"""星驰的「服务端会话状态」垫片：`previous_response_id` 的本地还原。

## 为什么需要（2026-12-08 线上）

星驰的 `/v1/responses` **没有服务端会话状态**（`previous_response_id` 直接回
`previous_response_id is not available for this user`），所以网关从第一天就
要求客户端每轮全量重放历史；带 `previous_response_id` 的请求被硬拒 422
`stateful_history_unsupported`。

问题是**客户端会自己切到有状态模式**：Codex 这类 agent 在长会话里会只发
「这一轮新增的一条消息 + previous_response_id」，把历史交给服务端。于是：

  · 客户端：发的 body 只有 1 条 message（实测 32 字符）；
  · 网关：看到 `previous_response_id` → 422，2 毫秒返回；
  · 用户：每条请求都被秒拒，界面上一句「用不了」，日志里 ev=0。

## 这一层做什么

网关自己记「每个 response id 当时发出去的完整 input + 上游回来的 output」，
下一轮把 `previous_response_id` 还原成完整历史再发给上游。对客户端来说，
它以为服务端有状态；对上游来说，它收到的永远是一次无状态的全量请求。

**找不到就明说**：进程重启或超出容量后，回一个 400 让客户端重发全量历史，
而不是拼一个半截对话糊弄过去 —— 半截对话会让模型在错误的上下文里继续干活，
比报错难查得多。

## 容量

只在内存里，按 TTL + 条数 + 单条体积三重上限淘汰。历史本来就是**可重建**的
（客户端还留着完整 transcript），丢一个 id 的代价只是让对方重发一次。
"""
from __future__ import annotations

import logging
import copy
import threading
import time

logger = logging.getLogger("admin.platform.xingchi.stateful")

#: 单个 id 记住多久。比一次 agent 任务长得多，又不至于把一天的上下文全留内存。
TTL_SECONDS = 2 * 3600.0
#: 最多同时记住多少个 response id。
MAX_ENTRIES = 128
#: 单条历史（序列化后字符数）上限；超过就不记，宁可让客户端重发。
MAX_ENTRY_CHARS = 4 * 1024 * 1024

_ENTRIES: dict[tuple[str, str], tuple[float, tuple]] = {}
_LOCK = threading.Lock()
_HITS = {"hit": 0, "miss": 0, "stored": 0, "dropped": 0}


def _size_of(items: tuple) -> int:
    """粗估历史体积（只看字符串与容器，不做真序列化）。"""
    total = 0
    stack = list(items)
    while stack:
        value = stack.pop()
        if isinstance(value, str):
            total += len(value)
        elif isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, (list, tuple)):
            stack.extend(value)
        if total > MAX_ENTRY_CHARS:
            return total
    return total


def _prune(now: float) -> None:
    expired = [key for key, (at, _) in _ENTRIES.items() if now - at > TTL_SECONDS]
    for key in expired:
        _ENTRIES.pop(key, None)
    if len(_ENTRIES) <= MAX_ENTRIES:
        return
    # 旧的先走：会话是「越新越会被接着用」的访问模式。
    for key, _ in sorted(_ENTRIES.items(), key=lambda kv: kv[1][0])[:len(_ENTRIES) - MAX_ENTRIES]:
        _ENTRIES.pop(key, None)


def remember(response_id: str, input_items, output_items=None, *, owner: str = "") -> bool:
    """记一次「这个 response id 之后的历史」。返回是否真的记下。

    `input_items` 是**这一次发给上游的完整 input**，`output_items` 是上游回的
    `response.output`。两者拼起来就是下一轮要的前缀。
    """
    if not isinstance(response_id, str) or not response_id.strip():
        return False
    if not isinstance(input_items, (list, tuple)):
        return False
    merged = list(input_items)
    if isinstance(output_items, (list, tuple)):
        merged.extend(output_items)
    if not merged:
        return False
    snapshot = tuple(merged)
    if _size_of(snapshot) > MAX_ENTRY_CHARS:
        with _LOCK:
            _HITS["dropped"] += 1
        logger.warning("星驰状态垫片：历史过大（>%d 字符），不缓存 id=%s",
                       MAX_ENTRY_CHARS, response_id)
        return False
    snapshot = copy.deepcopy(snapshot)
    now = time.time()
    with _LOCK:
        _ENTRIES[(owner, response_id)] = (now, snapshot)
        _HITS["stored"] += 1
        _prune(now)
    return True


def recall(response_id: str, *, owner: str = ""):
    """按 id 取回完整历史；取不到返回 None（**过期也算取不到**）。"""
    if not isinstance(response_id, str) or not response_id.strip():
        return None
    now = time.time()
    cache_key = (owner, response_id)
    with _LOCK:
        entry = _ENTRIES.get(cache_key)
        if entry is None:
            _HITS["miss"] += 1
            return None
        at, items = entry
        if now - at > TTL_SECONDS:
            _ENTRIES.pop(cache_key, None)
            _HITS["miss"] += 1
            return None
        _ENTRIES[cache_key] = (now, items)   # 续命：正在用的会话不该被淘汰
        _HITS["hit"] += 1
        return copy.deepcopy(list(items))


def stats() -> dict:
    with _LOCK:
        return {"entries": len(_ENTRIES), **_HITS}


def reset() -> None:
    """测试用：清空所有记录。"""
    with _LOCK:
        _ENTRIES.clear()
        for key in _HITS:
            _HITS[key] = 0
