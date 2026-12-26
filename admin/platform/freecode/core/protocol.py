"""FreeCode 的协议细节：DPoP 证明、设备身份头、Chromium 凭据解密。

## 三件必须做对的事（漏一件就 4xx）

1. **DPoP**（RFC 9449）：ES256 签名，`htu` 只到 origin+pathname（不带查询串），
   用 access token 时要加 `ath=base64url(sha256(token))`。签名是裸 `r||s`，
   不是 DER —— 直接塞 DER 会得到 401 invalid_dpop_proof。
2. **Authorization 头是 `DPoP <token>`**，不是 `Bearer`。
3. **设备身份头 `x-freecode-machine-identity`**：推理接口缺它直接 403
   `device_verification_required`。它是本机硬件快照的哈希，不是随机串 ——
   客户端算的是 os_machine / hardware_uuid / hardware_serial / hostname /
   system_shape / mac 这几个分量的哈希 + 一个总指纹。

## 为什么身份头可以按机器算而不必登录

上游只校验「这是一个可复现的真实设备」，不做设备注册。所以本机自己按同一套
口径算出来的头跟客户端发的一模一样（2026-12-25 实测 200）。
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import locale
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import uuid

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import endpoints

IDENTITY_VERSION = 1
FINGERPRINT_SALT = "freecode:machine-fingerprint:v1\x00"
COMPONENT_SALT = "freecode:machine-component:v1:"
#: 客户端要求的分量哈希形态（43 字符 base64url = 32 字节）
HASH_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")

_IDENTITY_LOCK = threading.Lock()
_IDENTITY_CACHE = {"value": "", "at": 0.0}
_CLOCK_OFFSET_MS = 0.0


# ---------------------------------------------------------------------------
# 编码小工具
# ---------------------------------------------------------------------------
def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    raw = str(text or "").encode("ascii")
    return base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))


def sha256_b64u(data) -> str:
    payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    return b64u(hashlib.sha256(payload).digest())


def stable_json(obj) -> str:
    """键排序 + 紧凑分隔符。上游对快照做哈希，多一个空格就换指纹。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# DPoP
# ---------------------------------------------------------------------------
def private_key_from_jwk(jwk: dict):
    """把客户端的 P-256 私钥 JWK 还原成 cryptography 私钥对象。"""
    if not isinstance(jwk, dict):
        raise ValueError("DPoP 私钥缺失")
    d = jwk.get("d")
    if not d:
        raise ValueError("DPoP 私钥缺少 d 分量")
    secret = int.from_bytes(b64u_decode(d), "big")
    key = ec.derive_private_key(secret, ec.SECP256R1())
    x = jwk.get("x")
    y = jwk.get("y")
    if x and y:
        numbers = key.public_key().public_numbers()
        if (numbers.x != int.from_bytes(b64u_decode(x), "big")
                or numbers.y != int.from_bytes(b64u_decode(y), "big")):
            raise ValueError("DPoP 私钥与公钥分量不匹配")
    return key


def public_jwk_of(key) -> dict:
    numbers = key.public_key().public_numbers()
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": b64u(numbers.x.to_bytes(32, "big")),
        "y": b64u(numbers.y.to_bytes(32, "big")),
    }


def new_private_jwk() -> dict:
    """生成一把新的 P-256 私钥 JWK（DPoP 用；每个设备/每次登录一把）。"""
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    numbers = key.private_numbers()
    public = numbers.public_numbers
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": b64u(public.x.to_bytes(32, "big")),
        "y": b64u(public.y.to_bytes(32, "big")),
        "d": b64u(numbers.private_value.to_bytes(32, "big")),
    }

def _raw_signature(der: bytes) -> bytes:
    """DER(SEQUENCE{INTEGER r, INTEGER s}) → r||s 各 32 字节。"""
    index = 2
    if der[0] != 0x30:
        raise ValueError("DPoP 签名不是 DER 序列")
    if der[1] & 0x80:
        index += der[1] & 0x7F
    def read_int(offset: int) -> tuple[int, int]:
        if der[offset] != 0x02:
            raise ValueError("DPoP 签名分量不是 INTEGER")
        length = der[offset + 1]
        start = offset + 2
        return int.from_bytes(der[start:start + length], "big"), start + length
    r, cursor = read_int(index)
    s, _ = read_int(cursor)
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def clock_offset_ms() -> float:
    return _CLOCK_OFFSET_MS


