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

## 协议（2026-12-22 用官方登录页 `account.wps.cn/login` 的 JS 复核）

    GET  {qr}/api/v3/login_qrcode?accessid=…&_jsonp=…&code_challenge=…
         → quickGetQrcodeJsonpCallback({"loginid":"ENUl…"})
    GET  {qr}/api/v3/login_qrcode/url?data={"accessid":…}&loginid=…
         → {"result":"ok","url":"https://qr.wps.cn/api/qrcode/png?data=…"}
    GET  {qr}/api/v3/login_qrcode/login?loginid=…&state=…&_jsonp=…
         → {"result":"ok","state":"pending"}
           {"result":"ok","state":"scan","avatar":…,"nickname":…}
           {"result":"ok","state":"logined","authcode":…,"kso_authcode":…,"keeponline":…}
           {"result":"QRCodeExpired"} / {"result":"InvalidQRLoginId"}

### 状态机（这一版修的就是它）

官方 `window.quickQrcodeJsonpCallback` 的三段式，**状态名不是 confirm**：

| 上游 `state` | 官方动作 | 本地对应 |
|---|---|---|
| `pending` | 继续轮询，`state` 仍传 `scan` | 保持等待 |
| `scan` | **`state` 切成 `confirm`** 再轮询，显示手机头像/昵称 | `scanned=True`，界面进「等手机确认」 |
| `logined` | 拿 `authcode` / `kso_authcode` 换票 | 换 `wps_sid` 入库 |

旧实现有两处硬伤，表现出来就是「手机扫了、网页一点反应都没有」：

1. `state` 恒传 `scan`。上游返回 `scan` 之后不切 `confirm`，会话停在
   「未被扫描」阶段，后续轮询拿不到 `logined`；
2. 只认 `code` 字段。上游给的是 `authcode` / `kso_authcode`，所以永远
   进不了换票分支，只能一路 `pending` 到超时。

### 换票（两条，优先 kso_authcode）

    POST {account}/passport/secure/api/grant_token
         {grant_type:"authorization_code", code:<kso_authcode>,
          code_verifier:<PKCE>, is_append:false, login_scenario:"qr",
          slv:"ecdsa_itk", public_key, code_sign}      → Set-Cookie: wps_sid

    POST {account}/api/session/exchange/login  {authcode:<authcode>}
         → Set-Cookie: wps_sid（没给 kso_authcode 时的回落）

## `public_key` / `code_sign` 怎么来的

官网用 WebCrypto：`generateKey(ECDSA P-256)` → `exportKey("jwk")` → JSON 串再
**base64url**（SDK 里的 `uy()` = `btoa` 后 `+→-`、`/→_`、去掉 `=`）；
`code_sign` = 用私钥对 **换票用的那个 code** 做 `ECDSA/SHA-256`，签名取 raw
`r||s` 再 base64url。这里用 `cryptography` 复刻同一套。

## 线程模型

上游 `login` 接口是「挂 27 秒再回当前状态」的伪长轮询。**不能让前端每 2 秒
直接打它**：HTTP 读超时一断，那一轮的状态就丢了；并发几条还会互相踩。

所以：`begin()` 起一个后台 watcher 线程，串行长轮询上游、把状态写进会话；
前端 `poll` 只读内存快照，立刻返回。上游断开就重连，状态不丢。

## 注意

`accessid` 取自登录页 `window.appConfig.miniprogramCodeAccessid`
（2026-12-22 = `AK20180906QIFYXI`，也是 `/api/v3/qrcode/config` 的默认值）。
上游换值时改这个常量即可，或用 `ADMIN_WPS_LINGXI_ACCESSID` 覆盖。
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
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy.orm import Session

from admin.platform.wps_lingxi.services import accounts as lingxi_accounts

logger = logging.getLogger("admin.platform.wps_lingxi.qr_auth")

#: 登录页 `window.appConfig.miniprogramCodeAccessid`（2026-12-22 采集）。
ACCESSID = os.getenv("ADMIN_WPS_LINGXI_ACCESSID") or "AK20180906QIFYXI"

