"""Keep mobile SSE readers alive and finish settlement before terminal events."""
import asyncio
import json
import re

import anyio
from starlette.responses import Response, StreamingResponse

from admin.observability import request_metrics

_boundary = re.compile(rb'\r?\n\r?\n')
HEARTBEAT_INTERVAL = 5
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_TERMINAL_FRAMES = 16


class MobileResponse(Response):
    """Watch disconnects during preflight and keep slow first tokens alive.

    Preflight may still return an HTTP error before the first heartbeat. Once
    bytes have been sent, failures must use the protocol's SSE error event.
    """
    def __init__(self, source, prepare):
        super().__init__()
        self.source = source
        self.prepare = prepare

    async def __call__(self, scope, receive, send):
        stream = events(self.source, interval=HEARTBEAT_INTERVAL)
        response = None

        async def run():
            nonlocal response
            try:
                response = await self.prepare(stream)
                if isinstance(response, StreamingResponse):
                    # This outer task group already owns disconnect monitoring,
                    # including the wait before any response headers are sent.
                    await response.stream_response(send)
                else:
                    await response(scope, receive, send)
            finally:
                with anyio.CancelScope(shield=True):
                    try:
                        if isinstance(response, StreamingResponse):
                            await response.body_iterator.aclose()
                    finally:
                        await stream.aclose()

        async with anyio.create_task_group() as group:
            async def produce():
                await run()
                group.cancel_scope.cancel()
            group.start_soon(produce)
            while True:
                if (await receive())['type'] == 'http.disconnect':
                    group.cancel_scope.cancel()
                    break


def _event(frame):
    event, data = '', []
    for line in frame.decode('utf-8', errors='replace').splitlines():
        if line.startswith('event:'):
            event = line[6:].strip()
        elif line.startswith('data:'):
            data.append(line[5:].lstrip())
    text = '\n'.join(data)
    if text == '[DONE]':
        return True, False
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return False, False
    if not isinstance(obj, dict):
        return False, False
    kind = event or obj.get('type', '')
    error = bool(obj.get('error')) or kind in ('error', 'response.failed')
    if error:
        request_metrics.mark_stream_error()
    terminal = error or kind in ('message_stop', 'response.completed', 'response.failed', 'response.incomplete')
    delta = obj.get('delta')
    meaningful = isinstance(delta, str) and bool(delta)
    if isinstance(delta, dict):
        meaningful = any(delta.get(k) for k in ('text', 'thinking', 'partial_json'))
    for choice in obj.get('choices') or []:
        if isinstance(choice, dict):
            delta = choice.get('delta') or {}
            if isinstance(delta, dict):
                meaningful = meaningful or any(delta.get(k) for k in ('content', 'reasoning_content', 'reasoning', 'tool_calls'))
    return terminal, meaningful


async def events(source, interval=5):
    """Send complete frames and heartbeats; drain settlement before termination.

    ## 为什么用「字节缓冲 + 消费游标」而不是 `buffer = buffer[boundary.end():]`

    一个 2 MiB 的响应帧（长回答的单帧 / 带图片的 tool 结果）按 4 KiB 分片到达
    时，旧写法每来一片都要从缓冲区**开头**重新正则搜索一遍，并且用切片复制
    剩余字节 —— 512 片 × 平均 1 MiB ≈ 500 MB 的内存搬运，实测 12.9 秒。

    现在：
      * `bytearray` 原地 `+=`，拼接不再每次复制整块；
      * 搜索游标 `start` 只向前推进，一整块里的所有帧一次扫完（O(n)）；
      * 前缀压缩在「这一块处理完」时做一次 `del buffer[:start]`，
        而不是每帧复制一次尾巴。

    分帧结果与旧实现逐字节一致（`tests/test_mobile_stream_framing.py` 钉住）。
    """
    pending, buffer, terminal = None, bytearray(), []
    terminal_bytes = 0
    start = 0                      # 已产出的前缀长度：下一帧从这里开始
    scan = 0                       # 已确认「不含分隔符」的位置：搜索从这里开始
    try:
        while True:
            if pending is None:
                pending = asyncio.create_task(source.__anext__())
            ready, _ = await asyncio.wait({pending}, timeout=interval)
            if not ready:
                yield b': keep-alive\n\n'
                continue
            task, pending = pending, None
            try:
                chunk = task.result()
            except StopAsyncIteration:
                break
            buffer += chunk if isinstance(chunk, (bytes, bytearray)) else chunk.encode('utf-8')
            while True:
                boundary = _boundary.search(buffer, scan)
                if boundary is None:
                    if len(buffer) - start > MAX_FRAME_BYTES:
                        raise ValueError('SSE frame exceeds size limit')
                    # 这一块里没有完整分隔符：记住已经扫到哪儿，下一片从
                    # 这里继续 —— 留 3 字节重叠，分隔符可能正好跨在两片之间。
                    scan = max(start, len(buffer) - 3)
                    break
                end = boundary.end()
                if end - start > MAX_FRAME_BYTES:
                    raise ValueError('SSE frame exceeds size limit')
                frame = bytes(buffer[start:end])
                start = scan = end
                ended, meaningful = _event(frame)
                if meaningful:
                    request_metrics.mark_first_delta()
                if ended:
                    terminal_bytes += len(frame)
                    if len(terminal) >= MAX_TERMINAL_FRAMES or terminal_bytes > MAX_FRAME_BYTES:
                        raise ValueError('Too many SSE terminal frames')
                    terminal.append(frame)
                else:
                    yield frame
            if start:
                # 这一块处理完了：把已产出的前缀一次性丢掉（一次 memmove，
                # 而不是每帧复制一次剩余缓冲区）。
                del buffer[:start]
                scan = max(0, scan - start)
                start = 0
        if buffer:
            yield bytes(buffer)
        for frame in terminal:
            request_metrics.mark_terminal()
            yield frame
    finally:
        # StreamingResponse uses level cancellation on disconnect. Shield
        # producer cleanup so the next request can reuse its slots and session.
        with anyio.CancelScope(shield=True):
            try:
                if pending is not None:
                    pending.cancel()
                    try:
                        await pending
                    except (asyncio.CancelledError, StopAsyncIteration):
                        pass
            finally:
                await source.aclose()
