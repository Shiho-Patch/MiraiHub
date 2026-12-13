"""星驰历史折叠切片：`compaction` 作为可选实现接入 `_open_upstream` 的测试。

纯逻辑：不连网、不连库（`admin.db` 只在 import 期建 engine，不连接）。
默认启用预算折叠；显式关闭时合法原生历史不变，仍做发送守卫，绝不走
旧 `services/history.pack`。原生配对/近期尾部/拒绝/回执断言保留。
"""
from __future__ import annotations

import asyncio

import pytest

from admin.platform.xingchi import compaction
from admin.platform.xingchi import gateway
from admin.platform.xingchi.services import history


def message(role: str, text: str) -> dict:
    return {"type": "message", "role": role,
            "content": [{"type": "input_text", "text": text}]}


def call(i: int) -> dict:
    return {"type": "function_call", "call_id": "c%d" % i, "name": "shell",
            "arguments": "{\"cmd\":\"ls %d\"}" % i}


def output(i: int) -> dict:
    return {"type": "function_call_output", "call_id": "c%d" % i,
            "output": "ok %d" % i}


def session(calls: int) -> dict:
    """1 条 user + N 组 (assistant 说明 + call/output)；轮次 = 1 + N。"""
    items = [message("user", "[task] refactor the repo")]
    for i in range(calls):
        items += [message("assistant", "step %d" % i), call(i), output(i)]
    return {"model": "gpt-6.1-sol", "input": items}


def turns(body: dict) -> int:
    return compaction.count_model_turns(body["input"])


@pytest.fixture
def env(monkeypatch):
    """清掉所有 compaction/history 相关环境变量，避免开发机配置影响断言。"""
    for name in (
        "XINGCHI_COMPACT_MODE", "XINGCHI_COMPACT_MODE_FILE",
        "XINGCHI_COMPACT_TURNS", "XINGCHI_COMPACT_TAIL_USERS",
        "XINGCHI_COMPACT_BLOCK_CALLS", "XINGCHI_COMPACT_STEP_TURNS",
        "XINGCHI_COMPACT_TAIL_CALLS", "XINGCHI_COMPACT_TAIL_TURNS",
        "XINGCHI_COMPACT_TAIL_GROUPS", "XINGCHI_COMPACT_DIGEST_CHARS",
        "XINGCHI_COMPACT_LINE_CHARS", "XINGCHI_COMPACT_COUNT_MODE",
        "XINGCHI_HISTORY_PACK", "XINGCHI_HISTORY_BUDGET",
    ):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def fold_env(env, *, target: int, tail: int, block: int = 5) -> None:
    env.setenv("XINGCHI_COMPACT_TURNS", str(target))
    env.setenv("XINGCHI_COMPACT_TAIL_CALLS", str(tail))
    env.setenv("XINGCHI_COMPACT_BLOCK_CALLS", str(block))
    env.setenv("XINGCHI_COMPACT_STEP_TURNS", "0")


def test_fold_lowers_turns_and_keeps_recent_receipts(env):
    fold_env(env, target=20, tail=5)
    body = session(40)
    assert turns(body) == 41

    folded, stats = gateway._compact_fold(body, 20)

    assert stats["folded"] > 0
    assert turns(folded) < turns(body)
    assert turns(folded) <= 20
    # 最近 5 条工具回执仍原生：call+output 成对、顺序不变、对象未被复制/改写
    tail_calls = [item for item in folded["input"]
                  if item.get("type") == "function_call"][-5:]
    tail_outputs = [item for item in folded["input"]
                    if item.get("type") == "function_call_output"][-5:]
    recent_ids = ["c%d" % i for i in range(35, 40)]
    assert [item["call_id"] for item in tail_calls] == recent_ids
    assert [item["call_id"] for item in tail_outputs] == recent_ids
    assert all(a is b for a, b in zip(folded["input"][-15:], body["input"][-15:]))


