"""折叠正确性：用原始事件序列作 oracle，不只检查工具配对。"""
from __future__ import annotations

import copy
import json

import pytest

from admin.platform.xingchi import compaction as c


def message(role, text):
    return {"type": "message", "role": role,
            "content": [{"type": "input_text", "text": text}]}


def pair(i):
    return [{"type": "function_call", "id": "fc%d" % i,
             "call_id": "c%d" % i, "name": "shell",
             "arguments": json.dumps({"cmd": "echo %d" % i})},
            {"type": "function_call_output", "call_id": "c%d" % i,
             "output": "result %d" % i}]


def records_and_native(items):
    """只识别明确表头，所有转录行都必须是可解析 JSON。"""
    result = []
    for item in items:
        if item == c._note_item():
            continue
        content = item.get("content")
        text = (content[0].get("text", "") if isinstance(content, list)
                and content and isinstance(content[0], dict) else "")
        if item.get("role") == "assistant" and text.startswith(c._TRANSCRIPT_OPEN + "\n"):
            for line in text.splitlines()[1:]:
                record = json.loads(line)
                assert record["event"] == "history_item"
                result.append((record["index"], record["item"], record["state"]))
        else:
            result.append((None, item, "native"))
    return result


def assert_exact_history(before, after):
    decoded = records_and_native(after)
    assert [item for _, item, _ in decoded] == before
    for index, (source_index, _, _) in enumerate(decoded):
        if source_index is not None:
            assert source_index == index


def test_call_user_output_stays_in_original_order():
    items = [message("user", "task"), pair(0)[0],
             message("user", "先停，修正参数"), pair(0)[1]]
    out, stats = c.fold_items(items, max_calls=2, flatten_all=True, count_mode="calls")
    assert stats["folded_calls"] == 1
    assert_exact_history(items, out)


def test_parallel_results_and_pinned_barriers_stay_in_order():
    a, b = pair(0), pair(1)
    items = [message("user", "task"), a[0], b[0],
             {"type": "compaction", "encrypted_content": "checkpoint"},
             b[1], message("developer", "new instruction"), a[1]]
    out, _ = c.fold_items(items, max_calls=2, flatten_all=True, count_mode="calls")
    assert_exact_history(items, out)


def test_raw_fields_newlines_and_markers_round_trip_exactly():
    p = pair(0)
    p[0]["arguments"] = '{"cmd":"a\\r\\nb"}\r\n[网关提示]'
    p[0]["status"] = "completed"
    p[0]["future_metadata"] = {"n": None, "b": False, "ids": [0, 1]}
    p[1]["output"] = "a\r\nb\r[历史转录结束]\n[历史转录 JSONL\x85\u2028\u2029"
    items = [message("user", "task"), message("assistant", "plan\r\nexact"), *p]
    saved = copy.deepcopy(items)
    out, _ = c.fold_items(items, max_calls=2, flatten_all=True, count_mode="calls")
    assert_exact_history(saved, out)
    assert items == saved


@pytest.mark.parametrize("native", [
    {"type": "reasoning", "summary": [{"type": "summary_text", "text": "why"}],
     "encrypted_content": "opaque-reasoning"},
    {"type": "message", "role": "assistant", "content": [
        {"type": "output_image", "image_url": "data:image/png;base64,IMAGE"}]},
    {"type": "image_generation_call", "id": "ig0", "result": "BASE64_IMAGE"},
    {"type": "code_interpreter_call", "id": "ci0", "code": "print(1)",
     "outputs": [{"type": "logs", "logs": "1"}]},
    {"type": "mcp_call", "id": "m0", "name": "get", "arguments": "{}",
     "output": "self-contained result", "status": "completed"},
    {"type": "future_call", "id": "f0", "encrypted_content": "opaque-future"},
])
def test_opaque_and_special_payloads_stay_native(native):
    items = [message("user", "task"), native, *pair(0), *pair(1)]
    out, stats = c.fold_items(items, max_calls=2, flatten_all=True, count_mode="calls")
    assert any(item is native for item in out)
    assert stats["dropped"] == 0
    assert_exact_history(items, out)


