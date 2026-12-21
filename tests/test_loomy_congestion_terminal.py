"""Loomy 平台堵塞：流中断必须**收成终止帧**，退避必须走「堵塞」档。

## 线上现象（2026-12-19）

    重试延迟：518 毫秒
    失败原因：Stream ended without finish_reason
    平台：loomy（上游在堵）

## 两个根因

1. **没有终止帧**。堵塞期上游会在流中间直接断掉（连接重置 / 读超时），
   原实现让异常穿出 `_sse_from_chunks` 的迭代循环，一路抛到 ASGI 层：
   响应头早已发出，收不回来，客户端只看到「流结束了却没有 finish_reason」，
   于是自己按退避重试 —— 又撞上同一波堵塞，看起来就是「一直重试」。
   慢路径「上游建连失败」那一支同样只发 error + `[DONE]`，缺 finish_reason。

2. **退避太短**。`network` / `bad_response` 与边缘抖动共用 `_backoff_seconds`：
   第一次失败只等 500ms（日志里的 518ms 就是它 + 开销）。边缘抖动几百毫秒
   就恢复，但**平台堵塞不是** —— 0.5 秒后重试只会再堵一次，重试预算在几秒内
   就打光。

修法见 `admin/platform/loomy/gateway.py` 的 `_terminal_frames` /
`_retry_backoff_seconds` 与 `admin/platform/loomy/core/client.py` 的 `_guarded`。
"""
import json

import pytest

from admin.platform.loomy import gateway
from admin.platform.loomy.core import client


class Chunks:
    """最简上游 chunk 源：值读完后按需抛出失败。"""

    def __init__(self, values=(), failure=None):
        self.values = iter(values)
        self.failure = failure
        self.closed = 0

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self.values)
        except StopIteration:
            if self.failure is not None:
                raise self.failure
            raise

    def close(self):
        self.closed += 1


def _frames(body: bytes) -> list:
    """把 SSE 字节流拆成 [dict | "[DONE]"]。"""
    out = []
    for raw in body.decode("utf-8").splitlines():
        line = raw.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        if payload == "[DONE]":
            out.append("[DONE]")
            continue
        out.append(json.loads(payload))
    return out


def _finishes(frames) -> list:
    return [choice.get("finish_reason")
            for frame in frames if isinstance(frame, dict)
            for choice in (frame.get("choices") or [])]


def _assert_clean_termination(body: bytes, frames: list) -> None:
    """客户端能据此**正常收尾**：错误说清原因 + finish_reason + [DONE]。"""
    assert any(isinstance(f, dict) and f.get("error") for f in frames), "缺少错误帧"
    assert "stop" in _finishes(frames), "缺少非空 finish_reason"
    assert frames[-1] == "[DONE]", "缺少 [DONE]"
    assert body.endswith(b"data: [DONE]\n\n")


@pytest.mark.parametrize("failure, expected_error", [
    (client.UpstreamError("上游流中断", status=0, kind="network"), "network"),
    (client.UpstreamError("上游未返回任何数据帧", status=0, kind="bad_response"),
     "bad_response"),
    (OSError("synthetic connection reset"), "stream_interrupted"),
])
def test_interrupted_stream_still_ends_with_terminal_frames(failure, expected_error):
    holder = {}
    chunks = Chunks([{"choices": [{"delta": {"content": "半句"}}]}], failure=failure)

    body = b"".join(gateway._sse_from_chunks(chunks, "m", holder))
    frames = _frames(body)

    # 半截正文照常发出去，不能因为上游断了就把已经生成的内容丢掉
    contents = [choice.get("delta", {}).get("content")
                for frame in frames if isinstance(frame, dict)
                for choice in (frame.get("choices") or [])]
    assert "半句" in contents
    _assert_clean_termination(body, frames)
    # 记账/健康判定必须看到失败，否则坏链路永远记成绿勾
    assert holder["error"] == expected_error
    assert chunks.closed == 0  # 关闭由 _StreamLease 统一负责，这里不越权


def test_zero_chunk_stream_is_not_reported_as_success():
    """SSE 头给了却一帧不出（堵塞期常见）：同样要收尾，不能静默结束。"""
    holder = {}
    body = b"".join(gateway._sse_from_chunks(Chunks(), "m", holder))
    frames = _frames(body)
    # 上游没报错、也没给内容：按 stop 收尾（内容为空是事实，但流必须合法结束）
    assert "stop" in _finishes(frames)
    assert frames[-1] == "[DONE]"


def test_client_guarded_translates_transport_error(monkeypatch):
    """读流时的原生异常 -> `UpstreamError(kind="network")`。"""
    seen = []
    monkeypatch.setattr(client, "note_sentinel",
                        lambda *args, **kwargs: seen.append((args, kwargs)))

    def lines():
        yield b'data: {"choices":[{"delta":{"content":"x"}}]}\n'
        raise ConnectionResetError("synthetic reset")

    with pytest.raises(client.UpstreamError) as caught:
        list(client._guarded(lines(), "cn", 7))
    assert caught.value.kind == "network"
    assert seen and seen[0][1]["detail"].startswith("ConnectionResetError")


def test_client_guarded_does_not_wrap_upstream_errors(monkeypatch):
    """已经是 `UpstreamError` 的原样上抛（不能被二次包装成 network）。"""
    monkeypatch.setattr(client, "note_sentinel", lambda *args, **kwargs: None)
    original = client.UpstreamError("账号已被停用", status=403, kind="auth")

    def lines():
        yield b"\n"
        raise original

    with pytest.raises(client.UpstreamError) as caught:
        list(client._guarded(lines(), "cn", 7))
    assert caught.value is original


def test_congestion_backoff_is_longer_than_edge_jitter(monkeypatch):
    """堵塞档 1.5s 起（不是 0.5s），并且仍然封顶。"""
    monkeypatch.setattr(gateway.random, "uniform", lambda low, high: 0.0)

    congested = [gateway._retry_backoff_seconds(step, "network")
                 for step in (1, 2, 3, 4, 9)]
    edge = [gateway._retry_backoff_seconds(step, "upstream_error")
            for step in (1, 2, 3, 9)]

    assert congested == [1.5, 3.0, 6.0, 6.0, 6.0]
    assert edge == [0.5, 1.0, 2.0, 3.0]
    assert congested[0] > edge[0], "第一次重试就必须比边缘抖动等得更久"


def test_backoff_jitter_stays_within_band(monkeypatch):
    """抖动只用来打散同相位重试，不能把等待放大到离谱或变成 0。"""
    monkeypatch.setattr(gateway.random, "uniform", lambda low, high: high)
    upper = gateway._retry_backoff_seconds(1, "network")
    monkeypatch.setattr(gateway.random, "uniform", lambda low, high: low)
    lower = gateway._retry_backoff_seconds(1, "network")

    assert lower >= 1.0
    assert upper <= gateway.CONGESTION_BACKOFF_MAX_SECONDS * 1.15
    assert upper > lower
