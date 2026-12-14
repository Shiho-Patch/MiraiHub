"""站点通道回环（loop detected）必须对客户端透明。

## 现场（2026-12-13 用户截图）

    loop detected: request looped back from upstream ext-channel#26(zoowyoo.xyz)

站点自己的通道路由把请求转回了同一个入口（A→B→A）。账号没封、模型没下线、
请求体也没问题 —— 换一条通道（换一个号）通常立刻就好。

原来的表现是**任务被打断**：这个 code 是站点自造的陌生值，
`_first_event_retryable()` 判 False，首块失败被原样转给客户端，Codex 直接把
整轮任务判死。

这组用例走完整 dispatch：前 N 个号回环失败，网关应当自己换号重试，
客户端最后拿到 200 + 正常内容，而不是 502。
"""
from __future__ import annotations

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules  # noqa: F401


def loop_event() -> dict:
    return dict(type="error", error=dict(
        code="channel_error",
        message="loop detected: request looped back from upstream "
                "ext-channel#26(zoowyoo.xyz)"))


@pytest.mark.parametrize("failures", [1, 2, 3])
def test_loop_detected_fails_over_to_another_account(h, monkeypatch, failures):
    # 闸门默认在测试里是关的（XINGCHI_FIRST_BYTE_SECONDS=0）；这里要它开，
    # 才能让「首块即失败」走换号路径，而不是把事件直接交给 `_relay`。
    monkeypatch.setenv("XINGCHI_CONTENT_GATE_SECONDS", "10")
    monkeypatch.setenv("XINGCHI_FIRST_BYTE_SECONDS", "10")

    h.reset_pool([{} for _ in range(failures + 1)])
    healthy = lease.Source(lease.wire(lease.event()))
    calls = []

    def opened(*args, **kwargs):
        calls.append(1)
        if len(calls) <= failures:
            return lease.Source(lease.wire(loop_event()))
        return healthy

    h.transport = opened

    async def check():
        response = await h.forward(stream=True)
        await lease.consume(response)
        assert response.status_code == 200, response.body
        assert len(h.opens) == failures + 1

    h.run(check())


def test_loop_detected_does_not_disable_accounts(h, monkeypatch):
    """回环不是号的错：换号之后账号必须还是 active，不能被永久停用。"""
    monkeypatch.setenv("XINGCHI_CONTENT_GATE_SECONDS", "10")
    monkeypatch.setenv("XINGCHI_FIRST_BYTE_SECONDS", "10")

    h.reset_pool([{}, {}])
    healthy = lease.Source(lease.wire(lease.event()))
    calls = []

    def opened(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return lease.Source(lease.wire(loop_event()))
        return healthy

    h.transport = opened

    async def check():
        response = await h.forward(stream=True)
        await lease.consume(response)
        assert response.status_code == 200

    h.run(check())
    assert all(h.account(aid).status == "active" for aid in (1, 2))
