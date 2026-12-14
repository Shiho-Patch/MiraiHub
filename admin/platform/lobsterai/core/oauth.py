"""LobsterAI 浏览器授权（免客户端登录）。

## 链路（拆包实测，2026-12-14）

```
① 取登录页地址（远程配置，公开可读，无需认证）
   GET https://api-overmind.youdao.com/openapi/get/luna/hardware/lobsterai/prod/login-url
     -> {"code":0,"data":{"value":"https://lobsterai.youdao.com/portal#/login"}}

② 拼授权 URL（客户端的 `tde()` 逻辑：带 hash 的 URL 要把参数拼进 **hash 内部**）
   登录页 = https://lobsterai.youdao.com/portal#/login
   redirect_uri = http://127.0.0.1:<网关端口>/api/lobsterai/auth/callback
                  ?return_to=<urlencode(登录页 + ?source=electron&electronLogin=success)>
   授权 URL = 登录页#/login?source=electron&redirect_uri=<...>&state=<rand>

③ 浏览器打开 → 门户前端读 hash 里的参数
     已登录有道（cookie 还在） -> 直接 302 回 redirect_uri?code=...&state=...
     未登录                -> 在门户输账号密码，成功后同样 302 回来

④ 网关收到 code
   POST https://lobsterai-server.youdao.com/api/auth/exchange
     {"authCode":"<code>"}          ← **只这一个字段**（实测多传无害）
     -> {"code":0,"data":{"accessToken":"eyJ…","refreshToken":"eyJ…","user":{…},"quota":{…}}}
```

## 为什么回调指向「网关自己的端口」而不是另起一个

客户端为了不改 URL 白名单，用的是随机端口 `127.0.0.1:<随机>/auth/callback`。
网关本来就在监听一个端口，直接复用 —— 浏览器（用户本机）和网关同机时天然可达。

> 网关不在用户本机时（远程部署），浏览器打不到 `127.0.0.1:8790`。
> 那条路走「手动授权码」：`POST /api/lobsterai/auth/exchange {"code": "…"}`，
> 用户从浏览器地址栏整段复制过来即可。**两条路都留着**，不假设部署形态。

## 「AUTO」到底是什么

浏览器里**已经有有道登录态**时，打开授权 URL 不需要输任何东西 ——
门户自己跳回回调。这就是所谓自动授权。它省掉的是「在客户端里登录一次」，
不是「登进有道」。第一次用仍然要登录。

## state 为什么不用存

回调可能落在另一个 worker 进程。用 HMAC 签名的无状态 state：
`<nonce>.<sig16>.<ts>`，校验签名 + 10 分钟时间窗。验不过直接拒，
不查任何共享存储。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import time
import urllib.parse

from . import client, endpoints

logger = logging.getLogger("admin.platform.lobsterai.oauth")

#: 远程登录页配置（有道 luna 配置中心，公开接口）
LOGIN_URL_CONFIG = ("https://api-overmind.youdao.com/openapi/get/luna/"
                    "hardware/lobsterai/prod/login-url")
#: 配置缓存（秒）。它是远程配置，但登录页地址极少变 —— 10 分钟够用，
#: 又不会在配置中心切换域名时长期用旧值。
LOGIN_URL_TTL = 600
#: 回调路径。**必须是根路径 `/auth/callback`，一个字都不能多。**
#:
#: 门户前端的校验是硬编码的（`LoginView-Da56XslY.js` / `auth-*.js`，2026-12-14 实测）：
#:
#:     n.protocol === "http:" && n.hostname === "127.0.0.1"
#:       && n.pathname === "/auth/callback" && !!n.port
#:
#: 不满足就走 `lobsterai://auth/callback` 深链（那是给桌面客户端注册的协议，
#: 浏览器里没人接）—— 表现为「登录完成了，但网关一条 code 都没收到」。
#: 所以不能用 `/api/lobsterai/auth/callback` 这种带前缀的路径。
CALLBACK_PATH = "/auth/callback"
#: state 有效期（秒）。客户端自身是 5 分钟，这里给 10 分钟余量。
STATE_TTL = 600

_LOGIN_CACHE: dict = {"value": "", "at": 0.0}
#: 兜底登录页（配置中心不可达时用实测值，不要让授权功能整体挂掉）
FALLBACK_LOGIN_URL = "https://lobsterai.youdao.com/portal#/login"


# ---------------------------------------------------------------------------
# 登录页地址
# ---------------------------------------------------------------------------
def login_base(*, refresh: bool = False) -> str:
    """登录页地址：`https://lobsterai.youdao.com/portal#/login`。"""
    now = time.time()
    if not refresh and _LOGIN_CACHE["value"] and now - _LOGIN_CACHE["at"] < LOGIN_URL_TTL:
        return str(_LOGIN_CACHE["value"])
    try:
        payload = client._read(
            LOGIN_URL_CONFIG,
            headers={"Accept": "application/json",
                     "User-Agent": endpoints.user_agent()},
            timeout=client.ADMIN_TIMEOUT)
        value = str(((payload.get("data") or {}).get("value")) or "").strip()
        if value:
            _LOGIN_CACHE.update({"value": value, "at": now})
            return value
    except Exception as exc:  # noqa: BLE001 - 配置中心挂了也要能授权
        logger.info("取登录页地址失败，用兜底值：%s", str(exc)[:120])
    return str(_LOGIN_CACHE["value"] or FALLBACK_LOGIN_URL)


def attach_params(url: str, params: dict) -> str:
    """把参数拼进 URL；**带 hash 的 URL 拼进 hash 内部**。

    对应客户端 `tde()`：`https://…/portal#/login` 的参数必须落在
    `#/login?…` 里，SPA 才读得到。拼到 `?…`（hash 之前）前端完全收不到 ——
    这是这类 hash 路由站点最容易错的一处。
    """
    parts = urllib.parse.urlsplit(str(url))
    if parts.fragment:
        head, _, query = parts.fragment.partition("?")
        merged = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))
        merged.update({str(k): str(v) for k, v in params.items()})
        fragment = head + ("?" + urllib.parse.urlencode(merged) if merged else "")
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, parts.query, fragment))
    merged = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    merged.update({str(k): str(v) for k, v in params.items()})
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path,
         urllib.parse.urlencode(merged), parts.fragment))


# ---------------------------------------------------------------------------
# state（无状态签名）
# ---------------------------------------------------------------------------
def _secret() -> bytes:
    raw = (os.environ.get("ADMIN_SECRET_KEY")
           or os.environ.get("ADMIN_SESSION_SECRET") or "lobsterai-oauth")
    return hashlib.sha256(str(raw).encode("utf-8")).digest()


def make_state() -> str:
    """`<base64url(nonce)>.<sig16>.<ts>`"""
    nonce = base64.urlsafe_b64encode(secrets.token_bytes(18)).decode().rstrip("=")
    ts = str(int(time.time()))
    sig = hmac.new(_secret(), ("%s.%s" % (nonce, ts)).encode("utf-8"),
                   hashlib.sha256).hexdigest()[:16]
    return "%s.%s.%s" % (nonce, sig, ts)


def check_state(state: str) -> tuple[bool, str]:
    """校验 state。返回 `(ok, 原因)`。"""
    text = str(state or "").strip()
    if not text:
        return False, "缺少 state"
    parts = text.split(".")
    if len(parts) != 3:
        return False, "state 格式不对"
    nonce, sig, ts = parts
    expect = hmac.new(_secret(), ("%s.%s" % (nonce, ts)).encode("utf-8"),
                      hashlib.sha256).hexdigest()[:16]
    if not hmac.compare_digest(sig, expect):
        return False, "state 签名不匹配"
    try:
        created = int(ts)
    except ValueError:
        return False, "state 时间戳非法"
    if time.time() - created > STATE_TTL:
        return False, "state 已过期（超过 %d 分钟）" % (STATE_TTL // 60)
    return True, ""


# ---------------------------------------------------------------------------
# 授权 URL
# ---------------------------------------------------------------------------
def callback_url(base: str = "") -> str:
    """本地回调地址。

    `base` 为空时用请求 Host（网关自己的端口）；远程部署时由调用方传入
    实际可达地址。
    """
    root = str(base or "").rstrip("/")
    return root + CALLBACK_PATH


def build_authorize_url(*, callback: str, state: str,
                        base: str = "") -> dict:
    """拼出浏览器授权 URL，同时给出每一步用的东西（便于排障）。"""
    login = attach_params(base or login_base(), {"source": "electron"})
    # return_to 是登录成功后门户要把用户送回哪 —— 客户端用「登录页 + 成功标记」，
    # 我们也照做（门户靠 electronLogin=success 判断要不要走桌面端收尾逻辑）。
    return_to = attach_params(base or login_base(),
                              {"source": "electron", "electronLogin": "success"})
    redirect = attach_params(callback, {"return_to": return_to})
    url = attach_params(base or login_base(), {
        "source": "electron",
        "redirect_uri": redirect,
        "state": state,
    })
    return {"authorize_url": url, "callback_url": callback,
            "redirect_uri": redirect, "return_to": return_to,
            "login_base": base or login_base(), "state": state}


# ---------------------------------------------------------------------------
# 换票
# ---------------------------------------------------------------------------
def exchange(auth_code: str, *, account_id: int = 0) -> dict:
    """`POST /api/auth/exchange` —— 授权码换 accessToken / refreshToken。

    实测（2026-12-14）：body 只需要 `authCode`；空 body 回
    `{"code":-2,"message":"authCode is required"}`，假码回
    `{"code":40102,"message":"无效或已过期的授权码"}`。
    """
    code = str(auth_code or "").strip()
    if not code:
        raise client.UpstreamError("缺少授权码", kind="bad_request")
    payload = client._read(
        endpoints.server_url(endpoints.EXCHANGE_PATH), method="POST",
        body={"authCode": code},
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 "User-Agent": endpoints.user_agent()},
        timeout=client.ADMIN_TIMEOUT, account_id=account_id)
    data = client._unwrap(payload)
    access = str(data.get("accessToken") or "")
    if not access:
        raise client.UpstreamError(
            "上游没有返回 accessToken",
            kind="bad_response",
            detail=str(payload)[:300])
    return {
        "token": access,
        "refresh_token": str(data.get("refreshToken") or ""),
        "user": data.get("user") or {},
        "quota": data.get("quota") or {},
        "raw": data,
    }


def account_record(exchanged: dict, *, source: str = "browser") -> dict:
    """把 exchange 的结果转成 `import_record()` 能吃的形状。"""
    from admin.platform.lobsterai.services import scan as lb_scan

    user = exchanged.get("user") or {}
    token = str(exchanged.get("token") or "")
    user_id = str(user.get("userId") or user.get("id") or "")
    yid = str(user.get("yid") or "")
    uid = ""
    if yid or user_id:
        uid = lb_scan.uid_of({"user_id": user_id, "yid": yid,
                              "phone": user.get("phone") or "",
                              "nickname": user.get("nickname") or ""})
    return {
        "token": token,
        "access_token": token,
        "refresh_token": str(exchanged.get("refresh_token") or ""),
        "uid": uid or lb_scan.uid_of_token(token),
        "name": "LobsterAI %s" % (str(user.get("nickname") or "").strip()
                                  or user_id or token[-6:]),
        "user_id": user_id,
        "yid": yid,
        "phone": str(user.get("phone") or ""),
        "nickname": str(user.get("nickname") or ""),
        "account_mode": str(user.get("accountMode") or ""),
        "version": endpoints.client_version(),
        "source": source,
    }
