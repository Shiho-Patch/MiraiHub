"""千问办公「授权链接 + 回调」：生成授权链接 → 用户登录 → 回调换票入库。

## 为什么要有这条路（2026-12-23 晚）

用户的诉求很明确：**别弹浏览器，给一条授权链接，点开登录完把回调交回来就行**。
这正是 RFC 8252 的原生 App 授权码流程，官方客户端也是这么走的
（`auth-v2.dat` 里 `protocol: "native-oauth-iam-business"`，`redirect` 是
`qwenwork-cn://` 自定义协议）。

## 服务端能做与不能做

| 环节 | 谁做 | 说明 |
|---|---|---|
| 生成授权链接 | 我们 | PKCE `S256`，`client_id=qwenwork-desktop-app`（客户端 JWT 的 `app_id`） |
| 打开链接并登录 | 用户 | 手机号 / 扫码都在官方页面里完成，我们**不唤起任何浏览器** |
| 拿回调里的 `code` | 两种都支持 | ① 用户把回调地址粘回来；② 若 redirect 是 `http://127.0.0.1:端口/…`，本模块能起回环监听接住 |
| `code` 换 token | 我们 | `POST /auth/oauth/token`（业务 JWT）与 `/oauth2/token`（Hydra）双路试 |

## 唯一的外部未知：`redirect_uri` 白名单

Hydra 只在 `redirect_uri` 与客户端注册值**逐字符一致**时才放行，不匹配统一回
`invalid_request`（无法据此枚举）。所以：

* `redirect_uri` 是**入参**，不写死；
* 用户手里那条官方链接用的是什么，回调地址里就带着什么 —— 我们把 query 去掉就是
  它，然后原样交给 token 端点；
* 也支持 `raw` 模式：用户直接用官方客户端给的链接登录，只把回调贴回来。

## 实测记录

* `GET /oauth2/auth?...&client_id=qwenwork-desktop-app` → `invalid_request`
  （client 存在：换别的 client_id 是 `invalid_client`）；12 个候选 `redirect_uri`
  （`qwenwork-cn://`、`…/auth/callback`、`…/oauth/callback`、`…/callback`、
  `http://127.0.0.1:8899/callback` 等）均未命中白名单，需要真实值。
* `POST /auth/oauth/token` 与 `/oauth2/token` 的 `refresh_token` 均可换新票
  （`client_id=qwenwork-desktop-app`，无需 secret），`refresh_token` 每次轮换。
* `device_code` grant 客户端没开；`/device/selectAccounts` 被网关整体拒。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from admin.platform.qwenwork.core import client, endpoints
from admin.platform.qwenwork.services import client_auth

logger = logging.getLogger("admin.platform.qwenwork.oauth_flow")

#: 一次授权流程的存活时间（秒）。够用户登录 + 贴回回调。
SESSION_TTL = 900
#: 同时存在的授权流程上限（多开是误触）
MAX_SESSIONS = 4
#: 默认 scope：客户端 JWT 里就是这三个
DEFAULT_SCOPE = "openid offline_access qwen_work"
#: 客户端 redirect_uri 默认值（客户端注册的那个 scheme；白名单未命中时由调用方覆盖）
DEFAULT_REDIRECT = "qwenwork-cn://"

_SESSIONS: dict[str, "OAuthSession"] = {}
_LOCK = threading.Lock()


class OAuthFlowError(RuntimeError):
    """授权流程起不来 / 换票失败。消息是给用户看的一句话。"""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class OAuthSession:
    def __init__(self, redirect_uri: str, scope: str) -> None:
        self.auth_id = secrets.token_hex(16)
        self.verifier = secrets.token_urlsafe(64)[:64]
        self.challenge = _b64url(hashlib.sha256(self.verifier.encode("ascii")).digest())
        self.state = secrets.token_hex(8)
        self.redirect_uri = redirect_uri
        self.scope = scope
        self.created_at = int(time.time())
        self.auth_url = self._build_url()

    def _build_url(self) -> str:
        query = urllib.parse.urlencode({
            "client_id": client_auth.DESKTOP_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": self.scope,
            "state": self.state,
            "code_challenge": self.challenge,
            "code_challenge_method": "S256",
        })
        return endpoints.SITE_ORIGIN + "/oauth2/auth?" + query

    def expired(self, now: int | None = None) -> bool:
        return (int(now or time.time()) - self.created_at) > SESSION_TTL

    def as_dict(self) -> dict:
        return {
            "auth_id": self.auth_id,
            "auth_url": self.auth_url,
            "verifier": self.verifier,
            "redirect_uri": self.redirect_uri,
            "scope": self.scope,
            "expires_in": max(0, SESSION_TTL - (int(time.time()) - self.created_at)),
            "hint": ("把这条链接发给用户自己打开（不要在这里 window.open/起浏览器）："
                     "登录完成后浏览器会跳到 redirect_uri?code=…，把那个地址原样贴回来。"),
        }


def prune(now: int | None = None) -> None:
    stamp = int(now or time.time())
    with _LOCK:
        for key in [k for k, v in _SESSIONS.items() if v.expired(stamp)]:
            _SESSIONS.pop(key, None)


def start(*, redirect_uri: str = "", scope: str = "") -> dict:
    """生成一条授权链接（不打开浏览器）。"""
    prune()
    with _LOCK:
        if len(_SESSIONS) >= MAX_SESSIONS:
            # 收掉最旧的，别让用户因为「开了几个没关」被卡住
            oldest = min(_SESSIONS.values(), key=lambda s: s.created_at)
            _SESSIONS.pop(oldest.auth_id, None)
    session = OAuthSession(str(redirect_uri or DEFAULT_REDIRECT).strip(),
                           str(scope or DEFAULT_SCOPE).strip())
    with _LOCK:
        _SESSIONS[session.auth_id] = session
    logger.info("千问办公授权链接已生成 auth_id=%s redirect=%s",
                session.auth_id[:8], session.redirect_uri)
    return session.as_dict()


def get(auth_id: str) -> "OAuthSession | None":
    return _SESSIONS.get(str(auth_id or ""))


def cancel(auth_id: str) -> bool:
    with _LOCK:
        return bool(_SESSIONS.pop(str(auth_id or ""), None))


def active_count() -> int:
    return len(_SESSIONS)


def parse_callback(text: str) -> dict:
    """从「回调地址」或「纯 code」里取出 code / state / redirect_uri。

    用户可能会贴：`qwenwork-cn://?code=xxx&state=yyy`、带自定义 scheme 的各种形态、
    或者只贴 `xxx`。都认。
    """
    raw = str(text or "").strip()
    if not raw:
        raise OAuthFlowError("没有提供回调地址或 code")
    if "code=" not in raw and "?" not in raw and "/" not in raw:
        return {"code": raw, "state": "", "redirect_uri": ""}
    # 自定义 scheme 的 URL 用 urlsplit 解析不了 path/query 时，手工切
    split = urllib.parse.urlsplit(raw.replace("\\", "/"))
    query = split.query or (raw.split("?", 1)[1] if "?" in raw else "")
    params = urllib.parse.parse_qs(query)
    code = (params.get("code") or [""])[0]
    state = (params.get("state") or [""])[0]
    redirect = raw.split("?", 1)[0] if "?" in raw else split._replace(query="", fragment="").geturl()
    if not code:
        raise OAuthFlowError("回调里没有 code（是不是点了拒绝，或者链接不全）")
    return {"code": code, "state": state, "redirect_uri": redirect}


def _exchange(path: str, form: dict) -> tuple[int, dict, str]:
    data = urllib.parse.urlencode(form).encode()
    request = urllib.request.Request(endpoints.SITE_ORIGIN + path, data=data,
                                     method="POST", headers={
                                         "Content-Type": "application/x-www-form-urlencoded",
                                         "Accept": "application/json",
                                         "User-Agent": "qoderwork/2.4.4",
                                     })
    try:
        with urllib.request.urlopen(request, timeout=25) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code or 0)
        text = exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        raise OAuthFlowError("换票网络失败：%s" % exc) from exc
    payload: dict = {}
    if text.strip():
        try:
            parsed = json.loads(text)
            payload = parsed if isinstance(parsed, dict) else {"data": parsed}
        except ValueError:
            payload = {"raw": text[:300]}
    return status, payload, text


def complete(auth_id: str, callback: str) -> dict:
    """用回调里的 code 换票 → 可直接喂 `accounts.import_record` 的凭证。"""
    session = get(auth_id)
    if session is None:
        raise OAuthFlowError("授权会话不存在或已过期，重新生成一条链接")
    if session.expired():
        cancel(auth_id)
        raise OAuthFlowError("授权链接已过期（%d 分钟），重新生成一条"
                             % (SESSION_TTL // 60))
    parsed = parse_callback(callback)
    redirect_uri = session.redirect_uri or parsed.get("redirect_uri") or DEFAULT_REDIRECT
    if parsed.get("state") and parsed["state"] != session.state:
        raise OAuthFlowError("回调里的 state 与本次授权不匹配（可能贴了别一次的链接）")

    base_form = {
        "grant_type": "authorization_code",
        "code": parsed["code"],
        "redirect_uri": redirect_uri,
        "client_id": client_auth.DESKTOP_CLIENT_ID,
        "code_verifier": session.verifier,
    }
    last = ""
    for path in client_auth.TOKEN_PATHS:
        status, payload, text = _exchange(path, base_form)
        last = text
        if status == 200:
            token = str(payload.get("access_token") or payload.get("token") or "")
            refresh = str(payload.get("refresh_token") or "")
            if not token:
                continue
            credentials = {
                "token": token,
                "refresh_token": refresh,
                "source": "oauth-code",
                "renewable": bool(refresh),
            }
            # 业务 JWT 里带 user_id；没有就查一次 account-context
            profile = {}
            try:
                profile = client.fetch_account_context(token)
            except client.UpstreamError:
                profile = {}
            root = (profile.get("data") if isinstance(profile.get("data"), dict) else profile) or {}
            user = root.get("user") if isinstance(root, dict) else None
            if isinstance(user, dict):
                credentials["uid"] = str(user.get("id") or "")
                credentials["name"] = str(user.get("name") or user.get("username") or "")
                credentials["email"] = str(user.get("email") or "")
            cancel(auth_id)
            logger.info("千问办公授权码换票成功（refresh=%s）", bool(refresh))
            return credentials
    raise OAuthFlowError("code 换票被上游拒绝：%s" % last[:200])
