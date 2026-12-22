"""科搭手机号验证码登录 —— 服务端代理 + 前端阿里云人机验证。

## 协议（`codar.speedai.com/login` 前端实测，2026-12-22）

人机验证是**阿里云 Captcha4**（不是极验）：

    SDK        https://codar.speedai.com/ct4.js      （`"v1.0.0 Captcha4 Inc."`，暴露 window.initAlicom4）
    captchaId  bb7f810ecc9f6d21dcf72bcae120c8c5      （打包产物里的 `Kr` 常量）

    前端用法（原文）：
        initAlicom4({captchaId: Kr, language: "zh-cn", product: "bind",
                     protocol: "https:", https: true}, t => {
            t.appendTo("body").onNextReady(() => t.showCaptcha())
             .onClose(…).onError(…).onSuccess(() => {
                 const {lot_number, captcha_output, pass_token, gen_time} = t.getValidate();
             });
        });

发码：

    POST https://api.kuaipaper.com/v1/verification-code
         {phone, name: "user", type: "login",
          lot_number, captcha_output, pass_token, gen_time}

登录（前端有两条路，这里两条都试）：

    POST /v1/login       {username: <手机号>, password: <验证码>}
    POST /v1/bind-phone  {username: <手机号>, phone: <手机号>, code: <验证码>}

成功回执里都有 `token` + `username`。

## 为什么必须走「前端控件 + 服务端代理」

`/v1/verification-code` 对缺四元组的请求直接拒绝（人机验证没过），而 `pass_token`
只有浏览器里跑完 SDK 才拿得到 —— 纯协议拿不到。所以：

    前端（initAlicom4）→ 四元组 → POST /api/codar/auth/sms/start → 服务端转发发码
    用户填验证码      → POST /api/codar/auth/sms/submit → 服务端登录 → 入库

与小浣熊同一套思路（那边是阿里云 `captcha_token`，这边是 Captcha4 四元组）。
"""
from __future__ import annotations

import logging

import httpx

from admin.platform.codar.core import endpoints
from admin.platform.codar.services import accounts as codar_accounts

logger = logging.getLogger("admin.platform.codar.sms_auth")

#: 阿里云 Captcha4 的场景 id（前端打包产物里的 `Kr`）
CAPTCHA_ID = "bb7f810ecc9f6d21dcf72bcae120c8c5"
#: 验证码 SDK（科搭自己的域名，跟着它走，上游换版本我们自动跟上）
CAPTCHA_SDK_URL = "https://codar.speedai.com/ct4.js"

VERIFY_CODE_PATH = "/v1/verification-code"
LOGIN_PATH = "/v1/login"
BIND_PHONE_PATH = "/v1/bind-phone"

TIMEOUT = 25.0

#: 四元组的字段名（顺序无关，缺一个上游都认不了）
CAPTCHA_FIELDS = ("lot_number", "captcha_output", "pass_token", "gen_time")


class SmsAuthError(RuntimeError):
    """带一句能照做的话。`code` 是上游业务码（有就带上）。"""

    def __init__(self, message: str, *, code: int = 0):
        super().__init__(message)
        self.code = code


def _client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, trust_env=False, headers={
        "User-Agent": endpoints.USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://codar.speedai.com",
        "Referer": "https://codar.speedai.com/login",
    })


def _post(path: str, body: dict) -> dict:
    url = endpoints.ACCOUNT_BASE.rstrip("/") + path
    try:
        with _client() as client:
            resp = client.post(url, json=body)
    except httpx.HTTPError as exc:
        raise SmsAuthError("连接科搭登录服务失败（%s）" % type(exc).__name__) from exc
    try:
        payload = resp.json()
    except ValueError as exc:
        raise SmsAuthError("科搭返回非 JSON（HTTP %d）" % resp.status_code) from exc
    if not isinstance(payload, dict):
        raise SmsAuthError("科搭返回结构异常（HTTP %d）" % resp.status_code)
    code = payload.get("code")
    if isinstance(code, int) and code >= 400:
        raise SmsAuthError(str(payload.get("message") or "科搭返回 HTTP %d" % resp.status_code)[:160],
                           code=code)
    return payload


def _data(payload: dict) -> dict:
    data = payload.get("data")
    return data if isinstance(data, dict) else payload


def captcha_of(raw: dict | None) -> dict:
    """只留四元组；缺任何一个就报清楚（前端没跑完 SDK 时最常见）。"""
    raw = raw or {}
    out = {key: str(raw.get(key) or "").strip() for key in CAPTCHA_FIELDS}
    missing = [key for key, value in out.items() if not value]
    if missing:
        raise SmsAuthError(
            "人机验证结果不完整（缺 %s）：请在页面上把滑块拖完再点「获取验证码」"
            % "、".join(missing))
    return out


def send_code(phone: str, captcha: dict | None) -> dict:
    """转发发码。`captcha` 是前端 `getValidate()` 的四元组。"""
    phone = str(phone or "").strip()
    if not phone:
        raise SmsAuthError("手机号为空")
    body = {"phone": phone, "name": "user", "type": "login"}
    body.update(captcha_of(captcha))
    payload = _post(VERIFY_CODE_PATH, body)
    logger.info("科搭发码成功 phone=%s***", phone[:3])
    return {"ok": True, "raw": _data(payload)}


def login(phone: str, code: str) -> dict:
    """验证码登录。两条上游路径都试，返回 `{token, username}`。"""
    phone = str(phone or "").strip()
    code = str(code or "").strip()
    if not phone or not code:
        raise SmsAuthError("手机号或验证码为空")

    attempts = [
        (LOGIN_PATH, {"username": phone, "password": code}),
        (BIND_PHONE_PATH, {"username": phone, "phone": phone, "code": code}),
    ]
    last: Exception | None = None
    for path, body in attempts:
        try:
            payload = _post(path, body)
        except SmsAuthError as exc:
            logger.info("科搭登录 %s 未通过：%s", path, exc)
            last = exc
            continue
        data = _data(payload)
        token = str(data.get("token") or "").strip()
        if not token:
            last = SmsAuthError("科搭没有返回令牌：%s" % str(data)[:140])
            continue
        logger.info("科搭手机号登录成功（%s）", path.rsplit("/", 1)[-1])
        return {"ok": True, "token": token,
                "username": str(data.get("username") or phone)}
    raise last if isinstance(last, SmsAuthError) else SmsAuthError("登录失败")


def commit(db, token: str, username: str) -> dict:
    """把登录令牌落成账号（复用扫码那条入库路径）。"""
    from admin.platform.codar.core import paths

    verified = paths.verify_token(token)
    account, created = codar_accounts.import_record(
        db, {"token": verified["token"],
             "username": username or verified.get("username"),
             "source": "sms"})
    return {"account_id": int(getattr(account, "id", 0) or 0),
            "name": getattr(account, "name", "") or "",
            "created": bool(created)}
