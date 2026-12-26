# -*- coding: utf-8 -*-
"""FreeCode 平台测试（全 mock，无网络无 DB）。

覆盖三块：

  1. core/bridge.py  —— OpenAI ⟷ Anthropic 双向翻译与流式折算
  2. gateway.py      —— 选号重试、错误分级、流式 SSE、dispatch 路由
  3. services / platform_gateway —— 凭证判定与对外视图脱敏
"""
from __future__ import annotations

import asyncio
import json
import types

import pytest

from admin.platform import shared
from admin.platform.freecode import gateway
from admin.platform.freecode.core import bridge, client, endpoints
from admin.platform.freecode.services import accounts as fa


class _Account:
    """够 gateway 用的账号壳。"""

    def __init__(self, aid=1, name="freecode"):
        self.id = aid
        self.platform = "freecode"
        self.name = name
        self.uid = "u-%d" % aid
        self.auth_json = "{}"
        self.status = "active"
        self.balance_total = 0
        self.balance_remain = 0
        self.cool_until = None
        self.last_used_at = None
        self.err_count = 0
        self.last_err_msg = ""
        self.last_err_at = None


class _FakeSession:
    def __init__(self):
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        pass


def _request(**scope):
    scope.setdefault("type", "http")
    return types.SimpleNamespace(scope=scope, headers={}, client=None)


def _anthropic_reply(text="pong", stop_reason="end_turn", tool=False):
    content = [{"type": "text", "text": text}]
    if tool:
        content.append({"type": "tool_use", "id": "toolu_1", "name": "read_file",
                        "input": {"path": "/x"}})
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-free",
        "content": content, "stop_reason": stop_reason,
        "usage": {"input_tokens": 11, "output_tokens": 7},
    }


@pytest.fixture()
def pool(monkeypatch):
    state = {"calls": [], "leases": [], "success": [], "failures": [], "picked": []}
    account = _Account(7, "alpha")

    # 两个号：第一台失败要能换到第二台（真实池子的最小形态）
    spare = _Account(8, "beta")

    def pick(db, request, key, model, realm, exclude):
        for candidate in (account, spare):
            if candidate.id not in exclude:
                return candidate
        return None

    monkeypatch.setattr(gateway, "_pick", pick)
    monkeypatch.setattr(gateway, "_echo_model", lambda request, body: str(body.get("model") or ""))
    monkeypatch.setattr(gateway, "_realm", lambda request: "")
    monkeypatch.setattr(gateway, "_public", lambda request: "freecode")
    monkeypatch.setattr(gateway, "_client_ip", lambda request: "127.0.0.1")
    monkeypatch.setattr(shared, "lease", lambda acc: True)
    monkeypatch.setattr(shared, "release", lambda acc: None)
    monkeypatch.setattr(shared, "note_success", lambda acc: state["success"].append(int(acc.id)))
    monkeypatch.setattr(shared, "note_failure",
                        lambda db, acc, **kw: state["failures"].append(kw))
    monkeypatch.setattr(gateway, "_bill", lambda *a, **kw: None)
    monkeypatch.setattr(fa, "ensure_token",
                        lambda db, acc, *, force=False: {"access_token": "tok",
                                                         "dpop_jwk": {"kty": "EC"},
                                                         "installation_id": "h1_x",
                                                         "identity": "ident"})
    return state, account


