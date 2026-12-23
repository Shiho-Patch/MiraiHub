# -*- coding: utf-8 -*-
"""DuMate 浏览器登录捕获（面板「授权登录」按钮的后端）。

## 为什么要有这条路径

百度对**服务器发码**要求 `moonshad` 签名（浏览器里由 wasm 算），裸请求一律
`errno=18 请填写验证码` —— 实测 2026-12-23。而官方登录页在真实浏览器里
不弹验证码，所以「人在这台机器上登录一次」是唯一稳定可用的授权方式。

## 它做什么

    start()  起一个隔离 profile 的浏览器，打开 dumate 登录页
    poll()   每拍读该 context 的 cookie：有 BDUSS 就算登录成功，
             再等 `bce-*`（BCE 单点写的）落下来，然后交给上层入库
    cancel() 关窗口、删 profile

窗口用的是独立临时 profile，不碰用户日常浏览器的登录态，结束即删。
"""
from __future__ import annotations

import logging
import threading
import time
import uuid

logger = logging.getLogger("admin.platform.dumate.browser_login")

#: 登录页（带上回跳，登录完直接进 dumate 应用，bce-* 才会被写下来）
LOGIN_URL = ("https://passport.baidu.com/v2/?login&tpl=mn"
             "&u=https%3A%2F%2Fdumate.baidu.com%2Fapp")
#: 整个会话最长活 10 分钟（用户可能慢慢扫码/收码）
SESSION_TTL_S = 600.0
#: 拿到 BDUSS 后等 bce-* 的时间
BCE_GRACE_S = 10.0

_LOCK = threading.Lock()
_SESSIONS: dict[str, dict] = {}


class BrowserLoginError(RuntimeError):
    """浏览器登录链路的可读错误。"""


def _prune() -> None:
    now = time.time()
    with _LOCK:
        for key, item in list(_SESSIONS.items()):
            if now - item["at"] > SESSION_TTL_S:
                _close_quietly(item)
                _SESSIONS.pop(key, None)


def _close_quietly(item: dict) -> None:
    browser = item.get("browser")
    if browser is None:
        return
    try:
        browser.close()
    except Exception:  # noqa: BLE001 - 清理失败不影响结论
        logger.debug("关闭登录浏览器失败", exc_info=True)


def _cookies_of(browser) -> dict:
    try:
        rows = browser.cookies()
    except Exception as exc:  # noqa: BLE001 - CDP 偶发断连按「这拍没读到」
        logger.debug("读 cookie 失败：%s", exc)
        return {}
    out = {}
    for row in rows or []:
        if isinstance(row, dict) and row.get("name"):
            out[str(row["name"])] = str(row.get("value") or "")
    return out


def start() -> dict:
    """起浏览器并返回会话 id（前端据此轮询）。"""
    from admin.platform.browser_cdp import BrowserError, LocalBrowser

    _prune()
    browser = LocalBrowser()
    try:
        browser.start()
        browser.open_page(LOGIN_URL)
    except BrowserError as exc:
        raise BrowserLoginError(str(exc)) from exc
    session_id = uuid.uuid4().hex[:12]
    with _LOCK:
        _SESSIONS[session_id] = {"browser": browser, "at": time.time(),
                                 "bduss_at": 0.0}
    logger.info("DuMate 浏览器登录已启动 session=%s port=%s", session_id,
                browser.port)
    return {"ok": True, "session_id": session_id,
            "hint": "在弹出的窗口里用「短信登录」完成登录（不要关窗口）",
            "ttl_s": int(SESSION_TTL_S), "url": LOGIN_URL}


def poll(session_id: str) -> dict:
    """查一次：等待 / 已拿到凭证（返回 cookies）/ 过期。"""
    key = str(session_id or "")
    with _LOCK:
        item = _SESSIONS.get(key)
    if item is None:
        return {"status": "expired", "session_id": key,
                "message": "登录会话不存在或已关闭，重新点一次「授权登录」"}
    if time.time() - item["at"] > SESSION_TTL_S:
        cancel(key)
        return {"status": "expired", "session_id": key,
                "message": "登录窗口超时（10 分钟），请重新发起"}

    cookies = _cookies_of(item["browser"])
    names = sorted(cookies)
    if not cookies.get("BDUSS"):
        return {"status": "pending", "session_id": key, "phase": "waiting",
                "cookie_count": len(cookies),
                "hint": "在窗口里输入手机号并提交验证码"}

    # 有 BDUSS 了：等 BCE 单点把 bce-* 写下来
    if not item.get("bduss_at"):
        item["bduss_at"] = time.time()
        logger.info("DuMate 浏览器登录检测到 BDUSS session=%s", key)
    waited = time.time() - item["bduss_at"]
    if not cookies.get("bce-login-accountid") and waited < BCE_GRACE_S:
        return {"status": "pending", "session_id": key, "phase": "bce",
                "cookie_count": len(cookies),
                "hint": "已登录，正在等 BCE 下发 bce-* cookie"}
    cancel(key)
    return {"status": "done", "session_id": key, "cookies": cookies,
            "cookie_count": len(cookies),
            "account_id": cookies.get("bce-login-accountid", ""),
            "has_bce": bool(cookies.get("bce-login-accountid"))}


def cancel(session_id: str) -> bool:
    key = str(session_id or "")
    with _LOCK:
        item = _SESSIONS.pop(key, None)
    if item is None:
        return False
    _close_quietly(item)
    return True


def active_count() -> int:
    _prune()
    with _LOCK:
        return len(_SESSIONS)


def reset() -> None:
    """关掉所有会话（测试 / 进程收尾用）。"""
    with _LOCK:
        items = list(_SESSIONS.values())
        _SESSIONS.clear()
    for item in items:
        _close_quietly(item)
