"""Pre-output recovery optimizations absorbed from magpie-plugin-xingchi.

What is absorbed (original Python implementation for MiraiHub):
1. Empty message / content-part prelude shells do not end the first-content peek,
   so a response.failed right behind them is still caught before any output byte
   reaches the client (Codex never sees a spurious failed turn / reconnect loop).
2. Prelude peek has a 64 KiB byte budget (never accumulates unbounded bytes over
   the content-gate window).
3. Permanent error text (model/quota/invalid/context/...) is never retried even
   when the upstream stamps code="upstream_error" on it.
4. Transient pre-output failures use magpie's bounded backoff plan (2 attempts:
   2s then 5s, Retry-After aware, cumulative wait <= 15s), and never replay
   requests carrying server-side tools or background=true.
5. Pre-header connection-level failures get one 1.2s retry without a 3-minute
   account cooldown or permanently excluding the account from this request.
"""
from __future__ import annotations

import asyncio
import http.client
import time

import pytest

from admin.platform.xingchi import gateway as gw
from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules  # noqa: F401


def sse(*events) -> bytes:
    return lease.wire(*events)


def failed_event(code="upstream_error", message="Upstream request failed"):
    return {
        "type": "response.failed",
        "response": {"status": "failed", "error": {"code": code, "message": message}},
    }


def record_sleeps(monkeypatch):
    delays = []

    async def fake_sleep(seconds):
        delays.append(round(float(seconds), 4))

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return delays


def enable_gates(monkeypatch):
    monkeypatch.setenv("XINGCHI_CONTENT_GATE_SECONDS", "10")
    monkeypatch.setenv("XINGCHI_FIRST_BYTE_SECONDS", "10")


