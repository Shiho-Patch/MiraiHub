"""PR153's actual send boundary; synthetic ASGI/upstream and no live service."""
from __future__ import annotations

import asyncio
import copy
import io
import json
import os
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from admin.platform.xingchi import compaction as c
from admin.platform.xingchi import gateway as g
from admin.platform.xingchi import rich_transcript as rich
from admin.platform.xingchi.services import history as legacy_history


def user(i=0, **extra):
    return {"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": "synthetic-%d" % i}], **extra}


def pair(i):
    return [{"type": "function_call", "id": "native-%d" % i,
             "call_id": "call-%d" % i, "name": "synthetic", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call-%d" % i,
             "output": "synthetic-receipt-%d" % i}]


def history(total, shape="pairs"):
    if shape == "users":
        return [user(i) for i in range(total)]
    items = [user()] + [item for i in range(total - 1) for item in pair(i)]
    if shape == "control":
        items += [{"type": "compaction_trigger"}]
    elif shape == "control_v2":
        items += [{"type": "compaction_trigger_v2"}]
    return items


def restore(items):
    result = []
    for item in items:
        content = item.get("content")
        if item == rich.NOTE:
            continue
        if (isinstance(content, list) and content
                and content[0].get("text", "").startswith(rich.HEADER + "\n")):
            result += [value for _, value in rich.decode_carrier(item)]
        elif c.is_gateway_transcript(item):
            result += [json.loads(row)["item"] for row in item["content"][0]["text"].split("\n")[1:]]
        elif item != c._note_item():
            result.append(item)
    return result


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    for name in tuple(os.environ):
        if name.startswith("XINGCHI_COMPACT_") or name.startswith("XINGCHI_HISTORY_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(legacy_history, "pack", lambda *_a, **_k: pytest.fail("lossy legacy pack"))
    monkeypatch.setattr(legacy_history, "tighten", lambda *_a, **_k: pytest.fail("lossy legacy retry"))


@pytest.fixture
def transport(monkeypatch):
    state = SimpleNamespace(sent=[], held=0, opened=[], bills=[])
    monkeypatch.setattr(g, "SessionLocal", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(g.shared, "authenticate", lambda *_a, **_k: None)
    monkeypatch.setattr(g.xaccounts, "pick", lambda *_a, **_k: SimpleNamespace(id=987654321))
    monkeypatch.setattr(g.xaccounts, "revalidate_selection", lambda _db, acc: acc)
    monkeypatch.setattr(g.xaccounts, "hard_cap", lambda _acc: 10)
    monkeypatch.setattr(g.xaccounts, "export_record", lambda _a: {"key": "synthetic-never-networked"})
    def hold(_aid): state.held += 1
    def release(_aid): state.held -= 1
    monkeypatch.setattr(g.xaccounts, "hold", hold)
    monkeypatch.setattr(g.xaccounts, "release", release)
    monkeypatch.setattr(g.xaccounts, "inflight_of", lambda _aid: state.held)
    for name in ("mark_used", "sticky_set", "cooldown"):
        monkeypatch.setattr(g.xaccounts, name, lambda *_a, **_k: None)
    monkeypatch.setattr(g, "_bill", lambda *_a, **_k: state.bills.append(1))
    terminal = g._sse({"type": "response.completed", "response": {
        "status": "completed", "output": []}})
    def opened(_path, body, _key):
        if not c.is_compaction_request(body["input"]):
            assert c.count_model_turns(body["input"], mode="turns") <= 100
        assert c.validate(body["input"]) == []
        state.sent.append(copy.deepcopy(body))
        source = io.BytesIO(terminal)
        state.opened.append(source)
        return source
    monkeypatch.setattr(g.client, "open_stream", opened)
    app = FastAPI()
    @app.post("/v1/responses")
    async def endpoint(request: Request):
        return await g.dispatch(request, "/v1/responses")
    with TestClient(app) as http:
        state.http = http
        yield state
    assert state.held == 0
    assert all(source.closed for source in state.opened)


@pytest.mark.parametrize("mode", [None, "off", "shadow", "fold", "flatten_all"])
@pytest.mark.parametrize("total", [99, 100, 101, 125])
@pytest.mark.parametrize("shape", ["users", "pairs", "control", "control_v2"])
@pytest.mark.parametrize("stream", [False, True])
def test_all_modes_guard_actual_asgi_send(transport, monkeypatch, mode, total, shape, stream):
    if mode is not None:
        monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    original = history(total, shape)
    effective_mode = mode or "fold"
    expected = (200 if shape == "control" else
                422 if total > 100 and effective_mode not in {"fold", "flatten_all"} else 200)
    response = transport.http.post("/v1/responses", json={"input": original, "stream": stream,
        "model": "synthetic", "prompt_cache_key": "synthetic-pck"})
    assert response.status_code == expected, response.text
    if expected == 422:
        assert response.json()["error"]["code"] == "compaction_unsupported"
        assert transport.sent == [] and transport.bills == []
    else:
        assert len(transport.sent) == 1
        sent = transport.sent[0]
        assert sent["prompt_cache_key"] == "synthetic-pck"
        assert restore(sent["input"]) == original
        if effective_mode not in {"fold", "flatten_all"} or shape == "control":
            assert sent["input"] == original


@pytest.mark.parametrize("mode", [None, "off", "shadow", "fold", "flatten_all"])
@pytest.mark.parametrize("kind", ["missing_reference", "duplicate_reference", "call_id_reference",
                                    "rich_orphan", "rich_wrong_pair", "nonstring_reference"])
def test_invalid_low_budget_history_never_reaches_upstream(transport, monkeypatch, mode, kind):
    if mode is not None:
        monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    call, result = pair(0)
    result["output"] = [{"type": "input_image", "image_url": "https://synthetic.invalid/native.png"}]
    shapes = {
        "missing_reference": [user(), {"type": "item_reference", "id": "missing"}],
        "duplicate_reference": [user(0, id="duplicate"), user(1, id="duplicate"), {"type": "item_reference", "id": "duplicate"}],
        "call_id_reference": [user(), call, result, {"type": "item_reference", "id": call["call_id"]}],
        "rich_orphan": [user(), result],
        "rich_wrong_pair": [user(), {**call, "type": "custom_tool_call"}, result],
        "nonstring_reference": [user(), {"type": "item_reference", "id": {}}],
    }
    response = transport.http.post("/v1/responses", json={"input": shapes[kind]})
    assert response.status_code == 422, response.text
    assert transport.sent == []


@pytest.mark.parametrize("mode", [None, "off", "shadow", "fold", "flatten_all"])
def test_pending_call_is_preserved_with_honest_unknown_execution_state(transport, monkeypatch, mode):
    if mode is not None:
        monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    original = [user(), pair(0)[0]]
    response = transport.http.post("/v1/responses", json={"input": original})
    assert response.status_code == 200
    sent = transport.sent[0]["input"]
    assert restore(sent) == original
    records = [json.loads(row) for item in sent if c.is_gateway_transcript(item)
               for row in item["content"][0]["text"].split("\n")[1:]]
    assert any(row["state"] == "missing_output_unknown_execution" for row in records)
    assert not any(item.get("type") == "function_call_output" for item in sent)


@pytest.mark.parametrize("turns,expected", [(None, ("fold", 90)), ("", ("fold", 90)),
    ("  ", ("fold", 90)), ("0", ("off", 0)), ("-1", ("off", 0)),
    ("invalid", ("off", 0)), ("77", ("fold", 77)), ("101", ("fold", 100))])
def test_gateway_defaults_to_fold_and_retains_explicit_legacy_disable(monkeypatch, turns, expected):
    if turns is not None:
        monkeypatch.setenv("XINGCHI_COMPACT_TURNS", turns)
    assert g._compaction_policy() == expected
    assert c.env_mode() == "fold"


@pytest.mark.parametrize("mode,turns,expected", [
    ("off", "77", ("off", 0)), ("shadow", "77", ("shadow", 0)),
    ("fold", "0", ("fold", 90)), ("fold", "invalid", ("fold", 90)),
    ("flatten_all", "-1", ("flatten_all", 90))])
def test_explicit_mode_keeps_precedence_over_legacy_turns(monkeypatch, mode, turns, expected):
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    monkeypatch.setenv("XINGCHI_COMPACT_TURNS", turns)
    assert g._compaction_policy() == expected


@pytest.mark.parametrize("text,expected", [
    ("off", ("off", 0)), ('{"mode":"shadow","turns":30}', ("shadow", 0)),
    ('{"mode":"fold","turns":77}', ("fold", 77)),
    ('{"mode":"fold","turns":true}', ("fold", 90)),
    ('{"turns":77}', ("fold", 77)), ("{broken", ("fold", 90)),
    ("", ("fold", 90)), ('{"mode":"invalid"}', ("fold", 90))])
def test_live_mode_file_has_validated_precedence(monkeypatch, tmp_path, text, expected):
    path = tmp_path / "synthetic-policy.json"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("XINGCHI_COMPACT_MODE_FILE", str(path))
    assert g._compaction_policy() == expected


@pytest.mark.parametrize("text", ["", "{broken", '{"turns":77}', '{"mode":"invalid"}'])
@pytest.mark.parametrize("mode,turns,expected", [
    ("off", "77", ("off", 0)), ("shadow", "77", ("shadow", 0)),
    (None, "0", ("off", 0))])
def test_mode_file_without_valid_mode_preserves_explicit_disable(monkeypatch, tmp_path, text, mode, turns, expected):
    path = tmp_path / "synthetic-policy.json"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("XINGCHI_COMPACT_MODE_FILE", str(path))
    monkeypatch.setenv("XINGCHI_COMPACT_TURNS", turns)
    if mode is not None:
        monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    assert g._compaction_policy() == expected


@pytest.mark.parametrize("mode,turns,expected", [
    ("off", "77", ("off", 0)), ("shadow", "77", ("shadow", 0)),
    ("fold", "0", ("fold", 90))])
def test_valid_mode_file_overrides_environment_mode_and_turns(monkeypatch, tmp_path, mode, turns, expected):
    path = tmp_path / "synthetic-policy.txt"
    path.write_text(mode, encoding="utf-8")
    monkeypatch.setenv("XINGCHI_COMPACT_MODE_FILE", str(path))
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", "shadow" if mode == "fold" else "fold")
    monkeypatch.setenv("XINGCHI_COMPACT_TURNS", turns)
    assert g._compaction_policy() == expected


def test_missing_mode_file_falls_back_to_default_or_explicit_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("XINGCHI_COMPACT_MODE_FILE", str(tmp_path / "missing-policy.txt"))
    assert g._compaction_policy() == ("fold", 90)
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", "off")
    assert g._compaction_policy() == ("off", 0)


@pytest.mark.parametrize("mode", [None, "off", "shadow"])
def test_disabled_mode_does_not_fold_after_upstream_rejection(monkeypatch, mode):
    if mode is not None:
        monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    else:
        monkeypatch.setenv("XINGCHI_COMPACT_TURNS", "0")
    calls = []
    def opened(*args):
        calls.append(args)
        raise g.client.UpstreamError(400, "reached 100 turns")
    monkeypatch.setattr(g.client, "open_stream", opened)
    with pytest.raises(g.client.UpstreamError):
        asyncio.run(g._open_upstream("synthetic", {"input": history(20)}))
    assert len(calls) == 1


@pytest.mark.parametrize("error", ["已满100轮", "已用100轮", "reached 100 turns", "100 turns"])
def test_retry_really_reduces_budget_and_rechecks_guard(monkeypatch, error):
    monkeypatch.setenv("XINGCHI_COMPACT_TURNS", "40")
    monkeypatch.setenv("XINGCHI_COMPACT_STEP_TURNS", "0")
    monkeypatch.setenv("XINGCHI_COMPACT_TAIL_CALLS", "0")
    calls = []
    sentinel = object()
    def opened(_path, body, _key):
        assert g._send_guard(body, {}) == {}
        calls.append(copy.deepcopy(body))
        if len(calls) == 1:
            raise g.client.UpstreamError(400, error)
        return sentinel
    monkeypatch.setattr(g.client, "open_stream", opened)
    original = {"input": history(80, "users")}
    before = copy.deepcopy(original)
    response, sent = asyncio.run(g._open_upstream("synthetic", original))
    assert response is sentinel and len(calls) == 2
    assert g._count_model_turns(calls[1]) < g._count_model_turns(calls[0])
    assert restore(sent["input"]) == original["input"]
    assert original == before


@pytest.mark.parametrize("mode", [None, "fold"])
def test_valid_string_input_is_canonicalized_without_losing_text(transport, monkeypatch, mode):
    if mode is not None:
        monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    response = transport.http.post("/v1/responses", json={"input": "synthetic original text"})
    assert response.status_code == 200
    assert transport.sent[0]["input"][0]["content"] == [
        {"type": "input_text", "text": "synthetic original text"}]
    assert response.headers["x-xingchi-compaction"] == "1/1"


def test_over_budget_default_archives_and_recovers_all_old_records(transport):
    original = history(300, "users")
    response = transport.http.post("/v1/responses", json={"input": original})
    assert response.status_code == 200, response.text
    assert len(transport.sent) == 1
    sent = transport.sent[0]["input"]
    assert c.count_model_turns(sent) <= 90
    assert restore(sent) == original
    assert response.headers["x-xingchi-compaction"].endswith("/300")


@pytest.mark.parametrize("turns", ["0", "-1", "invalid"])
def test_explicit_legacy_disable_still_refuses_over_budget_before_send(transport, monkeypatch, turns):
    monkeypatch.setenv("XINGCHI_COMPACT_TURNS", turns)
    response = transport.http.post("/v1/responses", json={"input": history(300, "users")})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "compaction_unsupported"
    assert transport.sent == [] and transport.bills == []


def test_actual_sender_recovers_referenced_text_capacity_without_moving_objects(transport, monkeypatch):
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", "fold")
    original = [user()]
    references = []
    for i in range(101):
        if i < 36:
            original += [{"type": "message", "role": "assistant", "id": "text-%d" % i,
                "content": [{"type": "output_text", "text": "referenced-%d" % i}]}]
            references.append({"type": "item_reference", "id": "text-%d" % i})
        original += pair(i)
    original += references
    response = transport.http.post("/v1/responses", json={"input": original})
    assert response.status_code == 200, response.text
    sent = transport.sent[0]["input"]
    assert c.count_model_turns(original) == 102 and c.count_model_turns(sent) == 77
    assert restore(sent) == original
    assert all(item in sent for item in references)
    recent = {"call-%d" % i for i in range(36, 101)}
    assert recent <= {item.get("call_id") for item in sent if item.get("type") == "function_call"}


@pytest.mark.parametrize("mime", ["png", "jpeg", "gif"])
@pytest.mark.parametrize("stream", [False, True])
def test_actual_sender_uses_only_reversible_finite_static_media(transport, monkeypatch, mime, stream):
    from tests.test_xingchi_rich_codec import IMAGE, history as rich_history
    from tests.test_xingchi_rich_mimes import JPEG, STATIC_GIF
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", "fold")
    original = rich_history(media={"png": IMAGE, "jpeg": JPEG, "gif": STATIC_GIF}[mime])
    response = transport.http.post("/v1/responses", json={"input": original, "stream": stream})
    assert response.status_code == 200, response.text
    sent = transport.sent[0]["input"]
    assert c.count_model_turns(sent) == 100
    assert sent[-130:] == original[-130:]
    assert restore(sent) == original


@pytest.mark.parametrize("kind", ["pdf", "webp", "animated_gif", "remote_url", "file_id"])
def test_actual_sender_refuses_unsupported_media_instead_of_flattening(transport, monkeypatch, kind):
    from tests.test_xingchi_rich_codec import FILE, history as rich_history
    from tests.test_xingchi_rich_mimes import WEBP, ANIMATED_GIF
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", "fold")
    media = {"pdf": FILE, "webp": WEBP, "animated_gif": ANIMATED_GIF,
        "remote_url": {"type": "input_image", "image_url": "https://synthetic.invalid/media.png"},
        "file_id": {"type": "input_file", "file_id": "synthetic-file"}}[kind]
    response = transport.http.post("/v1/responses", json={"input": rich_history(media=media)})
    assert response.status_code == 422, response.text
    assert transport.sent == []


@pytest.mark.parametrize("mode", [None, "off", "shadow", "fold", "flatten_all"])
@pytest.mark.parametrize("field", ["previous_response_id", "conversation", "conversation_id"])
def test_unknown_server_side_history_is_explicitly_refused(transport, monkeypatch, mode, field):
    """未知的服务端历史 id：**明确拒绝**，绝不发半截对话给上游。

    2026-12-08 之前这里一律拒（`stateful_history_unsupported`）。现在网关自己
    记着每个 response id 的完整历史（见 `stateful.py`），能还原就还原；这个
    用例给的是一个**从没见过的 id**，还原不了 —— 那就必须报错让客户端重发
    全量历史，而不是拼一个断了前文的请求。
    """
    if mode is not None:
        monkeypatch.setenv("XINGCHI_COMPACT_MODE", mode)
    response = transport.http.post("/v1/responses", json={"input": [user()], field: "synthetic-server-state"})
    assert response.status_code == 422, response.text
    assert "stateful_history_unknown" in response.text or "stateful_history_unsupported" in response.text
    assert transport.sent == []


def test_known_server_side_history_is_rehydrated(transport, monkeypatch):
    """能还原就还原：客户端只发一条新增消息，上游收到的必须是全量历史。"""
    from admin.platform.xingchi import stateful

    first = user()
    stateful.remember("synthetic-known", [first], None)
    monkeypatch.setenv("XINGCHI_COMPACT_MODE", "fold")
    response = transport.http.post("/v1/responses", json={
        "input": [{"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": "synthetic-next"}]}],
        "previous_response_id": "synthetic-known"})
    assert response.status_code == 200, response.text
    sent = transport.sent[-1]["input"]
    assert sent[0] == first and len(sent) == 2
    assert "previous_response_id" not in transport.sent[-1]
    stateful.reset()


