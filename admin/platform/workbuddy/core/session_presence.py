"""设备会话上报 + 心跳（`/v2/plugin/auth/sessions/{report,heartbeat}`）。

## 客户端 5.13.2 的两个新端点（2026-12-22 实测存在）

    POST {endpoint}/v2/plugin/auth/sessions/report      每次登录成功后一次
    POST {endpoint}/v2/plugin/auth/sessions/heartbeat   按上游返回的节奏续

    端点前缀来自客户端 `SessionPresenceService`（`main/connector-harness-marketplace.js`）：
        is = `/v2/plugin/auth/sessions/report`
        as = `/v2/plugin/auth/sessions/heartbeat`

    请求头（客户端口径，`AuthService.startSessionPresence` 里组装的）：
        Authorization: Bearer <accessToken>
        X-Domain: <auth.domain>            （有才发）
        X-Device-Id / X-Channel-Device-Id / X-Device-Name
                                           （device-report 提供器注入第三条路径）
    请求体：**没有**（axios.post(url, undefined, config)）。

## 节奏与退避（逐条对齐客户端常量）

    report 之外的心跳间隔 = 响应里的 `next_heartbeat_seconds`，
        夹在 [10s, 3600s]；取不到就 30s。
    失败 → `min(300s, 30s * 2^n)`（n 从 0 起，最多 5 次指数）；
    404 / 501 → 认为功能未上线，退避 1800s（半小时）后再试；
    拿到 token 之后首次调度：登录后 500ms、恢复登录态后 5s
        （客户端 `loginDelayMs=500` / `restoreDelayMs=5000`）。
    同一 (endpoint, deviceId, deviceName, uid, enterpriseId) 只 report 一次；
    客户端用 `<configDir>/<hash>.device-report` 标记，我们进程内记账 ——
    服务重启后重报一次，与客户端重启行为一致。
    刷新被上游拒绝（`onRefreshRejected`）→ 立即停表，等下一次登录。

## 为什么这对「退登」重要

`report` 是客户端告诉上游「这台设备此刻真的在线」的唯一动作；心跳是它的续期。
一个从来不上报设备会话的调用方，在上游侧就是**没有设备会话的纯令牌持有者** ——
这正是风控/ID 服务撤销 refresh token（实测错误码 `12153 … refresh token revoked`）
的天然靶子。

## 开关

    ADMIN_WB_PRESENCE=0        完全关闭（默认 1：登录成功后上报一次）
    ADMIN_WB_PRESENCE_LOOP=1   额外开启后台心跳线程（默认 0，避免号池无谓出站）
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from typing import Callable, Iterable

import httpx

_logger = logging.getLogger("admin.wb_presence")

_epr = "/v2/plugin/auth/sessions/report"
_epb = "/v2/plugin/auth/sessions/heartbeat"

#: 心跳夹取区间（客户端 os=10 / ss=3600）。
MIN_HEARTBEAT_S = 10
MAX_HEARTBEAT_S = 3600
#: 取不到 `next_heartbeat_seconds` 时的默认间隔（客户端 us=3e4）。
DEFAULT_HEARTBEAT_S = 30
#: 失败退避上限（客户端 ds=3e5）。
MAX_BACKOFF_S = 300
#: 404/501 视为功能未上线时的退避（客户端 fs=18e5）。
DISABLED_RETRY_S = 1800
#: 单次请求超时（客户端 ps=15e3）。
TIMEOUT_S = 15.0

_DISABLED = ("0", "off", "false", "no", "disable", "disabled")

#: 已上报过的设备指纹（进程内）。
_reported: set[str] = set()
_lock = threading.Lock()


def enabled() -> bool:
    return os.getenv("ADMIN_WB_PRESENCE", "1").strip().lower() not in _DISABLED


def loop_enabled() -> bool:
    return os.getenv("ADMIN_WB_PRESENCE_LOOP", "0").strip().lower() \
        not in _DISABLED + ("",)


def _client() -> httpx.Client:
    from admin.upstream_http import ssl_context, upstream_trust_env

    return httpx.Client(
        timeout=httpx.Timeout(TIMEOUT_S, connect=5.0, pool=5.0),
        verify=ssl_context(), trust_env=upstream_trust_env())


def _headers(token: str, domain: str = "", device: dict | None = None) -> dict:
    h = {"Authorization": "Bearer " + str(token), "Accept": "application/json"}
    if domain:
        h["X-Domain"] = domain
    h.update(device or {})
    return h


def fingerprint(device_id: str, device_name: str, uid: str,
                enterprise_id: str = "") -> str:
    """客户端 `currentFingerprint` 的同款组合（一个设备一份上报）。"""
    raw = "\x1f".join([device_id or "", device_name or "",
                       uid or "", enterprise_id or ""])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def report(endpoint: str, token: str, *, uid: str = "", domain: str = "",
           enterprise_id: str = "", auth: dict | None = None) -> dict:
    """一次设备会话上报。返回 `{"ok", "status", "code", "skipped"}`。

    同一指纹只发一次；没 token 直接跳过 —— 两者都不抛异常（这是遥测，
    失败绝不能影响登录结果）。

    `auth`：该号凭证的 `auth` 子对象（或整份凭证）。设备身份**只从它里面读**
    （一个号一套、绑在凭证里），没有就退化成「不带设备头的上报」而不是
    临时造一个 —— 造出来的值是另一台机器，比不报更糟。
    """
    if not enabled():
        return {"ok": False, "skipped": "disabled"}
    token = (token or "").strip()
    if not token:
        return {"ok": False, "skipped": "no-token"}

    from admin.platform.workbuddy.core import device_id as dev

    value = dev.resolve(uid, auth)
    name = dev.name_for(uid, auth)
    fp = fingerprint(value, name, uid, enterprise_id)
    with _lock:
        if fp in _reported:
            return {"ok": True, "skipped": "already-reported"}
        _reported.add(fp)

    url = endpoint.rstrip("/") + _epr
    device = dev.headers(uid, auth)
    try:
        with _client() as c:
            r = c.post(url, headers=_headers(token, domain, device))
        body = {}
        if r.content[:1] == b"{":
            try:
                body = r.json() or {}
            except Exception:                                  # noqa: BLE001
                body = {}
        code = body.get("code")
        ok = r.status_code == 200 and (code in (None, 0))
        if not ok:
            with _lock:            # 失败要把指纹退回去，下一拍重试
                _reported.discard(fp)
            _logger.warning("wb_presence: report 未通过 status=%s code=%s",
                            r.status_code, code)
        else:
            _logger.info("wb_presence: device reported uid=%s device=%s",
                         (uid or "-")[:8], dev.mask(value))
        return {"ok": ok, "status": r.status_code, "code": code}
    except Exception as exc:                                   # noqa: BLE001
        with _lock:
            _reported.discard(fp)
        _logger.warning("wb_presence: report 异常 %s: %s",
                        type(exc).__name__, exc)
        return {"ok": False, "error": type(exc).__name__}


def heartbeat(endpoint: str, token: str, *, domain: str = "",
              uid: str = "", auth: dict | None = None) -> dict:
    """一次设备会话心跳。返回 `{"ok", "status", "next_s", "disabled"}`。"""
    if not enabled():
        return {"ok": False, "skipped": "disabled"}
    token = (token or "").strip()
    if not token:
        return {"ok": False, "skipped": "no-token"}

    from admin.platform.workbuddy.core import device_id as dev

    url = endpoint.rstrip("/") + _epb
    try:
        with _client() as c:
            r = c.post(url, headers=_headers(token, domain, dev.headers(uid, auth)))
        next_s = ""
        if r.content[:1] == b"{":
            try:
                body = r.json() or {}
            except Exception:                                  # noqa: BLE001
                body = {}
            data = body.get("data") if isinstance(body.get("data"), dict) else body
            next_s = data.get("next_heartbeat_seconds") if isinstance(data, dict) else None
        next_s = clamp_interval(next_s)
        return {"ok": r.status_code == 200, "status": r.status_code,
                "next_s": next_s,
                "disabled": r.status_code in (404, 501)}
    except Exception as exc:                                   # noqa: BLE001
        _logger.warning("wb_presence: heartbeat 异常 %s: %s",
                        type(exc).__name__, exc)
        return {"ok": False, "error": type(exc).__name__}


def clamp_interval(value) -> int:
    """客户端 `clampIntervalMs`：非法/<=0 → 30s，否则夹到 [10s, 3600s]。"""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return DEFAULT_HEARTBEAT_S
    if seconds <= 0:
        return DEFAULT_HEARTBEAT_S
    return max(MIN_HEARTBEAT_S, min(MAX_HEARTBEAT_S, seconds))


def backoff_interval(failures: int) -> int:
    """失败退避：`min(300, 30 * 2^(n))`，n 从 0 起。"""
    n = max(0, min(int(failures) - 1, 4))
    return int(min(MAX_BACKOFF_S, DEFAULT_HEARTBEAT_S * (2 ** n)))


class HeartbeatLoop:
    """一只账号一个心跳线程（客户端 `SessionPresenceService` 的服务端版）。

    `session_provider` 每次被调用返回：
        dict `{"token", "domain", "uid", "auth"}`（推荐，`auth` 用来取绑定的设备身份）
        或三元组 `(token, domain, uid)`
    返回空 token 时循环自动停下（等价于客户端「会话消失 → stopUntilNextLogin」）。
    """

    def __init__(self, endpoint: str,
                 session_provider: Callable[[], object],
                 *, name: str = "wb-presence"):
        self.endpoint = endpoint.rstrip("/")
        self.session_provider = session_provider
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=name, args=(name,))

    # -- 生命周期 -----------------------------------------------------
    def start(self) -> "HeartbeatLoop":
        if loop_enabled():
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    # -- 主循环 -------------------------------------------------------
    def _run(self, name: str) -> None:
        # 客户端：登录后 500ms 起算；恢复登录态后 5s。
        delay = 0.5
        failures = 0
        while not self._stop.wait(delay):
            try:
                token, domain, uid, auth = _unpack(self.session_provider())
            except Exception:                                  # noqa: BLE001
                token = ""
                domain = uid = ""
                auth = None
            if not token:
                _logger.info("wb_presence: %s 停下（当前无登录态）", name)
                return
            try:
                rep = report(self.endpoint, token, uid=uid, domain=domain, auth=auth)
                if not rep.get("ok") and rep.get("status") in (404, 501):
                    delay = DISABLED_RETRY_S
                    continue
            except Exception:                                  # noqa: BLE001
                pass
            hb = heartbeat(self.endpoint, token, domain=domain, uid=uid, auth=auth)
            if hb.get("disabled"):
                delay = DISABLED_RETRY_S
                failures = 0
                continue
            if hb.get("ok"):
                failures = 0
                delay = int(hb.get("next_s") or DEFAULT_HEARTBEAT_S)
            else:
                failures += 1
                delay = backoff_interval(failures)


def _unpack(value) -> tuple[str, str, str, dict | None]:
    """`session_provider` 的返回值归一化（dict / 3 元组 / 4 元组都认）。"""
    if isinstance(value, dict):
        return (str(value.get("token") or ""), str(value.get("domain") or ""),
                str(value.get("uid") or ""), value.get("auth") or None)
    if isinstance(value, (tuple, list)):
        items = list(value) + [None] * (4 - len(value))
        token = str(items[0] or "")
        domain = str(items[1] or "")
        uid = str(items[2] or "")
        auth = items[3] if isinstance(items[3], dict) else None
        return token, domain, uid, auth
    return "", "", "", None


def report_after_login(credential: dict, account: dict, *,
                       endpoint: str = "", auth: dict | None = None) -> dict:
    """登录成功后的那一次上报（`build_credential_from_token` 收尾调用）。

    绝不抛异常：上报失败不影响入库。
    """
    if not enabled():
        return {"ok": False, "skipped": "disabled"}
    try:
        token = str((credential or {}).get("accessToken") or "")
        acct = account or {}
        # 设备身份取「刚绑定好的那份凭证里的档案」，不是临时现造的：
        # 上报头里的设备必须与登录时、之后业务请求用的是同一个。
        profile_source = auth if isinstance(auth, dict) else credential
        return report(endpoint or _default_endpoint(), token,
                      uid=str(acct.get("uid") or ""),
                      domain=str((credential or {}).get("domain") or ""),
                      enterprise_id=str(acct.get("enterpriseId") or ""),
                      auth=profile_source)
    except Exception as exc:                                   # noqa: BLE001
        _logger.warning("wb_presence: 登录后上报失败 %s: %s",
                        type(exc).__name__, exc)
        return {"ok": False, "error": type(exc).__name__}


def _default_endpoint() -> str:
    """接口主机：客户端 `productManager.getEndpoint()` = `https://copilot.tencent.com`。"""
    try:
        from converter import BACKEND

        return str(BACKEND or "https://copilot.tencent.com")
    except Exception:                                          # noqa: BLE001
        return "https://copilot.tencent.com"


def paths() -> Iterable[str]:
    return (_epr, _epb)


__all__ = ["enabled", "loop_enabled", "report", "heartbeat", "report_after_login",
           "HeartbeatLoop", "clamp_interval", "backoff_interval", "fingerprint",
           "paths", "MIN_HEARTBEAT_S", "MAX_HEARTBEAT_S", "DEFAULT_HEARTBEAT_S"]