def test_empty_shell_prelude_before_failure_is_recovered(h, monkeypatch):
    """response.created + empty message/part shells + response.failed -> retry."""
    enable_gates(monkeypatch)
    record_sleeps(monkeypatch)
    h.reset_pool([{}, {}])

    prelude_chunks = [
        sse({"type": "response.created", "response": {"id": "r1", "status": "in_progress", "output": []}}),
        sse({"type": "response.output_item.added", "output_index": 0,
             "item": {"id": "msg_1", "type": "message", "role": "assistant", "content": []}}),
        sse({"type": "response.content_part.added", "output_index": 0, "content_index": 0,
             "part": {"type": "output_text", "text": "", "annotations": []}}),
        sse(failed_event()),
    ]
    healthy = lease.Source(sse(lease.event()))
    calls = []

    def opened(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return lease.Source(*prelude_chunks)
        return healthy

    h.transport = opened

    async def check():
        response = await h.forward(stream=True)
        body = await lease.consume(response)
        assert response.status_code == 200
        assert b"Upstream request failed" not in body
        assert b"response.completed" in body

    h.run(check())
    assert len(calls) == 2, f"expected retry behind empty prelude shells, got {len(calls)} opens"


def test_real_output_before_failure_is_never_replayed(h, monkeypatch):
    """Non-empty content or tool item before failure => real output, never replay."""
    enable_gates(monkeypatch)
    record_sleeps(monkeypatch)
    h.reset_pool([{}, {}])

    out_then_fail = sse(
        {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "hello"},
        failed_event(),
    )
    calls = []

    def opened(*args, **kwargs):
        calls.append(1)
        return lease.Source(out_then_fail)

    h.transport = opened

    async def check():
        response = await h.forward(stream=True)
        body = await lease.consume(response)
        assert b"Upstream request failed" in body

    h.run(check())
    assert len(calls) == 1, "output already started; must not replay"


def test_peek_first_content_has_byte_budget(monkeypatch):
    monkeypatch.setenv("XINGCHI_CONTENT_GATE_SECONDS", "30")
    monkeypatch.setenv("XINGCHI_FIRST_BYTE_SECONDS", "30")
    asyncio.run(_check_peek_byte_budget())


async def _check_peek_byte_budget():

    # 160 KiB of non-terminal prelude metadata events, then EOF.
    chunk = b'event: custom.meta\ndata: {"x":"' + (b"a" * 1024) + b'"}\n\n'
    payload = chunk * (160 * 1024 // len(chunk))

    class FakeResp:
        def __init__(self, data):
            self.data = data
            self.read_bytes = 0

        def read1(self, size):
            if not self.data:
                return b""
            part, self.data = self.data[:size], self.data[size:]
            self.read_bytes += len(part)
            return part

    resp = FakeResp(payload)
    buffered = await gw._peek_first_content(resp)
    assert buffered is not None
    # 预算只管「什么时候停止预读」，不是截断线：`read1` 读走的字节必须原样交出，
    # 砍尾巴会把一条 SSE 事件断在半截（`prefetch` 原样写进客户端，后面接不上）。
    assert len(buffered) == resp.read_bytes, (
        f"peek consumed {resp.read_bytes} bytes but returned {len(buffered)}")
    assert payload.startswith(buffered)
    assert resp.read_bytes < len(payload), "budget did not stop the peek"
    # 上限 = 64 KiB + 一次读（`_read_some` 单次 ≤64 KiB）。
    assert len(buffered) <= 128 * 1024, f"prelude buffer ran away: {len(buffered)}"


def test_permanent_message_with_upstream_error_code_not_retried(h, monkeypatch):
    """Permanent failure text wins over upstream_error code (magpie PERMANENT priority)."""
    enable_gates(monkeypatch)
    record_sleeps(monkeypatch)
    h.reset_pool([{}, {}])
    calls = []

    def opened(*args, **kwargs):
        calls.append(1)
        return lease.Source(sse(failed_event("upstream_error", "model gpt-6.3-astra does not exist in this group")))

    h.transport = opened

    async def check():
        response = await h.forward(stream=True)
        body = await lease.consume(response)
        assert b"does not exist" in body

    h.run(check())
    assert len(calls) == 1, f"permanent failure was retried {len(calls)} times"


def test_transient_recovery_backoff_and_budget(h, monkeypatch):
    enable_gates(monkeypatch)
    delays = record_sleeps(monkeypatch)
    h.reset_pool([{}, {}, {}])
    healthy = lease.Source(sse(lease.event()))
    calls = []

    def opened(*args, **kwargs):
        calls.append(1)
        if len(calls) <= 2:
            return lease.Source(sse(failed_event()))
        return healthy

    h.transport = opened

    async def check():
        response = await h.forward(stream=True)
        body = await lease.consume(response)
        assert response.status_code == 200
        assert b"response.completed" in body

    h.run(check())
    assert len(calls) == 3
    assert [d for d in delays if d in (2.0, 5.0)] == [2.0, 5.0]


def test_transient_plan_respects_retry_after_and_cumulative_cap():
    assert gw._first_event_recovery_plan({"attempts": 0, "waited": 0.0}) == 2.0
    assert gw._first_event_recovery_plan({"attempts": 1, "waited": 2.0}) == 5.0
    assert gw._first_event_recovery_plan({"attempts": 2, "waited": 7.0}) is None
    # Retry-After 10s on attempt 1 => max(5, 10)=10s, cumulative 12+10=22 > 15 => give up.
    assert gw._first_event_recovery_plan({"attempts": 1, "waited": 12.0}, retry_after=10) is None
    # Cumulative 8 + 5 = 13 <= 15 => allowed.
    assert gw._first_event_recovery_plan({"attempts": 1, "waited": 8.0}) == 5.0


def test_server_side_tools_and_background_are_not_replayed(h, monkeypatch):
    enable_gates(monkeypatch)
    record_sleeps(monkeypatch)

    for body_extra in (
        {"tools": [{"type": "web_search"}]},
        {"tools": [{"type": "code_interpreter", "container": "auto"}]},
        {"background": True},
    ):
        h.reset_pool([{}, {}])
        calls = []

        def opened(*args, **kwargs):
            calls.append(1)
            return lease.Source(sse(failed_event()))

        h.transport = opened

        async def check():
            response = await h.forward(stream=True, body=body_extra)
            await lease.consume(response)

        h.run(check())
        assert len(calls) == 1, f"side-effecting body {body_extra} was replayed"


def test_client_function_and_custom_tools_still_recover(h, monkeypatch):
    enable_gates(monkeypatch)
    record_sleeps(monkeypatch)
    h.reset_pool([{}, {}])
    healthy = lease.Source(sse(lease.event()))
    calls = []

    def opened(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return lease.Source(sse(failed_event()))
        return healthy

    h.transport = opened
    tools = [{"type": "function", "name": "exec"}, {"type": "custom", "name": "apply_patch"}]

    async def check():
        response = await h.forward(stream=True, body={"tools": tools})
        body = await lease.consume(response)
        assert b"response.completed" in body

    h.run(check())
    assert len(calls) == 2


def test_preheader_connection_reset_single_account_recovers_after_1_2s(h, monkeypatch):
    """One TCP reset before headers must not 3-min-cooldown our only account into 503."""
    enable_gates(monkeypatch)
    delays = record_sleeps(monkeypatch)
    h.reset_pool([{}])  # single account pool
    calls = []

    def opened(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionResetError(10054, "connection reset by peer")
        return lease.Source(sse(lease.event()))

    h.transport = opened

    async def check():
        response = await h.forward(stream=True)
        body = await lease.consume(response)
        assert response.status_code == 200, (response.status_code, body)
        assert b"response.completed" in body

    h.run(check())
    assert len(calls) == 2
    assert 1.2 in delays
    assert all(d >= 1.19 for d in delays), f"expected only the 1.2s backoff, saw {delays}"


def test_preheader_timeout_is_not_transport_retried(h, monkeypatch):
    """TimeoutError on connect is excluded from the free 1.2s replay (magpie rule)."""
    enable_gates(monkeypatch)
    delays = record_sleeps(monkeypatch)
    h.reset_pool([{}])
    calls = []

    def opened(*args, **kwargs):
        calls.append(1)
        raise TimeoutError("upstream connect timed out")

    h.transport = opened

    async def check():
        response = await h.forward(stream=True)
        assert response.status_code in (502, 503, 504)

    h.run(check())
    assert 1.2 not in delays
    assert len(calls) <= 2