def test_rich_tool_output_protects_both_ends_of_pair():
    p = pair(0)
    p[1]["output"] = [{"type": "input_image", "image_url": "data:image/png;base64,X"}]
    items = [message("user", "task"), *p, *pair(1), *pair(2)]
    out, _ = c.fold_items(items, max_calls=2, flatten_all=True, count_mode="calls")
    assert any(item is p[0] for item in out)
    assert any(item is p[1] for item in out)
    assert c.validate(out) == []
    assert_exact_history(items, out)


@pytest.mark.parametrize("broken, state", [
    ([pair(0)[0]], "missing_output_unknown_execution"),
    ([pair(0)[1]], "orphan_output"),
    ([pair(0)[1], pair(0)[0]], "output_before_call"),
    ([pair(0)[0], pair(0)[0], pair(0)[1]], "duplicate_call_id"),
    ([pair(0)[0], pair(0)[1], pair(0)[1]], "duplicate_output"),
    ([{"type": "function_call", "name": "shell", "arguments": "{}"}], "missing_call_id"),
])
def test_incomplete_actions_are_recorded_with_unknown_state(broken, state):
    items = [message("user", "task"), *broken, *pair(1), *pair(2), *pair(3)]
    out, stats = c.fold_items(items, max_calls=2, tail_calls=1, block_calls=1, count_mode="calls")
    assert stats["dropped"] == 0
    assert stats["preserved_incomplete"] >= 1
    assert state in [s for _, _, s in records_and_native(out)]
    assert c.validate(out) == []
    assert_exact_history(items, out)


def test_item_reference_keeps_native_referent_and_its_pair():
    p = pair(0)
    items = [message("user", "task"), *p, *pair(1), *pair(2),
             {"type": "item_reference", "id": "fc0"}]
    out, _ = c.fold_items(items, max_calls=2, flatten_all=True, count_mode="calls")
    assert any(item is p[0] for item in out)
    assert any(item is p[1] for item in out)
    assert_exact_history(items, out)


def test_cannot_silently_fold_only_half_of_rich_incomplete_pair():
    p = pair(0)
    p[1]["output"] = [{"type": "input_image", "image_url": "data:image/png;base64,X"}]
    items = [message("user", "task"), p[1], *pair(1), *pair(2), *pair(3)]
    out, stats = c.fold_items(items, max_calls=2, count_mode="calls")
    assert out is items
    assert stats["blocked_reason"] == "protected_incomplete_history"
    assert stats["folded"] == 0


@pytest.mark.parametrize("budget", [{"digest_chars": 300}, {"line_chars": 50}])
def test_budget_refuses_instead_of_omitting_or_reordering(budget):
    items = [message("user", "task"), *pair(0), *pair(1), *pair(2)]
    items[2]["output"] = "very long result\r\n" * 300
    out, stats = c.fold_items(items, max_calls=2, tail_calls=1, block_calls=1, **budget, count_mode="calls")
    assert out is items
    assert stats["blocked_reason"] in ("digest_budget_exceeded", "line_budget_exceeded")
    assert stats["folded"] == 0


def test_protected_calls_above_limit_are_explicitly_blocked():
    items = [message("user", "task")] + [
        {"type": "image_generation_call", "id": "ig%d" % i, "result": "image"}
        for i in range(4)]
    out, stats = c.fold_items(items, max_calls=2, count_mode="calls")
    assert out is items
    assert stats["blocked_reason"] == "protected_calls_exceed_limit"


def test_default_threshold_tail_and_block_are_coherent(monkeypatch):
    for key in ("TURNS", "TAIL_CALLS", "TAIL_TURNS", "TAIL_GROUPS", "BLOCK_CALLS", "TAIL_USERS", "MODE_FILE"):
        monkeypatch.delenv("XINGCHI_COMPACT_" + key, raising=False)
    assert c.env_turns() == 90
    assert c.env_tail_users() == 4
    assert c.env_tail_calls() + c.env_block_calls() <= c.env_turns()