QR_BASE = "https://qr.wps.cn"
ACCOUNT_BASE = "https://account.wps.cn"
CREATE_PATH = "/api/v3/login_qrcode"
URL_PATH = "/api/v3/login_qrcode/url"
POLL_PATH = "/api/v3/login_qrcode/login"
GRANT_PATH = "/passport/secure/api/grant_token"
EXCHANGE_PATH = "/api/session/exchange/login"

#: 一次扫码会话的存活时间（秒）：二维码本身也差不多这么久就过期了。
TTL_S = 300
#: 上游 `login` 是伪长轮询，实测挂 27 秒才回；超时给足，别把状态掐在断点上。
TIMEOUT = 45.0
#: 前端轮询间隔（秒）。服务端只读内存快照，给短一点界面才跟手。
POLL_INTERVAL_S = 1.5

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


def _cookies_from(resp: httpx.Response) -> dict:
    """把 `Set-Cookie` 收成字典（换票的两条路都靠它）。"""
    cookies: dict[str, str] = {}
    for raw in resp.headers.get_list("set-cookie"):
        head = str(raw).split(";", 1)[0]
        name, _, value = head.partition("=")
        name, value = name.strip(), value.strip()
        if name and value:
            cookies[name] = value
    return cookies


def _cookie_header(cookies: dict) -> str:
    """`wps_sid=…; uid=…`（入库那一层认这个格式）。"""
    raw = "wps_sid=%s" % cookies.get("wps_sid", "")
    if cookies.get("uid"):
        raw += "; uid=%s" % cookies["uid"]
    return raw


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
def _sweep() -> None:
    now = time.time()
    with _LOCK:
        stale = [key for key, item in _SESSIONS.items()
                 if now - float(item.get("created") or 0) > TTL_S]
        for key in stale:
            session = _SESSIONS.pop(key, None)
            if session:
                session["closed"] = True


def owns(auth_id: str) -> bool:
    with _LOCK:
        return str(auth_id or "") in _SESSIONS


def _get(auth_id: str) -> dict | None:
    with _LOCK:
        return _SESSIONS.get(str(auth_id or ""))


def begin() -> dict:
    """领一张二维码，并起一个 watcher 线程盯着状态。

    返回 `{auth_id, qr_image, qr_source_url, expires_in, poll_interval, hint}`。

    **故意不带 `url`**：前端 `authStateOf` 见到 `url` 会当成「登录地址」去
    `window.open`，而这里的地址是金山的二维码 PNG，打开只会多一个标签页。
    """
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
        _SESSIONS[auth_id] = {
            "loginid": loginid, "verifier": verifier, "qr_url": qr_url,
            "created": time.time(), "status": "pending",
            #: 上游状态机的当前阶段：`scan` → 收到 `scan` 后切 `confirm`
            "state": "scan", "scanned": False, "phase": "pending",
            "avatar": "", "nickname": "",
            "authcode": "", "kso_authcode": "", "keeponline": "",
            "cookie": "", "error": "", "importing": False, "closed": False,
            "png": b"",
        }
    _spawn_watcher(auth_id)
    logger.info("灵犀扫码会话已创建 %s（loginid=%s…）", auth_id, loginid[:10])
    return {"auth_id": auth_id, "qr_source_url": qr_url,
            "qr_image": "/api/wps-lingxi/auth/qr.png?auth_id=%s" % auth_id,
            "expires_in": TTL_S, "poll_interval": POLL_INTERVAL_S,
            "hint": "用手机 WPS 扫这个二维码，确认后会自动入库"}


def qr_png(auth_id: str) -> bytes:
    """把金山的二维码图取回来（控制台用自己的地址渲染，避免跨域/混合内容）。"""
    session = _get(auth_id)
    if session is None:
        raise QrAuthError("二维码会话不存在或已过期")
    if session.get("png"):
        return session["png"]
    with _client() as client:
        resp = client.get(session["qr_url"])
    if resp.status_code >= 400 or not resp.content:
        raise QrAuthError("二维码图片读取失败（HTTP %d）" % resp.status_code)
    content = resp.content
    session["png"] = content
    return content


