"""Offline counterexamples from the December 11 compatibility review."""
import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import pytest

from tests.helpers.xingchi_protocol import gateway as g
from tests.test_xingchi_compaction_budget import assert_exact, message, pair


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    for key in list(__import__('os').environ):
        if key.startswith('XINGCHI_COMPACT_'):
            monkeypatch.delenv(key, raising=False)
    g.stateful.reset()


def test_stateful_owner_and_snapshot_are_isolated():
    source = [message('user', 'first')]
    expected = copy.deepcopy(source)
    assert g.stateful.remember('same-id', source, owner='key:1|stateful')
    source[0]['content'][0]['text'] = 'changed after store'
    assert g.stateful.recall('same-id', owner='key:2|stateful') is None
    assert g.stateful.recall('same-id') is None
    result = g.stateful.recall('same-id', owner='key:1|stateful')
    assert result == expected
    result[0]['content'].clear()
    assert g.stateful.recall('same-id', owner='key:1|stateful') == expected
    assert g.stateful.remember('same-id', [message('user', 'other')], owner='key:2|stateful')
    assert g.stateful.recall('same-id', owner='key:1|stateful') == expected


def test_gateway_resolution_and_terminal_use_same_owner():
    seed = [message('user', 'seed')]
    state = dict(stateful_seed=seed, stateful_owner='key:1|stateful')
    g._capture_response_event({'type': 'response.completed', 'response': {
        'id': 'private', 'status': 'completed', 'output': []}}, {}, state)
    body = dict(previous_response_id='private', input='next')
    token = g._STATEFUL_OWNER.set('key:2|stateful')
    try:
        with pytest.raises(g.CompactionBlocked, match='stateful_history_unknown'):
            g._resolve_stateful(body)
    finally:
        g._STATEFUL_OWNER.reset(token)
    token = g._STATEFUL_OWNER.set('key:1|stateful')
    try:
        assert g._resolve_stateful(body)['input'] == seed + [message('user', 'next')]
    finally:
        g._STATEFUL_OWNER.reset(token)


@pytest.mark.parametrize('value', ['inf', 'NaN', '-1', '1e300', 'bad', {}, None])
def test_retry_after_rejects_invalid_values(value):
    assert g._retry_seconds(value, 15) == 15
    assert g._rate_limited({'retry_after': value}).headers['Retry-After'] == '15'


def test_retry_after_header_accepts_http_date_and_caps_delay():
    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=20), usegmt=True)
    delay = g._retry_after_from('', future)
    assert delay is not None and 1 <= delay <= 21
    far_future = format_datetime(datetime.now(timezone.utc) + timedelta(days=2), usegmt=True)
    assert g._retry_after_from('', far_future) == 120


def test_balance_classifier_reads_top_level_code_with_nested_message():
    raw = json.dumps({'code': ' insufficient_balance ', 'error': {'message': 'synthetic'}})
    assert g._http_balance_error(raw)['code'] == 'INSUFFICIENT_BALANCE'
    assert g._http_balance_error(json.dumps({'message': 'INSUFFICIENT_BALANCE'})) is None
    assert g._http_balance_error(json.dumps({'error': {
        'code': 'billing_error', 'message': 'synthetic billing failure'}}))['code'] == 'INSUFFICIENT_BALANCE'
    assert g._http_balance_error(json.dumps({'error': {
        'code': 'temporary', 'message': '账户余额不足，请充值'}}))['code'] == 'INSUFFICIENT_BALANCE'
    assert g._http_balance_error(json.dumps({'error': {
        'code': 'temporary', 'message': 'synthetic policy denial'}})) is None


def pressure_history():
    items = [message('user', 'first')]
    for i in range(75):
        items.extend(pair(i))
        # Configuration boundaries create extra model runs without tool budget.
        if i < 32:
            items.extend([message('assistant', 'thinking'),
                          {'type': 'configuration_update', 'id': 'config-%d' % i},
                          message('assistant', 'continued')])
    return items