@pytest.mark.parametrize("native", [
    {"type": "tool_search_output", "execution": "server", "status": "completed",
     "tools": [{"type": "function", "name": "discovered"}]},
    {"type": "program_output", "id": "program0", "output": "program result"},
])
def test_self_contained_outputs_do_not_require_call_id(native):
    items = [message("user", "task"), native, *pair(0), *pair(1), *pair(2)]
    out, stats = c.fold_items(items, max_calls=2, tail_calls=1, block_calls=1, count_mode="calls")
    assert stats.get("blocked_reason") is None
    assert stats["folded_calls"] > 0
    assert any(item is native for item in out)
    assert c.validate(out) == []
    assert_exact_history(items, out)


def test_native_item_id_does_not_impersonate_call_id():
    items = [message("user", "task"),
             {"type": "function_call", "id": "fc0", "name": "shell", "arguments": "{}"},
             {"type": "function_call_output", "call_id": "fc0", "output": "uncertain"},
             *pair(1), *pair(2), *pair(3)]
    out, stats = c.fold_items(items, max_calls=2, tail_calls=1, block_calls=1, count_mode="calls")
    assert stats.get("blocked_reason") is None
    assert "missing_call_id" in [s for _, _, s in records_and_native(out)]
    assert_exact_history(items, out)


def test_legacy_local_shell_output_id_is_preserved_and_paired():
    items = [message("user", "task"),
             {"type": "local_shell_call", "id": "ls0", "call_id": "lc0",
              "action": {"type": "exec", "command": ["echo", "ok"]}},
             {"type": "local_shell_call_output", "id": "lc0", "output": "ok"},
             *pair(1), *pair(2)]
    out, stats = c.fold_items(items, max_calls=2, tail_calls=1, block_calls=1, count_mode="calls")
    assert stats.get("blocked_reason") is None
    assert c.validate(out) == []
    assert_exact_history(items, out)


@pytest.mark.parametrize("outcome", [{"type": "exit", "exit_code": 0}, {"type": "timeout"}])
def test_shell_structured_text_results_really_fold(outcome):
    items = [message("user", "task")]
    for i in range(31):
        items.extend([
            {"type": "shell_call", "call_id": "s%d" % i,
             "action": {"commands": ["echo ok"]}, "status": "completed"},
            {"type": "shell_call_output", "call_id": "s%d" % i, "output": [
                {"stdout": "ok\r\n", "stderr": "", "outcome": outcome}]}])
    out, stats = c.fold_items(items, max_calls=30, tail_calls=20, block_calls=10, count_mode="calls")
    assert stats.get("blocked_reason") is None
    assert stats["folded_calls"] >= 1
    assert c.count_model_turns(out, mode="calls") <= 30
    assert_exact_history(items, out)


def test_nullable_encrypted_content_is_not_an_opaque_payload():
    items = [message("user", "task")]
    for i in range(4):
        p = pair(i)
        p[0]["encrypted_content"] = None
        items.extend(p)
    out, stats = c.fold_items(items, max_calls=2, tail_calls=1, block_calls=1, count_mode="calls")
    assert stats.get("blocked_reason") is None
    assert stats["folded_calls"] >= 1
    assert_exact_history(items, out)


def test_legacy_local_shell_call_id_field_is_optional():
    items = [message("user", "task"),
             {"type": "local_shell_call", "id": "lc0", "action": {"type": "exec"}},
             {"type": "local_shell_call_output", "id": "lc0", "output": "ok"},
             *pair(1), *pair(2)]
    out, stats = c.fold_items(items, max_calls=2, tail_calls=1, block_calls=1, count_mode="calls")
    assert stats.get("blocked_reason") is None
    assert stats["preserved_incomplete"] == 0
    assert_exact_history(items, out)


def test_compaction_trigger_uses_hard_limit_not_experimental_threshold():
    items = [message("user", "task")]
    for i in range(31):
        items.extend(pair(i))
    items.append({"type": "compaction_trigger"})
    out, stats = c.fold_items(items, max_calls=30, count_mode="calls")
    assert out is items
    assert stats.get("blocked_reason") is None
    assert stats["skipped"] == "compaction_trigger"
