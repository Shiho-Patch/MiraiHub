# -*- coding: utf-8 -*-
"""DuMate 手机号验证码登录（走百度 passport）。

## 为什么要自己走 passport

DuMate 没有自己的登录接口：网页版 `dumate.baidu.com/app` 的「手机号登录」
就是百度 passport（`passport.baidu.com`）的短信登录，登录成功后由 BCE 的
单点把 `BDUSS` / `bce-login-accountid` / `bce-long-term-sessionid` /
`bce-user-info`（= csrftoken）下发到 console 域。所以：

    发码：GET  pass/v2/?regphonesend&tpl=mn&apiver=v3&token=..&phone=..
    登录：POST pass/v2/api/?login（表单，username=手机号 + smscode=验证码）
    换域：GET  https://console.bce.baidu.com/  → 落地 bce-* cookie
    取票：GET  https://www.dumate.cn/api/dumate/app/token/get（账号池已有的逻辑）

## 两个必须注意的点

1. **token 是一次性的**：`?getapi&class=login` 拿到的 token 必须和本次发码/
   登录属于同一个 cookie 会话，所以这里全程用同一个 CookieJar。
2. **必须访问一次 console 域**：passport 只发 `BDUSS`/`STOKEN`，
   `bce-*` 是 BCE 单点写的 —— 少了它们，对话请求会 `required headers invalid`，
   而账号看上去「导入成功」。
"""
from __future__ import annotations

import http.cookiejar
import json
import logging
import re
import random
import time
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger("admin.platform.dumate.login")

PASSPORT = "https://passport.baidu.com"
CONSOLE = "https://console.bce.baidu.com/"
DUMATE_APP = "https://dumate.baidu.com/app"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

#: 发码/登录共用的 token 存活 5 分钟（超过就要重新 getapi）。
TOKEN_TTL_S = 300.0
#: `_TOKENS[phone] = {"token", "jar", "at", "codestring"}` —— 图形验证码是
#: **一次会话一次性**的，必须和发码/登录共用同一个 CookieJar 与 codestring。
_TOKENS: dict[str, dict] = {}

#: passport 的 errInfo.no → 人话。只收实测见过的；其余原样回码。
NO_MESSAGES = {
    "0": "成功",
    "130019": "手机号格式不正确",
    "257": "需要图形验证码（请在浏览器里登录一次再重试）",
    "400023": "验证码已过期，请重新获取",
    "400025": "验证码错误",
    "400026": "验证码错误次数过多，请稍后再试",
    "400031": "该手机号未注册百度账号，请先在百度注册",
    "120021": "登录被风控拦截，请在浏览器里完成一次登录",
    "6": "验证码错误",
    "257": "需要图形验证码（请在浏览器里登录一次再重试）",
}

#: 登录动态密码端点（`senddpass`）的 `data.errno` → 人话。
#:
#: 与 `errInfo.no` 是两套编码：发码失败只看 errno，登录失败只看 errInfo.no。
ERRNO_MESSAGES = {
    "1": "需要图形验证 / 该出口被风控，请换浏览器扫码登录",
    "2": "发送太频繁，请 1 分钟后再试",
    "3": "手机号未注册百度账号",
    "4": "验证码下发失败，请稍后重试",
    "120021": "风控拦截，请在浏览器里完成一次登录",
}


class LoginError(RuntimeError):
    """登录链路的可读错误（带 `code`，前端直接展示）。"""

    def __init__(self, message: str, *, code: str = "", detail: str = ""):
        super().__init__(message)
        self.message = message
        self.code = str(code or "")
        self.detail = str(detail or "")


def _jsonp(text: str) -> dict:
    """剥 jsonp 包装（`bd__cbs__abc({"data":...})`）再走宽松 JSON 解析。"""
    body = (text or "").strip()
    match = re.match(r"^[A-Za-z0-9_$.]+\((.*)\)\s*;?$", body, re.S)
    if match:
        body = match.group(1)
    return _json(body)


def _opener(jar: http.cookiejar.CookieJar):
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPRedirectHandler(),
    )


def _get(opener, url: str, *, timeout: float = 20.0) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://passport.baidu.com/v2/?login",
    })
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()[:4000].decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()[:2000].decode("utf-8", "replace")


def _post(opener, url: str, form: dict, *, timeout: float = 25.0) -> tuple[int, str]:
    data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": UA,
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://passport.baidu.com/v2/?login",
    })
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()[:4000].decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()[:2000].decode("utf-8", "replace")


