"""平台插件：zip 安装 / 卸载 / 启停 / 打包。

## 插件长什么样

一个插件就是一个**平台包**（`admin/platform/<id>/` 那套契约：`install()` 自登记
`PlatformSpec`、可选 `mount_routers()` / `root_routes()`），外面再裹一层清单：

```
<id>/                    # zip 根目录（也允许 zip 根直接就是文件）
├── plugin.json          # 必需：id / version / name …
├── __init__.py          # 必需：必须定义 install()
└── …其余模块 / 资源
```

`plugin.json`：

```json
{
  "id": "qwenwork",
  "name": "千问办公",
  "version": "1.0.0",
  "description": "设备流授权 + COSY 签名",
  "author": "…",
  "homepage": "https://…",
  "requires_gateway": ">=1.6",
  "requires": ["httpx"],
  "platform_ids": ["qwenwork"]
}
```

## 装在哪

`<仓库>/plugins/<id>/`（可用 `MIRAIHUB_PLUGIN_DIR` 改）。这个目录会被追加进
`admin.platform.__path__`，于是 `import admin.platform.<id>` 照常可用 —— 不需要
自定义 import hook，也不会被仓库升级覆盖（仓库里的 `admin/platform/` 才是内建插件）。

## 什么时候生效

**重启后**（`python main.py --restart`）。平台包是进程级模块：热装载会让
`sys.modules`、路由表、在途请求看到不一致的状态，收益远小于风险。安装/启停接口
一律回 `restart_required: true`，由调用方决定何时重启。

## 安全边界

zip 是**不可信输入**：只收白名单后缀、禁绝对路径与 `..`、禁符号链接、限体积与
条目数；`id` 必须匹配 `^[a-z][a-z0-9_]{1,31}$` 且与包目录同名；`__init__.py` 必须
定义 `install()`。装完不会自动执行任何代码 —— 下次启动才 import。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass, field

from sqlalchemy import DateTime

logger = logging.getLogger("admin.platform.plugin")

#: 清单文件名（zip 内必须存在）。
MANIFEST_NAME = "plugin.json"

#: 允许出现在插件包里的后缀。**故意收得很紧**：插件是能 import 的代码，
#: 但不该顺手塞进可执行文件 / 二进制 / 任意资源。
ALLOWED_SUFFIXES = frozenset({
    ".py", ".json", ".md", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".ico",
    ".css", ".html", ".jinja", ".yaml", ".yml", ".toml", ".sql",
})

#: 明确拒绝的目录/文件名（打包产物、缓存、版本控制元数据）。
FORBIDDEN_PARTS = frozenset({"__pycache__", ".git", ".svn", ".idea", ".vscode",
                             "node_modules", ".pytest_cache"})

#: 单个插件包的体积与条目上限。
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 4000

#: 插件 id = 包名，必须是合法 Python 标识符且小写。
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_VERSION_RE = re.compile(r"^\d+\.\d+(\.\d+)?([-+][0-9A-Za-z.\-]+)?$")

#: 启停状态的进程内缓存（秒）。装配期读一次就够，接口读可以稍旧。
_STATE_TTL = 5.0
_state_cache: dict = {"at": 0.0, "enabled": {}}


class PluginError(ValueError):
    """插件操作被拒绝（给用户看的可读原因）。"""


@dataclass
class Manifest:
    id: str
    name: str = ""
    version: str = ""
    description: str = ""
    author: str = ""
    homepage: str = ""
    requires_gateway: str = ""
    requires: list[str] = field(default_factory=list)
    platform_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "version": self.version,
            "description": self.description, "author": self.author,
            "homepage": self.homepage, "requires_gateway": self.requires_gateway,
            "requires": list(self.requires), "platform_ids": list(self.platform_ids),
        }


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------
def plugin_dir() -> pathlib.Path:
    """插件安装目录（`<仓库>/plugins`，可用 `MIRAIHUB_PLUGIN_DIR` 覆盖）。"""
    override = (os.getenv("MIRAIHUB_PLUGIN_DIR") or "").strip()
    if override:
        return pathlib.Path(override).expanduser().resolve()
    # admin/platform/plugin.py → parents[2] = 仓库根
    return pathlib.Path(__file__).resolve().parents[2] / "plugins"


def builtin_dir() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parent


def _display_path(path: pathlib.Path) -> str:
    """尽量给仓库相对路径；插件目录被指到仓库外（`MIRAIHUB_PLUGIN_DIR`）时给绝对路径。"""
    root = pathlib.Path(__file__).resolve().parents[2]
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def ensure_plugin_path() -> pathlib.Path:
    """把插件目录追加进 `admin.platform.__path__`（幂等），并确保目录存在。

    追加 `__path__` 而不是写自定义 finder：Python 的包查找本来就支持多目录，
    `import admin.platform.<id>` 零改动可用，也不必处理 spec/loader 的细节。
    """
    import admin.platform as pkg

    directory = plugin_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # noqa: BLE001 - 只读部署：装不了插件但不该崩
        logger.warning("插件目录不可创建（%s）：%s", directory, exc)
    text = str(directory)
    if text not in list(pkg.__path__):
        pkg.__path__.append(text)
    return directory


# ---------------------------------------------------------------------------
# 清单与 zip 校验
# ---------------------------------------------------------------------------
def parse_manifest(raw: dict) -> Manifest:
    if not isinstance(raw, dict):
        raise PluginError("plugin.json 必须是对象")
    pid = str(raw.get("id") or "").strip().lower()
    if not _ID_RE.match(pid):
        raise PluginError(
            "plugin.json 的 id 不合法（要求 %s）：%r" % (_ID_RE.pattern, raw.get("id")))
    version = str(raw.get("version") or "").strip()
    if version and not _VERSION_RE.match(version):
        raise PluginError("plugin.json 的 version 不是语义化版本：%r" % version)

    def _list(key: str) -> list[str]:
        value = raw.get(key) or []
        if isinstance(value, str):
            value = [value]
        return [str(item).strip() for item in value if str(item).strip()]

    return Manifest(
        id=pid,
        name=str(raw.get("name") or pid),
        version=version,
        description=str(raw.get("description") or ""),
        author=str(raw.get("author") or ""),
        homepage=str(raw.get("homepage") or ""),
        requires_gateway=str(raw.get("requires_gateway") or ""),
        requires=_list("requires"),
        platform_ids=_list("platform_ids"),
    )


def _safe_member(name: str) -> bool:
    """zip 条目名是否安全（无绝对路径 / 无 `..` / 无盘符 / 无黑名单目录）。"""
    if not name or name.startswith(("/", "\\")):
        return False
    normalized = name.replace("\\", "/")
    if ".." in normalized.split("/"):
        return False
    if re.match(r"^[A-Za-z]:", normalized):
        return False
    for part in normalized.split("/"):
        if part in FORBIDDEN_PARTS:
            return False
    return True


def inspect_zip(zip_path: pathlib.Path) -> tuple[Manifest, str, list[str]]:
    """校验 zip 并返回 `(清单, 包内根前缀, 文件列表)`。不落盘。"""
    try:
        with zipfile.ZipFile(zip_path) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, OSError) as exc:
        raise PluginError("不是可读的 zip：%s" % exc) from exc
    if not infos:
        raise PluginError("zip 是空的")
    if len(infos) > MAX_ENTRIES:
        raise PluginError("zip 条目过多（%d > %d）" % (len(infos), MAX_ENTRIES))

    total = 0
    names: list[str] = []
    for info in infos:
        name = info.filename
        if not _safe_member(name):
            raise PluginError("zip 里有不安全的路径：%r" % name)
        # 符号链接（unix mode 的 S_IFLNK）一律拒绝：解压时会指向包外。
        mode = (info.external_attr >> 16) & 0xF000
        if mode == 0xA000:
            raise PluginError("zip 里有符号链接：%r" % name)
        if info.is_dir():
            continue
        suffix = pathlib.PurePosixPath(name.replace("\\", "/")).suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            raise PluginError("zip 里有不允许的文件类型：%r" % name)
        total += info.file_size
        if total > MAX_TOTAL_BYTES:
            raise PluginError("zip 解压后超过 %d MB" % (MAX_TOTAL_BYTES // 1024 // 1024))
        names.append(name.replace("\\", "/"))

    manifest_name = next((n for n in names if n == MANIFEST_NAME), "")
    prefix = ""
    if not manifest_name:
        # 允许「zip 根只有一个目录」，清单在那个目录里。
        roots = {n.split("/", 1)[0] for n in names if "/" in n}
        if len(roots) != 1:
            raise PluginError("zip 里找不到 %s（根目录必须只有清单或唯一一个包目录）"
                              % MANIFEST_NAME)
        prefix = roots.pop() + "/"
        manifest_name = prefix + MANIFEST_NAME
        if manifest_name not in names:
            raise PluginError("zip 里找不到 %s" % MANIFEST_NAME)

    with zipfile.ZipFile(zip_path) as archive:
        try:
            raw = json.loads(archive.read(manifest_name).decode("utf-8"))
        except (ValueError, KeyError, UnicodeDecodeError) as exc:
            raise PluginError("%s 解析失败：%s" % (MANIFEST_NAME, exc)) from exc
    manifest = parse_manifest(raw)
    if prefix and prefix.rstrip("/") != manifest.id:
        raise PluginError("包目录名 %r 与 plugin.json 的 id %r 不一致"
                          % (prefix.rstrip("/"), manifest.id))
    init_name = prefix + "__init__.py"
    if init_name not in names:
        raise PluginError("插件包缺少 __init__.py")
    with zipfile.ZipFile(zip_path) as archive:
        init_text = archive.read(init_name).decode("utf-8", "replace")
    if "def install(" not in init_text:
        raise PluginError("插件包的 __init__.py 必须定义 install()")
    return manifest, prefix, names


def _sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# 状态（DB）
# ---------------------------------------------------------------------------
def _db():
    from admin.db import SessionLocal

    return SessionLocal()


def _row_to_dict(row) -> dict:
    return {
        "id": row.id,
        "version": row.version or "",
        "source": row.source or "zip",
        "enabled": bool(row.enabled),
        "checksum": row.checksum or "",
        "path": row.path or "",
        "installed_at": row.installed_at.isoformat() if row.installed_at else None,
        "manifest": _safe_json(row.manifest),
    }


def _safe_json(raw: str) -> dict:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _read_state(result: dict[str, dict]) -> None:
    from admin.models import PlatformPlugin

    with _db() as db:
        for row in db.query(PlatformPlugin).all():
            result[row.id] = _row_to_dict(row)


def _ensure_table() -> bool:
    """老库升级后第一次装配早于 `init_db()` —— 就地补建 `platform_plugins`。

    为什么必须在这里补：平台装配发生在 app 启动的最前面（`admin/platform`
    的 `install()`），而建表在 `admin/db.py::init_db()` 里、要更晚。不补的话
    升级后第一次启动会读不到表，把「用户停用过的插件」全部按启用装配，
    第二次启动才正常 —— 表现是「停用了又自己活过来」。

    建不出来（只读库 / 无 DDL 权限 / 非本地库）就照旧退回「按全部启用」，
    绝不因为建表失败挡住启动。
    """
    try:
        from admin.db import Base, engine  # noqa: F401 - 导入即注册元数据
        from admin.models import PlatformPlugin

        PlatformPlugin.__table__.create(bind=engine, checkfirst=True)
        return True
    except Exception:  # noqa: BLE001 - 建不出来不影响装配
        logger.debug("platform_plugins 建表失败", exc_info=True)
        return False


def state_map(*, refresh: bool = False) -> dict[str, dict]:
    """全部插件状态（DB）。读不到库时返回空 dict —— 调用方按「全部启用」处理。"""
    now = time.monotonic()
    if not refresh and _state_cache["at"] and now - _state_cache["at"] < _STATE_TTL:
        return dict(_state_cache["enabled"])
    result: dict[str, dict] = {}
    try:
        _read_state(result)
    except Exception as exc:  # noqa: BLE001 - 库不可用不能挡住装配
        if not _ensure_table():
            logger.warning("读取插件状态失败（按全部启用处理）：%s", exc)
            return dict(_state_cache["enabled"])
        try:
            result.clear()
            _read_state(result)
        except Exception as again:  # noqa: BLE001 - 建完还读不到就认命
            logger.warning("读取插件状态失败（按全部启用处理）：%s", again)
            return dict(_state_cache["enabled"])
    _state_cache.update({"at": now, "enabled": dict(result)})
    return result


def disabled_ids(*, refresh: bool = False) -> set[str]:
    return {pid for pid, row in state_map(refresh=refresh).items()
            if not row.get("enabled", True)}


def invalidate_state() -> None:
    _state_cache.update({"at": 0.0, "enabled": {}})


def _upsert(plugin_id: str, **fields) -> dict:
    from admin.models import PlatformPlugin

    with _db() as db:
        row = db.query(PlatformPlugin).filter(PlatformPlugin.id == plugin_id).first()
        if row is None:
            row = PlatformPlugin(id=plugin_id)
            db.add(row)
        for key, value in fields.items():
            setattr(row, key, value)
        db.commit()
        db.refresh(row)
        payload = _row_to_dict(row)
    invalidate_state()
    return payload


# ---------------------------------------------------------------------------
# 列表
# ---------------------------------------------------------------------------
def installed_ids() -> list[str]:
    """磁盘上已安装的插件 id（`plugins/<id>/__init__.py` 存在即算）。"""
    directory = plugin_dir()
    if not directory.is_dir():
        return []
    out = []
    for child in sorted(directory.iterdir()):
        if child.is_dir() and (child / "__init__.py").is_file() and _ID_RE.match(child.name):
            out.append(child.name)
    return out


def builtin_ids() -> list[str]:
    """内建平台包 id（`admin/platform/<id>/__init__.py` 里定义了 `install()`）。"""
    root = builtin_dir()
    out = []
    try:
        children = sorted(root.iterdir())
    except OSError:  # 冻结后磁盘上没有这个目录
        children = []
    for child in children:
        if not child.is_dir() or child.name.startswith(("_", ".")):
            continue
        init = child / "__init__.py"
        if not init.is_file():
            continue
        try:
            text = init.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "def install(" in text:
            out.append(child.name)
    if not out:
        # 冻结运行时（PyInstaller 的 EXE / Android 的 zip）`admin/platform/<id>/`
        # 只在归档里，磁盘上没有目录和 `__init__.py` 可扫。不兜这一下，插件控制台
        # 在客户端里恒为空 —— 源码跑得好好的，一打包就「没有插件可管」。
        # 归档清单本来就是权威来源，id 取模块名最后一段。
        from admin.platform import loader

        out = [mod.rsplit(".", 1)[-1] for mod in loader.BUILTIN]
    return out


def list_plugins() -> list[dict]:
    """内建 + 已安装插件的合并视图（给 API / CLI / 控制台）。"""
    from admin.platform import loader

    states = state_map()
    loaded = set(loader.status().get("loaded") or [])
    failures = loader.status().get("failed") or {}
    builtin_set = set(builtin_ids())
    installed_set = set(installed_ids())
    items: list[dict] = []
    seen: set[str] = set()
    for pid in sorted(builtin_set | installed_set):
        if pid in seen:
            continue
        seen.add(pid)
        state = states.get(pid) or {}
        module = "admin.platform.%s" % pid
        is_builtin = pid in builtin_set
        is_installed = pid in installed_set
        manifest = state.get("manifest") or {}
        items.append({
            "id": pid,
            "name": manifest.get("name") or pid,
            "version": state.get("version") or manifest.get("version") or "",
            # 装了插件就以插件为准（哪怕内建源码还在）：这正是「改完内建 → 打包 →
            # 导入即更新」的路径。
            "source": "zip" if is_installed else "builtin",
            "enabled": bool(state.get("enabled", True)),
            "installed": True,
            "uninstallable": is_installed,
            "overrides_builtin": is_builtin and is_installed,
            "loaded": module in loaded,
            "error": failures.get(module) or "",
            "path": state.get("path") or (
                _display_path(plugin_dir() / pid) if is_installed else ""),
            "installed_at": state.get("installed_at"),
            "checksum": state.get("checksum") or "",
            "manifest": manifest,
        })
    # 库里有行、磁盘上却没了的（被手工删目录）：也要显示，否则用户以为它还在。
    for pid, state in states.items():
        if pid in seen:
            continue
        items.append({
            "id": pid, "name": pid, "version": state.get("version") or "",
            "source": state.get("source") or "zip",
            "enabled": bool(state.get("enabled", True)), "installed": False,
            "uninstallable": True, "overrides_builtin": False, "loaded": False,
            "error": "插件目录不存在（已被手工删除）",
            "path": state.get("path") or "", "installed_at": state.get("installed_at"),
            "checksum": state.get("checksum") or "", "manifest": state.get("manifest") or {},
        })
    return items


# ---------------------------------------------------------------------------
# 安装 / 卸载 / 启停 / 打包
# ---------------------------------------------------------------------------
def install_from_zip(zip_path: pathlib.Path, *, replace: bool = False,
                     override: bool = False) -> dict:
    """校验并安装一个插件包。**不 import、不执行**；重启后由 loader 装配。

    `override=True` 允许**覆盖内建平台**：装到 `plugins/<id>` 后，装配期优先加载
    插件那份（仓库里的 `admin/platform/<id>/` 源码可以留着，也可以删）。
    这就是「改了内建源码 → 打包 → 导入即更新」的路径。
    """
    zip_path = pathlib.Path(zip_path)
    if not zip_path.is_file():
        raise PluginError("安装包不存在：%s" % zip_path)
    manifest, prefix, _names = inspect_zip(zip_path)
    pid = manifest.id
    is_builtin = pid in set(builtin_ids())
    if is_builtin and not override:
        raise PluginError(
            "id %r 与内建平台同名：这是「覆盖内建」操作，请显式传 override"
            "（CLI: --override / API: ?override=true）。"
            "覆盖后装配期优先加载插件那份；卸载插件即回到内建实现。" % pid)
    target = plugin_dir() / pid
    if target.exists() and not replace:
        raise PluginError("插件 %r 已安装（要覆盖请传 replace）" % pid)

    ensure_plugin_path()
    staging = pathlib.Path(tempfile.mkdtemp(prefix="plugin-%s-" % pid,
                                            dir=str(plugin_dir().parent)))
    try:
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(staging)
        source = staging / prefix.rstrip("/") if prefix else staging
        if not source.is_dir():
            raise PluginError("解压后找不到插件目录")
        # 先写 DB 行（失败就整体回滚，不留半个插件在磁盘上）。
        backup = None
        if target.exists():
            backup = target.with_name(target.name + ".old-%d" % int(time.time()))
            shutil.move(str(target), str(backup))
        try:
            shutil.move(str(source), str(target))
            row = _upsert(
                pid, version=manifest.version, source="zip", enabled=1,
                checksum=_sha256(zip_path),
                manifest=json.dumps(manifest.to_dict(), ensure_ascii=False),
                path=_display_path(target),
            )
        except Exception:
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            if backup is not None and backup.exists():
                shutil.move(str(backup), str(target))
            raise
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    logger.info("插件 %s %s 已安装（重启后生效）", pid, manifest.version)
    return {"plugin": row, "restart_required": True}


def _storage_names(pid: str) -> set[str]:
    """这个插件在库里可能用到的落库平台名（`accounts.platform` / `model_configs.platform`
    / `schedules.platform`）。注册表里已登记的 spec 的 `storage()` + 插件 id 本身。"""
    names = {pid}
    try:
        from admin.platform import mount, registry

        package = "admin.platform.%s" % pid
        for spec in registry.all_platforms(enabled_only=False):
            if mount.package_of(spec) == package:
                names.add(str(spec.storage() or spec.id).lower())
    except Exception:  # noqa: BLE001 - 拿不到就只用 id
        pass
    return names


def _row_dict(row, model) -> dict:
    return {column.name: getattr(row, column.name)
            for column in model.__table__.columns}


def purge_platform_data(pid: str, *, snapshot: bool = True) -> dict:
    """清掉这个平台**留在库里的运行时数据**：模型配置、定时任务。

    为什么必须清：平台卸载后如果 `model_configs` / `schedules` 还留着，
    `/v1/models` 会继续下发一个已经不存在的平台的模型、调度器会继续尝试跑
    它的任务（`_platform_runner` 找不到平台就静默跳过，但任务行会一直挂着），
    排查时非常干扰。账号与用量日志**不动**（那是历史数据）。

    **删之前先落一份快照**（`backups/plugin-purge-<id>-<时间戳>.json`）：
    模型配置是同步出来的心血，删掉后没有账号就再也同步不回来，所以清理必须
    可回滚 —— 用 `restore_purge()` 或 CLI 的 `restore-purge` 恢复。
    """
    from admin.models import ModelConfig, Schedule

    names = _storage_names(pid)
    removed = {"model_configs": 0, "schedules": 0, "snapshot": ""}
    try:
        with _db() as db:
            model_rows = db.query(ModelConfig).filter(
                ModelConfig.platform.in_(sorted(names))).all()
            schedule_rows = db.query(Schedule).filter(
                Schedule.platform.in_(sorted(names))).all()
            if snapshot and (model_rows or schedule_rows):
                payload = {
                    "plugin": pid,
                    "storage_names": sorted(names),
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "model_configs": [_row_dict(row, ModelConfig) for row in model_rows],
                    "schedules": [_row_dict(row, Schedule) for row in schedule_rows],
                }
                # 快照目录可用 `MIRAIHUB_PLUGIN_BACKUP_DIR` 改（测试指向临时目录，
                # 免得每次跑单测都在仓库 backups/ 里堆一份 demo 快照）。
                override = (os.getenv("MIRAIHUB_PLUGIN_BACKUP_DIR") or "").strip()
                backup_dir = (pathlib.Path(override).expanduser()
                              if override
                              else pathlib.Path(__file__).resolve().parents[2] / "backups")
                backup_dir.mkdir(parents=True, exist_ok=True)
                path = backup_dir / ("plugin-purge-%s-%s.json"
                                     % (pid, time.strftime("%Y%m%d-%H%M%S")))
                path.write_text(json.dumps(payload, ensure_ascii=False, default=str,
                                           indent=2), encoding="utf-8")
                removed["snapshot"] = _display_path(path)
            removed["model_configs"] = (
                db.query(ModelConfig)
                .filter(ModelConfig.platform.in_(sorted(names)))
                .delete(synchronize_session=False) or 0)
            removed["schedules"] = (
                db.query(Schedule)
                .filter(Schedule.platform.in_(sorted(names)))
                .delete(synchronize_session=False) or 0)
            db.commit()
    except Exception as exc:  # noqa: BLE001 - 清理失败不能挡住卸载本身
        logger.warning("清理平台 %s 的模型/任务失败：%s", pid, exc)
    return removed


def restore_purge(path: pathlib.Path) -> dict:
    """把 `purge_platform_data` 的快照导回去（模型配置 + 定时任务）。"""
    from datetime import datetime

    from admin.models import ModelConfig, Schedule

    path = pathlib.Path(path)
    if not path.is_file():
        raise PluginError("快照不存在：%s" % path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise PluginError("快照解析失败：%s" % exc) from exc

    def _coerce(model, row: dict) -> dict:
        out = {}
        for column in model.__table__.columns:
            if column.name not in row:
                continue
            value = row[column.name]
            if value is not None and isinstance(column.type, DateTime) \
                    and isinstance(value, str):
                try:
                    value = datetime.fromisoformat(value)
                except ValueError:
                    value = None
            out[column.name] = value
        return out

    restored = {"model_configs": 0, "schedules": 0}
    with _db() as db:
        for row in payload.get("model_configs") or []:
            db.add(ModelConfig(**_coerce(ModelConfig, row)))
            restored["model_configs"] += 1
        for row in payload.get("schedules") or []:
            db.add(Schedule(**_coerce(Schedule, row)))
            restored["schedules"] += 1
        db.commit()
    logger.info("已从 %s 恢复模型 %d / 任务 %d", path.name,
                restored["model_configs"], restored["schedules"])
    return restored


def unload_runtime(pid: str) -> dict:
    """**热卸载**：把平台从注册表摘掉、撤掉它的管理路由、清空选路缓存。

    做完之后：控制台卡片立刻消失、`/v1/*` 不再选到它、`/api/<id>/*` 返回 404。
    模块本身还留在 `sys.modules`（下次重启才真正消失），但已经没有任何入口
    能走到它 —— 这是「卸载立刻生效」的关键。
    """
    result = {"specs": [], "routes": 0, "caches_cleared": False}
    package = "admin.platform.%s" % pid
    try:
        from admin.platform import mount, registry

        for spec_id, spec in list(registry._REGISTRY.items()):
            if mount.package_of(spec) == package:
                registry._REGISTRY.pop(spec_id, None)
                result["specs"].append(spec_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("从注册表摘掉平台 %s 失败：%s", pid, exc)
    try:
        from admin.server import app

        routes = getattr(getattr(app, "router", None), "routes", None)
        if isinstance(routes, list):
            prefix = "/api/%s" % pid

            def _hits(route) -> bool:
                # 这一版 FastAPI 把 `include_router` 的结果包成 `_IncludedRouter`
                # （`path` 为空，真正的路由在 `original_router` 里），只看
                # `route.path` 会一条都匹配不到 —— 必须连内层前缀一起看。
                inner = getattr(route, "original_router", None)
                if inner is not None:
                    inner_prefix = str(getattr(inner, "prefix", "") or "")
                    if inner_prefix.startswith(prefix):
                        return True
                    return any(str(getattr(item, "path", "")).startswith(prefix)
                               for item in getattr(inner, "routes", []) or [])
                return str(getattr(route, "path", "")).startswith(prefix)

            keep = [route for route in routes if not _hits(route)]
            result["routes"] = len(routes) - len(keep)
            if result["routes"]:
                routes[:] = keep
                # 父路由可能按「版本号」缓存了展开后的路由表：改完列表要顶一下，
                # 否则被摘掉的路由还会被命中。
                router = getattr(app, "router", None)
                for name in dir(router):
                    if name.endswith("_version"):
                        try:
                            value = getattr(router, name)
                            if isinstance(value, int):
                                setattr(router, name, value + 1)
                        except Exception:  # noqa: BLE001 - 顶不动就算了
                            pass
    except Exception as exc:  # noqa: BLE001 - 撤路由失败只影响管理接口
        logger.warning("撤销平台 %s 的管理路由失败：%s", pid, exc)
    try:
        from admin.platform import dispatch

        dispatch._invalidate_candidates()
        dispatch._health_cache.clear()
        dispatch._disabled_cache.update({"at": 0.0, "value": None})
        result["caches_cleared"] = True
    except Exception:  # noqa: BLE001 - 缓存清不掉只是短暂不一致
        pass
    return result


def uninstall(plugin_id: str, *, force: bool = False) -> dict:
    """卸载插件：**立刻生效**（卡片消失、模型与任务清掉），下次重启彻底消失。

    顺序：先热卸载（注册表 / 路由 / 缓存）→ 清模型与任务 → 删目录与状态行。
    任何一步失败都只记日志，不影响其它步骤 —— 卸载是「让它消失」，不是事务。
    """
    pid = str(plugin_id or "").strip().lower()
    if not _ID_RE.match(pid):
        raise PluginError("插件 id 不合法：%r" % plugin_id)
    if pid in set(builtin_ids()) and pid not in set(installed_ids()):
        raise PluginError("内建插件不能卸载（只能停用）；装了覆盖插件时才能卸覆盖层")
    accounts = 0
    try:
        from admin.models import Account

        with _db() as db:
            accounts = db.query(Account).filter(Account.platform == pid).count()
    except Exception as exc:  # noqa: BLE001 - 数不出来就按 0，别因为一次查询失败卸不掉
        logger.warning("统计插件 %s 的账号数失败：%s", pid, exc)
    if accounts and not force:
        raise PluginError("插件 %r 名下还有 %d 个账号：先迁走/删除账号，或用 force=true 强制卸载"
                          % (pid, accounts))
    # 覆盖内建的插件：卸掉覆盖层要回到内建实现，所以**不能**热卸载、也不能清数据。
    overrides_builtin = pid in set(builtin_ids())
    if overrides_builtin:
        target = plugin_dir() / pid
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        try:
            from admin.models import PlatformPlugin

            with _db() as db:
                db.query(PlatformPlugin).filter(PlatformPlugin.id == pid).delete()
                db.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("删除插件 %s 的状态行失败：%s", pid, exc)
        invalidate_state()
        logger.info("插件 %s 的覆盖层已卸载：回到内建实现（重启后生效）", pid)
        return {"id": pid, "restart_required": True, "overrides_builtin": True,
                "removed": {"model_configs": 0, "schedules": 0},
                "note": "覆盖层已删除，下次启动回到仓库里的内建实现"}

    runtime = unload_runtime(pid)
    removed = purge_platform_data(pid)
    target = plugin_dir() / pid
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    try:
        from admin.models import PlatformPlugin

        with _db() as db:
            db.query(PlatformPlugin).filter(PlatformPlugin.id == pid).delete()
            db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("删除插件 %s 的状态行失败：%s", pid, exc)
    invalidate_state()
    logger.info("插件 %s 已卸载：摘掉 %d 个 spec、撤 %d 条路由、清模型 %d / 任务 %d",
                pid, len(runtime["specs"]), runtime["routes"],
                removed["model_configs"], removed["schedules"])
    return {"id": pid, "removed_accounts_warning": accounts,
            "removed": removed, "runtime": runtime,
            # 卡片与路由已经立刻消失；重启只是把模块从内存里彻底清掉。
            "restart_required": False,
            "note": "已立即生效；下次重启时模块不再装载"}


def set_enabled(plugin_id: str, enabled: bool) -> dict:
    """启停插件。**下次启动**才真正生效（被停用的插件连 import 都不会发生）。

    要「立刻不参与调度」请用网关层的禁用开关（`/api/gateway/disable`）——
    那是运行期即时生效、且账号仍可管理的另一套开关。"""
    pid = str(plugin_id or "").strip().lower()
    if not _ID_RE.match(pid):
        raise PluginError("插件 id 不合法：%r" % plugin_id)
    builtin = pid in set(builtin_ids())
    if not builtin and pid not in set(installed_ids()):
        raise PluginError("插件 %r 未安装" % pid)
    # 记下来源：否则给内建平台切开关时会留下一行 `source=zip`，看起来像第三方插件。
    row = _upsert(pid, enabled=1 if enabled else 0,
                  source="builtin" if builtin else "zip")
    logger.info("插件 %s 已%s（重启后生效）", pid, "启用" if enabled else "停用")
    return {"plugin": row, "restart_required": True}


def pack(plugin_id: str, out_path: pathlib.Path | None = None,
         *, version: str = "1.0.0") -> pathlib.Path:
    """把一个插件（内建或已安装）打成 zip，用于分发 / 备份。

    内建插件没有 `plugin.json`：按包内容生成一份最小清单（`version` 默认 1.0.0，
    可用参数覆盖），平台 id 取自注册表里已装配的 spec。
    """
    pid = str(plugin_id or "").strip().lower()
    if not _ID_RE.match(pid):
        raise PluginError("插件 id 不合法：%r" % plugin_id)
    source = None
    if (plugin_dir() / pid / "__init__.py").is_file():
        source = plugin_dir() / pid
    elif (builtin_dir() / pid / "__init__.py").is_file():
        source = builtin_dir() / pid
    if source is None:
        raise PluginError("插件 %r 不存在" % pid)
    manifest_path = source / MANIFEST_NAME
    manifest = {"id": pid, "name": pid, "version": version}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise PluginError("现有 plugin.json 解析失败：%s" % exc) from exc
    else:
        # 内建插件没有清单：打包时按包内容生成一份最小清单（id/版本/平台 id）。
        # 先装配一次平台，否则注册表是空的、拿不到 label 与 notes。
        try:
            from admin.platform import loader, registry

            loader.load_platforms()
            spec = registry.get(pid)
            if spec is not None:
                manifest = {"id": pid, "name": spec.label, "version": version,
                            "description": spec.notes or "",
                            "platform_ids": [spec.id]}
        except Exception:  # noqa: BLE001 - 生成不了就用最小清单
            pass
        manifest_path = None
    out_path = pathlib.Path(out_path or ("%s.zip" % pid))
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as archive:
        if manifest_path is None:
            archive.writestr("%s/%s" % (pid, MANIFEST_NAME),
                             json.dumps(manifest, ensure_ascii=False, indent=2))
        for path in sorted(source.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(source)
            if any(part in FORBIDDEN_PARTS for part in rel.parts):
                continue
            if path.suffix.lower() not in ALLOWED_SUFFIXES:
                continue
            archive.write(path, "%s/%s" % (pid, rel.as_posix()))
    return out_path