class TestBridge:
    def test_openai_request_is_translated_with_system_and_tools(self):
        body = {
            "model": "free",
            "messages": [
                {"role": "system", "content": "be nice"},
                {"role": "user", "content": "hi"},
            ],
            "max_tokens": 64,
            "temperature": 0.3,
            "response_format": {"type": "json_object"},
            "seed": 7,
            "tools": [{"type": "function",
                       "function": {"name": "read_file", "description": "read",
                                    "parameters": {"type": "object", "properties": {}}}}],
        }
        out = bridge.openai_to_anthropic(body)
        assert out["max_tokens"] == 64
        assert out["system"] == [{"type": "text", "text": "be nice"}]
        assert [m["role"] for m in out["messages"]] == ["user"]
        assert out["tools"][0]["name"] == "read_file"
        assert out["tools"][0]["input_schema"] == {"type": "object", "properties": {}}
        dropped = out.get("_dropped") or []
        assert "response_format" in dropped and "seed" in dropped

    def test_default_max_tokens_applied(self):
        out = bridge.openai_to_anthropic({"model": "free",
                                          "messages": [{"role": "user", "content": "hi"}]})
        assert out["max_tokens"] == bridge.DEFAULT_MAX_TOKENS

    def test_tool_use_reply_becomes_tool_calls(self):
        data = _anthropic_reply(text="call", stop_reason="tool_use", tool=True)
        out = bridge.anthropic_to_openai(data, "free")
        choice = out["choices"][0]
        assert choice["message"]["content"] == "call"
        assert choice["message"]["tool_calls"][0]["function"]["name"] == "read_file"
        assert json.loads(choice["message"]["tool_calls"][0]["function"]["arguments"]) == {"path": "/x"}
        assert choice["finish_reason"] == "tool_calls"
        assert out["usage"]["prompt_tokens"] == 11
        assert out["usage"]["completion_tokens"] == 7

    def test_stream_deltas_become_openai_chunks(self):
        tr = bridge.AnthropicToOpenAiStream("free")
        first = tr.feed("message_start", {"message": {"id": "msg_1", "model": "claude-free",
                                                      "usage": {"input_tokens": 9}}})
        assert first and first[0]["choices"][0]["delta"].get("role") == "assistant"
        chunks = tr.feed("content_block_delta", {"delta": {"type": "text_delta", "text": "po"}})
        assert chunks[0]["choices"][0]["delta"]["content"] == "po"
        tr.feed("message_delta", {"delta": {"stop_reason": "end_turn"},
                                  "usage": {"output_tokens": 4}})
        tail = tr.finish()
        assert tail and tail[-1]["choices"][0]["finish_reason"] == "stop"
        assert tr.usage["input_tokens"] == 9
        assert tr.usage["output_tokens"] == 4

    def test_count_tokens_counts_text(self):
        small = bridge.count_tokens({"messages": [{"role": "user", "content": "hi"}]})
        big = bridge.count_tokens({"messages": [{"role": "user", "content": "hi" * 400}]})
        assert 0 < small < big


