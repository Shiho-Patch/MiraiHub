"""星驰请求观测切片：只验 `observe.py` 本身，不连网、不连库。

用例依赖模块级 `from admin.platform.xingchi import observe`：把
`admin/platform/xingchi/observe.py` 移走后本文件连收集都过不了（红），
这就是「观测代码缺失时用例会失败」的保证。
"""
from __future__ import annotations

import asyncio
import base64
import json

import pytest

from admin.platform.xingchi import observe
from admin.platform.xingchi import gateway


def _records(directory) -> list[dict]:
    paths = sorted(directory.glob("observe-*.jsonl"))
    assert paths, "没有落盘任何观测记录"
    lines = [line for path in paths
             for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def test_preparation_survives_both_filters_and_disk_readback(observe_dir):
    trace = observe.start('synthetic-review', mode='responses', stream=False)
    trace.request({'model': 'synthetic-model'})
    trace.preparation({'before': 102, 'after': 76, 'items_before': 512,
                       'items_after': 86, 'model_runs_before': 110,
                       'model_runs_after': 83, 'tail_forced': 32,
                       'budget_target_forced': 70, 'sanitized_encrypted': 2,
                       'converted_encrypted': 2, 'dropped_encrypted': 0,
                       'run_pressure': True, 'tool_calls_after': 'secret',
                       'blocked_reason': 'sensitive-diagnostic-value',
                       'input': 'private payload', 'encrypted_content': 'secret'})
    trace.finish('eof', http_status=200)
    assert observe.flush(5)
    rows = _records(observe_dir)
    assert len(rows) == 2 and rows[0]['kind'] == 'request' and rows[1]['kind'] == 'response'
    assert 'tail_forced' not in rows[0]
    row = rows[1]
    assert row['tail_forced'] == 32 and row['model_runs_after'] == 83
    assert row['items_before'] == 512 and row['items_after'] == 86
    assert row['converted_encrypted'] == 2 and row['run_pressure'] is True
    assert row['fold_blocked'] is True and row['fold_blocked_reason'] == 'other'
    assert 'tool_calls_after' not in row and 'input' not in row
    assert 'secret' not in json.dumps(rows) and 'private payload' not in json.dumps(rows)
    assert 'sensitive-diagnostic-value' not in json.dumps(rows)


def test_real_upstream_preparation_merges_repair_and_fold_receipts(observe_dir, monkeypatch):
    trace = observe.start('synthetic-egress', mode='responses', stream=False)
    opaque = base64.urlsafe_b64encode(b'\x80' + b'\x11' * 72).decode('ascii')
    body = {'input': [{'type': 'message', 'role': 'user', 'content': [
        {'type': 'encrypted_content', 'encrypted_content': 'synthetic plaintext'},
        {'type': 'encrypted_content', 'encrypted_content': opaque},
    ]}]}
    trace.request({'model': 'synthetic-model'})
    monkeypatch.setattr(gateway, '_resolve_stateful', lambda value: value)
    monkeypatch.setattr(gateway, '_strip_history_reasoning', lambda value: (value, 0))
    monkeypatch.setattr(gateway, '_fit_context', lambda value: (value, {}))
    monkeypatch.setattr(gateway, '_compaction_policy', lambda: ('fold', 90))
    def fold(candidate, *_args, **_kwargs):
        return candidate, {'before': 102, 'after': 76, 'model_runs_before': 110,
                           'model_runs_after': 83, 'tail_forced': 32,
                           'budget_target_forced': 70, 'run_pressure': True}
    monkeypatch.setattr(gateway, '_compact_fold', fold)
    monkeypatch.setattr(gateway.client, 'open_stream', lambda *_args, **_kwargs: object())
    token = gateway._PREPARATION_OBSERVER.set(trace)
    try:
        response, sent = asyncio.run(gateway._open_upstream('synthetic-key', body))
    finally:
        gateway._PREPARATION_OBSERVER.reset(token)
    assert response is not None
    assert sent['input'][0]['content'] == [
        {'type': 'input_text', 'text': 'synthetic plaintext'},
        {'type': 'encrypted_content', 'encrypted_content': opaque},
    ]
    trace.finish('eof', http_status=200)
    assert observe.flush(5)
    row = next(item for item in _records(observe_dir) if item['kind'] == 'response')
    assert row['sanitized_encrypted'] == 2
    assert row['converted_encrypted'] == 1 and row['dropped_encrypted'] == 0
    assert row['tail_forced'] == 32 and row['budget_target_forced'] == 70
    assert row['model_runs_after'] == 83 and row['run_pressure'] is True


def test_blocked_preparation_reason_is_restricted_and_persisted(observe_dir, monkeypatch):
    trace = observe.start('synthetic-blocked', mode='responses', stream=False)
    body = {'input': [{'type': 'message', 'role': 'user', 'content': 'synthetic'}]}
    monkeypatch.setattr(gateway, '_compact_fold', lambda *_args, **_kwargs: (
        body, {'blocked_reason': 'unresolved_item_reference',
               'items_before': 1, 'items_after': 1}))
    token = gateway._PREPARATION_OBSERVER.set(trace)
    try:
        with pytest.raises(gateway.CompactionBlocked):
            asyncio.run(gateway._open_upstream_compaction('synthetic-key', body, 90))
    finally:
        gateway._PREPARATION_OBSERVER.reset(token)
    trace.finish('error', http_status=422, error_kind='compaction_blocked')
    assert observe.flush(5)
    rows = _records(observe_dir)
    response = next(row for row in rows if row['kind'] == 'response')
    assert response['fold_blocked'] is True
    assert response['fold_blocked_reason'] == 'unresolved_item_reference'
    assert response['items_before'] == response['items_after'] == 1


@pytest.fixture()
def observe_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XINGCHI_OBSERVE", "1")
    monkeypatch.setenv("XINGCHI_OBSERVE_DIR", str(tmp_path))
    return tmp_path


def test_trace_lands_one_json_line_per_record(observe_dir):
    trace = observe.start("sk-session-abc", mode="responses", stream=True)
    assert trace is not None
    payload = {"model": "gpt-6.1-sol", "tools": 2,
               "body": observe.body_stats([
                   {"type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "hi"}]}])}
    assert observe.safe(trace, "request", payload) is None
    assert observe.safe(trace, "attempt") is None
    assert observe.safe(trace, "feed_line",
                        b'data: {"type":"response.completed","response":'
                        b'{"status":"completed","usage":{"input_tokens":3}}}\n\n') is None
    assert observe.safe(trace, "finish", "eof", http_status=200) is None
    assert observe.flush(5.0) is True

    records = _records(observe_dir)
    assert [record["kind"] for record in records] == ["request", "response"]
    request, response = records
    assert request["trace"] == response["trace"] == trace.trace_id
    assert request["mode"] == "responses" and request["stream"] is True
    assert request["schema"] == 3 and request["request_record"] == 1
    assert request["body"]["items"] == 1
    assert request["body"]["types"] == {"message": 1}
    assert "model_hash" in request and "model" not in request
    assert response["status"] == "completed" and response["close_reason"] == "eof"
    assert response["http_status"] == 200 and response["attempts"] == 1
    assert response["events"] == 1 and response["usage"] == {"input_tokens": 3}
    assert response["completed"] is True and response["terminal_received"] is True
    # 会话 key 只以 hash 出现，原文（含请求体文本）不得落盘
    assert request["session_hash"] == trace.session_hash != "sk-session-abc"
    dumped = json.dumps(records, ensure_ascii=False)
    assert "sk-session-abc" not in dumped and "gpt-6.1-sol" not in dumped


def test_safe_swallows_bad_event_names_and_oversized_fields(observe_dir):
    trace = observe.start("sk-safe", mode="responses", stream=False)
    # 非法事件名 / 空观测对象：getattr 之类的异常必须被 safe 吞掉
    assert observe.safe(trace, "no_such_event") is None
    assert observe.safe(None, "request", {}) is None
    assert observe.safe(trace, "finish", "eof", bad_keyword=1) is None  # 也不行，但不应抛

    long_value = "x" * 100000
    assert observe.safe(trace, "request", {
        "status": long_value, "error_kind": long_value,
        "http_status": 10 ** 30, "bytes": -1, "ttfb_ms": 3.5,
        "transport_stage": "bogus",
        "body": {"items": long_value, "chars": long_value,
                 "types": {"message": long_value}},
    }) is None
    observe.safe(trace, "finish", "eof", http_status=200, error_kind=long_value)
    assert observe.flush(5.0) is True

    records = _records(observe_dir)
    request = next(record for record in records if record["kind"] == "request")
    assert request["status"] == "x" * 128          # 字符串按 128 截断
    assert request["http_status"] == 10 ** 15      # 超大数值按上限截断
    assert "bytes" not in request                  # 负数非法 → 整字段丢弃
    assert request["ttfb_ms"] == 3.5               # 合法浮点保留
    assert request["transport_stage"] == "other"   # 非白名单阶段归一化
    assert request["body"]["types"] == {} and "items" not in request["body"]
    assert len(request["error_kind"]) == 128
    assert [record["kind"] for record in records] == ["request", "response"]


def test_transport_error_keeps_only_class_and_stage(observe_dir):
    trace = observe.start("sk-transport", mode="responses", stream=True)
    exc = ConnectionResetError(
        "upstream https://api.example.com/v1/responses?token=SECRET leaked body")
    exc.reason = RuntimeError("SOCKS tunnel closed; SECRET in text")
    assert observe.safe(trace, "transport_error", exc, stage="read") is None
    assert observe.safe(trace, "finish", "error", http_status=502) is None

    # 非白名单阶段归一化成 other；没有异常对象时也不补 exception 字段
    other = observe.start("sk-transport-2", mode="responses", stream=False)
    observe.safe(other, "transport_error", None, stage="weird")
    observe.safe(other, "finish", "eof", http_status=200)
    assert observe.flush(5.0) is True

    response, fallback = [record for record in _records(observe_dir)
                          if record["kind"] == "response"]
    assert response["transport_errors"] == 1
    assert response["transport_stage"] == "read"
    assert response["transport_exception"] == "ConnectionResetError"
    assert response["transport_cause"] == "RuntimeError"
    assert response["transport_after_bytes"] is False
    assert response["status"] == "error" and response["http_status"] == 502
    assert fallback["transport_stage"] == "other"
    assert "transport_exception" not in fallback

    dumped = json.dumps([response, fallback], ensure_ascii=False)
    for leaked in ("api.example.com", "SECRET", "leaked body", "token",
                   "SOCKS", "upstream "):
        assert leaked not in dumped
