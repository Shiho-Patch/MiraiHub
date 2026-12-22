"""设备身份档案（`X-Device-Id` / `X-Channel-Device-Id` / `X-Device-Name`）。

## 这是什么（2026-12-22 复刻客户端 5.13.2）

客户端 `main/server.js` 里有一个独立的**出站头提供器** `device-report`，只在
三条路径上注入设备身份：

    /auth/state$                                    ← 设备授权发起
    /auth-v2/realms/<realm>/signin/<id>/login$      ← 新登录端点
    /auth/sessions/report$                          ← 设备会话上报

    ownedHeaders: X-Device-Id, X-Channel-Device-Id, X-Device-Name
    X-Device-Id = X-Channel-Device-Id = getStableDeviceId()   // 小写 GUID
    X-Device-Name = encodeURIComponent(getFriendlyDeviceName())

真机口径：Windows 上 `getStableDeviceId()` 取
`HKLM\\SOFTWARE\\Microsoft\\Cryptography` 的 `MachineGuid`；`X-Device-Name`
取主机名。也就是说真机是「一台机器一个 GUID」，设备名往往还带 `DESKTOP-`
前缀 —— 同一个操作员的多台机器之间是可关联的。

## 号池口径：**一号生成一套，绑死在该号凭证里**

上面那套真机口径搬到号池就是灾难：几十个号共用同一串 GUID / 同一个主机名，
上游做一次关联就能把整池串成一窝。所以这里的规则是：

    1 **随机生成，不写死、不派生**：`new_profile()` 用 `secrets`/`uuid4`
      现造一组值，只有当这个号第一次需要设备身份时才造一次。
    2 **绑定进凭证**：生成后立刻写进这套凭证的 `auth.device`，并镜像到
      `auth.deviceId` / `auth.deviceName` / `auth.qimei36` / `auth.umid`
      （兼容既有读取方）。之后无论是登录、上报、心跳还是业务请求，读到的
      都是这同一套值 —— 跨重启、跨进程、跨客户端重装都不变。
    3 **互相隔离**：不同账号之间没有任何共享字段，连设备名的前缀都不共用
      （`DESKTOP-` / `LAPTOP-` / `WIN-` 随机取，后缀 7 位随机字母数字）。
    4 **真机导入值优先**：凭证里本来就带 `deviceId` / `qimei36` 的（从真机
      导出的号），一律以它为准，绝不覆盖 —— 那是真正在用这台设备的那个人。

档案结构（`auth.device`）::

    {
      "deviceId":    "9f1c…-(v4 GUID)",     # X-Device-Id / X-Channel-Device-Id
      "deviceName":  "DESKTOP-7KQ2M4F",     # X-Device-Name（已 URL 编码前的原值）
      "qimei36":     "24hex + 3000 + 8hex", # X-Device-Id-List 里的 qimei36
      "umid":        "32 hex",              # 统一设备指纹位（**不发送**，见下）
      "fingerprint": "32 hex",              # 上面几项的组合哈希，仅供本地对账
      "createdAt":   1793…,                 # ms
      "uid":         "…",                   # 生成时属于哪个号（只本地用）
      "source":      "generated" | "imported"
    }

## 关于 `umid`

WorkBuddy 5.13.2 的链路里**没有** umid：`app.asar` 全文只有 Windows 的
`AUMID`（应用标识）噪声，没有 UMID 这种设备标识，也没有任何请求头带它。
所以这个字段只作为「这个号的一串统一指纹」留在档案里，用于本地对账 / 将来
接其它平台，**不进任何请求头** —— 凭空发一个上游从未见过的头，比不发更危险。

## 开关

    ADMIN_WB_DEVICE_ID=0        不带设备三头（回落到改前行为）
    WORKBUDDY_DEVICE_ID=<guid>  强制整机用一个（**只在单号调试时用**）
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import string
import urllib.parse
import uuid

#: 档案在凭证里的键名。
PROFILE_KEY = "device"
#: 客户端 `readDeviceIdOverride` 的同款校验：小写、字母数字与连字符、8~64 位。
_OVERRIDE_RE = re.compile(r"^[a-z0-9-]{8,64}$")
#: qimei36 的格式标记与位置（与 `core/qimei.py` 同一口径）。
_QIMEI_MARK = "3000"
_QIMEI_MARK_POS = 24
#: 视为「关闭」的取值。
_DISABLED = ("0", "off", "false", "no", "disable", "disabled")
#: `X-Device-Name` 的上限（客户端 `HJ=64`，按码点计）。
_NAME_MAX = 64
#: 设备名前缀池：别让整池都是 `DESKTOP-`。
_NAME_PREFIXES = ("DESKTOP", "LAPTOP", "WIN", "PC")
_NAME_ALPHABET = string.ascii_uppercase + string.digits


def enabled() -> bool:
    return os.getenv("ADMIN_WB_DEVICE_ID", "1").strip().lower() not in _DISABLED


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------
def _rand_hex(n: int) -> str:
    return secrets.token_hex(n // 2 + 1)[:n]


def new_device_id() -> str:
    """一个小写 v4 GUID（与真机 MachineGuid 同形态，但不是任何真实机器的）。"""
    return str(uuid.uuid4()).lower()


def new_name() -> str:
    """随机主机名：`DESKTOP-7KQ2M4F`。

    为什么不用「本机 hostname + uid 后缀」：那样整池账号共享同一个前缀，
    本身就是一条可关联特征。这里前缀与后缀都随机，池子里任意两台「设备」
    之间没有任何公共子串。
    """
    prefix = _NAME_PREFIXES[secrets.randbelow(len(_NAME_PREFIXES))]
    suffix = "".join(_NAME_ALPHABET[secrets.randbelow(len(_NAME_ALPHABET))]
                     for _ in range(7))
    return f"{prefix}-{suffix}"[:_NAME_MAX]


def new_qimei36() -> str:
    """一串合法 qimei36：`24 hex + 3000 + 8 hex`（第 24-27 位是格式标记）。"""
    head = _rand_hex(_QIMEI_MARK_POS)
    return head + _QIMEI_MARK + _rand_hex(8)


def new_umid() -> str:
    """32 hex 的统一设备指纹位（**不发送**，见模块头）。"""
    return _rand_hex(32)


def fingerprint(profile: dict) -> str:
    """把档案里可发送的几项组合成一个指纹，仅供本地对账 / 去重。"""
    raw = "\x1f".join(str(profile.get(k) or "") for k in
                      ("deviceId", "deviceName", "qimei36", "umid"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def new_profile(uid: str = "", source: str = "generated") -> dict:
    """给一个号现造一整套设备身份。**只在没有档案时调用一次。**"""
    import time

    prof = {
        "deviceId": new_device_id(),
        "deviceName": new_name(),
        "qimei36": new_qimei36(),
        "umid": new_umid(),
        "createdAt": int(time.time() * 1000),
        "uid": str(uid or ""),
        "source": source,
    }
    prof["fingerprint"] = fingerprint(prof)
    return prof


# ---------------------------------------------------------------------------
# 读 / 写凭证
# ---------------------------------------------------------------------------
def is_valid(value) -> bool:
    """是否形如客户端认可的设备 ID（小写 GUID / 自定义短串）。"""
    return isinstance(value, str) and bool(_OVERRIDE_RE.match(value.strip().lower()))


def _auth_of(session) -> dict | None:
    """兼容两种入参：整份凭证 `{"account","auth"}` 或直接 `auth` 子对象。"""
    if not isinstance(session, dict):
        return None
    auth = session.get("auth")
    if isinstance(auth, dict):
        return auth
    # 传进来的就是 auth 本身：有令牌字段或已经是档案容器
    if any(k in session for k in ("accessToken", "refreshToken", PROFILE_KEY,
                                  "deviceId", "qimei36")):
        return session
    return None


def profile_of(auth) -> dict:
    """读出这份凭证的设备档案（没有就返回 `{}`）。

    兼容三种历史形态，优先级从高到低：

        1 `auth.device` 完整档案（本模块写的，新号都是这个）
        2 `auth.deviceId` / `auth.deviceName` / `auth.qimei36` 平铺镜像
        3 什么都没有 → `{}`

    第 2 种是上一版写的（只落了 `deviceId`/`qimei36`），这里补齐成完整形状，
    不重新生成 —— 换了值等于给这个号换了台机器。
    """
    target = _auth_of(auth)
    if not target:
        return {}
    stored = target.get(PROFILE_KEY)
    prof: dict = {}
    if isinstance(stored, dict):
        prof = {k: stored.get(k) for k in
                ("deviceId", "deviceName", "qimei36", "umid",
                 "fingerprint", "createdAt", "uid", "source")}
    if not prof.get("deviceId"):
        legacy = target.get("deviceId")
        if is_valid(legacy):
            prof["deviceId"] = str(legacy).strip().lower()
    if not prof.get("qimei36"):
        legacy_q = target.get("qimei36") or target.get("qimei")
        if isinstance(legacy_q, str) and len(legacy_q.strip()) == 36:
            prof["qimei36"] = legacy_q.strip().lower()
    if not prof.get("deviceName"):
        legacy_n = target.get("deviceName")
        if isinstance(legacy_n, str) and legacy_n.strip():
            prof["deviceName"] = legacy_n.strip()[:_NAME_MAX]
    if not prof.get("deviceId"):
        return {}
    prof.setdefault("source", str(target.get("deviceSource") or "legacy"))
    if not prof.get("fingerprint"):
        prof["fingerprint"] = fingerprint(prof)
    return {k: v for k, v in prof.items() if v not in (None, "")}


def write_profile(auth, profile: dict) -> dict:
    """把档案写进凭证（含平铺镜像）。返回写进去的那份 `auth`。"""
    target = _auth_of(auth)
    if not target or not isinstance(profile, dict) or not profile.get("deviceId"):
        return target or {}
    prof = dict(profile)
    prof.setdefault("fingerprint", fingerprint(prof))
    target[PROFILE_KEY] = prof
    # 平铺镜像：既有读取方（qimei.override_of / 导入导出 / 控制台）都认这几个键。
    target["deviceId"] = prof["deviceId"]
    if prof.get("qimei36"):
        target["qimei36"] = prof["qimei36"]
    if prof.get("deviceName"):
        target["deviceName"] = prof["deviceName"]
    if prof.get("umid"):
        target["umid"] = prof["umid"]
    target["deviceSource"] = str(prof.get("source") or "generated")
    return target


def ensure_profile(session, uid: str = "") -> dict | None:
    """确保这份凭证带一整套设备身份。

    返回**本次新生成的档案**（已有档案则返回 None）—— 调用方据此决定要不要
    回写凭证。幂等、不抛异常：设备身份坏掉绝不能挡住登录或转发。
    """
    try:
        auth = _auth_of(session)
        if not auth:
            return None
        existing = profile_of(auth)
        if existing and existing.get("deviceId"):
            # 补齐老档案缺的字段（比如只有 deviceId、没有 deviceName/qimei）
            missing = [k for k in ("deviceName", "qimei36") if not existing.get(k)]
            if not missing:
                return None
            patched = dict(existing)
            if not patched.get("deviceName"):
                patched["deviceName"] = new_name()
            if not patched.get("qimei36"):
                patched["qimei36"] = new_qimei36()
            if not patched.get("umid"):
                patched["umid"] = new_umid()
            patched["source"] = str(patched.get("source") or "backfilled")
            write_profile(auth, patched)
            return patched
        if not enabled():
            return None
        prof = new_profile(uid or str(auth.get("uid") or ""))
        write_profile(auth, prof)
        return prof
    except Exception:                                          # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 取值（登录 / 上报 / 业务请求都走这里）
# ---------------------------------------------------------------------------
def from_env() -> str:
    value = (os.getenv("WORKBUDDY_DEVICE_ID") or "").strip().lower()
    return value if _OVERRIDE_RE.match(value) else ""


def resolve(uid: str = "", auth=None) -> str:
    """生效的设备 ID：凭证档案 > 平铺 deviceId > 环境变量 > 空。

    **不再按 uid 派生**。派生出来的值虽然一号一串，但它是「算出来的」而不是
    「生成后绑定的」：换命名空间、换实现就会整池漂移，且一旦算法外泄整池可被
    预测。现在只有两条来源 —— 凭证里绑定的那份，或者显式环境变量。
    """
    if not enabled():
        return ""
    prof = profile_of(auth)
    if prof.get("deviceId"):
        return str(prof["deviceId"])
    return from_env()


def name_for(uid: str = "", auth=None) -> str:
    """生效的设备名：凭证档案 > 空（不拿本机 hostname 兜底）。"""
    prof = profile_of(auth)
    if prof.get("deviceName"):
        return str(prof["deviceName"])[:_NAME_MAX]
    return ""


def encode_name(name: str) -> str:
    """客户端 `encodeDeviceNameHeader`：按码点截到 64 再 `encodeURIComponent`。"""
    text = (name or "").strip()
    if not text:
        return ""
    trimmed = "".join(list(text)[:_NAME_MAX])
    return urllib.parse.quote(trimmed, safe="")


def headers(uid: str = "", auth=None, *, name: bool = True) -> dict:
    """这三条路径要发的设备身份头（`device-report` 提供器的同形状输出）。"""
    value = resolve(uid, auth)
    if not value:
        return {}
    out = {"X-Device-Id": value, "X-Channel-Device-Id": value}
    if name:
        encoded = encode_name(name_for(uid, auth))
        if encoded:
            out["X-Device-Name"] = encoded
    return out


#: 客户端注入设备身份头的三条路径（`UJ` 里的三个正则）。
DEVICE_PATHS = (
    re.compile(r"/auth/state$"),
    re.compile(r"/auth-v2/realms/[^/]+/signin/[^/]+/login$"),
    re.compile(r"/auth/sessions/report$"),
)


def path_applies(url: str) -> bool:
    """这个 URL 该不该带设备身份头（与客户端 `isDeviceReportPath` 同一判据）。"""
    try:
        path = urllib.parse.urlparse(str(url or "")).path
    except Exception:                                          # noqa: BLE001
        path = str(url or "").split("?")[0]
    return any(p.search(path) for p in DEVICE_PATHS)


def mask(value) -> str:
    """日志用：只露头尾。"""
    text = str(value or "")
    return f"{text[:8]}…{text[-4:]}" if len(text) > 14 else "-"


def describe(auth) -> dict:
    """控制台展示用的一行（不含任何可直接复用的完整值以外的东西）。"""
    prof = profile_of(auth)
    if not prof:
        return {"device_id": "", "device_name": "", "qimei36": "",
                "umid": "", "source": ""}
    return {
        "device_id": str(prof.get("deviceId") or ""),
        "device_name": str(prof.get("deviceName") or ""),
        "qimei36": str(prof.get("qimei36") or ""),
        "umid": str(prof.get("umid") or ""),
        "source": str(prof.get("source") or ""),
    }


__all__ = ["enabled", "new_profile", "new_device_id", "new_name", "new_qimei36",
           "new_umid", "fingerprint", "profile_of", "write_profile",
           "ensure_profile", "resolve", "name_for", "encode_name", "headers",
           "path_applies", "describe", "mask", "is_valid", "from_env",
           "PROFILE_KEY", "DEVICE_PATHS"]
