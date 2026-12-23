"""MiniMax Code 客户端设备指纹：签到接口公共 query 的来源。

## 为什么签到必须带这一串 query（2026-12-23 实测）

上游 `minimax-cloud/api/v1/signin/*` 不只是 Bearer 接口 —— 它按**网页端**
的公共 query 识别调用来源。只带 `timezone_id` 时上游照样回 HTTP 200，
`claim_result=1`、`points=400`、连 `claim_id` 都给，但**不落积分明细**：

    缺 query：连续两次 claim，credit/details 里 `total_count` 不变（0 新增）
    补 query：一次 claim 后立刻多一条 granted_amount=400 / remaining=400

所以「签到没打通」不是没授权、也不用浏览器，是这串设备参数没发。
本模块负责把它们从客户端自己的落盘文件里取出来（取不到就用实测兜底值）。

字段来源（官方客户端 3.1.24）：

    deviceID        %APPDATA%\\MiniMax\\minimax-agent-cn-config.json → sharedUser.deviceID
    realUserID      同上 → sharedUser.realUserID（与 profile 的 user_id 一致）
    uuid            客户端 localStorage 里的设备 UUID（无公开文件；实测值 + 环境变量覆盖）
    desktop_version resources/app.asar → package.json 的 version
    version_code    客户端内置版本号（22201，可环境变量覆盖）

可覆盖项（多实例 / 换机器 / 客户端换目录）：

    MINIMAX_DEVICE_ID / MINIMAX_DEVICE_UUID / MINIMAX_USER_ID
    MINIMAX_VERSION_CODE / MINIMAX_DESKTOP_VERSION / MINIMAX_INSTALL_DIR

多账号池：**不要依赖本模块的全局身份**。每号的身份由 `core/identity.py` 派生
并落库，通过 `signin_query(identity=...)` 传入；这一份只作单号 / 无身份时的兜底。
"""
from __future__ import annotations

import json
import os
import struct
import time

#: 客户端 3.1.24 实测：localStorage 里的设备 UUID（服务端只要求存在且稳定）
DEVICE_UUID_FALLBACK = "9ada82bb-2bbd-462c-9488-a0d841006748"
#: 客户端安装后写入的 deviceID 兜底（真实值优先从 minimax-agent-cn-config.json 读；
#: 实测上游口径是 18 位纯数字，所以兜底也给同形态的值，别给短号）
DEVICE_ID_FALLBACK = "585078152464961539"
VERSION_CODE_FALLBACK = 22201
DESKTOP_VERSION_FALLBACK = "3.1.24"

#: 客户端安装目录候选（读 app.asar 里的 package.json 拿版本号，读不到就回落）
INSTALL_CANDIDATES = (
    r"D:\MiniMax Code",
    r"C:\Program Files\MiniMax Code",
    r"C:\Program Files (x86)\MiniMax Code",
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "MiniMax Code"),
)

_ASAR_CACHE: dict[str, str] = {}


def client_config_path() -> str:
    """客户端主配置（账号 / 设备标识都在里面）。"""
    appdata = os.environ.get("APPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Roaming")
    return os.path.join(appdata, "MiniMax", "minimax-agent-cn-config.json")


def read_client_config() -> dict:
    try:
        with open(client_config_path(), encoding="utf-8-sig") as handle:
            payload = json.load(handle)
    except Exception:  # noqa: BLE001 - 客户端没装/没登录时全部走兜底
        return {}
    return payload if isinstance(payload, dict) else {}


def _shared_user() -> dict:
    shared = read_client_config().get("sharedUser")
    return shared if isinstance(shared, dict) else {}


def device_id() -> str:
    override = os.environ.get("MINIMAX_DEVICE_ID", "").strip()
    if override:
        return override
    value = str(_shared_user().get("deviceID") or "").strip()
    return value or DEVICE_ID_FALLBACK


def real_user_id() -> str:
    override = os.environ.get("MINIMAX_USER_ID", "").strip()
    if override:
        return override
    return str(_shared_user().get("realUserID") or "").strip()


def device_uuid() -> str:
    override = os.environ.get("MINIMAX_DEVICE_UUID", "").strip()
    return override or DEVICE_UUID_FALLBACK


def version_code() -> int:
    override = os.environ.get("MINIMAX_VERSION_CODE", "").strip()
    try:
        return int(override) if override else VERSION_CODE_FALLBACK
    except ValueError:
        return VERSION_CODE_FALLBACK