def _json(text: str) -> dict:
    """passport 的响应**不保证是严格 JSON**。

    实测两种情况：外层包 `<pre>`，以及对象里有尾逗号/裸标识符
    （`json.loads` 直接 `Expecting property name`）。所以先试严格解析，
    失败就退化成字段抽取 —— 我们只要 `errInfo.no` 与 `data.token`，
    为这两项引一个宽松解析器不值得。
    """
    body = re.sub(r"^\s*<pre>|</pre>\s*$", "", text.strip())
    try:
        data = json.loads(body)
        return data if isinstance(data, dict) else {}
    except ValueError:
        pass
    no_match = re.search(r'"no"\s*:\s*"?([0-9A-Za-z_\-]+)"?', body)
    errno_match = re.search(r'"errno"\s*:\s*(-?\d+)', body)
    token_match = re.search(r'"token"\s*:\s*"([^"]*)"', body)
    msg_match = re.search(r'"msg"\s*:\s*"([^"]*)"', body)
    data: dict = {}
    if token_match:
        data["token"] = token_match.group(1)
    if errno_match:
        data["errno"] = errno_match.group(1)
    err: dict = {}
    if no_match:
        err["no"] = no_match.group(1)
    if msg_match:
        err["msg"] = msg_match.group(1)
    return {"errInfo": err, "data": data}


def _no_of(payload: dict) -> str:
    err = payload.get("errInfo") if isinstance(payload.get("errInfo"), dict) else {}
    return str(err.get("no") or "0")


def _message_of(payload: dict) -> str:
    err = payload.get("errInfo") if isinstance(payload.get("errInfo"), dict) else {}
    return str(err.get("msg") or "")


def _api_token(opener) -> str:
    # 先访问一次登录页：passport 用这一步下发 BAIDUID 等会话 cookie，
    # 没有它 `getapi` 会回一个占位 token（"the fisrt two args should be string type"）。
    _get(opener, PASSPORT + "/v2/?login")
    code, text = _get(opener, PASSPORT + "/v2/api/?getapi&tpl=mn&apiver=v3&class=login")
    payload = _json(text)
    token = str(((payload.get("data") or {}).get("token")) or "")
    if not token or "should be string" in token:
        raise LoginError("拿不到 passport token（登录页结构可能变了）",
                         code=str(code), detail=text[:180])
    return token


def captcha_url(codestring: str) -> str:
    """图形验证码图片地址（`vcodestr` 直接拼进 genimage 查询串）。"""
    return ("https://passport.baidu.com/cgi-bin/genimage?%s"
            % str(codestring or "").strip())


def send_code(phone: str, *, verifycode: str = "", codestring: str = "") -> dict:
    """发**登录**动态密码（不是注册验证码）。失败抛 `LoginError`。

    ## 为什么是 `senddpass` 而不是 `regphonesend`

    `regphonesend` 是**注册**用的发码（百度对它回 130020「手机号已被注册」/
    130049「注册场景不允许」）。登录场景走的是另一个端点：

        GET https://passport.baidu.com/v2/api/senddpass   （PC，jsonp）
        GET https://wappass.baidu.com/wp/api/login/sms    （移动端）

    它把验证码当「动态密码」下发，登录时填在 `password` 字段里
    （见 `login()`），不是 `smscode`。这是 2026-12-23 实测踩出来的：
    走注册端点会一直 130049，账号明明存在却发不出码。
    """
    phone = str(phone or "").strip()
    if not re.fullmatch(r"1\d{10}", phone):
        raise LoginError("手机号格式不正确（要 11 位大陆手机号）", code="bad_phone")
    cached = _TOKENS.get(phone)
    if cached and time.time() - cached.get("at", 0) < TOKEN_TTL_S:
        jar, token = cached["jar"], cached["token"]
    else:
        jar = http.cookiejar.CookieJar()
        token = _api_token(_opener(jar))
    opener = _opener(jar)
    callback = "bd__cbs__%s" % ("".join(
        __import__("random").choice("abcdefghijklmnopqrstuvwxyz0123456789")
        for _ in range(6)))
    query = ("callback=%s&token=%s&tpl=mn&apiver=v3&tt=%d"
             "&username=%s&type=mobile&countrycode=&isphone=true"
             % (callback, urllib.parse.quote(token), int(time.time() * 1000),
                urllib.parse.quote(phone)))
    # 图形验证码：`vcodestr` 必须原样回传（`codestring`），旁边的
    # `verifycode` 是用户看图片输的 4 位字符。少了这两项上游一律 errno=18。
    codestring = codestring or (cached or {}).get("codestring", "")
    vcodesign = (cached or {}).get("vcodesign", "")
    if verifycode:
        # 三个参数必须成套：`codestring`（vcodestr）+ `vcodesign` + 用户看图的
        # `verifycode`。只给前两个之一，上游会当作「没填验证码」再发一张新图。
        query += "&codestring=%s&vcodesign=%s&verifycode=%s" % (
            urllib.parse.quote(codestring), urllib.parse.quote(vcodesign),
            urllib.parse.quote(verifycode))
    url = "%s/v2/api/senddpass?%s" % (PASSPORT, query)
    code, text = _get(opener, url)
    payload = _jsonp(text)
    # errno 可能在**顶层**（`{"errno":18,...}`），也可能在 `data` 里 ——
    # 之前只读 `data.errno` 导致"没读到=成功"的假 OK（2026-12-23 实测踩到）。
    errno = str(payload.get("errno") if payload.get("errno") is not None
                else ((payload.get("data") or {}).get("errno")
                      if isinstance(payload.get("data"), dict) else ""))
    vcodestr = str(payload.get("vcodestr") or (payload.get("data") or {}).get(
        "vcodestr") or "")
    vcodesign_new = str(payload.get("vcodesign") or (
        payload.get("data") or {}).get("vcodesign") or "")
    if errno == "18" or (vcodestr and not verifycode):
        _TOKENS[phone] = {"token": token, "jar": jar, "at": time.time(),
                          "codestring": vcodestr, "vcodesign": vcodesign_new}
        return {
            "ok": False,
            "need_captcha": True,
            "phone": phone,
            "captcha": {"codestring": vcodestr,
                        "vcodesign": vcodesign_new,
                        "image_url": captcha_url(vcodestr),
                        "hint": "把图片里的 4 位字符带 verifycode 再 POST 一次"},
            "message": "百度要求图形验证码（自动化出口比浏览器更容易被要求）",
        }
    if errno not in ("0",):
        raise LoginError(ERRNO_MESSAGES.get(errno, "发码失败（errno=%s）" % errno),
                         code=errno,
                         detail=str(payload.get("msg") or "")[:160])
    _TOKENS[phone] = {"token": token, "jar": jar, "at": time.time(),
                      "codestring": codestring, "vcodesign": vcodesign}
    logger.info("DuMate 手机号 %s 已发码", phone[:3] + "****" + phone[-2:])
    return {"ok": True, "phone": phone, "provider": "baidu-passport",
            "endpoint": "senddpass",
            "hint": "验证码已发送；请在 5 分钟内提交", "ttl_s": int(TOKEN_TTL_S)}


