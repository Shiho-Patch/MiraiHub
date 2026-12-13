"""Only a complete U+200B assistant placeholder may be filtered."""
import copy
import json

import pytest

from tests.helpers.xingchi_protocol import gateway as g
from tests.test_xingchi_sse_terminal import Source, collect, objects, terminal, wire


def placeholder(text="​"):
    return {"id": "msg_placeholder", "type": "message", "role": "assistant",
            "status": "completed", "content": [{"type": "output_text", "text": text}]}


def test_complete_response_removes_only_exact_assistant_placeholder():
    text = "​正文" + chr(10) * 3 + "保留"
    response = {"id": "resp_synthetic", "status": "completed", "output_text": text,
                "output": [placeholder(),
                    {"id": "msg_real", "type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": text}]},
                    {"type": "reasoning", "summary": [
                        {"type": "summary_text", "text": "标题" + chr(10) * 3 + "正文"}]},
                    {"type": "function_call", "arguments": "​" + chr(10) * 3}]}
    original = copy.deepcopy(response)
    cleaned = g.clean_response(response)
    assert response == original
    assert cleaned["output"][0]["id"] == "msg_real"
    assert cleaned["output"][0]["content"][0]["text"] == text
    assert cleaned["output"][1]["summary"][0]["text"] == "标题" + chr(10) * 3 + "正文"
    assert cleaned["output"][2]["arguments"] == "​" + chr(10) * 3
    assert cleaned["output_text"] == text


@pytest.mark.parametrize("size", [1, 13, 65536])
def test_stream_suppresses_only_full_placeholder_item(size):
    item = placeholder()
    events = [
        {"type": "response.output_item.added", "output_index": 0,
         "item": {"id": item["id"], "type": "message", "role": "assistant",
                  "status": "in_progress", "content": []}},
        {"type": "response.content_part.added", "output_index": 0,
         "item_id": item["id"], "content_index": 0,
         "part": {"type": "output_text", "text": ""}},
        {"type": "response.output_text.delta", "output_index": 0,
         "item_id": item["id"], "content_index": 0, "delta": "​"},
        {"type": "response.output_text.done", "output_index": 0,
         "item_id": item["id"], "content_index": 0, "text": "​"},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        terminal(output=[item]),
    ]
    raw = b"".join(wire(event) for event in events)
    source = Source([raw[i:i + size] for i in range(0, len(raw), size)])
    out, state, usage, closed = collect(g, source)
    emitted = objects(out)
    assert state["status"] == "completed" and usage["total_tokens"] == 14
    assert closed == [1]
    assert not any(event.get("type", "").startswith("response.output_text")
                   or event.get("type") in {"response.output_item.added", "response.output_item.done"}
                   for event in emitted)
    assert emitted[-1]["response"]["output"] == []


def test_non_placeholder_zero_width_and_whitespace_are_preserved_in_stream():
    text = "​正文" + chr(10) * 3 + "后续"
    item = {"id": "msg_real", "type": "message", "role": "assistant",
            "status": "completed", "content": [{"type": "output_text", "text": text}]}
    events = [
        {"type": "response.output_item.added", "output_index": 0,
         "item": {"id": item["id"], "type": "message", "role": "assistant",
                  "status": "in_progress", "content": []}},
        {"type": "response.output_text.delta", "output_index": 0,
         "item_id": item["id"], "delta": "​"},
        {"type": "response.output_text.delta", "output_index": 0,
         "item_id": item["id"], "delta": "正文" + chr(10) * 3 + "后续"},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        terminal(output=[item]),
    ]
    raw = b"".join(wire(event) for event in events)
    out, state, _, _ = collect(g, Source([raw[i:i + 7] for i in range(0, len(raw), 7)]))
    emitted = objects(out)
    deltas = "".join(event.get("delta", "") for event in emitted
                     if event.get("type") == "response.output_text.delta")
    assert state["status"] == "completed"
    assert deltas == text
    assert emitted[-1]["response"]["output"][0]["content"][0]["text"] == text


def test_json_aggregate_filters_placeholder_without_rewriting_other_text():
    text = "a" + chr(10) * 3 + "b​"
    value = terminal(output=[placeholder(),
        {"id": "real", "type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": text}]}])["response"]
    result = g._aggregate(json.dumps(value, ensure_ascii=False).encode(), {}, "responses", "synthetic")
    assert result.status_code == 200
    body = json.loads(result.body)
    assert [item["id"] for item in body["output"]] == ["real"]
    assert body["output"][0]["content"][0]["text"] == text

