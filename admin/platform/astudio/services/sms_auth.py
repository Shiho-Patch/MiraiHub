"""AStudio 手机号 + 验证码登录：**服务器全程驱动，不依赖本机浏览器**。

## 为什么要有这条路

浏览器授权那条链（`browser_auth`）必须在运行网关的机器上起一个浏览器窗口 ——
本机能看到窗口才行，云上部署就没意义。而 AStudio 的网页登录本身就是
「手机号 + 短信验证码」，接口是纯 HTTP：

    POST {studio}/login/mobile/send-verify-code?mobile=…     发码
    POST {studio}/login/phone-quick-login?mobile=…&verifyCode=…  登录
         → Set-Cookie: ssoSessionId=…; account_id=…（就是我们要的会话）

于是「服务器访问 + 用户在控制台里填一次验证码」就能完成授权，**一个窗口都不用弹**。

## 发码那一步的坎（实测）

`send-verify-code` 前面挂着一道**极验滑块**（`chat/gee-captcha` 发 gt/challenge，
前端 `initGeetest4` 拿到 `lot_number / captcha_output / pass_token / gen_time`
再随发码请求提交）。所以：

* 服务器**无法**自己发码（除非把滑块也解了）；
* 用户要拿到验证码，最省事的路径是在官方登录框里点一次「获取验证码」
  （滑块由他自己拉一下），再把 6 位码填回控制台；
* 验证码一旦到手，`phone-quick-login` 就是纯服务端调用 —— 见 `login()`。

## 契约（2026-12-19 实测）

    POST /xingchen-studio/login/phone-quick-login?mobile=00000000000&verifyCode=000000
      → 200 {"flag":false,"code":10501002,"desc":"验证码无效，请重新获取并验证"}
      （说明参数名就是 mobile / verifyCode，且这一步不需要任何前置会话）

    POST /xingchen-studio/login/mobile/send-verify-code?mobile=00000000000
      → 200 {"flag":false,"code":19901001,"desc":"参数无效"}   ← 号码格式先被挡下

登录成功后 `ssoSessionId` + `account_id` 会写在 `Set-Cookie` 里（也可能只回
在信封 data 里），两条都认。
"""
from __future__ import annotations

import base64
import logging
import secrets
import threading
import time

import httpx
from sqlalchemy.orm import Session

from admin.platform.astudio.core import client as astudio_client
from admin.platform.astudio.core import endpoints
from admin.platform.astudio.services import accounts as astudio_accounts

logger = logging.getLogger("admin.platform.astudio.sms_auth")

PLATFORM = endpoints.PLATFORM

SEND_PATH = "login/mobile/send-verify-code"
QUICK_LOGIN_PATH = "login/phone-quick-login"
CAPTCHA_PATH = "chat/gee-captcha"

TIMEOUT = 20.0
#: 一次极验挑战的有效期（秒）。发码要在它过期前完成。
CAPTCHA_TTL_S = 300
#: 同时在跑的挑战上限（正常只有一个）。
MAX_CAPTCHA_SESSIONS = 8
#: 一次「手机号 + 验证码」授权会话的存活时间（秒）。够用户慢慢去拿码。
SESSION_TTL_S = 600


class SmsAuthError(RuntimeError):
    """带一句能照做的话。"""


# ---------------------------------------------------------------------------
# 会话（给前端轮询用：`begin` → pending，登录成功 → done）
# ---------------------------------------------------------------------------
_SESSIONS: dict[str, dict] = {}
_SESSION_LOCK = threading.Lock()


def begin_session() -> dict:
    """开一条授权会话。前端拿到 `auth_id` 后会按它轮询。"""
    now = time.time()
    with _SESSION_LOCK:
        stale = [key for key, item in _SESSIONS.items()
                 if now - item["created"] > SESSION_TTL_S]
        for key in stale:
            _SESSIONS.pop(key, None)
        auth_id = "sms-" + secrets.token_urlsafe(18)
        _SESSIONS[auth_id] = {"created": now, "status": "pending",
                              "account_id": 0, "account": ""}
    return {"auth_id": auth_id, "created": now}


def owns(auth_id: str) -> bool:
    with _SESSION_LOCK:
        return str(auth_id or "") in _SESSIONS


def mark_done(auth_id: str, account_id: int, account: str) -> None:
    with _SESSION_LOCK:
        item = _SESSIONS.get(str(auth_id or ""))
        if item is None:
            return
        item.update(status="done", account_id=int(account_id or 0),
                    account=str(account or ""))


def poll(auth_id: str) -> dict:
    """前端轮询：pending / done / expired。"""
    now = time.time()
    with _SESSION_LOCK:
        item = _SESSIONS.get(str(auth_id or ""))
    if item is None:
        return {"status": "expired", "auth_id": str(auth_id or ""),
                "message": "授权会话不存在或已过期，重新点一次「授权登录」即可"}
    remaining = max(0, int(SESSION_TTL_S - (now - item["created"])))
    status = item["status"]
    if status == "pending" and remaining <= 0:
        status = "expired"
    return {"status": status, "auth_id": str(auth_id or ""),
            "account_id": int(item.get("account_id") or 0),
            "account": item.get("account") or "",
            "expires_in": remaining, "poll_interval": 2,
            "hint": "把手机号填在下面 → 点「获取验证码」拖一下滑块 → 填短信码提交"}