def set_clock_offset_ms(value: float) -> None:
    """用上游 `x-freecode-server-time` 校准 iat（只容忍 2 秒偏差）。"""
    global _CLOCK_OFFSET_MS
    try:
        _CLOCK_OFFSET_MS = float(value)
    except (TypeError, ValueError):
        _CLOCK_OFFSET_MS = 0.0


def now_seconds() -> int:
    return int(time.time() + _CLOCK_OFFSET_MS / 1000.0)


def dpop_proof(jwk: dict, method: str, url: str, *, access_token: str = "",
               nonce: str = "", iat: int | None = None) -> str:
    """生成 DPoP 头部（紧凑 JWT）。`url` 里的查询串会被丢掉。"""
    key = private_key_from_jwk(jwk)
    parsed = _split_url(url)
    payload = {
        "htm": str(method or "POST").upper(),
        "htu": parsed,
        "iat": int(iat if iat is not None else now_seconds()),
        "jti": str(uuid.uuid4()),
    }
    if access_token:
        payload["ath"] = sha256_b64u(access_token)
    if nonce:
        payload["nonce"] = nonce
    header = {"typ": "dpop+jwt", "alg": "ES256", "jwk": public_jwk_of(key)}
    signing_input = "%s.%s" % (b64u(stable_json(header).encode()),
                               b64u(stable_json(payload).encode()))
    der = key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    return signing_input + "." + b64u(_raw_signature(der))


def _split_url(url: str) -> str:
    """origin + pathname（DPoP 的 htu 不含查询串与 fragment）。"""
    text = str(url or "")
    for sep in ("?", "#"):
        cut = text.find(sep)
        if cut >= 0:
            text = text[:cut]
    return text


# ---------------------------------------------------------------------------
# 客户端头
# ---------------------------------------------------------------------------
def client_headers(installation_id: str = "", *, identity: str = "",
                   extra: dict | None = None) -> dict:
    """每个请求都要带的客户端身份头（缺 UA 会被 Cloudflare 403 error 1010）。"""
    headers = {
        "user-agent": endpoints.CLIENT_UA,
        "x-freecode-version": endpoints.CLIENT_VERSION,
        "x-freecode-platform": "win32" if sys.platform == "win32" else sys.platform,
        "x-freecode-architecture": "x64" if sys.maxsize > 2 ** 32 else "ia32",
        "x-freecode-device-label": "Free Code on %s" % (
            "Windows" if sys.platform == "win32" else platform.system() or "Desktop"),
        "x-freecode-timezone": _timezone_name(),
        "accept": "application/json",
    }
    if installation_id:
        headers["x-freecode-installation"] = str(installation_id)
    if identity:
        headers["x-freecode-machine-identity"] = str(identity)
    if extra:
        headers.update({str(k): str(v) for k, v in extra.items() if v is not None})
    return headers


def _timezone_name() -> str:
    """时区名必须能进 HTTP 头（ASCII）。

    `time.tzname` 在中文 Windows 上是「中国标准时间」，直接放进头会让 httpx 抛
    UnicodeEncodeError；所以只认 TZ 环境变量和注册表里的英文键名，最后兜底 UTC。
    """
    for value in (os.environ.get("TZ"), _windows_timezone_key(), ""):
        text = str(value or "").strip()
        if text and text.isascii():
            return text
    return "UTC"


def _windows_timezone_key() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg
    except ImportError:
        return ""
    path = r"SYSTEMCurrentControlSetControlTimeZoneInformation"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as handle:
            value, _ = winreg.QueryValueEx(handle, "TimeZoneKeyName")
            return str(value or "")
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# 设备身份头
# ---------------------------------------------------------------------------
def component_hash(kind: str, value: str) -> str:
    return sha256_b64u(COMPONENT_SALT + str(kind) + "\x00" + str(value))


def _decode_console(raw: bytes) -> str:
    """命令行输出解码：中文 Windows 上 reg / getmac 是 GBK，powershell 是 UTF-8。

    统一按「UTF-8 → 本地代码页 → 替换」的顺序试，绝不让解码异常打断取硬件信息。
    """
    if not raw:
        return ""
    for encoding in ("utf-8", locale.getpreferredencoding(False) or "cp936", "gbk"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _run(cmd: list[str], timeout: float = 20.0) -> str:
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=timeout,
                              creationflags=_no_window())
        return _decode_console(done.stdout or b"")
    except Exception:  # noqa: BLE001 - 取硬件信息失败要能降级
        return ""


