"""千问办公「手机号登录」主路径：本机浏览器接力 → 登录态 → 设备流收口。

## 为什么主路径是浏览器接力（2026-12-23 实测，证据见 `docs/qwenwork-auth-live.md`）

| 尝试 | 上游回应 |
|---|---|
| `GET gateway/device/selectAccounts?<整套 PKCE 参数>` | `400 INVALID_DEVICE_FLOW`（`details.field=query` / `reason=not_allowed`）|
| `POST /auth/qr-login/transactions`（空 / return_to / 设备参数 / camelCase / 全套 `X-QwenWork-*` 头） | `400 {"code":"bad-request","msg":"invalid QR login request"}` |
| `POST /user/phone/send-code`（缺事务号） | `400 输入信息有误` |
| `POST /user/phone/verify`（`{code}`） | `400 验证码已过期`（事务不在这个会话里）|

也就是说：**登录事务必须在真浏览器里建**（页面会用 `window.__baxia__` 生成阿里
umid/wua 风控令牌），设备授权页当前又被网关整体拒掉。剩下唯一能走到底的路：
在本机起一扇真浏览器，让用户在那扇窗口里用手机号 + 验证码正常登录，然后把那次
登录的会话取回来。

## 链路

    控制台点「手机号登录」
      ↓  POST /api/qwenwork/auth/browser/start
    本机起一扇隔离 profile 的浏览器（`browser_cdp.LocalBrowser`），打开
    `https://qwenwork.cn/biz/signin?return_to=/app`（官方手机号登录页）
      ↓  用户在那扇窗口里填手机号 → 收短信 → 填验证码
    抓取线程每 1 秒读一次 Cookie：
      · 会话起来了（`/user/info` 200）
      ↓  先试**设备流收口**：在同一浏览器里打开 `device/selectAccounts?...`，
         页面里点授权 → 服务端 `deviceToken/poll` 换到 token + refresh_token
         （可续期，最优）
      ↓  设备流还是 400：退而取会话里的 JWT（Cookie / localStorage 里扫 JWT），
         用 `account-context` 验一次（能续期字段为空 = 不可续期）
      ↓  入库：`accounts.import_record(..., allow_no_refresh=True)`
      ↓
    浏览器关掉，控制台下一次 poll 判定 done

## 与 astudio / 星驰的关系

起浏览器、读 Cookie 用的是同一套公共层（`admin/platform/browser_cdp.py`），
登录流程、换票、入库留在本平台，符合那层的分工约定。
"""
from __future__ import annotations

import atexit
import logging
import re
import threading
import time

from admin.platform.qwenwork.core import client, endpoints
from admin.platform.qwenwork.services import device as device_service

logger = logging.getLogger("admin.platform.qwenwork.browser_login")

#: 一次接力的最长等待（秒）。手机号登录慢一点，给 10 分钟。
SESSION_TTL = 600
#: 抓取线程轮询间隔（秒）。Cookie 是毫秒级写入的，1 秒足够「填完码立刻成功」。
POLL_S = 1.0
#: 设备流收口的最长等待（秒）：打开授权页后等用户点「授权」。
DEVICE_GRACE_S = 90
#: 同时存在的接力会话上限（多开是误触，不是需求）。
MAX_SESSIONS = 2

#: JWT 形态（三段 base64url）。网页登录态里有几个长字符串是混淆用的，靠这个筛。
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")

_SESSIONS: dict[str, "BrowserSession"] = {}
_LOCK = threading.Lock()


class BrowserLoginError(RuntimeError):
    """起不了浏览器 / 会话已经结束。消息是给用户看的一句话。"""


def available() -> dict:
    """本机能不能走「起浏览器」这条路。"""
    from admin.platform import browser_cdp

    binary = ""
    try:
        binary = browser_cdp.find_browser()
    except Exception as exc:  # noqa: BLE001 - 找不到就给原因
        return {"ok": False, "reason": str(exc)[:160], "binary": ""}
    if not binary:
        return {"ok": False, "binary": "",
                "reason": "本机没有 Chromium 系浏览器（Edge / Chrome）；"
                          "服务器部署下这条路不可用，只能等服务端手机号链路放开"}
    return {"ok": True, "binary": binary}