def cancel_session(auth_id: str) -> dict:
    with _SESSION_LOCK:
        item = _SESSIONS.pop(str(auth_id or ""), None)
    return {"status": "canceled" if item else "expired",
            "auth_id": str(auth_id or "")}


def _headers() -> dict:
    return {
        "Accept": "application/json, text/plain, */*",
        "clientType": endpoints.CLIENT_TYPE,
        "studioVersion": endpoints.STUDIO_VERSION,
        "Referer": "https://agent.xfyun.cn/overview/",
        "Origin": "https://agent.xfyun.cn",
    }


def _url(path: str) -> str:
    return endpoints.STUDIO_API_BASE.rstrip("/") + "/" + path


def _envelope(payload) -> tuple[bool, str, object]:
    """`{flag, code, desc, data}` → (ok, 人话, data)。"""
    if not isinstance(payload, dict):
        return False, "上游返回不是对象", None
    ok = bool(payload.get("flag")) and payload.get("code") in (0, None)
    desc = str(payload.get("desc") or payload.get("message") or "")
    return ok, desc, payload.get("data")


def normalize_mobile(mobile: str) -> str:
    """只留数字；去掉 +86 / 86 / 空格横线。长度 11 位（大陆）。"""
    digits = "".join(ch for ch in str(mobile or "") if ch.isdigit())
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("1"):
        pass
    if len(digits) == 12 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) != 11 or not digits.startswith("1"):
        raise SmsAuthError("手机号要有 11 位且以 1 开头（大陆号码）")
    return digits


class CaptchaSession:
    """一次极验挑战的服务端上下文。

    为什么要攥着 `httpx.Client` 而不是把 gt/challenge 直接丢给前端：
    上游的 `gee-captcha` 会下发一个 `JSESSIONID`，发码时要用**同一个会话**
    去校验挑战；换个连接就是「验证失败」。
    """

    __slots__ = ("sid", "client", "created", "gt", "challenge", "new_captcha",
                 "success")

    def __init__(self, sid: str, client: httpx.Client, data: dict):
        self.sid = sid
        self.client = client
        self.created = time.time()
        self.gt = str((data or {}).get("gt") or "")
        self.challenge = str((data or {}).get("challenge") or "")
        self.new_captcha = bool((data or {}).get("new_captcha"))
        self.success = bool((data or {}).get("success"))

    def public(self) -> dict:
        return {"sid": self.sid, "gt": self.gt, "challenge": self.challenge,
                "new_captcha": self.new_captcha, "success": self.success,
                "expires_in": max(0, int(CAPTCHA_TTL_S - (time.time() - self.created)))}

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:  # noqa: BLE001
            pass


_CAPTCHAS: dict[str, CaptchaSession] = {}
_CAPTCHA_LOCK = threading.Lock()


def _sweep_captchas() -> None:
    now = time.time()
    with _CAPTCHA_LOCK:
        stale = [sid for sid, item in _CAPTCHAS.items()
                 if now - item.created > CAPTCHA_TTL_S]
        items = [_CAPTCHAS.pop(sid) for sid in stale]
        # 超上限时把最老的挤掉（每条都攥着一个连接池，不能无限攒）
        while len(_CAPTCHAS) >= MAX_CAPTCHA_SESSIONS:
            oldest = min(_CAPTCHAS, key=lambda key: _CAPTCHAS[key].created)
            items.append(_CAPTCHAS.pop(oldest))
    for item in items:
        item.close()


def start_captcha() -> dict:
    """领一次极验挑战（gt / challenge），并把它绑在一个会话上。

    前端拿到这些参数后用极验的 `initGeetest` 渲染滑块，用户拖完拿回
    `geetest_challenge / geetest_validate / geetest_seccode`，连同 `sid`
    一起交给 `send_code`。
    """
    _sweep_captchas()
    client = httpx.Client(timeout=TIMEOUT)
    try:
        resp = client.get(_url(CAPTCHA_PATH), headers=_headers())
        payload = resp.json()
    except httpx.HTTPError as exc:
        client.close()
        raise SmsAuthError("取人机验证参数失败：%s" % type(exc).__name__) from exc
    except ValueError as exc:
        client.close()
        raise SmsAuthError("人机验证参数不是 JSON（HTTP %d）" % resp.status_code) from exc
    ok, desc, data = _envelope(payload)
    if not ok or not isinstance(data, dict) or not data.get("gt"):
        client.close()
        raise SmsAuthError(desc or "上游没给极验参数")
    session = CaptchaSession(secrets.token_urlsafe(12), client, data)
    with _CAPTCHA_LOCK:
        _CAPTCHAS[session.sid] = session
    logger.info("AStudio 极验挑战已下发：sid=%s gt=%s…", session.sid,
                session.gt[:8])
    return session.public()


