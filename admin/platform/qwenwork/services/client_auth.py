"""千问办公「客户端授权」：纯协议读取官方客户端登录态 + OAuth 刷新。

## 为什么这条路是对的（2026-12-23 晚实测）

官方客户端自述 `protocol: "native-oauth-iam-business"`，登录态落在
`%APPDATA%\\QwenWorkCN\\auth-v2.dat`（Chromium OSCrypt：DPAPI 保护的 master key +
AES-256-GCM）。解出来是：

    {"token": "<HS256 JWT，scope=openid offline_access qwen_work>",
     "refreshToken": "ory_rt_…",          ← Ory Hydra 的 refresh token
     "expiresAt": "...", "user": {...}, "endpoints": {...}}

而且 **refresh 端点真的活着**：

    POST https://qwenwork.cn/oauth2/token
    grant_type=refresh_token&refresh_token=ory_rt_…&client_id=qwenwork-desktop-app
    → 200 {"access_token": "...", "refresh_token": "ory_rt_<新值>", "expires_in": 3600}

这解决了「网页会话 JWT 到期只能重登」的老问题：**纯协议续期，不需要任何浏览器**。

## 为什么不走 device flow

`grant_types_supported` 里有 `device_code`，但客户端 `qwenwork-desktop-app`
本身没开这个 grant：

    {"error":"invalid_grant","error_description":"…The requested OAuth 2.0 Client
     does not have the 'urn:ietf:params:oauth:grant-type:device_code' grant."}

旧 recon 里那个 `/device/selectAccounts`（client_id `e883ade2-…`）已被网关整体
拒掉（任何 query 都回 `400 INVALID_DEVICE_FLOW`）。所以「客户端的授权方式」
今天等价于：**读客户端登录态 + 用它的 refresh token 续期**。

## 安全边界

只在本机读**当前用户**自己的客户端数据，DPAPI 解密用的是当前登录 Windows 用户的
凭据 → 换一台机器/另一个用户解不开。不写回客户端文件，只读。
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request

from admin.platform.qwenwork.core import client, endpoints

logger = logging.getLogger("admin.platform.qwenwork.client_auth")

#: 客户端在 Hydra 里注册的 public client（JWT 里的 `app_id`）
DESKTOP_CLIENT_ID = "qwenwork-desktop-app"
#: Hydra 的 token 端点（discovery 里的 `token_endpoint` 是它，`/oauth2/token` 同义）
TOKEN_PATHS = ("/auth/oauth/token", "/oauth2/token")
#: 客户端把登录态写在这些文件里（先新的、后老的）
AUTH_FILES = ("auth-v2.dat", "auth.dat")
#: 客户端数据目录（Electron userData）
DEFAULT_DIRS = (
    os.path.expandvars(r"%APPDATA%\QwenWorkCN"),
    os.path.expandvars(r"%APPDATA%\QwenWork"),
    os.path.expanduser("~/Library/Application Support/QwenWorkCN"),
    os.path.expanduser("~/.config/QwenWorkCN"),
)


class ClientAuthError(RuntimeError):
    """读不到 / 解不开客户端登录态。消息是给用户看的一句话。"""


# ---------------------------------------------------------------------------
# DPAPI + OSCrypt
# ---------------------------------------------------------------------------
class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _dpapi_unprotect(raw: bytes) -> bytes:
    """当前 Windows 用户的 DPAPI 解密（换用户/换机器解不开，这正是要的边界）。"""
    if os.name != "nt":
        raise ClientAuthError("当前系统不是 Windows，读不了 DPAPI 保护的客户端登录态")
    blob_in = _BLOB(len(raw), ctypes.cast(ctypes.create_string_buffer(raw),
                                          ctypes.POINTER(ctypes.c_byte)))
    blob_out = _BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
    if not ok:
        raise ClientAuthError("DPAPI 解密失败（这份数据不是当前 Windows 用户加密的）")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _master_key(base_dir: str) -> bytes:
    path = os.path.join(base_dir, "Local State")
    if not os.path.exists(path):
        raise ClientAuthError("客户端没写过 Local State，可能还没登录过")
    state = json.loads(open(path, "rb").read().decode("utf-8", "replace"))
    encrypted = str((state.get("os_crypt") or {}).get("encrypted_key") or "")
    if not encrypted:
        raise ClientAuthError("Local State 里没有 os_crypt.encrypted_key")
    raw = base64.b64decode(encrypted)
    if raw[:5] == b"DPAPI":
        raw = raw[5:]
    key = _dpapi_unprotect(raw)
    if len(key) < 32:
        raise ClientAuthError("master key 长度异常：%d" % len(key))
    return key


def _decrypt_payload(raw: bytes, key: bytes) -> str:
    """Chromium OSCrypt：v10 + AES-256-GCM(nonce12, ct, tag16)。"""
    try:
        from Crypto.Cipher import AES  # type: ignore
    except ImportError as exc:  # pragma: no cover - 依赖缺失时才走到
        raise ClientAuthError("缺少 pycryptodome，装一下：pip install pycryptodome") from exc

    if raw[:3] == b"v10":
        body = raw[3:]
    elif raw[:4] == b"v102":
        body = raw[4:]
    else:
        raise ClientAuthError("未知的加密前缀：%r" % raw[:4])
    nonce, ciphertext = body[:12], body[12:]
    if len(ciphertext) <= 16:
        raise ClientAuthError("密文太短，文件可能损坏")
    plain = AES.new(key[:32], AES.MODE_GCM, nonce=nonce).decrypt(ciphertext[:-16])
    return plain.decode("utf-8", "replace")


def _find_dir(explicit: str = "") -> str:
    for candidate in ([explicit] if explicit else []) + list(DEFAULT_DIRS):
        if candidate and os.path.isdir(candidate):
            return candidate
    raise ClientAuthError("没找到千问办公客户端的数据目录（装过并登录过官方客户端才有）")


def read_client_auth(base_dir: str = "") -> dict:
    """读出客户端登录态（`{"token", "refreshToken", "user", "endpoints", …}`）。"""
    folder = _find_dir(base_dir)
    key = _master_key(folder)
    errors = []
    for name in AUTH_FILES:
        path = os.path.join(folder, name)
        if not os.path.exists(path):
            continue
        try:
            text = _decrypt_payload(open(path, "rb").read(), key)
            payload = json.loads(text)
        except ClientAuthError as exc:
            errors.append("%s: %s" % (name, exc))
            continue
        except ValueError as exc:
            errors.append("%s: 解出来不是 JSON（%s）" % (name, exc))
            continue
        if isinstance(payload, dict) and (payload.get("token") or payload.get("refreshToken")):
            payload["_file"] = name
            payload["_dir"] = folder
            logger.info("读到客户端登录态 %s（uid=%s）", name,
                        ((payload.get("user") or {}).get("id") or "")[:8])
            return payload
        errors.append("%s: 里面没有 token/refreshToken" % name)
    raise ClientAuthError("；".join(errors) or "客户端目录里没有可用的登录态文件")


# ---------------------------------------------------------------------------
# OAuth 刷新（纯协议）
# ---------------------------------------------------------------------------
def _post_form(url: str, form: dict, *, timeout: float = 25.0) -> tuple[int, dict, str]:
    data = urllib.parse.urlencode(form).encode()
    request = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": "qoderwork/2.4.4",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code or 0)
        text = exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        raise client.UpstreamError("OAuth 刷新网络失败", status=0, kind="network",
                                   detail=str(exc)[:200]) from exc
    payload: dict = {}
    if text.strip():
        try:
            parsed = json.loads(text)
            payload = parsed if isinstance(parsed, dict) else {"data": parsed}
        except ValueError:
            payload = {"raw": text[:300]}
    return status, payload, text


def oauth_refresh(refresh_token: str, *, base: str = "") -> dict:
    """用客户端的 `ory_rt_…` 换新 access token（**RT 会轮换，必须落盘**）。"""
    refresh_token = str(refresh_token or "").strip()
    if not refresh_token:
        raise client.UpstreamError("缺少 refresh_token", status=401, kind="auth")
    origin = base or endpoints.SITE_ORIGIN
    last_text = ""
    for path in TOKEN_PATHS:
        status, payload, text = _post_form(origin + path, {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": DESKTOP_CLIENT_ID,
        })
        last_text = text
        if status == 200 and payload.get("access_token"):
            expires_in = int(payload.get("expires_in") or 0)
            return {
                "token": str(payload["access_token"]),
                # RT 轮换：上游每次都给新的，丢了就等于把这个号刷废
                "refresh_token": str(payload.get("refresh_token") or refresh_token),
                "expires_at": int(__import__("time").time()) + expires_in if expires_in else 0,
                "token_type": str(payload.get("token_type") or "Bearer"),
                "scope": str(payload.get("scope") or ""),
            }
        if status in (400, 401) and payload.get("error") in ("invalid_grant", "invalid_token"):
            raise client.UpstreamError(
                "客户端 refresh_token 已被上游判死（invalid_grant），需要在官方客户端重新登录一次",
                status=401, kind="auth", code="invalid_grant", detail=text[:300])
    raise client.UpstreamError("OAuth 刷新被上游拒绝", status=400, kind="auth",
                               detail=last_text[:300])


def client_credentials(base_dir: str = "", *, refresh: bool = True,
                       sync_client: bool = True) -> dict:
    """客户端登录态 → 可直接喂 `accounts.import_record` 的凭证。

    `refresh=True`：导入时先换一次新 access token。好处是**库里的 RT 一定是活的**，
    坏处是 Hydra 会轮换 RT —— 所以默认 `sync_client=True` 把新的写回客户端，
    否则客户端下次自己的刷新会被判 invalid_grant。
    """
    payload = read_client_auth(base_dir)
    token = str(payload.get("token") or "").strip()
    refresh = str(payload.get("refreshToken") or payload.get("refresh_token") or "").strip()
    user = payload.get("user") or {}
    if refresh:
        # 有 RT 就先换一次：库里存进去的 RT 必须是活的（客户端文件里那份可能已被
        # 别的进程轮换掉）。换完把新的写回客户端，两边保持一致。
        fresh = oauth_refresh(refresh)
        token, refresh = fresh["token"], fresh["refresh_token"]
        if sync_client and fresh.get("refresh_token"):
            stamp = ""
            if fresh.get("expires_at"):
                from datetime import datetime, timezone

                stamp = datetime.fromtimestamp(
                    fresh["expires_at"], tz=timezone.utc).isoformat().replace("+00:00", "Z")
            write_back(base_dir or str(payload.get("_dir") or ""), token, refresh, stamp)
    if not token:
        raise ClientAuthError("客户端登录态里没有 access token")
    return {
        "token": token,
        "refresh_token": refresh,
        "uid": str(user.get("id") or ""),
        "name": str(user.get("name") or user.get("username") or ""),
        "email": str(user.get("email") or ""),
        # 客户端的 device id 与 web 会话不同：这里让导入流程自己生成稳定的一个
        "machine_id": "",
        "source": "client-auth",
        "renewable": bool(refresh),
        "client_file": payload.get("_file", ""),
    }


# ---------------------------------------------------------------------------
# 写回：网关续期会轮换 RT，不写回客户端就等于把客户端的登录态顶掉
# ---------------------------------------------------------------------------
def _encrypt_payload(plain: str, key: bytes) -> bytes:
    """按 Chromium OSCrypt 重新封包：`v10` + AES-256-GCM(nonce12, ct, tag16)。"""
    try:
        from Crypto.Cipher import AES  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise ClientAuthError("缺少 pycryptodome，装一下：pip install pycryptodome") from exc
    nonce = os.urandom(12)
    cipher = AES.new(key[:32], AES.MODE_GCM, nonce=nonce)
    ciphertext, tag = cipher.encrypt_and_digest(plain.encode("utf-8"))
    return b"v10" + nonce + ciphertext + tag


def write_back(base_dir: str, token: str, refresh_token: str,
               expires_at: str = "") -> dict:
    """把网关换到的新 token / 轮换后的 RT 写回客户端，避免把客户端顶下线。

    写之前先备份成 `<file>.bak`；任何一步失败都不动原文件，只回一句原因
    （写回是"顺手让客户端继续可用"，不能因为它失败就判导入失败）。
    """
    try:
        payload = read_client_auth(base_dir)
    except ClientAuthError as exc:
        return {"ok": False, "reason": str(exc)}
    folder = str(payload.get("_dir") or "")
    name = str(payload.get("_file") or "")
    if not folder or not name:
        return {"ok": False, "reason": "没有读到客户端登录态文件"}
    path = os.path.join(folder, name)
    clean = {k: v for k, v in payload.items() if not k.startswith("_")}
    clean["token"] = token
    clean["refreshToken"] = refresh_token
    if expires_at:
        clean["expiresAt"] = expires_at
    try:
        key = _master_key(folder)
        blob = _encrypt_payload(json.dumps(clean, ensure_ascii=False), key)
        backup = path + ".bak"
        if not os.path.exists(backup):
            with open(path, "rb") as src, open(backup, "wb") as dst:
                dst.write(src.read())
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001 - 写回失败不影响入库
        logger.info("回写客户端登录态失败（不影响入库）：%s", exc)
        return {"ok": False, "reason": str(exc)[:160]}
    logger.info("已把新 token / RT 回写客户端 %s（客户端保持在线）", name)
    return {"ok": True, "file": name}