def test_tool_calls_and_outputs_never_orphaned(env):
    fold_env(env, target=12, tail=3, block=3)
    body = session(30)

    folded, stats = gateway._compact_fold(body, 12)

    assert stats["folded"] > 0
    assert compaction.validate(folded["input"]) == []
    seen: dict[str, int] = {}
    for index, item in enumerate(folded["input"]):
        if item.get("type") == "function_call":
            seen[item["call_id"]] = index
        elif item.get("type") == "function_call_output":
            assert item["call_id"] in seen  # 没有 dangling output
            assert seen[item["call_id"]] < index
    # 折叠前的配对也是完整的：没有哪一半被单独搬进转录
    folded_calls = {item["call_id"] for item in folded["input"]
                    if item.get("type") == "function_call"}
    folded_outputs = {item["call_id"] for item in folded["input"]
                      if item.get("type") == "function_call_output"}
    assert folded_calls == folded_outputs


def test_blocked_instead_of_sacrificing_recent_receipts(env):
    # tail 覆盖全部回执：硬限 10 下无论怎么折都进不去 → blocked，而不是把最近回执转文本
    fold_env(env, target=5, tail=70)
    body = session(30)

    folded, stats = gateway._compact_fold(body, 5, hard_limit=10)

    assert folded is body
    assert stats["blocked_reason"] == "protected_turns_exceed_limit"
    assert stats["folded"] == 0
    assert stats["after"] == stats["before"] == 31
    assert [item for item in folded["input"] if item.get("call_id")] == [
        item for item in body["input"] if item.get("call_id")]


def test_switch_off_keeps_native_history_and_never_uses_legacy_pack(env, monkeypatch):
    env.setenv("XINGCHI_COMPACT_MODE", "off")
    body = session(40)
    seen: list[dict] = []
    monkeypatch.setattr(history, "pack",
                        lambda value, *a, **k: seen.append(value) or pytest.fail("lossy legacy path"))

    def boom(*_a, **_k):
        raise AssertionError("开关关闭时不得调用 compaction.fold_items")

    monkeypatch.setattr(gateway.compaction, "fold_items", boom)
    sentinel = object()
    opened: list[tuple] = []
    monkeypatch.setattr(gateway.client, "open_stream",
                        lambda *args, **kwargs: opened.append(args) or sentinel)

    resp, sent_body = asyncio.run(gateway._open_upstream("key-1", body))

    assert resp is sentinel
    assert sent_body is body
    assert seen == []
    assert opened == [("/v1/responses", body, "key-1")]


def test_run_pressure_can_reduce_protected_tail_after_primary_fold_fails(env, monkeypatch):
    # The configured tail is a preference for this oversized shape; the
    # bounded run-pressure matrix may reduce it while keeping a reversible fold.
    fold_env(env, target=5, tail=1000)
    body = session(120)
    opened: list[tuple] = []
    monkeypatch.setattr(gateway.client, "open_stream",
                        lambda *args, **kwargs: opened.append(args))

    response, sent = asyncio.run(gateway._open_upstream("key-1", body))
    assert response is None and len(opened) == 1
    sent_body = {"input": sent["input"]}
    assert turns(sent_body) <= 100
    assert turns(sent_body) < turns(body)


def test_compaction_header_includes_default_and_positive_turns_modes(env):
    fold_env(env, target=20, tail=5)
    body = session(40)
    folded, _stats = gateway._compact_fold(body, 20)

    env.delenv("XINGCHI_COMPACT_TURNS", raising=False)
    expected = {"X-Xingchi-Compaction": "%d/%d" % (turns(folded), turns(body))}
    assert gateway._compaction_response_header(body, folded) == expected

    env.setenv("XINGCHI_COMPACT_TURNS", "20")
    assert gateway._compaction_response_header(body, folded) == expected

    env.setenv("XINGCHI_COMPACT_MODE", "off")
    env.delenv("XINGCHI_COMPACT_TURNS", raising=False)
    assert gateway._compaction_response_header(body, folded) == {}