def send_code(mobile: str, *, sid: str = "", challenge: str = "",
              validate: str = "", seccode: str = "") -> dict:
    """替用户向官方发一次验证码。

    带齐极验三件套（challenge / validate / seccode）才发得出去；没带时上游
    回「请完成人机验证」，这里如实把 `need_captcha` 带回去，由前端去领挑战。
    """
    phone = normalize_mobile(mobile)
    params = {"countryCode": "86", "mobile": phone}
    if challenge and validate:
        # `geetest_seccode` 要 **base64** 再发：官网前端就是这么干的
        # （bundle 里 `geetest_seccode: Pu.encode($.geetest_seccode)`，
        # `Pu.encode` 即 base64-js 的 toBase64）。发原文上游一律回
        # 「geetest verify failed」—— 这条踩过。
        seccode_b64 = base64.b64encode(
            str(seccode).encode("utf-8")).decode("ascii") if seccode else ""
        params.update({"geetest_challenge": challenge,
                       "geetest_validate": validate,
                       "geetest_seccode": seccode_b64})

    session = None
    with _CAPTCHA_LOCK:
        session = _CAPTCHAS.pop(str(sid or ""), None)
    client = session.client if session is not None else httpx.Client(timeout=TIMEOUT)
    try:
        resp = client.post(_url(SEND_PATH), params=params, headers=_headers())
    except httpx.HTTPError as exc:
        raise SmsAuthError("发码请求失败：%s" % type(exc).__name__) from exc
    finally:
        if session is None:
            client.close()
        else:
            session.close()
    try:
        payload = resp.json()
    except ValueError as exc:
        raise SmsAuthError("发码接口返回非 JSON（HTTP %d）" % resp.status_code) from exc
    ok, desc, _data = _envelope(payload)
    if not ok:
        # 排障用：只记长度与是否 base64，不记内容。
        logger.info("AStudio 发码被拒：%s（challenge=%d validate=%d seccode=%d）",
                    desc or "-", len(str(challenge or "")),
                    len(str(validate or "")), len(str(params.get("geetest_seccode") or "")))
    return {"ok": ok, "sent": ok, "desc": desc,
            "need_captcha": (not ok) and ("验证" in desc or "人机" in desc),
            "mobile": phone}


def login(db: Session, mobile: str, code: str, *, auth_id: str = "") -> dict:
    """验证码登录 → 取会话 → 换 modelBearerToken → 入库。

    `phone-quick-login` 不需要任何前置会话（实测：无 Cookie 也能拿到
    「验证码无效」这种业务回执），所以这里一次调用就够。
    """
    phone = normalize_mobile(mobile)
    verify = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(verify) < 4:
        raise SmsAuthError("验证码不对：至少 4 位数字")

    try:
        with httpx.Client(timeout=TIMEOUT) as client:
            resp = client.post(_url(QUICK_LOGIN_PATH),
                               params={"mobile": phone, "verifyCode": verify},
                               headers=_headers())
            set_cookies = resp.headers.get_list("set-cookie")
    except httpx.HTTPError as exc:
        raise SmsAuthError("登录请求失败：%s" % type(exc).__name__) from exc

    try:
        payload = resp.json()
    except ValueError as exc:
        raise SmsAuthError("登录接口返回非 JSON（HTTP %d）" % resp.status_code) from exc

    ok, desc, data = _envelope(payload)
    session = _session_from(resp, set_cookies, data)
    if not ok:
        raise SmsAuthError(desc or "登录失败（上游没给原因）")
    if not session.get("account_id"):
        raise SmsAuthError("登录成功但没拿到 account_id（上游改了回包形状？）")

    key = astudio_client.exchange_model_token(session)
    record = {
        "key": key,
        "session_token": str(session.get("token") or ""),
        "account_id": str(session.get("account_id") or ""),
        "sso_session_id": str(session.get("sso_session_id") or ""),
        "uid": str(session.get("account_id") or ""),
        "source": "sms",
    }
    account, created = astudio_accounts.import_record(db, record)
    logger.info("AStudio 验证码登录成功：uid=%s（%s）", record["uid"],
                "新建" if created else "更新")
    row_id = int(account.id or 0)
    mark_done(auth_id, row_id, account.name or "")
    return {"status": "done", "account_id": row_id,
            "account": account.name or "", "created": created}


#: Set-Cookie 里认的键（与网页会话同一套）。
_COOKIE_KEYS = {
    "token": ("token",),
    "account_id": ("account_id", "accountId"),
    "sso_session_id": ("ssoSessionId", "sso_sessionid", "sso_session_id"),
}


def _session_from(resp, set_cookies, data) -> dict:
    """从 Set-Cookie / 回包 data 里拼出会话（缺 account_id 即视为没拿到）。"""
    pairs: dict[str, str] = {}
    for raw in set_cookies or []:
        head = str(raw).split(";", 1)[0]
        name, _, value = head.partition("=")
        if name.strip() and value.strip():
            pairs[name.strip()] = value.strip()
    blob = data if isinstance(data, dict) else {}
    found: dict[str, str] = {}
    for target, aliases in _COOKIE_KEYS.items():
        for alias in aliases:
            value = pairs.get(alias) or blob.get(alias)
            if value:
                found[target] = str(value)
                break
    return found
