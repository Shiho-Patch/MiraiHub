"""千问办公「手机号 + 短信验证码」——服务端纯 HTTP 链路（与官方网页登录同构）。

## 协议（2026-12-23 从官网 `edition-login-page` / `oauth.signin` 包还原）

    1. POST {site}/auth/qr-login/transactions
           body {"return_to": "/app"}                                    → transaction_id
    2. POST {site}/user/phone/send-code
           body {"purpose":"qr_login", "transaction_id":…,
                 "country_code":"86", "phone_number":…, "token":<阿里滑块票据>}
    3. POST {site}/auth/qr-login/transactions/{id}/phone/complete
           body {"country_code":"86", "phone_number":…, "code":"xxxxxx",
                 "agreement_accepted":true}                              → profile_required?
    4. POST {site}/auth/qr-login/transactions/{id}/poll                  → status / redirect_to
    5. GET  {site}/user/info          （带本次会话 Cookie）              → 登录态自检
    6. POST {site}/biz/user/v1/auth/login（带本次会话 Cookie）           → 换 access token

## 现状（必须写在代码里，否则会被当成我们的 bug）

第 1 步现在**必然 400**：

    {"code":"bad-request","msg":"invalid QR login request"}

同一份请求从真浏览器里发就正常，说明上游在「建事务」这一步校验了浏览器侧的风控
令牌（阿里 umid / wua，网页里由 `window.__baxia__` 生成）。服务端拼不出来，所以：

* 本模块的定位是**协议实现 + 探针**：把上游每一步的原话抛给调用方，
  上游放开（或换成不带风控的场景）当天就能直接用；
* 真正能落地的「手机号登录」主路径是本包的 `browser_login`（本机浏览器接力，
  风控令牌由页面自己生成，用户在那扇窗口里填手机号和验证码）。

## 为什么发码要带 `transaction_id`

`/user/phone/send-code` 不是「给这个号发条短信」这种无状态接口：它把这条登录
事务当前状态（`purpose=qr_login`）绑在事务上，后面 `phone/complete` 只带
`code`，手机号是被事务记住的。所以三步必须在同一个 Cookie 会话里连着走。
"""
from __future__ import annotations

import http.cookiejar
import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.request

from admin.platform.qwenwork.core import client, endpoints

logger = logging.getLogger("admin.platform.qwenwork.phone_login")

#: 一次「手机号 + 验证码」会话的存活时间（秒）。够用户去拿码、回填。
SESSION_TTL = 600
#: 上游拒绝建事务时给用户看的那句话（含下一步怎么办）。
PHONE_BLOCKED_HINT = (
    "上游在「建登录事务」这一步要求浏览器侧风控令牌（阿里 umid/wua），服务端拼不出来；"
    "改用「浏览器接力登录」：在本机弹出的窗口里填手机号 + 验证码，网关自动把凭证入库。"
)
#: 上游这些错误码属于「这个号/这台机器的风控」，重试没有意义。
FATAL_CODES = ("invalid-credential", "forbidden", "too-many-request")

_SESSIONS: dict[str, "PhoneSession"] = {}
_LOCK = threading.Lock()


