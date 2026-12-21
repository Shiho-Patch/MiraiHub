"""Incremental SSE frame splitting without O(n^2) tail copies.

## 为什么单独一个模块

`admin/routers/agent.py` 的流式循环原来是：

    while '\\n\\n' in buffer:
        event, buffer = buffer.split('\\n\\n', 1)   # 每次复制剩余尾巴
        chunks.append(event + '\\n\\n')

一次工具调用密集的回答可能在**一块里**带回几千个 SSE 帧，于是每一帧都要
复制剩下的一整段缓冲区：8000 帧 ≈ 数 GB 的字符串拷贝（实测 59.7 ms，
而且帧越多越慢，是平方增长）。上游一旦把响应攒成一大块再发，事件循环就
被按在那里做纯拷贝。

现在用「扫描游标 + 一次切片」：

    idx = text.find('\\n\\n', start)   # 只向前找
    frames.append(text[start:idx + 2])
    start = idx + 2

整块只扫一遍（`find` 是 C 层实现），每帧复制的是**帧本身**而不是剩余缓冲区；
余下未成帧的尾巴原样留给下一次 `feed()`。

## 语义

与旧循环逐字节一致（`tests/test_sse_frames.py` 钉住）：

* 分隔符只认 `\\n\\n`（agent 对话的上游就是这种格式）；
* 产出的帧**带**结尾的 `\\n\\n`，与 `event + '\\n\\n'` 相同；
* `flush()` 只在尾巴里有非空白内容时补一个 `\\n\\n`（旧代码的 `buffer.strip()` 判断）。
"""
from __future__ import annotations


class FrameBuffer:
    """把任意切分的文本块拼成完整的 SSE 帧。"""

    __slots__ = ("_pending",)

    def __init__(self) -> None:
        self._pending = ""

    @property
    def pending(self) -> str:
        """还没成帧的尾巴（只读，测试与观测用）。"""
        return self._pending

    def feed(self, chunk: str) -> list[str]:
        """吃进一个文本块，返回其中所有完整帧（各自带结尾 `\\n\\n`）。"""
        if not chunk:
            return []
        text = self._pending + chunk if self._pending else chunk
        frames: list[str] = []
        start = 0
        while True:
            idx = text.find("\n\n", start)
            if idx < 0:
                break
            frames.append(text[start:idx + 2])
            start = idx + 2
        self._pending = text[start:] if start else text
        return frames

    def flush(self) -> str:
        """流结束时把尾巴交出来；纯空白尾巴丢弃（与旧实现一致）。"""
        tail = self._pending
        self._pending = ""
        return tail + "\n\n" if tail.strip() else ""