class BrowserSession:
    """一次浏览器接力会话。"""

    def __init__(self) -> None:
        import secrets

        self.auth_id = secrets.token_hex(16)
        self.created_at = int(time.time())
        self.state = "pending"          # pending / done / failed / expired
        self.message = ""
        self.phase = "waiting_login"    # waiting_login / waiting_authorize / harvesting
        self.credentials: dict = {}
        self.profile: dict = {}
        self.device_nonce = ""
        self.browser = None
        self.thread: threading.Thread | None = None

    def expired(self, now: int | None = None) -> bool:
        return (int(now or time.time()) - self.created_at) > SESSION_TTL

    def as_dict(self) -> dict:
        return {
            "auth_id": self.auth_id,
            "state": self.state,
            "phase": self.phase,
            "message": self.message,
            "expires_in": max(0, SESSION_TTL - (int(time.time()) - self.created_at)),
            "poll_interval": 1,
            "login_url": endpoints.signin_url(),
        }


def prune(now: int | None = None) -> None:
    stamp = int(now or time.time())
    with _LOCK:
        for key in [k for k, v in _SESSIONS.items()
                    if v.expired(stamp) and v.state in ("done", "failed", "expired")]:
            _SESSIONS.pop(key, None)


def get(auth_id: str) -> "BrowserSession | None":
    return _SESSIONS.get(str(auth_id or ""))


def begin() -> dict:
    """起一扇真浏览器并开始等登录。"""
    capability = available()
    if not capability.get("ok"):
        raise BrowserLoginError(str(capability.get("reason") or "本机起不了浏览器"))
    prune()
    live = [s for s in _SESSIONS.values() if s.state == "pending"]
    if len(live) >= MAX_SESSIONS:
        raise BrowserLoginError("已经有一扇登录窗口开着，先把它关掉再来")

    session = BrowserSession()
    thread = threading.Thread(target=_worker, args=(session,),
                              name="qwenwork-browser-login", daemon=True)
    session.thread = thread
    with _LOCK:
        _SESSIONS[session.auth_id] = session
    thread.start()
    logger.info("千问办公浏览器接力已启动 auth_id=%s", session.auth_id[:8])
    return session.as_dict()


