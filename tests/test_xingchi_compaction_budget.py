"""New conversation-budget contract. Pure synthetic data; no application or DB import."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SOURCE = Path(__file__).parents[1] / "admin/platform/xingchi/compaction.py"
spec = importlib.util.spec_from_file_location("xingchi_budget_pure", SOURCE)
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


@pytest.fixture(autouse=True)
def isolated_policy(monkeypatch):
    for key in ("MODE_FILE", "MODE", "TURNS", "TAIL_USERS", "COUNT_MODE", "TAIL_CALLS",
                "TAIL_TURNS", "TAIL_GROUPS", "BLOCK_CALLS", "STEP_TURNS",
                "DIGEST_CHARS", "LINE_CHARS"):
        monkeypatch.delenv("XINGCHI_COMPACT_" + key, raising=False)


def message(role, text):
    return {"type": "message", "role": role,
            "content": [{"type": "output_text" if role == "assistant" else "input_text", "text": text}]}


def pair(i, *, rich=False):
    return [{"type": "custom_tool_call", "call_id": "s%d" % i,
             "name": "synthetic", "input": "{\"index\":%d}" % i},
            {"type": "custom_tool_call_output", "call_id": "s%d" % i,
             "output": ([{"type": "input_image", "image_url": "data:image/png;base64,U1lOVEg="}]
                        if rich else "result-%d\r\nNEL\u0085LS\u2028PS\u2029" % i)}]


def agent(i, *, encrypted=False):
    return {"type": "agent_message", "id": "a%d" % i, "author": "synthetic-author",
            "recipient": "synthetic-recipient", "content":
            ([{"type": "encrypted_content", "encrypted_content": "SYNTHETIC-OPAQUE-%d" % i}]
             if encrypted else [{"type": "input_text", "text": "agent-%d" % i}])}


def assert_exact(source, output):
    """Reconstruct only new envelopes; existing native objects remain native."""
    originals = {id(item) for item in source}
    restored = []
    for item in output:
        if id(item) in originals:
            restored.append(item)
        elif item == c._note_item():
            continue
        else:
            assert c.is_gateway_transcript(item)
            assert item["role"] == "assistant" and item["content"][0]["type"] == "output_text"
            for line in item["content"][0]["text"].split("\n")[1:]:
                row = json.loads(line)
                assert row["index"] == len(restored)
                assert row["item"] == source[row["index"]]
                restored.append(row["item"])
    assert restored == source


def fold(items, target=90, **kwargs):
    kwargs.setdefault("step_turns", 0)  # legacy contract tests; step mode has dedicated cases below
    out, stats = c.fold_items(items, max_calls=target, tail_calls=20, block_calls=10, **kwargs)
    assert not stats.get("blocked_reason"), stats
    assert stats["after"] == c.count_model_turns(out, mode="turns")
    assert stats["tool_calls_before"] == c.count_tool_calls(items)
    assert stats["tool_calls_after"] == c.count_tool_calls(out)
    assert stats["dropped"] == stats["dropped_calls"] == 0
    assert_exact(items, out)
    return out, stats


def step_history(total, calls, *, users=1, rich_calls=False):
    items = [message("user", "first")]
    for i in range(calls):
        items.extend(pair(i, rich=rich_calls))
    for i in range(total - calls - 1):
        items.append(agent(i))
    if users > 1:
        for i in range(users - 1):
            items.append(message("user", "tail-user-%d" % i))
    return items


def step_records(items):
    records = []
    for item in items:
        if c.is_gateway_transcript(item):
            lines = item["content"][0]["text"].split("\n")[1:]
            records.extend(json.loads(line) for line in lines)
    return records


def step_body(items):
    return json.dumps({"input": items, "prompt_cache_key": "synthetic-session"},
                      ensure_ascii=False, separators=(",", ":"))


def test_step_turn_frontier_handles_91_turns_64_calls_and_hard_boundary():
    source91 = step_history(91, 64)
    source99 = step_history(99, 64)
    source100 = step_history(100, 64)
    out91, stats91 = c.fold_items(source91, max_calls=90, tail_calls=65,
                                  block_calls=25, step_turns=25)
    out99, stats99 = c.fold_items(source99, max_calls=90, tail_calls=65,
                                  block_calls=25, step_turns=25)
    out100, stats100 = c.fold_items(source100, max_calls=90, tail_calls=65,
                                    block_calls=25, step_turns=25)
    assert out91 is source91 and stats91["step_quota"] == 0
    assert stats91["target_unmet"] is True
    assert out99 is source99 and stats99["step_quota"] == 0
    assert stats100["step_quota"] == 25 and stats100["after"] == 75
    assert len(step_records(out100)) == 25
    assert source100[0] in out100
    assert all(call in out100 for i in range(64) for call in pair(i)[:1])


def test_step_turn_frontier_closes_call_output_dependency_after_interleaved_user():
    source = step_history(99, 64)
    call, output = pair(64)
    interleaved_user = message("user", "correction between call and receipt")
    source.extend([call, interleaved_user, output])
    out, stats = c.fold_items(source, max_calls=90, tail_calls=65, step_turns=25)
    assert stats["step_quota"] == 25 and stats["after"] == 76
    assert call in out and interleaved_user in out and output in out
    assert c.validate(out) == []


def test_step_turn_bucket_keeps_exact_folded_prefix_through_append_and_jumps_once():
    outputs = {}
    for total in (100, 101, 124, 125, 126):
        source = step_history(total, 64)
        outputs[total], stats = c.fold_items(source, max_calls=90, tail_calls=65,
                                             block_calls=25, step_turns=25)
        assert not stats.get("blocked_reason"), stats
    assert [record["item"] for record in step_records(outputs[100])] == [
        record["item"] for record in step_records(outputs[101])]
    assert [record["item"] for record in step_records(outputs[100])] == [
        record["item"] for record in step_records(outputs[124])]
    assert outputs[101][:len(outputs[100])] == outputs[100]
    assert outputs[124][:len(outputs[100])] == outputs[100]
    body100, body101 = step_body(outputs[100]), step_body(outputs[101])
    assert body101.startswith(body100[:-len('],"prompt_cache_key":"synthetic-session"}')])
    assert len(step_records(outputs[125])) == 50
    assert outputs[126][:len(outputs[125])] == outputs[125]

    # Neutral reasoning plus a new call and user within the same quota bucket
    # stay after the fixed raw-turn frontier and cannot change the archive set.
    original = step_history(100, 64)
    folded, _ = c.fold_items(original, max_calls=90, tail_calls=65, step_turns=25)
    suffix = [{"type": "reasoning", "summary": [], "encrypted_content": "opaque"},
              *pair(64), message("user", "new user")]
    grown, stats = c.fold_items(original + suffix, max_calls=90, tail_calls=65, step_turns=25)
    assert stats["step_quota"] == 25
    assert grown[:len(folded)] == folded
    assert grown[len(folded):] == suffix


def test_step_turn_frontier_preserves_users_opaque_references_and_recent_call_tail():
    source = step_history(125, 116, users=9)
    opaque = {"type": "reasoning", "id": "opaque-old", "summary": [],
              "encrypted_content": "SYNTHETIC-OPAQUE"}
    source.insert(4, opaque)
    referenced = agent(0)
    referenced["id"] = "referenced-agent"
    source.insert(5, referenced)
    source.append({"type": "item_reference", "id": "referenced-agent"})
    out, stats = c.fold_items(source, max_calls=90, tail_calls=65,
                              block_calls=25, step_turns=25)
    assert not stats.get("blocked_reason"), stats
    assert stats["step_quota"] == 50
    assert source[0] in out and source[4] in out and referenced in out
    assert all(item in out for item in [x for x in source if x.get("role") == "user"][-8:])
    native_calls = {item.get("call_id") for item in out if item.get("type") == "custom_tool_call"}
    assert {"s%d" % i for i in range(116 - 65, 116)} <= native_calls
    assert c.validate(out) == []


def test_step_turn_quota_unavailable_passes_under_limit_and_blocks_over_limit():
    under = step_history(100, 99, rich_calls=True)
    out, stats = c.fold_items(under, max_calls=90, tail_calls=65, step_turns=25)
    assert out is under and stats["quota_unavailable"] is True
    assert not stats.get("blocked_reason") and stats["before"] == 100

    over = step_history(101, 100, rich_calls=True)
    out, stats = c.fold_items(over, max_calls=90, tail_calls=65, step_turns=25)
    assert out is over and stats["quota_unavailable"] is True
    assert stats["blocked_reason"] == "step_quota_unavailable"
    assert stats["before"] == 101


def test_step_turn_unresolved_reference_is_quota_unavailable_under_hard_limit():
    under = step_history(100, 64)
    under.append({"type": "item_reference", "id": "missing-referent"})
    out, stats = c.fold_items(under, max_calls=90, tail_calls=65, step_turns=25)
    assert out is under and stats["quota_unavailable"] is True
    assert stats["step_window_hold"] is True and not stats.get("blocked_reason")

    over = step_history(101, 64)
    over.append({"type": "item_reference", "id": "missing-referent"})
    out, stats = c.fold_items(over, max_calls=90, tail_calls=65, step_turns=25)
    assert out is over and stats["quota_unavailable"] is True
    assert stats["blocked_reason"] == "unresolved_item_reference"


def test_step_turn_target_alignment_and_small_target_fallback():
    source100 = step_history(101, 64)
    folded100, stats100 = c.fold_items(source100, max_calls=100, tail_calls=65,
                                       step_turns=25, hard_limit=100)
    assert stats100["step_keep"] == 75 and stats100["step_quota"] == 25
    assert stats100["after"] == 76

    small = step_history(40, 0)
    folded_small, small_stats = c.fold_items(small, max_calls=25, tail_calls=10,
                                              step_turns=25, hard_limit=100)
    assert "step_quota" not in small_stats
    assert small_stats["after"] <= 25
    assert c.count_model_turns(folded_small, mode="turns") <= 25


def test_step_turn_leaves_pending_call_beyond_frontier_native_and_validates_structure():
    source = step_history(100, 64)
    pending = {"type": "function_call", "call_id": "pending-tail",
               "name": "synthetic", "arguments": "{}"}
    source.append(pending)
    out, stats = c.fold_items(source, max_calls=90, tail_calls=65, step_turns=25)
    assert out is source
    assert stats["blocked_reason"] == "native_validation_failed"
    assert pending in out
    assert stats["step_quota"] == 25


def test_default_budget_is_user_plus_agent_plus_raw_calls_despite_old_env(monkeypatch):
    monkeypatch.setenv("XINGCHI_COMPACT_COUNT_MODE", "calls")
    items = [message("user", "task"), message("assistant", "plan"), agent(0, encrypted=True),
             {"type": "reasoning", "summary": [], "encrypted_content": "SYNTHETIC"}, *pair(0)]
    assert c.count_model_turns(items) == 3
    assert c.count_model_turns(items, mode="turns") == 3
    assert c.count_model_turns(items, mode="conversation") == 3
    assert c.count_tool_calls(items) == 1
    assert c.count_model_turns(items, mode="calls") == 1
    assert c.count_model_turns(items, mode="assistant") == 1
    assert c.count_model_turns(items, mode="both") == 2


def test_raw_call_diagnostic_keeps_chat_compatibility_without_counting_nested_text():
    chat = {"role": "assistant", "content": "synthetic", "tool_calls": [{"id": "a"}, {"id": "b"}]}
    assert c.count_tool_calls([chat]) == 2
    assert c.count_tool_calls([pair(0)[0]]) == 1
    assert c.count_tool_calls([message("user", '{"type":"function_call"}')]) == 0


def test_120_users_and_assistant_fold_instead_of_bypassing_budget():
    items = [x for i in range(120) for x in (message("user", "u%d" % i), message("assistant", "a%d" % i))]
    out, stats = fold(items)
    assert stats["before"] == 120 and stats["after"] <= 90
    assert out[0] is items[0]


@pytest.mark.parametrize("encrypted", [False, True])
def test_120_agents_fold_complete_objects_including_authorized_ciphertext(encrypted):
    items = [agent(i, encrypted=encrypted) for i in range(120)]
    out, stats = fold(items)
    assert stats["before"] == 120 and stats["after"] <= 90
    assert any(c.is_gateway_transcript(item) for item in out)


def test_mixed_budget_restores_user_agent_call_and_unicode_exactly():
    items = [message("developer", "policy"), message("user", "first task")]
    for i in range(55):
        items.extend([message("user", "修正-%d\r\n\u2028" % i), agent(i, encrypted=i % 2 == 0), *pair(i)])
    out, stats = fold(items)
    assert stats["before"] == 166 and stats["after"] <= 90
    assert out[0] is items[0]


def test_first_and_recent_eight_users_are_native_and_zero_keeps_only_first():
    items = [message("user", "u%d" % i) for i in range(120)]
    out, _ = fold(items, target=9)
    native = [item for item in out if item.get("role") == "user"]
    assert len(native) == 9
    assert [id(item) for item in native] == [id(items[0]), *map(id, items[-8:])]
    out0, _ = fold(items, target=1, tail_users=0)
    assert [item for item in out0 if item.get("role") == "user"] == [items[0]]
    assert any(item is items[0] for item in out0)


def test_opaque_reasoning_identity_order_and_note_prefix_are_preserved():
    items, reasonings = [message("user", "first")], []
    for i in range(120):
        r = {"type": "reasoning", "id": "r%d" % i, "summary": [],
             "encrypted_content": "LAZY-SYNTHETIC-OPAQUE-%d" % i}
        reasonings.append(r)
        items.extend([r, agent(i, encrypted=True), *pair(i)])
    out, _ = fold(items)
    assert [id(item) for item in out if item.get("type") == "reasoning"] == list(map(id, reasonings))
    assert out.index(c._note_item()) < next(i for i, item in enumerate(out) if item is reasonings[0])


def test_growth_refold_pins_existing_envelopes_and_never_recursively_wraps():
    source = [message("user", "first"), *[x for i in range(120) for x in pair(i)]]
    first, _ = fold(source)
    old_transcripts = [item for item in first if c.is_gateway_transcript(item)]
    grown = first + [message("user", "u%d" % i) for i in range(110)]
    second, _ = fold(grown)
    assert all(any(item is prior for item in second) for prior in old_transcripts)
    assert all(c.is_pinned(item) for item in old_transcripts)


def test_reference_and_rich_dependency_components_remain_native():
    protected_agent = agent(0, encrypted=True)
    protected_pair = pair(0, rich=True)
    protected_pair[0]["id"] = "native-call-0"
    references = [{"type": "item_reference", "id": "a0"}, {"type": "item_reference", "id": "native-call-0"}]
    items = [message("user", "first"), protected_agent, *protected_pair, *references]
    items += [agent(i, encrypted=True) for i in range(1, 130)]
    out, _ = fold(items)
    assert all(any(item is original for item in out) for original in [protected_agent, *protected_pair, *references])


@pytest.mark.parametrize("total,blocked", [(90, False), (91, False), (100, False), (101, True)])
def test_step_quota_unavailable_respects_hard_limit_for_protected_rich_calls(total, blocked):
    items = [x for i in range(total) for x in pair(i, rich=True)]
    out, stats = c.fold_items(items, max_calls=90)
    assert bool(stats.get("blocked_reason")) is blocked
    if not blocked:
        assert out is items and stats["after"] == total
        if total == 100:
            assert stats["quota_unavailable"] is True
    else:
        assert out is items and stats["blocked_reason"] == "step_quota_unavailable"


def test_more_old_components_are_selected_before_declaring_blocked():
    items = []
    for i in range(90):
        items += [message("user", "u%d" % i), {"type": "reasoning", "summary": []}]
    items += [x for i in range(40) for x in pair(i)]
    out, stats = fold(items)
    assert stats["before"] == 130 and stats["after"] <= 90
    assert c.count_tool_calls(out) >= 20  # Prefer archiving eligible older users over the recent tool tail.


def test_partial_folding_does_not_report_success_above_target():
    items = [x for i in range(91) for x in pair(i, rich=True)] + pair(91)
    out, stats = c.fold_items(items, max_calls=90)
    assert out is items and stats["before"] == stats["after"] == 92
    assert stats["step_quota"] == 0 and stats["step_window_hold"] is True


def test_recent_recorded_calls_are_never_folded():
    """tail_calls 是硬保护：中部富输出不能把最近的 call/output 搬进转录。"""
    items = [message("user", "task")]
    for i in range(100):
        items += pair(i)
    # 把最后 20 个 output 变成不可转录的富内容，逼折叠器只看旧回合。
    for i in range(80, 100):
        items[1 + i * 2 + 1]["output"] = [{"type": "input_image",
                                           "image_url": "data:image/png;base64,AAAA"}]
    out, stats = c.fold_items(items, max_calls=95, tail_calls=20, block_calls=5,
                              count_mode="turns")
    assert not stats.get("blocked_reason")
    kept = {x.get("call_id") for x in out if x.get("type") == "custom_tool_call"}
    assert all("s%d" % i in kept for i in range(80, 100))
    assert stats["after"] <= 95


def test_recent_transcribable_calls_are_protected_with_middle_rich_output():
    """中部富输出吃掉配额时，最近 65 个**可转录** call 仍必须原生保留。"""
    items = [message("user", "task")]
    for i in range(150):
        items += pair(i)
    for i in range(60, 80):
        items[1 + i * 2 + 1]["output"] = [{"type": "input_image",
                                           "image_url": "data:image/png;base64,AAAA"}]
    out, stats = c.fold_items(items, max_calls=90, tail_calls=65, block_calls=25,
                              count_mode="turns", step_turns=0)
    assert not stats.get("blocked_reason")
    assert stats["after"] <= 90
    kept = {x.get("call_id") for x in out if x.get("type") == "custom_tool_call"}
    assert all("s%d" % i in kept for i in range(85, 150))
    rich = [x for x in out if x.get("type") == "custom_tool_call_output"
            and isinstance(x.get("output"), list)]
    assert len(rich) == 20


def test_over_hard_limit_cannot_sacrifice_recent_native_calls():
    """No safe old unit exists: preserve rich output and the native-call tail."""
    items = [message("user", "task")]
    for i in range(50):
        items += pair(i, rich=True)
    for i in range(60):
        items += pair(100 + i)
    out, stats = c.fold_items(items, max_calls=90, tail_calls=65, block_calls=25,
                              count_mode="turns", step_turns=0)
    assert stats.get("blocked_reason") == "protected_turns_exceed_limit"
    assert out is items
    assert stats["after"] == 111
    assert not stats.get("hard_limit_fallback")
    # 富输出不可转录，必须全部保持原生
    rich = [x for x in out if x.get("type") == "custom_tool_call_output"
            and isinstance(x.get("output"), list)]
    assert len(rich) == 50


def test_106_to_91_is_allowed_when_hard_limit_is_met():
    """原始 106、可折到 91：不能因为软目标 90 而拒绝。"""
    items = []
    for i in range(15):
        items += pair(i)
    for i in range(91):
        items += pair(1000 + i, rich=True)
    out, stats = c.fold_items(items, max_calls=90, tail_calls=65, block_calls=25,
                              count_mode="turns", step_turns=0)
    assert not stats.get("blocked_reason")
    assert stats["before"] == 106
    assert stats["after"] == 91
    assert stats["target_unmet"] is True


def test_continuous_assistant_is_a_byte_identical_noop():
    items = [message("assistant", "a%d" % i) for i in range(200)]
    out, stats = c.fold_items(items, max_calls=90)
    assert out is items and stats["before"] == stats["after"] == 0 and not stats["folded"]


def test_explicit_legacy_calls_mode_keeps_user_history_native():
    items = [message("user", "u%d" % i) for i in range(120)]
    out, stats = c.fold_items(items, max_calls=90, count_mode="calls")
    assert out is items and stats["before"] == stats["after"] == 0


def test_primary_trigger_exempts_turn_budget_but_not_v2():
    items = [message("user", "u%d" % i) for i in range(100)] + [{"type": "compaction_trigger"}]
    out, stats = c.fold_items(items, max_calls=90)
    assert out is items and stats["skipped"] == "compaction_trigger"
    assert stats["before"] == stats["after"] == 100 and not stats.get("blocked_reason")
    _, blocked_users = c.fold_items([message("user", "extra"), *items], max_calls=90)
    assert blocked_users["skipped"] == "compaction_trigger"
    assert not blocked_users.get("blocked_reason")
    _, blocked_agents = c.fold_items([agent(0), *items], max_calls=90)
    assert blocked_agents["skipped"] == "compaction_trigger"
    assert not blocked_agents.get("blocked_reason")
    too_many = [x for i in range(101) for x in pair(i)] + [{"type": "compaction_trigger"}]
    unchanged, control = c.fold_items(too_many, max_calls=90)
    assert unchanged is too_many and control["skipped"] == "compaction_trigger"
    assert control["before"] == 101 and not control.get("blocked_reason")


def test_v2_control_does_not_exempt_ordinary_budget_or_run_pressure():
    items = [message("user", "first")]
    for i in range(101):
        items.extend(pair(i))
    items.append({"type": "compaction_trigger_v2"})
    assert not c.is_compaction_request(items)
    out, stats = c.fold_items(items, max_calls=90, tail_calls=65, block_calls=10)
    assert out is not items
    assert not stats.get("blocked_reason")
    assert stats["after"] <= 100
    assert out[-1] == {"type": "compaction_trigger_v2"}
    assert_exact(items, out)


def test_user_between_call_and_result_stays_in_original_order_when_archived():
    items = [message("user", "first")]
    for i in range(120):
        call, result = pair(i)
        items += [call, message("user", "correction-%d" % i), result]
    fold(items)


def test_jsonl_envelope_validation_rejects_bad_indices_and_states():
    good = {"event": "history_item", "index": 3, "state": "recorded", "item": message("user", "public")}
    text = c._TRANSCRIPT_OPEN + "\n" + c._j(good)
    assert c.is_gateway_transcript(c._transcript_item(text))
    for changed in ({**good, "index": True}, {**good, "index": -1}, {**good, "state": ""}):
        assert not c.is_gateway_transcript(c._transcript_item(c._TRANSCRIPT_OPEN + "\n" + c._j(changed)))


def test_policy_defaults_and_legacy_live_mode_text(monkeypatch, tmp_path):
    # tail_users 默认从 8 降到 4：Codex 长任务一个 user 轮里几十条
    # function_call，「保护第一轮 + 最近 8 轮」自己就吃满上游 100 轮上限。
    assert c.env_turns() == 90 and c.env_tail_users() == 4
    assert c.env_step_turns() == 25
    assert c.UPSTREAM_CALL_LIMIT == c.UPSTREAM_TURN_LIMIT == 100
    monkeypatch.setenv("XINGCHI_COMPACT_STEP_TURNS", "0")
    assert c.env_step_turns() == 0
    mode_file = tmp_path / "mode.txt"
    mode_file.write_text(" SHADOW \n", encoding="utf-8")
    monkeypatch.setenv("XINGCHI_COMPACT_MODE_FILE", str(mode_file))
    monkeypatch.setenv("XINGCHI_COMPACT_TURNS", "30")
    assert c.env_mode() == "shadow" and c.env_turns() == 30


def test_live_json_policy_overrides_owner_env_per_validated_field(monkeypatch, tmp_path):
    mode_file = tmp_path / "mode.txt"
    mode_file.write_text(json.dumps({"mode": "fold", "turns": 90, "tail_users": 0}), encoding="utf-8")
    monkeypatch.setenv("XINGCHI_COMPACT_MODE_FILE", str(mode_file))
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", "off")
    monkeypatch.setenv("XINGCHI_COMPACT_TURNS", "30")
    monkeypatch.setenv("XINGCHI_COMPACT_TAIL_USERS", "8")
    assert (c.env_mode(), c.env_turns(), c.env_tail_users()) == ("fold", 90, 0)
    mode_file.write_text(json.dumps({"mode": "shadow", "turns": True, "tail_users": False}), encoding="utf-8")
    assert (c.env_mode(), c.env_turns(), c.env_tail_users()) == ("shadow", 30, 8)
    mode_file.write_text(json.dumps({"mode": "invalid", "turns": 106, "tail_users": -1}), encoding="utf-8")
    assert (c.env_mode(), c.env_turns(), c.env_tail_users()) == ("off", 30, 8)


def test_live_policy_malformed_or_nonobject_falls_back(monkeypatch, tmp_path):
    mode_file = tmp_path / "mode.txt"
    monkeypatch.setenv("XINGCHI_COMPACT_MODE_FILE", str(mode_file))
    monkeypatch.setenv("XINGCHI_COMPACT_TURNS", "77")
    for text in ("{broken", "[]", "true", '{"turns":"90"}'):
        mode_file.write_text(text, encoding="utf-8")
        assert c.env_turns() == 77


def test_recent_tool_tail_is_preferred_over_other_archivable_agent_components():
    recent_pair = pair(0)
    items = [message("user", "first"), *recent_pair, *[agent(i) for i in range(120)]]
    out, stats = fold(items)
    assert stats["after"] <= 90
    assert all(any(item is original for item in out) for original in recent_pair)


def test_large_requested_target_cannot_override_conversation_hard_limit():
    items = [message("user", "u%d" % i) for i in range(120)]
    out, stats = fold(items, target=500)
    assert stats["after"] <= 100 and c.count_model_turns(out) <= 100


def test_rich_agent_and_unknown_opaque_call_stay_native():
    rich = agent(0)
    rich["content"] = [{"type": "input_image", "image_url": "data:image/png;base64,U1lOVEg="}]
    unknown = {"type": "future_call", "id": "unknown", "encrypted_content": "SYNTHETIC-OPAQUE"}
    checkpoint = {"type": "compaction", "encrypted_content": "SYNTHETIC-CHECKPOINT"}
    items = [message("user", "first"), rich, unknown, checkpoint, *[agent(i) for i in range(1, 125)]]
    out, _ = fold(items)
    assert all(any(item is original for item in out) for original in (rich, unknown, checkpoint))