class TestGatewayAttempt:
    def test_chat_completions_returns_openai_shape(self, pool, monkeypatch):
        captured = {}

        def fake_messages(payload, token, jwk, **kw):
            captured.update(payload)
            return _anthropic_reply("pong")

        monkeypatch.setattr(client, "messages", fake_messages)
        body = {"model": "free", "messages": [{"role": "user", "content": "hi"}]}
        payload, account, _ = gateway._attempt(object(), _request(), None, body, "", "chat")
        assert payload["object"] == "chat.completion"
        assert payload["choices"][0]["message"]["content"] == "pong"
        assert captured["model"] == endpoints.canonical_model("free")
        assert captured["messages"][0]["role"] == "user"
        assert pool[0]["success"] == [7]

    def test_network_error_retries_same_request(self, pool, monkeypatch):
        calls = {"n": 0}

        def flaky(payload, token, jwk, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise client.UpstreamError("boom", status=502, kind="network")
            return _anthropic_reply("second")

        monkeypatch.setattr(client, "messages", flaky)
        body = {"model": "free", "messages": [{"role": "user", "content": "hi"}]}
        payload, _, _ = gateway._attempt(object(), _request(), None, body, "", "chat")
        assert calls["n"] == 2
        assert payload["choices"][0]["message"]["content"] == "second"
        assert len(pool[0]["failures"]) == 1

    def test_auth_error_stops_immediately(self, pool, monkeypatch):
        calls = {"n": 0}

        def bad(payload, token, jwk, **kw):
            calls["n"] += 1
            raise client.UpstreamError("bad token", status=401, kind="auth")

        monkeypatch.setattr(client, "messages", bad)
        body = {"model": "free", "messages": [{"role": "user", "content": "hi"}]}
        with pytest.raises(client.UpstreamError):
            gateway._attempt(object(), _request(), None, body, "", "chat")
        assert calls["n"] == 1
        assert len(pool[0]["failures"]) == 1

    def test_no_account_raises_platform_rejected(self, monkeypatch):
        monkeypatch.setattr(gateway, "_pick", lambda *a: None)
        monkeypatch.setattr(gateway, "_echo_model", lambda request, body: "free")
        body = {"model": "free", "messages": [{"role": "user", "content": "hi"}]}
        with pytest.raises(shared.PlatformRejected) as caught:
            gateway._attempt(object(), _request(), None, body, "", "chat")
        assert caught.value.status == 503
        assert caught.value.code == "no_available_account"


class TestGatewayStream:
    def _prepare(self, monkeypatch, events):
        account = _Account(7)
        monkeypatch.setattr(gateway, "_realm", lambda request: "")
        monkeypatch.setattr(gateway, "_client_ip", lambda request: "127.0.0.1")
        monkeypatch.setattr(gateway, "_bill", lambda *a, **kw: None)
        monkeypatch.setattr(shared, "authenticate", lambda db, request, platform="": None)
        monkeypatch.setattr(shared, "release", lambda acc: None)
        monkeypatch.setattr(shared, "note_success", lambda acc: None)
        import admin.db as admin_db
        monkeypatch.setattr(admin_db, "SessionLocal", _FakeSession)
        monkeypatch.setattr(gateway, "_attempt",
                            lambda db, request, key, body, realm, kind, stream=False:
                            ("stream", {"model": "m"}, account, 0.0, "tok", {}, "", "", "free"))

        async def fake_stream(payload, token, jwk, **kw):
            for item in events:
                yield item

        monkeypatch.setattr(client, "stream_messages", fake_stream)

    def test_chat_stream_emits_openai_chunks_and_done(self, monkeypatch):
        events = [
            ("message_start", {"message": {"id": "msg_1", "usage": {"input_tokens": 3}}}),
            ("content_block_delta", {"delta": {"type": "text_delta", "text": "hi"}}),
            ("message_delta", {"delta": {"stop_reason": "end_turn"},
                               "usage": {"output_tokens": 2}}),
        ]
        self._prepare(monkeypatch, events)

        async def run():
            resp = await gateway._stream({"model": "free", "stream": True},
                                         _request(), "chat")
            chunks = [c async for c in resp.body_iterator]
            return resp, b"".join(chunks)

        resp, raw = asyncio.run(run())
        text = raw.decode("utf-8")
        assert resp.media_type == "text/event-stream"
        assert '"content": "hi"' in text or '"content":"hi"' in text
        assert "data: [DONE]" in text

    def test_messages_stream_passes_anthropic_events(self, monkeypatch):
        events = [("content_block_delta", {"delta": {"type": "text_delta", "text": "yo"}})]
        self._prepare(monkeypatch, events)

        async def run():
            resp = await gateway._stream({"model": "free", "stream": True},
                                         _request(), "messages")
            return [c async for c in resp.body_iterator]

        chunks = asyncio.run(run())
        text = b"".join(chunks).decode("utf-8")
        assert "event: content_block_delta" in text
        assert '"text": "yo"' in text


class TestDispatch:
    def test_models_path_lists_freecode_models(self, monkeypatch):
        import admin.db as admin_db
        monkeypatch.setattr(admin_db, "SessionLocal", _FakeSession)
        monkeypatch.setattr(shared, "authenticate", lambda db, request, platform="": None)
        monkeypatch.setattr(gateway, "_public", lambda request: "freecode")
        from admin.platform.freecode import platform_gateway as pg
        monkeypatch.setattr(pg, "live_models", lambda db, **kw: [
            {"id": "free", "name": "DeepSeek 4.1 Flash 12-14",
             "context": 200000, "max_output": 32768}])

        resp = asyncio.run(gateway.dispatch(_request(), "/v1/models"))
        data = json.loads(resp.body)
        assert data["object"] == "list"
        assert any(item["owned_by"] == "freecode" for item in data["data"])

    def test_unknown_path_returns_404(self):
        resp = asyncio.run(gateway.dispatch(_request(), "/v1/embed"))
        assert resp.status_code == 404

    def test_count_tokens_path(self):
        async def run():
            return await gateway.dispatch(_request(), "/v1/messages/count_tokens")

        resp = asyncio.run(run())
        assert "input_tokens" in json.loads(resp.body)


class TestService:
    def test_usable_requires_refresh_and_jwk(self):
        assert fa.usable({"refresh_token": "r", "dpop_jwk": {"kty": "EC"}})
        assert not fa.usable({"refresh_token": "r"})
        assert not fa.usable({"dpop_jwk": {}})

    def test_needs_refresh_when_access_missing_or_expiring(self):
        assert fa.needs_refresh({})
        assert fa.needs_refresh({"access_token": "a", "expires_at": 1})
        assert not fa.needs_refresh({"access_token": "a", "expires_at": 99999999999})

    def test_account_key_prefers_installation(self):
        acc = _Account(3)
        acc.auth_json = json.dumps({"installation_id": "h1_abc"})
        assert fa.account_key_of(acc) == "h1_abc"
        acc.auth_json = "not json"
        assert fa.account_key_of(acc) == "u-3"

    def test_public_view_hides_credentials(self):
        from admin.platform.freecode import platform_gateway as pg
        acc = _Account(5)
        acc.auth_json = json.dumps({"refresh_token": "fc_rt_secret", "installation_id": "h1_x",
                                    "expires_at": 1})
        view = json.dumps(pg.public_view(acc), ensure_ascii=False)
        assert "fc_rt_secret" not in view
        assert "refresh_token" not in view