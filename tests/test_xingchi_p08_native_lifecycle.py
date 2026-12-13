"""Native wire/account assertions adapted to an in-memory source; no HTTP server."""
from __future__ import annotations
import asyncio
import json
from types import SimpleNamespace
import pytest
from tests.helpers.xingchi_protocol import compaction as c
from tests.helpers.xingchi_protocol import gateway as g


def history(calls=120):
    items = [{"type": "message", "role": "user", "content": "task"}]
    for i in range(calls):
        items.extend([
            {"type": "function_call", "call_id": "c%d" % i, "name": "shell",
             "arguments": json.dumps({"cmd": "echo %d" % i})},
            {"type": "function_call_output", "call_id": "c%d" % i,
             "output": "result %d\r\nexact" % i}])
        if i == 3:
            items.insert(len(items) - 1, {"type": "message", "role": "user",
                                          "content": "parameter revision"})
    return items


def platform_budget(items):
    """Independent requested DS budget; separate from raw calls and runs."""
    return sum(1 for item in items if item.get("role") == "user"
               or item.get("type") == "agent_message"
               or str(item.get("type", "")).endswith("_call"))


def decoded(items):
    out = []
    for item in items:
        if item == c._note_item():
            continue
        content = item.get("content")
        text = (content[0].get("text", "") if isinstance(content, list)
                and content and isinstance(content[0], dict) else "")
        if item.get("role") == "assistant" and text.startswith(c._TRANSCRIPT_OPEN + "\n"):
            out.extend(json.loads(line)["item"] for line in text.splitlines()[1:])
        else:
            out.append(item)
    return out


def upstream_sse():
    calls = [{"type": "function_call", "id": "fc_" + name,
              "call_id": "call_" + name, "name": "check",
              "arguments": json.dumps({"target": name}), "status": "completed"}
             for name in ("A", "B")]
    final = {"id": "resp-offline", "object": "response", "status": "completed",
             "output": calls, "usage": {"input_tokens": 10, "output_tokens": 4,
                                         "total_tokens": 14}}
    events = [{"type": "response.created", "response": {"id": "resp-offline"}}]
    events += [{"type": "response.output_item.added", "output_index": i,
                "item": {**call, "arguments": "", "status": "in_progress"}}
               for i, call in enumerate(calls)]
    # 先发 A/B 两次 added，再交错参数；不能把 A 的参数挂到 B 上。
    events += [{"type": "response.function_call_arguments.delta", "item_id": call["id"],
                "output_index": i, "delta": call["arguments"]}
               for i, call in enumerate(calls)]
    events += [{"type": "response.output_item.done", "output_index": i, "item": call}
               for i, call in enumerate(calls)]
    events += [{"type": "response.completed", "response": final}]
    wire = b"".join(g._sse(event) for event in events) + b"data: [DONE]\n\n"
    return wire, final


def assert_completed_sse(raw, wire):
    done = b"data: [DONE]\n\n"
    assert wire.endswith(done)
    # The gateway may stop after the full response.completed event and close
    # the upstream lease without relaying the optional post-terminal marker.
    assert raw in (wire, wire[:-len(done)])