# ---------------------------------------------------------------------------
# 后台 watcher：串行长轮询上游，把状态写回会话
# ---------------------------------------------------------------------------
def _spawn_watcher(auth_id: str) -> None:
    thread = threading.Thread(target=_watch, args=(auth_id,), daemon=True,
                              name="lingxi-qr-%s" % auth_id)
    thread.start()


def _apply(session: dict, payload: dict) -> str:
    """把上游一帧响应折进会话。返回这一帧的阶段名。"""
    result = str(payload.get("result") or "")
    if result and result not in ("ok",):
        if result in ("QRCodeExpired", "InvalidQRLoginId"):
            session["error"] = "二维码已过期，重新点一次「授权登录」即可"
        else:
            session["error"] = "上游返回 %s" % result
        return "error"

    phase = str(payload.get("state") or "").strip().lower()
    if phase == "scan":
        # 手机已扫、还没点确认：官方在这一步把 state 切成 confirm 再轮询。
        session["scanned"] = True
        session["state"] = "confirm"
        session["phase"] = "scan"
        session["avatar"] = str(payload.get("avatar") or "")
        session["nickname"] = str(payload.get("nickname") or "")
        return "scan"
    if phase in ("logined", "login", "success", "confirmed"):
        session["scanned"] = True
        session["phase"] = "logined"
        session["authcode"] = str(payload.get("authcode") or "")
        session["kso_authcode"] = str(payload.get("kso_authcode") or "")
        session["keeponline"] = str(payload.get("keeponline") or "")
        return "logined"
    session["phase"] = "pending"
    return "pending"


def _watch(auth_id: str) -> None:
    """单线程长轮询，直到拿到票 / 报错 / 会话过期。"""
    session = _get(auth_id)
    if session is None:
        return
    client = _client()
    try:
        while True:
            if session.get("closed") or session.get("cookie") or session.get("error"):
                return
            if time.time() - float(session.get("created") or 0) > TTL_S:
                session["error"] = "二维码已过期（5 分钟），请重新发起"
                return
            try:
                resp = client.get(QR_BASE + POLL_PATH, params={
                    "loginid": session["loginid"],
                    "state": session.get("state") or "scan",
                    "_jsonp": "quickQrcodeJsonpCallback",
                })
                payload = _jsonp(resp.text)
            except QrAuthError as exc:
                session["error"] = str(exc)[:200]
                return
            except Exception as exc:  # noqa: BLE001 - hold 超时/抖动：重连再来
                logger.debug("灵犀扫码轮询重连：%s", exc)
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
                client = _client()
                time.sleep(0.4)
                continue

            if _apply(session, payload) != "logined":
                continue

            try:
                session["cookie"] = _exchange_session(client, session)
            except QrAuthError as exc:
                session["error"] = str(exc)[:200]
            except Exception as exc:  # noqa: BLE001 - 换票失败如实报
                session["error"] = "换票失败：%s" % str(exc)[:160]
            return
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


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
    """`grant_token`：用 `kso_authcode` 换 `wps_sid`（Set-Cookie）。"""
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
    cookies = _cookies_from(resp)
    if cookies.get("wps_sid"):
        return cookies
    try:
        body = resp.json()
    except ValueError:
        body = {}
    sid = str(((body or {}).get("data") or {}).get("wps_sid") or "")
    if sid:
        cookies["wps_sid"] = sid
        return cookies
    raise QrAuthError("换票失败（HTTP %d）：%s"
                      % (resp.status_code, str(body)[:160]))


def _exchange(client: httpx.Client, code: str) -> dict:
    """`api/session/exchange/login`：没给 `kso_authcode` 时的回落。"""
    resp = client.post(ACCOUNT_BASE + EXCHANGE_PATH,
                       content=json.dumps({"authcode": code}),
                       headers={"Content-Type": "application/json",
                                "Origin": ACCOUNT_BASE,
                                "Referer": ACCOUNT_BASE + "/"})
    cookies = _cookies_from(resp)
    if cookies.get("wps_sid"):
        return cookies
    try:
        body = resp.json()
    except ValueError:
        body = {}
    data = (body or {}).get("data") if isinstance(body, dict) else {}
    sid = str((data or {}).get("wps_sid") or (data or {}).get("wpsSid") or "")
    if sid:
        cookies["wps_sid"] = sid
        return cookies
    raise QrAuthError("exchange 换票失败（HTTP %d）：%s"
                      % (resp.status_code, str(body)[:160]))