def status(auth_id: str) -> dict:
    """给前端 poll 的状态快照（不阻塞）。"""
    session = get(auth_id)
    if session is None:
        return {"status": "expired", "auth_id": str(auth_id or ""),
                "message": "登录会话已失效，重新点一次「手机号登录」"}
    if session.expired() and session.state == "pending":
        _finish(session, "expired", "登录窗口等了 %d 分钟没有完成，已关闭"
                % (SESSION_TTL // 60))
    if session.state == "pending":
        return {"status": "pending", "auth_id": session.auth_id,
                "phase": session.phase, "message": session.message or _hint(session.phase)}
    if session.state == "done":
        return {"status": "done", "auth_id": session.auth_id,
                "credentials": session.credentials}
    if session.state == "imported":
        # 已经入库过：只回终态，别把凭证再发一遍（避免重复导入）
        return {"status": "done", "auth_id": session.auth_id}
    return {"status": "failed", "auth_id": session.auth_id,
            "message": session.message or "登录没有完成"}


def consume(auth_id: str) -> dict:
    """入库成功后收尾：清掉凭证、关掉窗口、状态转 imported（幂等）。"""
    session = get(auth_id)
    if session is None:
        return {"ok": False}
    with _LOCK:
        credentials = session.credentials
        session.credentials = {}
        session.state = "imported"
    browser, session.browser = session.browser, None
    if browser is not None:
        try:
            browser.close()
        except Exception:  # noqa: BLE001
            logger.debug("关闭接力浏览器失败", exc_info=True)
    return {"ok": True, "credentials": credentials}


def cancel(auth_id: str) -> bool:
    session = get(auth_id)
    if session is None:
        return False
    if session.state != "pending":
        return True     # 已经结束的会话：收尾幂等，不把 done 改回 failed
    _finish(session, "failed", "已取消")
    return True


def active_count() -> int:
    return len([s for s in _SESSIONS.values() if s.state == "pending"])


def _hint(phase: str) -> str:
    if phase == "waiting_login":
        return "在弹出的窗口里用手机号 + 短信验证码登录（验证码由官方页面自己发）"
    if phase == "waiting_authorize":
        return "已经登录，正在官方授权页里选账号；点一下「授权」就自动入库"
    return "正在取回本次登录的凭证"


def _finish(session: BrowserSession, state: str, message: str = "") -> None:
    with _LOCK:
        if session.state != "pending":
            return
        session.state = state
        if message:
            session.message = message
    browser, session.browser = session.browser, None
    if browser is not None:
        try:
            browser.close()
        except Exception:  # noqa: BLE001 - 关不掉不影响业务
            logger.debug("关闭接力浏览器失败", exc_info=True)


# ---------------------------------------------------------------------------
# 会话取回
# ---------------------------------------------------------------------------
def _cookie_header(cookies: list[dict]) -> str:
    """拼 qwenwork 域下的 Cookie 头（同名取先出现的，浏览器已按域排好）。"""
    pairs, seen = [], set()
    for row in cookies or []:
        name = str(row.get("name") or "")
        value = str(row.get("value") or "")
        domain = str(row.get("domain") or "")
        if not name or not value or "qwenwork" not in domain:
            continue
        if name in seen:
            continue
        seen.add(name)
        pairs.append("%s=%s" % (name, value))
    return "; ".join(pairs)


def _logged_in(cookie: str) -> bool:
    """`/user/info` 200 就是登录态起来了（401 说明还没登）。"""
    if not cookie:
        return False
    try:
        client.request_json(endpoints.user_info_url(),
                            action="登录态自检",
                            headers={"Cookie": cookie},
                            timeout=8.0)
        return True
    except client.UpstreamError as exc:
        if exc.status in (401, 403):
            return False
        # 其他错误（网络抖动之类）不当作「已登录」，下一拍再试
        logger.debug("登录态自检失败：%s", exc.message)
        return False


def _harvest_tokens(browser, targets: list[str], cookies: list[dict]) -> list[str]:
    """从 Cookie 与页面存储里扫 JWT 候选（去重保序）。"""
    found: list[str] = []
    for row in cookies or []:
        value = str(row.get("value") or "")
        if JWT_RE.fullmatch(value.strip()):
            found.append(value.strip())

    script = ("JSON.stringify({c:document.cookie,"
              "l:Object.fromEntries(Object.entries(localStorage||{})),"
              "s:Object.fromEntries(Object.entries(sessionStorage||{}))})")
    for target in targets:
        try:
            dumped = browser.evaluate(target, script, timeout=8.0)
        except Exception:  # noqa: BLE001 - 页面还在跳转时读不到
            continue
        for match in JWT_RE.findall(str(dumped or "")):
            if match not in found:
                found.append(match)
    return found


def _adopt_token(tokens: list[str]) -> dict:
    """挑第一个能被网关 account-context 认下的 JWT，返回 profile。"""
    for token in tokens:
        try:
            profile = client.fetch_account_context(token)
        except client.UpstreamError:
            continue
        root = profile.get("data") if isinstance(profile.get("data"), dict) else profile
        user = root.get("user") if isinstance(root, dict) else None
        if isinstance(user, dict) and str(user.get("id") or ""):
            return {"token": token, "profile": profile,
                    "uid": str(user["id"]),
                    "name": str(user.get("name") or user.get("username") or "")}
    return {}


def _try_device_flow(session: BrowserSession, cookie: str) -> dict:
    """在同一浏览器里走一遍官方设备授权页，把可续期的 token 换回来。"""
    ticket = None
    try:
        auth = device_service.DeviceSession()
    except Exception as exc:  # noqa: BLE001
        logger.debug("建设备授权会话失败：%s", exc)
        return {}
    verdict = device_service.preflight(auth.auth_url)
    if not verdict.get("ok"):
        logger.info("设备授权页仍被上游拒绝（%s），改取会话凭证",
                    verdict.get("error_code") or verdict.get("status"))
        return {}

    session.device_nonce = auth.nonce
    session.phase = "waiting_authorize"
    session.message = _hint("waiting_authorize")
    try:
        with _LOCK:
            device_service._SESSIONS[auth.nonce] = auth  # noqa: SLF001 - 同包内共享会话表
        session.browser.open_page(auth.auth_url)
    except Exception as exc:  # noqa: BLE001
        logger.info("打开授权页失败：%s", exc)
        return {}

    deadline = time.time() + DEVICE_GRACE_S
    while time.time() < deadline:
        if session.state != "pending":
            return {}
        try:
            ticket = device_service.poll(auth.nonce)
        except client.UpstreamError as exc:
            logger.debug("设备授权轮询失败（继续等）：%s", exc.message)
            ticket = None
        if ticket:
            ticket["source"] = "browser-device"
            return ticket
        time.sleep(POLL_S)
    logger.info("设备授权页等了 %d 秒没人确认，改取会话凭证", DEVICE_GRACE_S)
    return {}


def _worker(session: BrowserSession) -> None:
    from admin.platform import browser_cdp

    browser = None
    try:
        browser = browser_cdp.LocalBrowser(window_size="1180,880").start()
        with _LOCK:
            session.browser = browser
        target = browser.open_page(endpoints.signin_url())
        targets = [target]
        while session.state == "pending" and not session.expired():
            cookies = browser.cookies()
            cookie = _cookie_header(cookies)
            if not _logged_in(cookie):
                time.sleep(POLL_S)
                continue

            if not session.profile:
                session.phase = "harvesting"
                session.message = _hint("harvesting")
                session.profile = {"cookie": True}

            # ① 设备流收口：可续期凭证
            if not session.device_nonce:
                ticket = _try_device_flow(session, cookie)
                if ticket:
                    with _LOCK:
                        session.credentials = ticket
                        session.state = "done"
                    logger.info("千问办公设备流收口成功（浏览器内授权）")
                    return

            # ② 兜底：会话里的 JWT
            tokens = _harvest_tokens(browser, targets, cookies)
            adopted = _adopt_token(tokens)
            if adopted:
                credentials = {
                    "token": adopted["token"],
                    "refresh_token": "",
                    "uid": adopted["uid"],
                    "name": adopted["name"],
                    "source": "browser",
                    "renewable": False,
                }
                with _LOCK:
                    session.credentials = credentials
                    session.state = "done"
                logger.info("千问办公浏览器接力成功（会话凭证，无 refresh_token）uid=%s",
                            credentials["uid"])
                return
            time.sleep(POLL_S)

        if session.state == "pending":
            _finish(session, "expired", "登录窗口等了 %d 分钟没有完成，已关闭"
                    % (SESSION_TTL // 60))
    except Exception as exc:  # noqa: BLE001 - 后台线程不能把异常抛给谁
        logger.exception("千问办公浏览器接力异常")
        _finish(session, "failed", "浏览器接力失败：%s" % str(exc)[:160])
    finally:
        if browser is not None and session.state != "pending":
            try:
                if session.browser is not None:
                    browser.close()
            except Exception:  # noqa: BLE001
                pass


@atexit.register
def _shutdown() -> None:
    for session in list(_SESSIONS.values()):
        browser, session.browser = session.browser, None
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