def test_reasoning_effort_is_capped_before_it_reaches_upstream(transport, monkeypatch):
    """`effort=max` 在长上下文里跑不完一次往返（2026-12-08 实测 5 分钟还没收敛）。

    这里锁的是**真正发上游的那份 body**：客户端要 max，上游收到的必须是压过的档位。
    """
    monkeypatch.delenv(g.REASONING_CAP_ENV, raising=False)
    response = transport.http.post("/v1/responses", json={
        "input": [user()], "reasoning": {"effort": "max", "summary": "auto"}})
    assert response.status_code == 200, response.text
    assert transport.sent[-1]["reasoning"] == {"effort": "high", "summary": "auto"}


def test_history_reasoning_items_never_reach_upstream(transport, monkeypatch):
    """历史里的推理条目每轮被客户端原样带回，实测占掉大半个请求体。"""
    monkeypatch.delenv(g.DROP_REASONING_ENV, raising=False)
    reasoning = {"type": "reasoning", "summary": [],
                 "content": [{"type": "reasoning_text", "text": "synthetic-thought"}]}
    response = transport.http.post("/v1/responses", json={
        "input": [user(0), reasoning, user(1)]})
    assert response.status_code == 200, response.text
    sent = transport.sent[-1]["input"]
    assert all(item.get("type") != "reasoning" for item in sent)
    assert len(sent) == 2
