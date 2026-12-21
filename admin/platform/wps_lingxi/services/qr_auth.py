"""WPS 灵犀（Lingxi）扫码登录：**服务端全程驱动，不开浏览器**。

## 为什么是扫码

灵犀自己没有登录页（`lingxi.wps.cn` → `lingxi.kdocs.cn`），登录发生在金山办公
统一账号 `account.wps.cn`。它的两条入口里：

* **手机号 + 验证码**：发码前挂着金山自家的 `smartCaptcha` 滑块，还要求
  `passport` 接口带 ECDSA 请求签名 —— 要再嵌一套 widget；
* **扫码**：`qr.wps.cn` 的三个接口是纯 JSONP，服务端直接能调，
  二维码由金山画好给我们（PNG），用户手机 WPS 扫一下即可。

所以这里走扫码：抽屉里显示二维码 → 用户扫 → 服务端换票 → 入库。
**一个浏览器窗口都不用开，云上部署同样可用。**

## 协议（2026-12-19 实测）

    GET  {qr}/api/v3/login_qrcode?accessid=…&_jsonp=…&code_challenge=…
         → quickGetQrcodeJsonpCallback({"loginid":"ENGlWZtdSwABSPM0"})
    GET  {qr}/api/v3/login_qrcode/url?data={"accessid":…}&loginid=…
         → {"result":"ok","url":"https://qr.wps.cn/api/qrcode/png?data=…"}
    GET  {qr}/api/v3/login_qrcode/login?loginid=…&state=scan&_jsonp=…
         → {"state":"pending"} / {"state":"confirm","code":"…"}
    POST {account}/passport/secure/api/grant_token
         {grant_type:"authorization_code", code, code_verifier, is_append:false,
          login_scenario:"qr", slv:"ecdsa_itk", public_key, code_sign}
         → Set-Cookie: wps_sid=…；uid=…

## `public_key` / `code_sign` 怎么来的

官网用 WebCrypto：`generateKey(ECDSA P-256)` → `exportKey("jwk")` → JSON 串再
**base64url**（SDK 里的 `uy()` = `btoa` 后 `+→-`、`/→_`、去掉 `=`）；
`code_sign` = 用私钥对 **code 字符串** 做 `ECDSA/SHA-256`，签名取 raw `r||s`
再 base64url。这里用 `cryptography` 复刻同一套。

## 注意

`accessid` 取自登录页 `window.appConfig.miniprogramCodeAccessid`
（2026-12-19 = `AK20180906QIFYXI`）。上游换值时改这个常量即可。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy.orm import Session

from admin.platform.wps_lingxi.core import endpoints
from admin.platform.wps_lingxi.services import accounts as lingxi_accounts

logger = logging.getLogger("admin.platform.wps_lingxi.qr_auth")

#: 登录页 `window.appConfig.miniprogramCodeAccessid`（2026-12-19 采集）。
ACCESSID = os.getenv("ADMIN_WPS_LINGXI_ACCESSID") or "AK20180906QIFYXI"

QR_BASE = "https://qr.wps.cn"
ACCOUNT_BASE = "https://account.wps.cn"
CREATE_PATH = "/api/v3/login_qrcode"
URL_PATH = "/api/v3/login_qrcode/url"
POLL_PATH = "/api/v3/login_qrcode/login"
GRANT_PATH = "/passport/secure/api/grant_token"

#: 一次扫码会话的存活时间（秒）：二维码本身也差不多这么久就过期了。
TTL_S = 300
TIMEOUT = 20.0

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

_SESSIONS: dict[str, dict] = {}
_LOCK = threading.Lock()


class QrAuthError(RuntimeError):
    """带一句能照做的话。"""


# ---------------------------------------------------------------------------
# 小工具：PKCE / base64url / JSONP
# ---------------------------------------------------------------------------
def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _pkce() -> tuple[str, str]:
    verifier = _b64url(os.urandom(32))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _jsonp(text: str) -> dict:
    """去掉 `callback({...})` 外壳；不是 JSONP 就按 JSON 解。"""
    raw = (text or "").strip()
    match = re.search(r"^[^(]*\((.*)\)[;\s]*$", raw, re.S)
    body = match.group(1) if match else raw
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise QrAuthError("上游返回不是 JSON：%s" % body[:120]) from exc
    return payload if isinstance(payload, dict) else {"data": payload}


def _client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, follow_redirects=True, headers={
        "User-Agent": _UA,
        "Referer": ACCOUNT_BASE + "/",
        "Accept": "*/*",
    })


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
def _sweep() -> None:
    now = time.time()
    with _LOCK:
        stale = [key for key, item in _SESSIONS.items()
                 if now - float(item.get("created") or 0) > TTL_S]
        for key in stale:
            _SESSIONS.pop(key, None)


def owns(auth_id: str) -> bool:
    with _LOCK:
        return str(auth_id or "") in _SESSIONS


def begin() -> dict:
    """领一张二维码。返回 `{auth_id, qr_image, url, expires_in}`。"""
    _sweep()
    verifier, challenge = _pkce()
    with _client() as client:
        resp = client.get(QR_BASE + CREATE_PATH, params={
            "accessid": ACCESSID,
            "_jsonp": "quickGetQrcodeJsonpCallback",
            "code_challenge": challenge,
        })
        created = _jsonp(resp.text)
        loginid = str(created.get("loginid") or "")
        if not loginid:
            raise QrAuthError("领二维码失败：%s" % json.dumps(created, ensure_ascii=False)[:160])

        resp = client.get(QR_BASE + URL_PATH, params={
            "data": json.dumps({"accessid": ACCESSID}, separators=(",", ":")),
            "loginid": loginid,
        })
        try:
            payload = resp.json()
        except ValueError as exc:
            raise QrAuthError("二维码内容返回非 JSON（HTTP %d）" % resp.status_code) from exc
        qr_url = str((payload or {}).get("url") or "")
        if not qr_url:
            raise QrAuthError("二维码内容为空：%s" % str(payload)[:160])

    auth_id = secrets.token_urlsafe(12)
    with _LOCK:
        _SESSIONS[auth_id] = {"loginid": loginid, "verifier": verifier,
                              "qr_url": qr_url, "created": time.time(),
                              "status": "pending", "png": b""}
    logger.info("灵犀扫码会话已创建 %s（loginid=%s…）", auth_id, loginid[:10])
    return {"auth_id": auth_id, "url": qr_url,
            "qr_image": "/api/wps-lingxi/auth/qr.png?auth_id=%s" % auth_id,
            "expires_in": TTL_S,
            "hint": "用手机 WPS 扫这个二维码，确认后会自动入库"}


def qr_png(auth_id: str) -> bytes:
    """把金山的二维码图取回来（控制台用自己的地址渲染，避免跨域/混合内容）。"""
    with _LOCK:
        session = _SESSIONS.get(str(auth_id or ""))
    if session is None:
        raise QrAuthError("二维码会话不存在或已过期")
    if session.get("png"):
        return session["png"]
    with _client() as client:
        resp = client.get(session["qr_url"])
    if resp.status_code >= 400 or not resp.content:
        raise QrAuthError("二维码图片读取失败（HTTP %d）" % resp.status_code)
    content = resp.content
    with _LOCK:
        session["png"] = content
    return content


# ---------------------------------------------------------------------------
# 换票
# ---------------------------------------------------------------------------
def _sign_params(code: str) -> dict:
    """复刻 WebCrypto 那套：ECDSA P-256 签名 + base64url(JWK)。"""
    key = ec.generate_private_key(ec.SECP256R1())
    numbers = key.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "x": _b64url(numbers.x.to_bytes(32, "big")),
        "y": _b64url(numbers.y.to_bytes(32, "big")),
        "ext": True,
        "key_ops": ["verify"],
    }
    der = key.sign(code.encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    # DER → raw r||s（WebCrypto 给的是 64 字节定长）
    r_len = der[3]
    r = int.from_bytes(der[4:4 + r_len], "big")
    offset = 4 + r_len
    s_len = der[offset + 1]
    s = int.from_bytes(der[offset + 2:offset + 2 + s_len], "big")
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return {
        "slv": "ecdsa_itk",
        "public_key": _b64url(json.dumps(jwk, separators=(",", ":")).encode("utf-8")),
        "code_sign": _b64url(raw),
    }


def _grant(client: httpx.Client, code: str, verifier: str) -> dict:
    """用扫码回来的 code 换 `wps_sid`（Set-Cookie）。"""
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "is_append": False,
        "login_scenario": "qr",
    }
    payload.update(_sign_params(code))
    resp = client.post(ACCOUNT_BASE + GRANT_PATH,
                       content=json.dumps(payload),
                       headers={"Content-Type": "application/json",
                                "Origin": ACCOUNT_BASE,
                                "Referer": ACCOUNT_BASE + "/"})
    cookies: dict[str, str] = {}
    for raw in resp.headers.get_list("set-cookie"):
        head = str(raw).split(";", 1)[0]
        name, _, value = head.partition("=")
        if name.strip() and value.strip():
            cookies[name.strip()] = value.strip()
    if not cookies.get("wps_sid"):
        # 有的响应把票据放在 body 里，或者直接 4xx
        try:
            body = resp.json()
        except ValueError:
            body = {}
        sid = str(((body or {}).get("data") or {}).get("wps_sid") or "")
        if sid:
            cookies["wps_sid"] = sid
        else:
            raise QrAuthError("换票失败（HTTP %d）：%s"
                              % (resp.status_code, str(body)[:160]))
    return cookies


def poll(db: Session, auth_id: str) -> dict:
    """轮询扫码状态；一旦确认就换票入库。"""
    with _LOCK:
        session = _SESSIONS.get(str(auth_id or ""))
    if session is None:
        return {"status": "expired", "auth_id": str(auth_id or ""),
                "message": "二维码已过期，重新点一次「授权登录」即可"}
    elapsed = time.time() - float(session.get("created") or 0)
    if elapsed > TTL_S:
        with _LOCK:
            _SESSIONS.pop(auth_id, None)
        return {"status": "expired", "auth_id": str(auth_id or ""),
                "message": "二维码已过期（5 分钟），请重新发起"}

    try:
        with _client() as client:
            resp = client.get(QR_BASE + POLL_PATH, params={
                "loginid": session["loginid"], "state": "scan",
                "_jsonp": "quickQrcodeJsonpCallback"})
            state = _jsonp(resp.text)
    except QrAuthError:
        raise
    except Exception as exc:  # noqa: BLE001 - 网络抖动就继续等
        logger.debug("灵犀扫码轮询失败：%s", exc)
        return {"status": "pending", "auth_id": auth_id,
                "remaining_s": int(TTL_S - elapsed)}

    phase = str(state.get("state") or "")
    code = str(state.get("code") or "")
    if not code:
        return {"status": "pending", "auth_id": auth_id,
                "phase": phase, "remaining_s": int(TTL_S - elapsed)}

    try:
        with _client() as client:
            cookies = _grant(client, code, session["verifier"])
        raw = "wps_sid=%s" % cookies["wps_sid"]
        if cookies.get("uid"):
            raw += "; uid=%s" % cookies["uid"]
        result = lingxi_accounts.import_record(db, raw, probe=True)
    except QrAuthError as exc:
        return {"status": "failed", "auth_id": auth_id, "message": str(exc)[:200]}
    except Exception as exc:  # noqa: BLE001 - 入库失败如实报
        logger.exception("灵犀扫码入库失败")
        return {"status": "failed", "auth_id": auth_id,
                "message": "入库失败：%s" % str(exc)[:160]}

    with _LOCK:
        _SESSIONS.pop(auth_id, None)
    logger.info("灵犀扫码登录成功 acc=%s", result.get("account_id"))
    return {"status": "done", "auth_id": auth_id,
            "account_id": result.get("account_id"),
            "uid": result.get("uid"),
            "name": result.get("account_id_label"),
            "probe": result.get("probe")}


def cancel(auth_id: str) -> dict:
    with _LOCK:
        session = _SESSIONS.pop(str(auth_id or ""), None)
    return {"ok": True, "closed": bool(session)}
