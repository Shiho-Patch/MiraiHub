"""LobsterAI 本机扫描：从客户端 SQLite 里读出模型凭证。

## 为什么是「读库」而不是「读文件」

别的 DSH 二开（QuWork）把密钥写进 `.dsh/.credentials.yaml`；LobsterAI 把它
放在 Electron userData 的 `lobsterai.sqlite` 里 —— `kv` 表的 `auth_tokens`
行，值是 `{"accessToken": "eyJ…", "refreshToken": "eyJ…"}`，**明文 JWT**。

所以：不需要 DPAPI / safeStorage 解密，也不需要设备流授权。
扫一下就能导入 —— 和 QuWork 同级的好情况。

## 只读打开，别锁库

客户端正在跑的时候，SQLite 有 `-wal` / `-shm`。用
`sqlite3.connect("file:...?mode=ro", uri=True)` 打开读，**绝不写** ——
写会撞上客户端的写锁，用户那边表现为「软件卡住」。

## kv 表里还有哪些有用的键

| 键 | 内容 | 用途 |
|---|---|---|
| `auth_tokens` | `{accessToken, refreshToken}` | ★ 模型凭证 |
| `auth_user` | `{yid, phone, nickname, userId, accountMode}` | `userId` 参数与账号名 |
| `installation_uuid` | `34ae3612-…` | 模型/余额接口要的 `uuid` 参数 |
| `app_config` | 模型与 provider 配置快照 | 兜底读默认模型 |
| `model_context_windows:<base>:<scope>:<uid>` | `{"deepseek-flash": 1000000}` | 上下文窗口 |
| `startup_auth_cache_v1` | 上次的模型目录缓存 | 离线兜底，别当权威 |
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path

logger = logging.getLogger("admin.platform.lobsterai.scan")

PLATFORM = "lobsterai"

#: kv 表里我们认的键
KV_AUTH_TOKENS = "auth_tokens"
KV_AUTH_USER = "auth_user"
KV_INSTALL_UUID = "installation_uuid"
KV_APP_CONFIG = "app_config"

#: 一个号的稳定身份从哪些字段派生（按优先级）
UID_FIELDS = ("yid", "userId", "phone", "nickname")


def mask(value: str, keep: int = 8) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= keep * 2:
        return text[:keep] + "***"
    return text[:keep] + "*" * 8 + text[-6:]


def data_dirs() -> list[Path]:
    """本机数据目录（不动盘符，交给 `core/paths.py`）。"""
    from admin.platform.lobsterai.core import paths

    out: list[Path] = []
    for raw in paths.data_dir_candidates(all_matches=True):
        path = Path(raw)
        if path.is_dir() and path not in out:
            out.append(path)
    return out


# ---------------------------------------------------------------------------
# 读 SQLite
# ---------------------------------------------------------------------------
def read_kv(data_dir: Path) -> dict:
    """读 `kv` 表全部键值（只读）。返回 `{key: 原始字符串}`。"""
    from admin.platform.lobsterai.core import paths

    path = paths.sqlite_file(str(data_dir))
    if not os.path.isfile(path):
        return {}
    uri = "file:%s?mode=ro" % path.replace("\\", "/")
    try:
        con = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error as exc:
        logger.info("LobsterAI 打开库失败 %s：%s", path, exc)
        return {}
    try:
        out: dict = {}
        for key, value in con.execute("select key, value from kv"):
            if isinstance(value, str):
                out[str(key)] = value
            elif isinstance(value, bytes):
                out[str(key)] = value.decode("utf-8", "replace")
        return out
    except sqlite3.Error as exc:
        logger.info("LobsterAI 读 kv 失败 %s：%s", path, exc)
        return {}
    finally:
        con.close()


def _loads(text) -> dict:
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_tokens(data_dir: Path) -> dict:
    """`auth_tokens` → `{accessToken, refreshToken}`（**含明文**）。"""
    data = _loads(read_kv(data_dir).get(KV_AUTH_TOKENS))
    access = str(data.get("accessToken") or "").strip()
    refresh = str(data.get("refreshToken") or "").strip()
    if not access:
        return {}
    return {"accessToken": access, "refreshToken": refresh}


def read_user(data_dir: Path) -> dict:
    return _loads(read_kv(data_dir).get(KV_AUTH_USER))


def read_app_config(data_dir: Path) -> dict:
    return _loads(read_kv(data_dir).get(KV_APP_CONFIG))


def read_installation_uuid(data_dir: Path) -> str:
    raw = (read_kv(data_dir).get(KV_INSTALL_UUID) or "").strip()
    if not raw:
        return ""
    return str(_loads(raw) or raw.strip('"') or raw)


def identity_of(data_dir: Path) -> dict:
    """扫描/导入共用的身份包（**不含 token** 的部分可以安全回前端）。"""
    from admin.platform.lobsterai.core import paths

    user = read_user(data_dir)
    config = read_app_config(data_dir)
    model_conf = (config.get("model") or {}) if isinstance(config, dict) else {}
    return {
        "installation_uuid": read_installation_uuid(data_dir),
        "user_id": str(user.get("userId") or ""),
        "yid": str(user.get("yid") or ""),
        "phone": str(user.get("phone") or ""),
        "nickname": str(user.get("nickname") or ""),
        "account_mode": str(user.get("accountMode") or ""),
        "default_model": str(model_conf.get("defaultModel") or ""),
        "default_provider": str(model_conf.get("defaultModelProvider") or ""),
        "first_keyfrom": str((config.get("keyfrom") or {}).get("firstKeyfrom")
                             or ""),
        "version": paths.client_version(),
    }


def uid_of(identity: dict) -> str:
    """账号稳定 id：优先用上游给的身份（换机导入也落同一行）。"""
    for field in UID_FIELDS:
        value = str(identity.get(field) or "").strip()
        if value:
            return "lb-%s" % value.replace("@", "_").replace(".", "_")[:60]
    import hashlib

    raw = "|".join(str(identity.get(f) or "") for f in UID_FIELDS)
    return "lb-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def uid_of_token(token: str) -> str:
    """没有 `auth_user` 时的兜底身份（同一个 token 稳定落同一行）。"""
    import hashlib

    digest = hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()
    return "lb-tk-%s" % digest[:12]


# ---------------------------------------------------------------------------
# 扫描 / 导入
# ---------------------------------------------------------------------------
def discover() -> dict:
    """扫描本机（**结果不含完整 token**，可以直接回给前端）。"""
    from admin.platform.lobsterai.core import paths

    dirs = data_dirs()
    installs = paths.install_dirs()
    items: list[dict] = []
    errors: list[str] = []

    for data_dir in dirs:
        try:
            tokens = read_tokens(data_dir)
            identity = identity_of(data_dir)
        except Exception as exc:  # noqa: BLE001 - 单个目录读失败不影响别的
            errors.append("%s: %s" % (data_dir, str(exc)[:120]))
            continue
        access = tokens.get("accessToken") or ""
        items.append({
            "source": str(data_dir),
            "data_dir": str(data_dir),
            "install_dir": installs[0] if installs else "",
            "client_version": identity.get("version") or "",
            "account_mode": identity.get("account_mode") or "",
            "user_id": identity.get("user_id") or "",
            "yid": identity.get("yid") or "",
            "phone": identity.get("phone") or "",
            "nickname": identity.get("nickname") or "",
            "default_model": identity.get("default_model") or "",
            "expires_in": token_ttl(access),
            "access_token": mask(access),
            "has_plain_credential": bool(access),
            "has_refresh_token": bool(tokens.get("refreshToken")),
            "db": paths.sqlite_file(str(data_dir)),
        })

    can_import = any(item["has_plain_credential"] for item in items)
    hint = ""
    if not items:
        hint = ("没找到 LobsterAI 的运行数据目录（应为 %%APPDATA%%\\LobsterAI，"
                "里面有 lobsterai.sqlite）。先在客户端登录一次，"
                "或在「客户端路径」里手动指定目录。")
    elif not can_import:
        hint = ("找到数据目录，但 lobsterai.sqlite 的 kv.auth_tokens 里没有"
                "accessToken。在客户端登录后重试（登录成功才会写这一行）。")
    return {
        "platform": PLATFORM,
        "data_dirs": [str(d) for d in dirs],
        "install_dirs": installs,
        "items": items,
        "can_import": can_import,
        "hint": hint,
        "errors": errors,
    }


def import_candidates() -> list[dict]:
    """给 `import_local` 用：完整 token + 身份 + 设备参数。"""
    from admin.platform.lobsterai.core import paths

    out: list[dict] = []
    seen: set[str] = set()
    for data_dir in data_dirs():
        tokens = read_tokens(data_dir)
        access = tokens.get("accessToken") or ""
        if not access or access in seen:
            continue
        seen.add(access)
        identity = identity_of(data_dir)
        out.append({
            "token": access,
            "access_token": access,
            "refresh_token": tokens.get("refreshToken") or "",
            "uid": uid_of(identity) if identity.get("user_id")
                   or identity.get("yid") else uid_of_token(access),
            "name": "LobsterAI %s" % (identity.get("nickname")
                                      or identity.get("user_id")
                                      or access[-6:]),
            "user_id": identity.get("user_id") or "",
            "yid": identity.get("yid") or "",
            "phone": identity.get("phone") or "",
            "nickname": identity.get("nickname") or "",
            "account_mode": identity.get("account_mode") or "",
            "installation_uuid": identity.get("installation_uuid") or "",
            "first_keyfrom": identity.get("first_keyfrom") or "",
            "version": identity.get("version") or "",
            "source": str(data_dir),
            "install_dir": paths.install_dirs()[0] if paths.install_dirs() else "",
        })
    return out


def token_ttl(token: str) -> int:
    """JWT 的剩余秒数（读 payload 的 `exp`，不验签）。

    `accessToken` 是标准 HS512 JWT：`{"sub":"205994","type":"access",
    "iat":…,"exp":…}`。解析失败就回 0（=「未知」），不要瞎猜。
    """
    try:
        import base64

        parts = str(token or "").split(".")
        if len(parts) != 3:
            return 0
        body = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(body).decode("utf-8"))
        exp = int(payload.get("exp") or 0)
        if not exp:
            return 0
        import time

        return max(0, exp - int(time.time()))
    except Exception:  # noqa: BLE001 - 形状不对就是未知
        return 0


def token_expires_at(token: str) -> int:
    """JWT 的 `exp`（秒级时间戳；解析失败回 0）。"""
    ttl = token_ttl(token)
    if not ttl:
        return 0
    import time

    return int(time.time()) + ttl


def capability_map() -> dict:
    """任意一个客户端目录的模型能力表（`{model_id: {contextWindow, …}}`）。

    来源是 kv 里的 `model_context_windows:*` 或 `app_config` 的 provider 表，
    给 `/v1/models` 兜底补字段用。读不到就返回空 —— 不编造数字。
    """
    from admin.platform.lobsterai.core import paths

    out: dict = {}
    for data_dir in data_dirs():
        kv = read_kv(data_dir)
        for key, value in kv.items():
            if not key.startswith("model_context_windows:"):
                continue
            for model_id, window in _loads(value).items():
                try:
                    window_int = int(window or 0)
                except (TypeError, ValueError):
                    continue
                if window_int > 0:
                    out.setdefault(str(model_id), {})["contextWindow"] = window_int
        config = _loads(kv.get(KV_APP_CONFIG))
        providers = config.get("providers") or {}
        if isinstance(providers, dict):
            for provider in providers.values():
                if not isinstance(provider, dict):
                    continue
                for item in provider.get("models") or []:
                    if not isinstance(item, dict):
                        continue
                    model_id = str(item.get("id") or "").strip()
                    if not model_id:
                        continue
                    entry = out.setdefault(model_id, {})
                    entry.setdefault("name", str(item.get("name") or model_id))
                    for src, dst in (("contextWindow", "contextWindow"),
                                     ("maxTokens", "maxTokens")):
                        value_int = int(item.get(src) or 0)
                        if value_int > 0:
                            entry.setdefault(dst, value_int)
                    if item.get("supportsImage") is not None:
                        entry.setdefault("input",
                                         ["text", "image"]
                                         if item.get("supportsImage")
                                         else ["text"])
        if out:
            return out
    return out
