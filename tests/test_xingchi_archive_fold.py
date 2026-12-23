"""Archive folding keeps control items (additional_tools/developer) and recent
native turns when the lossless fold is blocked or over budget.

Reference: magpie-plugin-xingchi turn-limit history packing.
"""
from admin.platform.xingchi import compaction as c
from admin.platform.xingchi import gateway as g


def _user(t):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": t}]}


def _pair(i):
    return [
        {"type": "function_call", "call_id": "k%d" % i, "name": "f", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "k%d" % i, "output": "y"},
    ]


def _additional_tools():
    return {"id": "at_1", "role": "developer", "type": "additional_tools",
            "tools": [{"name": "functions", "tools": [{"name": "exec"}]}]}


def _developer(text="dev"):
    return {"type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": text}]}


def _session(rounds=60):
    items = [_additional_tools(), _developer()]
    for i in range(rounds):
        items.append(_user("u%d" % i))
        items += _pair(i)
        items.append({"type": "message", "role": "assistant",
                      "content": [{"type": "output_text", "text": "ok"}]})
    return items


def _count(items, typ):
    return sum(1 for it in items if isinstance(it, dict) and it.get("type") == typ)


def test_archive_preserves_controls_and_reduces_load():
    items = _session(60)
    before = c.conservative_turn_load(items)
    out, archived = c.archive_oldest_segments(items, 100, metric=c.conservative_turn_load)
    assert archived > 0
    assert c.conservative_turn_load(out) <= 100
    assert before > c.conservative_turn_load(out)
    assert _count(out, "additional_tools") == 1
    assert any(it.get("role") == "developer" and it.get("type") == "message" for it in out)
    assert not c.validate(out)
    # 最后一轮（当前请求）必须保留原生
    assert any(it.get("role") == "user" and it.get("content") == [{"type": "input_text", "text": "u59"}]
               for it in out)
    archives = [it for it in out if c._unpack_archive(it) is not None]
    assert len(archives) == 1
    assert len(c._unpack_archive(archives[0])) > 0


def test_archive_merges_previous_archive_without_nesting():
    items = _session(80)
    once, n1 = c.archive_oldest_segments(items, 120, metric=c.conservative_turn_load)
    assert n1 > 0
    twice, n2 = c.archive_oldest_segments(once, 60, metric=c.conservative_turn_load)
    assert n2 > 0
    archives = [it for it in twice if c._unpack_archive(it) is not None]
    assert len(archives) == 1
    records = c._unpack_archive(archives[0])
    assert len(records) > 0
    # 旧归档被展开合并，不再包含嵌套的归档容器
    assert not any(c._unpack_archive(r) is not None for r in records)
    assert _count(twice, "additional_tools") == 1
    assert not c.validate(twice)


def test_compact_fold_falls_back_to_archive_when_blocked():
    body = {"model": "gpt-6.3-astra", "input": _session(60)}
    sent, stats = g._compact_fold(body, 45, hard_limit=45, aggressive=True)
    out = sent.get("input") or []
    assert not stats.get("blocked_reason")
    assert _count(out, "additional_tools") == 1
    assert c.conservative_turn_load(out) <= 45
    assert not c.validate(out)


def test_learned_turn_limit_cache_round_trip():
    g._LEARNED_TURN_LIMITS.clear()
    assert g._learned_turn_limit("k", "m") == 0
    g._remember_turn_limit("k", "m", 105)
    assert g._learned_turn_limit("k", "m") == 105
    g._LEARNED_TURN_LIMITS.clear()