def _no_window() -> int:
    """Windows 上别弹黑框（打包成桌面端后很显眼）。"""
    if sys.platform != "win32":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _machine_guid() -> str:
    if sys.platform != "win32":
        return ""
    out = _run(["reg", "query", r"HKLM\SOFTWARE\Microsoft\Cryptography",
                "/v", "MachineGuid"], timeout=10)
    match = re.search(r"MachineGuid\s+REG_SZ\s+(\S+)", out)
    return match.group(1) if match else ""


def _cim(class_name: str, props: list[str]) -> dict:
    if sys.platform != "win32":
        return {}
    script = ("$o=Get-CimInstance Win32_%s | Select-Object %s | ConvertTo-Json -Compress; $o"
              % (class_name, ",".join(props)))
    out = _run(["powershell", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-Command", script], timeout=25).strip()
    if not out:
        return {}
    try:
        data = json.loads(out)
    except ValueError:
        return {}
    if isinstance(data, list):
        return data[0] if data else {}
    return data if isinstance(data, dict) else {}


def _mac_addresses() -> list[str]:
    found: list[str] = []
    out = _run(["getmac", "/fo", "csv", "/nh"], timeout=10)
    for line in out.splitlines():
        parts = line.replace('"', "").split(",")
        mac = (parts[0] if parts else "").strip().lower().replace("-", ":")
        if re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
            found.append(mac)
    return sorted(set(found))


def machine_snapshot() -> dict:
    """本机硬件快照（客户端 runtime.mjs 里的同一份结构）。"""
    cs = _cim("ComputerSystemProduct", ["UUID", "IdentifyingNumber"])
    bios = _cim("BIOS", ["SerialNumber"])
    system = _cim("ComputerSystem", ["Manufacturer", "Model"])
    cpu = _cim("Processor", ["Name", "NumberOfCores", "Manufacturer"])
    macs = _mac_addresses()
    serial = str(bios.get("SerialNumber") or cs.get("IdentifyingNumber") or "")
    return {
        "machineId": _machine_guid(),
        "system": {
            "manufacturer": str(system.get("Manufacturer") or ""),
            "model": str(system.get("Model") or ""),
            "serial": serial,
            "uuid": str(cs.get("UUID") or ""),
        },
        "cpu": {
            "manufacturer": str(cpu.get("Manufacturer") or ""),
            "brand": str(cpu.get("Name") or ""),
            "cores": int(cpu.get("NumberOfCores") or 0),
            "physicalCores": int(cpu.get("NumberOfCores") or 0),
        },
        "os": {
            "platform": "win32" if sys.platform == "win32" else sys.platform,
            "distro": ("Windows_NT %s" % platform.version()) if sys.platform == "win32"
                      else platform.platform(),
            "arch": "x64" if sys.maxsize > 2 ** 32 else "ia32",
            "hostname": socket.gethostname(),
        },
        "runtime": {
            "nodeVersion": "v22.20.0",
            "platform": "win32" if sys.platform == "win32" else sys.platform,
            "arch": "x64" if sys.maxsize > 2 ** 32 else "ia32",
            "shell": "cmd.exe" if sys.platform == "win32" else "/bin/sh",
            "cpuCount": os.cpu_count() or 0,
            "memoryBucketGiB": _memory_bucket(),
        },
        "network": {
            "macAddresses": macs[:8],
            "interfaceCount": len(macs),
        },
    }


def _memory_bucket() -> int:
    """内存按 2 的幂归桶（客户端这么做：32GB → 32，48GB → 32）。"""
    try:
        total = _total_memory_gib()
    except Exception:  # noqa: BLE001
        return 16
    if total <= 0:
        return 16
    import math
    return int(2 ** round(math.log2(total)))


def _total_memory_gib() -> float:
    if sys.platform == "win32":
        class _Memory(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = _Memory()
        status.dwLength = ctypes.sizeof(_Memory)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return 0.0
        return status.ullTotalPhys / float(1024 ** 3)
    return 0.0


def machine_identity(*, refresh: bool = False) -> str:
    """`x-freecode-machine-identity` 的值（base64url(JSON)，进程内缓存）。"""
    with _IDENTITY_LOCK:
        cached = _IDENTITY_CACHE["value"]
        if cached and not refresh:
            return cached
        snapshot = machine_snapshot()
        components: dict[str, str] = {}
        pairs = (
            ("os_machine", snapshot["machineId"]),
            ("hardware_uuid", snapshot["system"]["uuid"]),
            ("hardware_serial", snapshot["system"]["serial"]),
            ("hostname", snapshot["os"]["hostname"]),
        )
        for kind, value in pairs:
            if value:
                components[kind] = component_hash(kind, value)
        shape = stable_json({
            "manufacturer": snapshot["system"]["manufacturer"],
            "model": snapshot["system"]["model"],
            "cpu": snapshot["cpu"]["brand"],
            "platform": snapshot["os"]["platform"],
            "distro": snapshot["os"]["distro"],
            "arch": snapshot["os"]["arch"],
            "memoryBucketGiB": snapshot["runtime"]["memoryBucketGiB"],
        })
        components["system_shape"] = component_hash("system_shape", shape)
        macs = [component_hash("mac", mac) for mac in snapshot["network"]["macAddresses"]]
        if macs:
            components["mac"] = macs
        strong = bool(snapshot["machineId"] or snapshot["system"]["uuid"])
        identity = {
            "v": IDENTITY_VERSION,
            "f": sha256_b64u(FINGERPRINT_SALT + stable_json(snapshot)),
            "q": "strong" if strong else ("medium" if macs else "weak"),
            "c": {k: v for k, v in components.items() if v},
        }
        value = b64u(stable_json(identity).encode("utf-8"))
        _IDENTITY_CACHE["value"] = value
        _IDENTITY_CACHE["at"] = time.time()
        return value


def identity_strength() -> str:
    """把缓存的 q 值取出来（面板展示「设备可信度」）。"""
    try:
        raw = json.loads(b64u_decode(machine_identity()).decode("utf-8"))
        return str(raw.get("q") or "")
    except Exception:  # noqa: BLE001
        return ""


def reset_identity_cache() -> None:
    with _IDENTITY_LOCK:
        _IDENTITY_CACHE["value"] = ""
        _IDENTITY_CACHE["at"] = 0.0


# ---------------------------------------------------------------------------
# Chromium OSCrypt（Windows 上是 DPAPI + AES-256-GCM）
# ---------------------------------------------------------------------------
def _dpapi_unprotect(blob: bytes) -> bytes:
    """CryptUnprotectData 的 ctypes 封装（同在用户会话即可解密）。"""
    if sys.platform != "win32":
        raise RuntimeError("只有 Windows 能用 DPAPI 解 OSCrypt 主密钥")
    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_char))]
    def blob_of(data: bytes) -> _Blob:
        buffer = ctypes.create_string_buffer(data, len(data))
        return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    source = blob_of(bytes(blob))
    target = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(source), None, None, None, None, 0, ctypes.byref(target)):
        raise RuntimeError("DPAPI 解密失败（凭据可能来自另一台机器/另一个用户）")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)