class PhoneLoginError(RuntimeError):
    """发码 / 校验 / 换票失败。`message` 是给用户看的一句话。"""

    def __init__(self, message: str, *, code: str = "", status: int = 0,
                 payload: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.payload = payload or {}


def _new_opener() -> urllib.request.OpenerDirector:
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def _json_call(opener: urllib.request.OpenerDirector, url: str, *,
               method: str = "GET", body: dict | None = None,
               headers: dict | None = None, action: str,
               timeout: float = 20.0) -> dict:
    """带 Cookie 会话的 JSON 请求；非 2xx 一律转成 `PhoneLoginError`。"""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    merged = {
        "Accept": "application/json",
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        "Origin": endpoints.SITE_ORIGIN,
        "Referer": endpoints.signin_url(),
    }
    if data is not None:
        merged["Content-Type"] = "application/json"
    merged.update(headers or {})
    request = urllib.request.Request(url, data=data, headers=merged, method=method)
    try:
        with opener.open(request, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code or 0)
        text = exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        raise PhoneLoginError("%s网络失败" % action, code="network",
                              payload={"detail": str(exc)[:200]}) from exc

    payload: dict = {}
    if text.strip():
        try:
            parsed = json.loads(text)
            payload = parsed if isinstance(parsed, dict) else {"data": parsed}
        except ValueError:
            payload = {"raw": text[:300]}
    if status >= 400:
        code = str(payload.get("code") or payload.get("errorCode") or "")
        message = str(payload.get("msg") or payload.get("errorMessage")
                      or payload.get("message") or payload.get("detail") or "")
        if code == "bad-request" and "QR login" in message:
            message = message + "（%s）" % PHONE_BLOCKED_HINT
        raise PhoneLoginError(message or ("%s失败（HTTP %d）" % (action, status)),
                              code=code, status=status, payload=payload)
    return payload


def _cookie_header(opener: urllib.request.OpenerDirector) -> str:
    jar = None
    for handler in getattr(opener, "handlers", ()):
        if isinstance(handler, urllib.request.HTTPCookieProcessor):
            jar = handler.cookiejar
            break
    if jar is None:
        return ""
    return "; ".join("%s=%s" % (c.name, c.value) for c in jar)


def _token_of(payload: dict) -> str:
    """在换票响应里找 access token（字段名上游换过几轮，逐个认）。"""
    queue = [payload]
    while queue:
        node = queue.pop(0)
        if not isinstance(node, dict):
            continue
        for key in ("token", "access_token", "accessToken", "device_token",
                    "deviceToken", "id_token"):
            value = node.get(key)
            if isinstance(value, str) and len(value) > 40:
                return value.strip()
        for value in node.values():
            if isinstance(value, dict):
                queue.append(value)
            elif isinstance(value, list):
                queue.extend(item for item in value if isinstance(item, dict))
    return ""


class PhoneSession:
    """一次手机号登录会话（含 Cookie 会话与上游事务号）。"""

    def __init__(self, phone: str, country_code: str = "86") -> None:
        self.auth_id = secrets.token_hex(16)
        self.phone = str(phone or "").strip()
        self.country_code = str(country_code or "86").lstrip("+")
        self.created_at = int(time.time())
        self.transaction_id = ""
        self.opener = _new_opener()
        self.retry_after = 0
        self.stage = "created"

    def expired(self, now: int | None = None) -> bool:
        return (int(now or time.time()) - self.created_at) > SESSION_TTL

    def as_dict(self) -> dict:
        return {
            "auth_id": self.auth_id,
            "phone": self.phone[:3] + "****" + self.phone[-4:] if len(self.phone) >= 8 else "",
            "country_code": self.country_code,
            "transaction_id": self.transaction_id,
            "retry_after": self.retry_after,
            "stage": self.stage,
            "expires_in": max(0, SESSION_TTL - (int(time.time()) - self.created_at)),
        }


def available() -> dict:
    """服务端直连这条路能不能走（当前：协议对、但上游 400 挡在建事务）。"""
    return {"ok": False,
            "reason": PHONE_BLOCKED_HINT,
            "recommend": "browser_login"}


def prune(now: int | None = None) -> None:
    stamp = int(now or time.time())
    with _LOCK:
        for key in [k for k, v in _SESSIONS.items() if v.expired(stamp)]:
            _SESSIONS.pop(key, None)


def get(auth_id: str) -> "PhoneSession | None":
    return _SESSIONS.get(str(auth_id or ""))


def begin(phone: str, *, country_code: str = "86", captcha_token: str = "",
          return_to: str = "/app") -> dict:
    """① 建事务 ② 发码。发码成功才返回 `auth_id`。"""
    phone = str(phone or "").strip()
    if len(phone) != 11 or not phone.isdigit() or not phone.startswith("1"):
        raise PhoneLoginError("手机号要有 11 位且以 1 开头（大陆号码）", code="bad_phone")
    prune()
    session = PhoneSession(phone, country_code)
    created = _json_call(session.opener, endpoints.qr_login_create_url(),
                         method="POST", body={"return_to": return_to},
                         action="建登录事务")
    transaction_id = str(created.get("transaction_id") or created.get("id") or "")
    if not transaction_id:
        raise PhoneLoginError("上游没有返回登录事务号", code="bad_response",
                              payload=created)
    session.transaction_id = transaction_id
    session.stage = "transaction"

    body = {
        "purpose": "qr_login",
        "transaction_id": transaction_id,
        "country_code": session.country_code,
        "phone_number": session.phone,
        "token": str(captcha_token or ""),
    }
    sent = _json_call(session.opener, endpoints.phone_send_code_url(),
                      method="POST", body=body, action="发送验证码")
    session.stage = "code_sent"
    session.retry_after = int(sent.get("retry_after_seconds")
                              or sent.get("retry_after") or 60)
    with _LOCK:
        _SESSIONS[session.auth_id] = session
    logger.info("千问办公手机号已发码 %s tx=%s", session.phone[:3] + "****",
                transaction_id[:8])
    return session.as_dict()


def submit_code(auth_id: str, code: str) -> dict:
    """③ 提交验证码 → ④ 轮询结果 → ⑤⑥ 换 token。

    返回可直接喂 `accounts.import_record` 的凭证；**没有 refresh_token** 时
    `renewable=False`，调用方要用 `allow_no_refresh=True` 入库。
    """
    key = str(auth_id or "")
    session = _SESSIONS.get(key)
    if session is None:
        raise PhoneLoginError("登录会话不存在或已过期，请重新发码", code="not_found",
                              status=404)
    if session.expired():
        with _LOCK:
            _SESSIONS.pop(key, None)
        raise PhoneLoginError("验证码会话已过期（%d 分钟），请重新发码"
                              % (SESSION_TTL // 60), code="expired", status=410)
    code = str(code or "").strip()
    if len(code) < 4:
        raise PhoneLoginError("验证码位数不对", code="bad_code")

    _json_call(session.opener, endpoints.qr_login_complete_url(session.transaction_id),
               method="POST", body={
                   "country_code": session.country_code,
                   "phone_number": session.phone,
                   "code": code,
                   "agreement_accepted": True,
               }, action="提交验证码")
    session.stage = "verified"

    result = _json_call(session.opener, endpoints.qr_login_poll_url(session.transaction_id),
                        method="POST", body={}, action="轮询登录结果")
    status = str(result.get("status") or "")
    if status and status not in ("completed", "success", "authorized"):
        raise PhoneLoginError("登录还没完成（上游状态 %s）" % status,
                              code="pending", payload=result)

    cookie = _cookie_header(session.opener)
    token = _token_of(result)
    if not token:
        login = _json_call(session.opener,
                           endpoints.SITE_ORIGIN + "/biz/user/v1/auth/login",
                           method="POST", body={"login_version": "v2"},
                           action="换发登录令牌")
        token = _token_of(login)
    if not token:
        raise PhoneLoginError(
            "登录态已建立但上游没有下发 access token（Cookie 会话不等于网关凭证）",
            code="no_token", payload={"cookie": bool(cookie)})

    profile = client.fetch_account_context(token)
    credentials = {
        "token": token,
        "refresh_token": "",
        "uid": str((profile.get("data") or {}).get("user", {}).get("id") or ""),
        "source": "phone",
        "phone": session.phone,
        "renewable": False,
    }
    with _LOCK:
        _SESSIONS.pop(key, None)
    logger.info("千问办公手机号登录成功 uid=%s", credentials["uid"])
    return credentials


def cancel(auth_id: str) -> bool:
    with _LOCK:
        return bool(_SESSIONS.pop(str(auth_id or ""), None))


def active_count() -> int:
    return len(_SESSIONS)
