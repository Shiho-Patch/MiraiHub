"""Immutable UI bundles, atomic activation and retained assets for open sessions."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import zipfile
from pathlib import Path, PurePosixPath

from desktop.common import VERSION, atomic_json, data_dir

MAX_UPLOAD = 48 * 1024 * 1024
MAX_EXPANDED = 160 * 1024 * 1024
_LOCK = threading.Lock()
_ID = re.compile(r"[a-f0-9]{64}")


def store() -> Path:
    override = os.environ.get("ADMIN_UI_UPDATE_DIR")
    return Path(override) if override else data_dir() / "ui-bundles"


def _state() -> dict:
    try:
        value = json.loads((store() / "active.json").read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def active_root(default: Path) -> Path:
    state = _state()
    bundle = str(state.get("active", ""))
    # A backend upgrade falls back to its bundled, matching UI automatically.
    if state.get("backend_version") == VERSION and _ID.fullmatch(bundle):
        root = store() / bundle
        if (root / "index.html").is_file():
            return root
    return default


def asset_roots(default: Path) -> list[Path]:
    roots = [active_root(default), default]
    # Keep old content-hashed chunks available to tabs opened before activation.
    base = store()
    if base.is_dir():
        roots.extend(p for p in base.iterdir() if p.is_dir() and _ID.fullmatch(p.name))
    return roots


def status() -> dict:
    state = _state()
    return {"active": state.get("active", "") if state.get("backend_version") == VERSION else "",
            "backend_version": VERSION, "mode": "frontend"}


def activate(archive: Path) -> dict:
    """Validate everything before changing the pointer; never overwrite served files."""
    if archive.stat().st_size > MAX_UPLOAD:
        raise ValueError("热更新包不能超过 48 MB")
    with _LOCK:
        base = store()
        base.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix="staging-", dir=base))
        try:
            with zipfile.ZipFile(archive) as bundle:
                entries = bundle.infolist()
                names = [entry.filename for entry in entries]
                if len(entries) > 4096 or len(names) != len(set(names)):
                    raise ValueError("热更新包文件清单无效")
                if sum(entry.file_size for entry in entries) > MAX_EXPANDED:
                    raise ValueError("热更新包展开后过大")
                for entry in entries:
                    path = PurePosixPath(entry.filename)
                    if (path.is_absolute() or '..' in path.parts or chr(92) in entry.filename
                            or '\x00' in entry.filename
                            or path.as_posix() != entry.filename
                            or ':' in entry.filename or entry.is_dir()
                            or (entry.external_attr >> 16) & 0o170000 == 0o120000):
                        raise ValueError("热更新包包含非法路径或链接")
                manifest_entry = bundle.getinfo("ui-update.json")
                if manifest_entry.file_size > 1024 * 1024:
                    raise ValueError("热更新清单过大")
                manifest = json.loads(bundle.read(manifest_entry))
                if not isinstance(manifest, dict):
                    raise ValueError("热更新清单无效")
                if manifest.get("backend_version") != VERSION:
                    raise ValueError("更新包与当前后端版本不匹配，请先升级完整程序")
                files = manifest.get("files")
                if not isinstance(files, dict) or set(files) != set(names) - {"ui-update.json"}:
                    raise ValueError("热更新包文件清单不完整")
                if not {"index.html", "login.html", "join.html"} <= set(files):
                    raise ValueError("热更新包缺少入口页面")
                allowed = {'.html', '.js', '.css', '.json', '.svg', '.png', '.jpg', '.jpeg',
                           '.webp', '.ico', '.avif', '.woff', '.woff2', '.ttf', '.txt'}
                for name, digest in files.items():
                    if PurePosixPath(name).suffix.lower() not in allowed:
                        raise ValueError("热更新包包含非前端文件")
                    content = bundle.read(name)
                    if hashlib.sha256(content).hexdigest() != digest:
                        raise ValueError("热更新包文件校验失败")
                    target = staging / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                # Entry points may only reference assets included in this bundle.
                for name in ("index.html", "login.html", "join.html"):
                    html = (staging / name).read_text(encoding="utf-8")
                    for asset in re.findall(r'''(?:src|href)=["'](/admin/assets/[^"'?#]+)''', html):
                        if asset.removeprefix("/admin/") not in files:
                            raise ValueError("热更新包缺少入口引用的资源")
            identity = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
            destination = base / identity
            if not destination.exists():
                staging.rename(destination)
            atomic_json(base / "active.json", {"active": identity, "backend_version": VERSION})
            return {"ok": True, **status()}
        except (zipfile.BadZipFile, KeyError, TypeError, UnicodeError) as exc:
            raise ValueError("热更新包格式无效") from exc
        finally:
            if staging.exists():
                shutil.rmtree(staging)


def reset() -> dict:
    with _LOCK:
        atomic_json(store() / "active.json", {"active": "", "backend_version": VERSION})
    return {"ok": True, **status()}