def _exchange_session(client: httpx.Client, session: dict) -> str:
    """两条换票路都试一遍，返回入库用的 Cookie 头。

    两条都失败时**把两边的错一起抛**：只留最后一条的话，
    「grant_token 400 + exchange 401」会退化成一个 401，看不出是哪条被打回。
    """
    errors: list[str] = []
    kso = str(session.get("kso_authcode") or "")
    authcode = str(session.get("authcode") or "")
    if kso:
        try:
            return _cookie_header(_grant(client, kso, session["verifier"]))
        except QrAuthError as exc:
            errors.append("grant_token → %s" % str(exc)[:120])
    if authcode:
        try:
            return _cookie_header(_exchange(client, authcode))
        except QrAuthError as exc:
            errors.append("exchange → %s" % str(exc)[:120])
    if not errors:
        raise QrAuthError("上游没有给出 authcode，无法换票")
    raise QrAuthError("；".join(errors))


# ---------------------------------------------------------------------------
# 前端入口
# ---------------------------------------------------------------------------
def poll(db: Session, auth_id: str) -> dict:
    """读会话快照；拿到 Cookie 就入库。**不打上游**（watcher 在跑）。"""
    auth_id = str(auth_id or "")
    session = _get(auth_id)
    if session is None:
        return {"status": "expired", "auth_id": auth_id,
                "message": "二维码已过期，重新点一次「授权登录」即可"}

    elapsed = time.time() - float(session.get("created") or 0)
    cookie = str(session.get("cookie") or "")

    if cookie:
        if session.get("importing"):
            return {"status": "pending", "phase": "importing", "auth_id": auth_id,
                    "remaining_s": max(0, int(TTL_S - elapsed))}
        session["importing"] = True
        try:
            result = lingxi_accounts.import_record(db, cookie, probe=True)
        except Exception as exc:  # noqa: BLE001 - 入库失败如实报
            logger.exception("灵犀扫码入库失败")
            session["importing"] = False
            session["cookie"] = ""
            session["error"] = "入库失败：%s" % str(exc)[:160]
            with _LOCK:
                _SESSIONS.pop(auth_id, None)
            session["closed"] = True
            return {"status": "failed", "auth_id": auth_id,
                    "message": session["error"]}
        with _LOCK:
            _SESSIONS.pop(auth_id, None)
        session["closed"] = True
        logger.info("灵犀扫码登录成功 acc=%s", result.get("account_id"))
        return {"status": "done", "auth_id": auth_id,
                "account_id": result.get("account_id"),
                "uid": result.get("uid"),
                "name": result.get("account_id_label"),
                "probe": result.get("probe")}

    error = str(session.get("error") or "")
    if error:
        with _LOCK:
            _SESSIONS.pop(auth_id, None)
        session["closed"] = True
        return {"status": "failed", "auth_id": auth_id, "message": error}

    scanned = bool(session.get("scanned"))
    return {
        "status": "scanned" if scanned else "pending",
        "scanned": scanned,
        "phase": str(session.get("phase") or "pending"),
        "auth_id": auth_id,
        "avatar": str(session.get("avatar") or ""),
        "nickname": str(session.get("nickname") or ""),
        "remaining_s": max(0, int(TTL_S - elapsed)),
        "hint": ("手机上点「确认登录」" if scanned
                 else "用手机 WPS 扫这个二维码"),
    }


def cancel(auth_id: str) -> dict:
    with _LOCK:
        session = _SESSIONS.pop(str(auth_id or ""), None)
    if session is not None:
        session["closed"] = True
    return {"ok": True, "closed": bool(session)}