def test_low_budget_high_runs_search_clears_old_rejection():
    items = pressure_history()
    body = dict(input=items)
    assert g._count_model_turns(body) < 90 and g._model_runs_of(body) > 99
    result, stats = g._apply_run_pressure(body, body, {
        'blocked_reason': 'protected_turns_exceed_target', 'quota_unavailable': True})
    assert result != body
    assert not stats.get('blocked_reason') and not stats.get('quota_unavailable')
    assert g._model_runs_of(result) <= 99
    assert g._count_model_turns(result) <= 100
    assert stats['items_before'] == len(items)
    assert stats['items_after'] == len(result['input'])
    assert stats['tool_calls_before'] == 75
    assert stats['tool_calls_after'] < stats['tool_calls_before']
    assert_exact(items, result['input'])
    assert not g._send_guard(result, stats).get('blocked_reason')


def test_force_tail_survives_history_normalization():
    source = [message('user', 'first')]
    for i in range(101):
        source.extend(pair(i))
    source.insert(1, {'type': 'agent_message', 'role': 'assistant',
                      'content': 'normalizable text'})
    normalized, _ = g.compaction.normalize_native_history(source)
    if normalized is source:
        source.insert(1, {'type': 'function_call', 'call_id': 'pending',
                          'name': 'synthetic', 'arguments': '{}'})
        normalized, _ = g.compaction.normalize_native_history(source)
    assert normalized is not source, 'exercise recursive normalization'
    direct, direct_stats = g._fold_body(dict(input=source), 50, aggressive=True,
                                       compact_mode='fold', force_tail=16)
    explicit, explicit_stats = g._fold_body(dict(input=normalized), 50, aggressive=True,
                                           compact_mode='fold', force_tail=16)
    assert direct == explicit
    assert direct_stats.get('blocked_reason') == explicit_stats.get('blocked_reason')
    assert direct_stats.get('tool_calls_after') == explicit_stats.get('tool_calls_after')


def test_session_limit_retries_once_same_key_with_new_body(monkeypatch):
    body = dict(input=pressure_history())
    sent = []
    def open_stream(path, value, key):
        sent.append((copy.deepcopy(value), key))
        if len(sent) == 1:
            raise g.client.UpstreamError(400, json.dumps({'error': {
                'code': 'session_turn_limit_exceeded', 'message': 'session limit'}}))
        return 'response'
    # Start with the original body to exercise error recovery independently
    # of the normal pre-send pressure reduction.
    monkeypatch.setattr(g, '_compact_fold', lambda body, *a, **kw: (body, {}))
    monkeypatch.setattr(g.client, 'open_stream', open_stream)
    response, result = asyncio.run(g._open_upstream_compaction('synthetic-key', body, 90))
    assert response == 'response' and len(sent) == 2
    assert sent[0][1] == sent[1][1]
    assert sent[0][0] != sent[1][0] == result
    assert g._model_runs_of(result) < g._model_runs_of(body)


def test_failed_matrix_keeps_original_and_its_error(monkeypatch):
    body = dict(input=pressure_history())
    stats = {'blocked_reason': 'unresolved_item_reference'}
    monkeypatch.setattr(g, '_fold_body', lambda *a, **kw: (body, stats))
    assert g._apply_run_pressure(body, body, stats) == (body, stats)


def test_final_wire_byte_guard_runs_after_folding(monkeypatch):
    monkeypatch.setenv('XINGCHI_MAX_PROMPT_BYTES', '300')
    monkeypatch.setenv('XINGCHI_FIT_CONTEXT', 'trim')
    original = dict(input=[message('user', 'small')])
    expanded = dict(input=[message('user', '中' * 200)])
    monkeypatch.setattr(g, '_compact_fold', lambda *a, **kw: (expanded, {}))
    def forbidden(*a, **kw):
        pytest.fail('over-byte request reached upstream')
    monkeypatch.setattr(g.client, 'open_stream', forbidden)
    with pytest.raises(g.ContextBudgetExceeded, match='UTF-8'):
        asyncio.run(g._open_upstream_compaction('synthetic-key', original, 90))