@pytest.mark.parametrize("stream,reject_first,cancel,compact_mode", [
    (False, False, False, "fold"), (True, False, False, "fold"),
    (True, True, False, "fold"), (True, False, True, "fold"),
    (True, True, False, "off"), (True, True, False, "shadow"),
])
def test_native_responses_wire_and_account_lifecycle(monkeypatch, stream, reject_first, cancel, compact_mode):
    received, held, released, bills, opened = [], [], [], [], []
    wire, final = upstream_sse()

    from tests.test_xingchi_p08_egress_contract import Source
    def synthetic_open(path, body, key):
        assert path == "/v1/responses" and key == "synthetic-only"
        received.append(json.loads(json.dumps(body)))
        if reject_first and len(received) == 1:
            raise g.client.UpstreamError(400, json.dumps({"error": {
                "code": "session_turn_limit_exceeded", "message": "已回复 100 轮"}}, ensure_ascii=False))
        source = Source([wire, AssertionError("read after terminal")])
        opened.append(source)
        return source
    monkeypatch.setattr(g.client, "open_stream", synthetic_open)
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", compact_mode)
    monkeypatch.delenv("XINGCHI_COMPACT_MODE_FILE", raising=False)
    for name, value in {"TURNS": "90", "TAIL_CALLS": "20", "BLOCK_CALLS": "10", "TAIL_USERS": "8",
                        "COUNT_MODE": "calls", "DIGEST_CHARS": "0", "LINE_CHARS": "0"}.items():
        monkeypatch.setenv("XINGCHI_COMPACT_" + name, value)
    monkeypatch.setenv("XINGCHI_HANDOFF_NUDGE", "0")
    monkeypatch.setattr(g, "SessionLocal", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(g.xaccounts, "pick", lambda *a, **kw: SimpleNamespace(id=7))
    monkeypatch.setattr(g.xaccounts, "export_record", lambda acc: {"key": "synthetic-only"})
    monkeypatch.setattr(g.xaccounts, "hold", held.append)
    monkeypatch.setattr(g.xaccounts, "release", released.append)
    monkeypatch.setattr(g.xaccounts, "mark_used", lambda *a, **kw: None)
    monkeypatch.setattr(g.xaccounts, "sticky_set", lambda *a, **kw: None)
    monkeypatch.setattr(g.xaccounts, "inflight_of", lambda *a: 1)
    monkeypatch.setattr(g.observe, "record", lambda *a, **kw: None)
    monkeypatch.setattr(g, "_bill", lambda request, acc, model, usage, **kw: bills.append(dict(usage)))

    def forbidden(*args, **kwargs):
        raise AssertionError("session limit must not cool an account")

    monkeypatch.setattr(g.xaccounts, "cooldown", forbidden)
    original = history(90) if compact_mode in ("off", "shadow") else history()
    if compact_mode in ("off", "shadow"):
        assert platform_budget(original) <= 100
    body = {"model": "offline", "input": original, "stream": stream, "store": False,
            "tools": [{"type": "function", "name": "check", "parameters": {"type": "object"}}],
            "prompt_cache_key": "offline-session"}

    async def run():
        response = await g._forward(None, "/v1/responses", body, mode="responses")
        if compact_mode in ("off", "shadow") and reject_first:
            assert response.status_code == 400
            assert json.loads(response.body)["error"]["code"] == "session_turn_limit_exceeded"
            return
        assert response.status_code == 200
        assert response.headers["X-Xingchi-Compaction"] == "%d/%d" % (
            platform_budget(received[-1]["input"]), platform_budget(original))
        assert response.headers["X-Xingchi-Account"] == "7"
        if stream:
            assert released == []
            if cancel:
                await anext(response.body_iterator)
                await response.body_iterator.aclose()
            else:
                assert_completed_sse(b"".join([chunk async for chunk in response.body_iterator]), wire)
        else:
            assert json.loads(response.body) == final

    asyncio.run(run())
    assert held == released == [7]
    assert all(response.closes == 1 for response in opened)
    assert len(received) == (2 if reject_first and compact_mode == "fold" else 1)
    for sent in received:
        if compact_mode in ("off", "shadow"):
            assert sent["input"] == original
        assert decoded(sent["input"]) == original
        assert c.validate(sent["input"]) == []
        assert sent["tools"] == body["tools"]
        assert sent["prompt_cache_key"] == body["prompt_cache_key"]
        assert c.count_model_turns(sent["input"], mode="calls") == c.count_tool_calls(sent["input"])
    if reject_first and compact_mode == "fold":
        assert (platform_budget(received[1]["input"]) < platform_budget(received[0]["input"])
                or c.count_model_runs(received[1]["input"]) < c.count_model_runs(received[0]["input"]))
    if not cancel and compact_mode == "fold":
        assert bills[0]["total_tokens"] == 14
