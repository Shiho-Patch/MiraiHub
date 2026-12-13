"""星驰站点的**全局退避闸**：429 一次，全场冷静一会儿。

## 现场（2026-12-09 11:54~11:57）

一分钟内 4 条 `rate_limit_exceeded`，来自**四个不同的号**
（677662590 / mdlaf.qgb939 / jewyna77 / 45359224103），每条 3.9~4.3 秒就回；
同时段 `/api/v1/auth/me` 连续 TLS 握手超时。

四条不同 key 同时被拒 → 不是「某个号死了」，是**出口 IP 被站点限流**。
48 个号共用一个出口，轮号轮得再勤也绕不过 IP 那一层；轮号只会把 48 份配额
一起烧掉，最后全体进冷却，看起来就像「号全废了」。

## 做法

只要出现一次 429 / `rate_limit_exceeded`，就开一个全局冷却窗口：
15 秒起，连续命中翻倍，封顶 120 秒。窗口内新请求**直接**回 429 +
`Retry-After`，一次上游都不打 —— 既不浪费号，也让客户端知道该等一下。

客户端如果按 `Retry-After` 退避，恢复会很快：第一次命中退 15 秒，第二次 30 秒，
一旦成功就清零。

冷却**不惩罚账号**：限流是站点对我们出口的态度，不是这个号有问题。

## 开关

    XINGCHI_RATE_BACKOFF=0    关闭退避（回到「每个请求都去撞一下」）
"""
from __future__ import annotations

import collections
import logging
import math
import os
import threading
import time

logger = logging.getLogger("admin.platform.xingchi.site_gate")

BACKOFF_ENV = "XINGCHI_RATE_BACKOFF"

#: 首次退避秒数；连续命中翻倍
BASE_BACKOFF = 15.0
MAX_BACKOFF = 120.0
#: 多久没有新的 429 就把退避等级清零
RESET_AFTER = 300.0

_lock = threading.Lock()
_state: dict = {"until": 0.0, "level": 0, "last_hit": 0.0, "hits": 0, "reason": ""}

#: 控制面（auth/me、签到、建号）的传输级失败熔断。
#:
#: 为什么单独一条：限流是 429，会被 `_state` 接住；而 `_ssl.c:990 handshake
#: timed out` / `WinError 10054` 这类**连不上**不会返回 429，于是一轮任务里
#: 47 个号各失败 2 次 × 45 秒，日志每 20~40 秒就刷一条，还把出口连接槽占满
#: （2026-12-09 12:20~12:29 连续 8 条）。
_TRANSPORT: dict = {"fails": 0, "until": 0.0, "at": 0.0, "paused_until": 0.0}

#: 上游终态失败（upstream_error）的滑动窗口；够数才退避
_ERRORS: dict = {"hits": collections.deque(maxlen=16)}

#: 连续多少次传输失败就暂停控制面任务；暂停多久
TRANSPORT_TRIP = 3
TRANSPORT_PAUSE = 600.0


def backoff_enabled() -> bool:
    return (os.environ.get(BACKOFF_ENV) or "1").strip().lower() not in (
        "0", "false", "off", "no")


def note_rate_limit(source: str = "gateway", retry_after=None) -> dict:
    """记一次上游限流，必要时开启/升级全局退避。返回最新状态。"""
    if not backoff_enabled():
        return state()
    now = time.time()
    with _lock:
        if now - _state["last_hit"] > RESET_AFTER:
            _state["level"] = 0
        _state["level"] = min(_state["level"] + 1, 4)
        wait = min(MAX_BACKOFF, BASE_BACKOFF * (2 ** (_state["level"] - 1)))
        try:
            requested = float(retry_after)
        except (TypeError, ValueError, OverflowError):
            requested = None
        if requested is not None and math.isfinite(requested) and requested >= 0:
            wait = min(MAX_BACKOFF, max(1.0, requested))
        _state.update(until=now + wait, last_hit=now,
                      hits=_state["hits"] + 1, reason=source)
        level, hits = _state["level"], _state["hits"]
    logger.warning("星驰站点限流：全局退避 %.0fs（第 %d 级，来源 %s，累计 %d 次）",
                   wait, level, source, hits)
    return state()


def state() -> dict:
    now = time.time()
    with _lock:
        remaining = max(0.0, _state["until"] - now)
        return {"cooling": remaining > 0, "remaining": round(remaining, 1),
                "level": _state["level"], "hits": _state["hits"],
                "reason": _state["reason"] if remaining > 0 else ""}