def _cookies_of(jar: http.cookiejar.CookieJar) -> dict:
    out: dict[str, str] = {}
    for cookie in jar:
        if cookie.name and cookie.value:
            out[cookie.name] = cookie.value
    return out


def _harvest_bce(opener, jar) -> dict:
    """访问 console / dumate 域，把 `bce-*` 单点 cookie 落下来。

    这一步**必须做**：passport 只发 `BDUSS`/`STOKEN`，`bce-login-accountid`
    与 `bce-user-info`（csrftoken）是 BCE 单点签发的。少了它们，
    任何对话请求都会 `required headers invalid`。
    """
    _get(opener, CONSOLE)
    _get(opener, DUMATE_APP)
    return _cookies_of(jar)


def login(phone: str, code: str) -> dict:
    """提交验证码完成登录，返回 `{ok, cookies, account_id, message}`。"""
    phone = str(phone or "").strip()
    code = str(code or "").strip()
    if not re.fullmatch(r"1\d{10}", phone):
        raise LoginError("手机号格式不正确", code="bad_phone")
    if not re.fullmatch(r"\d{4,8}", code):
        raise LoginError("验证码格式不正确", code="bad_code")

    cached = _TOKENS.get(phone)
    if cached and time.time() - cached.get("at", 0) < TOKEN_TTL_S:
        token, jar = cached["token"], cached["jar"]
        opener = _opener(jar)
    else:
        jar = http.cookiejar.CookieJar()
        opener = _opener(jar)
        token = _api_token(opener)

    form = {
        "staticpage": "https://passport.baidu.com/static/passpc-account/html/v3Jump.html",
        "charset": "UTF-8",
        "token": token,
        "tpl": "mn",
        "subpro": "",
        "apiver": "v3",
        "tt": str(int(time.time() * 1000)),
        "codestring": "",
        "safeflg": "0",
        "u": DUMATE_APP,
        "isPhone": "true",
        "username": phone,
        # `senddpass` 下发的是**动态密码**，登录时填 `password`（不是 `smscode`）。
        # 填错字段的表现是 errInfo.no=6「验证码有误」，看着像码错了其实是字段错。
        "password": code,
        "countrycode": "",
        "verifycode": "",
        "mem_pass": "on",
        "ppui_logintime": str(int(time.time() * 1000) % 100000),
    }
    status, text = _post(opener, PASSPORT + "/v2/api/?login", form)
    payload = _json(text)
    no = _no_of(payload)
    if no not in ("0", ""):
        raise LoginError(NO_MESSAGES.get(no, "登录失败（errInfo.no=%s）" % no),
                         code=no, detail=_message_of(payload)[:200])

    cookies = _cookies_of(jar)
    if not cookies.get("BDUSS"):
        # 少数情况下 passport 用 302 落地 BDUSS；再抓一次 console。
        cookies = _harvest_bce(opener, jar)
    cookies = _harvest_bce(opener, jar)
    if not cookies.get("BDUSS"):
        raise LoginError("登录接口没回 BDUSS（可能被风控）",
                         code="no_bduss", detail=text[:200])
    _TOKENS.pop(phone, None)
    logger.info("DuMate 手机号 %s 登录成功，拿到 cookie %d 个", phone[:3] + "****", len(cookies))
    return {
        "ok": True,
        "phone": phone,
        "cookies": cookies,
        "account_id": cookies.get("bce-login-accountid", ""),
        "has_bce": bool(cookies.get("bce-login-accountid")),
        "message": "登录成功",
    }


def reset() -> None:
    """清掉内存里的发码会话（测试用）。"""
    _TOKENS.clear()
