"""出口统一截断 ``Retry-After``：不让上游的「额度明天恢复」变成本地停摆。

问题
----
MiraiHub 在额度耗尽时会把 ``cool_until`` 写成 ``min(上游 reset_at, now+7d)``
（``admin/routers/proxy.py:_apply_account_policy``）。这个时刻如果被当作
``Retry-After`` 回给客户端，**本地号池是健康的**，但客户端会照单全收：

* OpenCode 把单次等待钳到 900s，然后对同一模型连问三次 —— 一次 429 就能让它
  坐等约 45 分钟；
* Claude Code / Codex 的 SDK 会按 ``Retry-After`` 进入休眠，整条会话挂住；
* 而真正该发生的事是「网关内部已经换下一个账号了，客户端什么都不用做」。

magpie 的 ``internal/gateway/retry_after_cap.go`` 就是在出口统一兜住这件事
（issue #5371）。本文件是它的 Python 等价物，**只改回给客户端的头**，不改
任何内部冷却逻辑：账号该休息多久还是多久，网关自己知道；客户端不需要知道。

两个必须一起做的动作
--------------------
1. ``Retry-After`` 与 ``Retry-After-Ms`` 都要截。OpenCode 与 OpenAI /
   Anthropic 的 SDK 会**先读** ``Retry-After-Ms``，只截秒数等于没截。
2. 被截断的长 429 还要带上 ``X-Should-Retry: false``。否则客户端会拿着
   「比真实情况短得多」的等待时间反复重问，把一次额度耗尽放大成密集重试。
   这个头是本仓库既有约定（``admin/routing/gateway_limits.py``）。

为什么是纯 ASGI 而不是 ``BaseHTTPMiddleware``
---------------------------------------------
``BaseHTTPMiddleware`` 会把流式响应包成新的迭代器，SSE 首字节延迟和
断开检测都会变；这里只需要改写 ``http.response.start`` 里的头，直接拦
``send`` 就够，零拷贝、零缓冲。
"""
from __future__ import annotations

import email.utils
import time
from typing import Awaitable, Callable

#: 只对失败响应动手。2xx/3xx 带 ``Retry-After`` 的情况（比如 202 排队）
#: 不属于「让客户端停下」的语义，改它反而是错的。
_FAILURE_FLOOR = 400

#: 被截断的长 429 上要加的头（见模块 docstring 第 2 点）。
_NO_RETRY_HEADER = (b"x-should-retry", b"false")


def cap_headers(
    headers: list[tuple[bytes, bytes]],
    cap_seconds: int,
    now: float | None = None,
    status: int | None = None,
) -> tuple[list[tuple[bytes, bytes]], float | None]:
    """把 ``headers`` 里的 ``Retry-After`` 系列截到 ``cap_seconds``。

    返回 ``(新头列表, 原始等待秒数)``：第二项供调用方判断「这是不是一次被
    截断的长等待」，原样返回是因为调用方（middleware）要据此决定加不加
    ``X-Should-Retry`` —— 这里不替它做决定，纯函数好测。

    ``Retry-After`` 的两种合法形式都认（RFC 7231）：秒数，或 HTTP-date。
    无法解析的值原样保留 —— 猜错的代价比不改更大。

    ``status`` 给了且不是失败码时**一律不动**：2xx 带 ``Retry-After``
    （202 排队、重定向）不属于「让客户端停下」的语义。
    """
    if cap_seconds <= 0 or not headers:
        return headers, None
    if status is not None and status < _FAILURE_FLOOR:
        return headers, None
    moment = time.time() if now is None else now

    kept: list[tuple[bytes, bytes]] = []
    original: float | None = None
    changed = False
    for name, value in headers:
        lowered = name.lower()
        if lowered == b"retry-after":
            original = _seconds_of(value, moment)
            if original is not None and original > cap_seconds:
                value = str(int(cap_seconds)).encode()
                changed = True
        elif lowered == b"retry-after-ms":
            # 毫秒版单独截：它有值、秒版没有时，original 也要记下来。
            millis = _millis_of(value)
            if millis is not None:
                if original is None:
                    original = millis / 1000.0
                if millis > cap_seconds * 1000:
                    value = str(int(cap_seconds) * 1000).encode()
                    changed = True
        kept.append((name, value))

    if changed and status is not None and status == 429:
        if not any(name.lower() == _NO_RETRY_HEADER[0] for name, _ in kept):
            kept.append(_NO_RETRY_HEADER)
    return (kept if changed else headers), original


def _seconds_of(value: bytes, now: float) -> float | None:
    text = value.decode("latin-1").strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - now)


def _millis_of(value: bytes) -> float | None:
    text = value.decode("latin-1").strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        return None


def _read_cap() -> int:
    """读上限配置。

    **每次请求现读**：后台「运行配置」保存后立即生效，不重启。
    读不到配置（单测直接构造 middleware、或 ``admin.config`` 尚未加载）
    时退化为「不截断」，而不是抛 —— 出口层抛异常会让正常响应也变 500。
    """
    try:
        from admin.runtime.runtime_settings import tuning
    except Exception:  # noqa: BLE001
        return 0
    try:
        return int(tuning("RETRY_AFTER_CAP", 0) or 0)
    except (TypeError, ValueError):
        return 0


class RetryAfterCapMiddleware:
    """纯 ASGI 中间件：截断出口的 ``Retry-After``。

    注册位置无所谓「外还是内」—— 它只看最终写出的响应头，谁写的都拦得住。
    但建议**靠外**（``add_middleware`` 里靠后注册），这样连外层中间件
    （限流、排空）写出的 429/503 也一并覆盖。
    """

    def __init__(self, app, cap_seconds: int | None = None,
                 dynamic: bool = True):
        self.app = app
        #: 固定上限；``None`` = 每次请求从运行配置读（面板可改）。
        self.cap_seconds = cap_seconds
        self.dynamic = dynamic and cap_seconds is None

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)

        cap = self.cap_seconds if not self.dynamic else _read_cap()
        if cap <= 0:
            return await self.app(scope, receive, send)

        async def capped_send(message):
            if message.get("type") == "http.response.start":
                status = int(message.get("status", 0) or 0)
                if status >= _FAILURE_FLOOR:
                    headers, _original = cap_headers(
                        list(message.get("headers") or ()), cap, status=status)
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, capped_send)


def install(app, cap_seconds: int | None = None) -> None:
    """挂到 FastAPI 应用上；上限为 0/未配置时**不挂**（零开销）。"""
    cap = _read_cap() if cap_seconds is None else cap_seconds
    if cap <= 0:
        return
    app.add_middleware(RetryAfterCapMiddleware,
                       cap_seconds=None if cap_seconds is None else cap,
                       dynamic=cap_seconds is None)
