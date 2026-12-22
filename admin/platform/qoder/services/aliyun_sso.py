"""阿里云 SSO 手机号验证码登录（纯协议 · 免滑块）。

## 这条路通向哪

Qoder 的登录有两条完全不同的入口：

| 入口 | 协议 | 现状 |
|---|---|---|
| 设备码 | `core/oauth.DeviceLogin`（PKCE + deviceToken/poll） | 已接，`/api/qoder/auth/*` |
| **阿里云 SSO** | 手机号 + 短信验证码 → 阿里云登录态 → `qoder.com.cn/sso/callback/aliyun?code=…` | **本模块** |

浏览器里那条 SSO 跳转是通的；这里把它拆成纯 HTTP。

## 实测（2026-12-22）

**发码不需要滑块、不需要 baxia token** —— 只带 `_csrf` + 空 `umidToken` 就过了：

    GET  https://passport.aliyun.com/mini_login.htm?...&appName=aliyun&appEntrance=new_aliyun_v2
         → Set-Cookie: JSESSIONID / XSRF-TOKEN / login_aliyunid_csrf
         → HTML 里 `"_csrf":"<32 hex>"`
    POST https://passport.aliyun.com/havanaone/loginLegacy/sms/sendSms.do
         loginId=…&countryCode=CN&phoneCode=86&codeLength=6&_csrf=…
         → {"hasError":false,"content":{"data":{"resultCode":100,"smsToken":"sm2_…"}}}

`resultCode == 100` 是成功。`smsToken` 是下一步提交时必须要的。

## 接口清单（`havana-nlogin/0.9.63` 里 `window.viewConfig.api`）

| 用途 | 路径 |
|---|---|
| 发码 | `/havanaone/loginLegacy/sms/sendSms.do` |
| 短信登录 | `/havanaone/loginLegacy/sms/login.do` |
| 短信登录（带注册） | `/havanaone/loginLegacy/sms/loginReg.do` |
| 密码登录 | `/havanaone/loginLegacy/password/login.do` |
| 快速登录（已登录态确认） | `/sso/ssoQuickLogin`（走 account.aliyun.com） |

## UMID 线索

`getCommonLoginData()`（`havana-nlogin`）里有两个风控字段：

```js
umidToken: this.getUmidToken(),   // 来自 window.um（阿里云 UMID SDK）
umidTag:   this.getUmidTag(),
```

Qoder 签到要的 `Cosy-MachineToken` 是同一族设备身份。**这条链路一旦跑通，
UMID 的真实取值就能从同一个会话里拿到** —— 这比在客户端里逆向 UMID 组件省事得多。
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse

import httpx

logger = logging.getLogger("admin.platform.qoder.aliyun_sso")

PASSPORT = "https://passport.aliyun.com"
ACCOUNT = "https://account.aliyun.com"
MINI_LOGIN = PASSPORT + "/mini_login.htm"
SEND_SMS = PASSPORT + "/havanaone/loginLegacy/sms/sendSms.do"
SMS_LOGIN = PASSPORT + "/havanaone/loginLegacy/sms/login.do"
SMS_LOGIN_REG = PASSPORT + "/havanaone/loginLegacy/sms/loginReg.do"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

#: 一次登录会话的存活时间（验证码一般 5 分钟）
SESSION_TTL_S = 300
TIMEOUT = 20.0


class AliyunError(RuntimeError):
    """带一句能照做的话。`code` 是上游 resultCode（有就带上）。"""

    def __init__(self, message: str, *, code: int = 0):
        super().__init__(message)
        self.code = code


def _phone_parts(phone: str) -> tuple[str, str, str]:
    """`13800138000` / `+8613800138000` → (loginId, phoneCode, countryCode)。"""
    digits = re.sub(r"[^\d+]", "", str(phone or ""))
    if not digits:
        raise AliyunError("手机号为空")
    country = "CN"
    prefix = "86"
    if digits.startswith("+"):
        match = re.match(r"\+(\d{1,3})(\d{6,15})$", digits)
        if not match:
            raise AliyunError("手机号格式不对：%s" % phone)
        prefix, body = match.group(1), match.group(2)
        country = "CN" if prefix == "86" else "OTHER"
    else:
        body = digits
    return body, prefix, country


class AliyunSession:
    """一次阿里云手机号登录。`client` 里的 cookie 就是登录态。"""

    def __init__(self):
        self.client = httpx.Client(
            timeout=TIMEOUT, follow_redirects=False, trust_env=False,
            headers={"User-Agent": UA,
                     "Accept-Language": "zh-CN,zh;q=0.9",
                     "Accept": "text/html,application/json"})
        self.csrf = ""
        self.sms_token = ""
        self.created = time.time()
        self.logged_in = False

    # ---- 基础 ----
    def _warm_up(self, app_entrance: str = "new_aliyun_v2") -> str:
        """打开登录页拿 `_csrf` 与 cookie（发码必须带）。"""
        url = MINI_LOGIN + "?" + urllib.parse.urlencode({
            "lang": "zh_CN", "appName": "aliyun", "appEntrance": app_entrance,
            "styleType": "auto", "bizParams": "", "notLoadSsoView": "false",
            "notKeepLogin": "false"})
        # 登录页会 301 到 `/havanaone/login/login.htm`：这里**只在这一次请求**里
        # 跟随跳转（client 全局关着 —— `sso_authorize` 要靠 302 判断 code）。
        resp = self.client.get(url, headers={"Referer": ACCOUNT + "/"},
                               follow_redirects=True)
        match = re.search(r'"_csrf":"([0-9a-fA-F]{16,64})"', resp.text)
        if not match:
            raise AliyunError("没拿到 _csrf（登录页结构变了？HTTP %d）" % resp.status_code)
        self.csrf = match.group(1)
        return self.csrf

    def _post(self, path: str, data: dict) -> dict:
        body = {
            "bizEntrance": "new_aliyun_v2",
            "appName": "aliyun",
            "appEntrance": "new_aliyun_v2",
            "requestScene": "login",
            "_csrf": self.csrf,
            "umidToken": "",
            "umidTag": "gray",
            "ua": UA,
        }
        body.update(data)
        resp = self.client.post(
            PASSPORT + path, data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                     "X-Requested-With": "XMLHttpRequest",
                     "Origin": PASSPORT,
                     "Referer": PASSPORT + "/"})
        try:
            payload = resp.json()
        except ValueError as exc:
            raise AliyunError("阿里云返回非 JSON（HTTP %d）：%s"
                              % (resp.status_code, resp.text[:120])) from exc
        if payload.get("hasError") is True:
            raise AliyunError("阿里云接口报错：%s"
                              % str(payload.get("message") or payload)[:160])
        return payload

    @staticmethod
    def _result(payload: dict) -> dict:
        content = payload.get("content") or {}
        data = (content.get("data") if isinstance(content, dict) else None) or {}
        return data if isinstance(data, dict) else {}

    # ---- 业务 ----
    def send_code(self, phone: str) -> dict:
        """发短信验证码。返回 `{ok, sms_token, result_code, raw}`。"""
        if not self.csrf:
            self._warm_up()
        login_id, phone_code, country = _phone_parts(phone)
        payload = self._post("/havanaone/loginLegacy/sms/sendSms.do", {
            "loginId": login_id, "phoneCode": phone_code,
            "countryCode": country, "codeLength": "6"})
        data = self._result(payload)
        code = int(data.get("resultCode") or 0)
        self.sms_token = str(data.get("smsToken") or "")
        if code != 100 or not self.sms_token:
            raise AliyunError("发码失败（resultCode=%s）：%s"
                              % (code, str(data)[:180]), code=code)
        logger.info("阿里云发码成功 loginId=%s…", login_id[:3])
        return {"ok": True, "sms_token": self.sms_token,
                "result_code": code, "raw": data}

    def login(self, phone: str, code: str) -> dict:
        """提交验证码。成功时 `self.client` 里已带登录态 cookie。"""
        if not self.sms_token:
            raise AliyunError("先调 send_code 拿到 smsToken，再提交验证码")
        login_id, phone_code, country = _phone_parts(phone)
        params = {
            "loginId": login_id, "phoneCode": phone_code,
            "countryCode": country, "codeLength": "6",
            "smsCode": str(code or "").strip(), "smsToken": self.sms_token,
            # 登录成功后阿里云会跳这里；不带的话它可能回登录页
            "returnUrl": "https://account.aliyun.com/",
        }
        for path in ("/havanaone/loginLegacy/sms/login.do",
                     "/havanaone/loginLegacy/sms/loginReg.do"):
            try:
                payload = self._post(path, params)
            except AliyunError as exc:
                last = exc
                continue
            data = self._result(payload)
            result_code = int(data.get("resultCode") or 0)
            if result_code == 100 or self.cookies().get("login_aliyunid_ticket"):
                self.logged_in = True
                logger.info("阿里云短信登录成功（%s）", path.rsplit("/", 1)[-1])
                return {"ok": True, "result_code": result_code,
                        "cookies": self.cookies(),
                        "need_register": bool(data.get("smsRegToken")),
                        "raw": data}
            last = AliyunError("登录未通过（resultCode=%s）：%s"
                               % (result_code, str(data)[:180]), code=result_code)
        raise last if isinstance(last, AliyunError) else AliyunError("登录失败")

    def cookies(self) -> dict:
        return {ck.name: ck.value for ck in self.client.cookies.jar}

    def cookie_header(self) -> str:
        return "; ".join("%s=%s" % (k, v) for k, v in self.cookies().items())

    # ---- SSO ----
    def sso_authorize(self, sso_url: str) -> dict:
        """带着登录态走 SSO 链接，看它把浏览器送到哪。

        返回 `{status, location, callback_url, code, state}`：

        * 302 到 `qoder.com.cn/sso/callback/aliyun?code=…&state=…` → `code` 非空
        * 302 回登录页 → 阿里云那边其实没登录成功
        * 200 → SSO 停在确认页（页面里可能有「继续」按钮）
        """
        resp = self.client.get(sso_url, headers={
            "Referer": ACCOUNT + "/", "Accept": "text/html"})
        location = resp.headers.get("location") or ""
        code = ""
        state = ""
        if location:
            query = urllib.parse.urlsplit(location).query
            params = urllib.parse.parse_qs(query)
            code = (params.get("code") or [""])[0]
            state = (params.get("state") or [""])[0]
        return {"status": resp.status_code, "location": location,
                "code": code, "state": state,
                "body_hint": resp.text[:200] if not location else ""}

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:  # noqa: BLE001
            pass