def install_dir() -> str:
    override = os.environ.get("MINIMAX_INSTALL_DIR", "").strip()
    if override:
        return override
    for candidate in INSTALL_CANDIDATES:
        if candidate and os.path.isfile(os.path.join(candidate, "resources", "app.asar")):
            return candidate
    return ""


def _version_from_asar(path: str) -> str:
    """从 app.asar 头部直接读 package.json 的 version（不解包 400MB 的包）。"""
    if path in _ASAR_CACHE:
        return _ASAR_CACHE[path]
    version = ""
    try:
        with open(path, "rb") as handle:
            head = handle.read(16)
            if len(head) < 16:
                return ""
            size = struct.unpack("<I", head[4:8])[0]
            raw = handle.read(size)
            start = raw.find(b"{")
            if start < 0:
                return ""
            depth, in_str, esc, end = 0, False, False, -1
            for index in range(start, len(raw)):
                char = raw[index]
                if in_str:
                    if esc:
                        esc = False
                    elif char == 0x5C:
                        esc = True
                    elif char == 0x22:
                        in_str = False
                    continue
                if char == 0x22:
                    in_str = True
                elif char == 0x7B:
                    depth += 1
                elif char == 0x7D:
                    depth -= 1
                    if depth == 0:
                        end = index
                        break
            if end < 0:
                return ""
            header = json.loads(raw[start:end + 1].decode("utf-8"))
            entry = (header.get("files") or {}).get("package.json") or {}
            size = int(entry.get("size") or 0)
            if entry.get("unpacked") or size > 64 * 1024:
                return ""
            handle.seek(8 + size + int(entry.get("offset") or 0))
            version = str(json.loads(handle.read(size).decode("utf-8"))
                          .get("version") or "")
    except Exception:  # noqa: BLE001 - 版本号只影响 UA，读不到不算失败
        version = ""
    _ASAR_CACHE[path] = version
    return version


def desktop_version() -> str:
    override = os.environ.get("MINIMAX_DESKTOP_VERSION", "").strip()
    if override:
        return override
    base = install_dir()
    if base:
        version = _version_from_asar(os.path.join(base, "resources", "app.asar"))
        if version:
            return version
    return DESKTOP_VERSION_FALLBACK


def timezone_offset() -> int:
    """浏览器口径的时区偏移（东八区 = 28800 秒）。"""
    return int(-time.timezone if not time.localtime().tm_isdst else -time.altzone)


def signin_query(realm: str = "cn", extra: dict | None = None,
                 identity: dict | None = None) -> dict:
    """签到接口的完整公共 query（每次调用重新取 unix，避免缓存命中）。

    `identity` 是本**账号**的设备身份（`core/identity.py` 的 `of()` / `ensure()`）：
    给了就用它，没给才回落到本机客户端那一份。多号池必须给 —— 否则整池共用
    同一串 uuid/device_id/user_id，等于对上游自报「我们是一伙的」。
    """
    from admin.platform.minimax.core.endpoints import conf_of

    ident = identity if isinstance(identity, dict) else {}
    query = {
        "device_platform": "web",
        "biz_id": "3",
        "app_id": "3001",
        "version_code": str(ident.get("version_code") or version_code()),
        "unix": str(int(time.time() * 1000)),
        "timezone_offset": str(timezone_offset()),
        "is_desktop": "1",
        "desktop_version": str(ident.get("desktop_version") or desktop_version()),
        "sys_language": "zh",
        "lang": "zh",
        "uuid": str(ident.get("uuid") or device_uuid()),
        "device_id": str(ident.get("device_id") or device_id()),
        "os_name": "Windows",
        "browser_name": "Chrome",
        "browser_language": "zh-CN",
        "browser_platform": "Win32",
        "screen_width": "1920",
        "screen_height": "1080",
        "client": "desktop",
        "timezone_id": conf_of(realm)["timezone_id"],
    }
    # 显式给了身份就**绝不**回落本机客户端的那份：回落等于把本机登录用户
    # 的 realUserID 又挂到这个号身上 —— 那正是连坐的原始来源。uid 不是纯
    # 数字时宁可不发这个参数（`identity.of()` 已把非数字 uid 归一成空串）。
    if isinstance(identity, dict):
        user_id = str(identity.get("user_id") or "")
    else:
        user_id = real_user_id()
    if user_id:
        query["user_id"] = user_id
    if extra:
        query.update({k: v for k, v in extra.items() if v not in (None, "")})
    return query