def guard() -> dict | None:
    """退避期内返回 `{retry_after, reason, level}`，否则 None。"""
    if not backoff_enabled():
        return None
    snap = state()
    if not snap["cooling"]:
        return None
    return {"retry_after": int(snap["remaining"]) + 1,
            "reason": "rate_limited", "level": snap["level"]}


def reset() -> dict:
    """手动清退避（确认站点已恢复时用）。"""
    with _lock:
        _state.update(until=0.0, level=0, hits=0, reason="")
        _TRANSPORT.update(fails=0, until=0.0, paused_until=0.0)
        _ERRORS["hits"].clear()
    return state()


# ---------------------------------------------------------------------------
# 上游终态失败（upstream_error）累计
# ---------------------------------------------------------------------------
#: 「Upstream service temporarily unavailable」是站点过载时的终态。单条不改策略
#: （可能只是那条请求运气差），但 120 秒内连出三条就说明站点跪了，值得退避。
UPSTREAM_ERROR_TRIP = 3
UPSTREAM_ERROR_WINDOW = 120.0


def note_upstream_error(source: str = "gateway") -> dict:
    now = time.time()
    with _lock:
        while _ERRORS["hits"] and _ERRORS["hits"][0] < now - UPSTREAM_ERROR_WINDOW:
            _ERRORS["hits"].popleft()
        _ERRORS["hits"].append(now)
        tripped = len(_ERRORS["hits"]) >= UPSTREAM_ERROR_TRIP
    if not tripped:
        return state()
    return note_rate_limit(source)


# ---------------------------------------------------------------------------
# 控制面传输失败熔断
# ---------------------------------------------------------------------------
def note_transport_failure(source: str = "control_api") -> dict:
    """记一次「连不上」。连续多次就暂停控制面任务十分钟。"""
    now = time.time()
    with _lock:
        if now - _TRANSPORT["at"] > TRANSPORT_PAUSE:
            _TRANSPORT["fails"] = 0
        _TRANSPORT.update(fails=_TRANSPORT["fails"] + 1, at=now, until=now + 60.0)
        fails = _TRANSPORT["fails"]
        trip = fails % TRANSPORT_TRIP == 0
        if trip:
            _TRANSPORT["paused_until"] = now + TRANSPORT_PAUSE
    if trip:
        logger.warning("星驰控制面连续失败 %d 次（最近来自 %s）：暂停后台任务 %.0fs",
                       fails, source, TRANSPORT_PAUSE)
    return transport_state()


def note_transport_ok() -> None:
    """控制面通了就立刻解除暂停：能连上就别再让后台任务等着。"""
    with _lock:
        was_paused = _TRANSPORT["paused_until"] > time.time()
        _TRANSPORT.update(fails=0, until=0.0, paused_until=0.0)
    if was_paused:
        logger.info("星驰控制面恢复，后台任务解除暂停")


def transport_state() -> dict:
    now = time.time()
    with _lock:
        remaining = max(0.0, _TRANSPORT["paused_until"] - now)
        return {"paused": remaining > 0, "remaining": round(remaining, 1),
                "fails": _TRANSPORT["fails"]}


def transport_guard() -> dict | None:
    """暂停期内返回 `{retry_after, reason}`，后台任务据此跳过这一轮。"""
    snap = transport_state()
    if not snap["paused"]:
        return None
    return {"retry_after": int(snap["remaining"]) + 1,
            "reason": "control_api_paused", "fails": snap["fails"]}


def paused() -> dict | None:
    """当前该不该停手（限流退避 **或** 控制面熔断）。返回 `{reason, retry_after}`。

    ## 为什么批量任务要在**账号循环里**调它

    `_req` 里的逐请求闸门只保证「不真的打上游」，不保证「不再遍历账号」：
    47 个号照样会挨个走一遍，每个都吃一次 0.6s 重试退避 + 两条日志。
    2026-12-09 13:51 控制面熔断那 10 分钟，日志里那串每秒一条的
    `account=494/495/…` 就是这么来的 —— 看着像「一直在请求」，实际一次
    上游都没打。

    批量循环每处理一个账号前调一次，命中就整轮退出、把剩下的留给下一轮：
    日志一条，CPU 也停了。
    """
    hit = guard() or transport_guard()
    if not hit:
        return None
    return {"reason": str(hit.get("reason") or "paused"),
            "retry_after": int(hit.get("retry_after") or 0)}