def oscrypt_key(local_state) -> bytes:
    """从 `Local State` 的 `os_crypt.encrypted_key` 还原 32 字节 AES 主密钥。

    入参可以是已解析的 dict，也可以是文件原文（JSON 字符串 / bytes）——
    调用方经常直接甩 `read_text()` 的结果，这里统一兜住。
    """
    if isinstance(local_state, (bytes, bytearray)):
        local_state = local_state.decode("utf-8", "replace")
    if isinstance(local_state, str):
        local_state = json.loads(local_state)
    os_crypt = (local_state or {}).get("os_crypt") or {}
    encoded = str(os_crypt.get("encrypted_key") or "")
    if not encoded:
        raise RuntimeError("Local State 里没有 os_crypt.encrypted_key")
    raw = base64.b64decode(encoded)
    if raw.startswith(b"DPAPI"):
        raw = raw[5:]
    key = _dpapi_unprotect(raw)
    if len(key) != 32:
        raise RuntimeError("OSCrypt 主密钥长度异常：%d" % len(key))
    return key


def oscrypt_decrypt(payload_b64: str, key: bytes) -> bytes:
    """`v10` 前缀：3 字节版本 + 12 字节 nonce + 密文（含 16 字节 tag，AAD 为空）。"""
    raw = base64.b64decode(str(payload_b64 or ""))
    if raw[:3] != b"v10":
        raise RuntimeError("不认识的 OSCrypt 前缀：%r" % raw[:3])
    nonce, ciphertext = raw[3:15], raw[15:]
    return AESGCM(bytes(key)).decrypt(nonce, ciphertext, None)


def oscrypt_encrypt(plaintext, key: bytes) -> str:
    """反向加密（刷新后要把轮换的 refresh token 写回客户端，否则客户端掉登录）。

    plaintext 给 str 或 bytes 都行——写回时拼的 "fcv3:" + JSON 本身就是 str。
    """
    if isinstance(plaintext, str):
        plaintext = plaintext.encode("utf-8")
    nonce = os.urandom(12)
    sealed = AESGCM(bytes(key)).encrypt(nonce, bytes(plaintext), None)
    return base64.b64encode(b"v10" + nonce + sealed).decode("ascii")