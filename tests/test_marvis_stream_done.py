# -*- coding: utf-8 -*-
"""Marvis SSE 流尾 `[DONE]` 兜底回归（2026-12-25）。

部分上游后端只发 `finish_reason` 帧、不发 `data: [DONE]`。网关之前只在
`finish` 与 `done` 都没有时补 `_terminal_frame()`（它自带 `[DONE]`），
因此「有 finish、没 [DONE]」的流会直接结束；依赖 `[DONE]` 判定正常收尾的
OpenAI 兼容客户端可能把这种流当成异常。这里补一帧 `[DONE]`，同时保证
上游已经带 `[DONE]`、以及缺终止帧走兜底时都不会重复。

运行：python -B -m unittest discover -s tests -p test_marvis_stream_done.py
"""
import asyncio
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from admin.platform.marvis import gateway as gw  # noqa: E402


class _Client:
    host = "127.0.0.1"


class _Req:
    headers = {}
    query_params = {}
    client = _Client()

    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload

    async def stream(self):
        yield json.dumps(self._payload).encode()


class _Account:
    id = 1
    uid = "u1"


class _ScriptedResp:
    def __init__(self, frames):
        self.frames = list(frames)
        self.closed = False

    def read1(self, _n=-1):
        return self.frames.pop(0) if self.frames else b""

    def read(self, n=-1):
        return self.read1(n)

    def close(self):
        self.closed = True


async def _bill(*args, **kwargs):
    return None


FINISH_FRAME = (b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n')
CONTENT_FRAME = (b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')
DONE_FRAME = b"data: [DONE]\n\n"


class StreamDoneSentinelTests(unittest.TestCase):
    def _collect(self, frames):
        response = _ScriptedResp(frames)
        original = (gw._validate_model, gw._prepare_body, gw._acquire,
                    gw._bill_async, gw.shared.note_success, gw.shared.release)
        gw._validate_model = lambda body: "main-auto"
        gw._prepare_body = lambda body, slot: dict(body)
        gw._acquire = lambda request, body, realm, *, stream: (
            object(), response, _Account(), 0.0)
        gw._bill_async = _bill
        gw.shared.note_success = lambda account: None
        gw.shared.release = lambda account: None
        try:
            async def run():
                result = await gw.chat_completions(_Req({
                    "model": "deepseek-v4.1-flash", "stream": True,
                    "messages": [{"role": "user", "content": "hi"}]}))
                return [piece async for piece in result.body_iterator]

            return b"".join(asyncio.run(run()))
        finally:
            (gw._validate_model, gw._prepare_body, gw._acquire,
             gw._bill_async, gw.shared.note_success, gw.shared.release) = original

    def test_finish_without_done_gets_done_sentinel(self):
        joined = self._collect([CONTENT_FRAME, FINISH_FRAME, b""])
        self.assertIn(b'"content":"hi"', joined)
        self.assertEqual(joined.count(b"data: [DONE]"), 1)
        self.assertTrue(joined.rstrip().endswith(b"data: [DONE]"))
        self.assertNotIn(b"stream_broken", joined)

    def test_upstream_done_is_not_duplicated(self):
        joined = self._collect([CONTENT_FRAME, FINISH_FRAME, DONE_FRAME, b""])
        self.assertEqual(joined.count(b"data: [DONE]"), 1)
        self.assertTrue(joined.rstrip().endswith(b"data: [DONE]"))

    def test_missing_finish_still_uses_terminal_frame_once(self):
        joined = self._collect([CONTENT_FRAME, b""])
        self.assertEqual(joined.count(b"data: [DONE]"), 1)
        self.assertTrue(joined.rstrip().endswith(b"data: [DONE]"))


if __name__ == "__main__":
    unittest.main()
