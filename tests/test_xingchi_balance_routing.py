"""Native balance eligibility and context-aware account ownership."""
from __future__ import annotations

from datetime import datetime
import json
from types import SimpleNamespace

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules


@pytest.mark.parametrize('raw,remaining,synced,expected', [
    (0, 100, None, 0.0),
    (0.4, 0, None, 0.4),
    (-1, 0, None, -1.0),
    (None, 0, None, None),
    (None, 0, datetime(2026, 1, 1), 0.0),
    (None, 17, None, 17.0),
    ('invalid', 0, None, None),
    ('NaN', 0, None, None),
    ('Infinity', 0, None, None),
    (True, 0, None, None),
])
def test_known_balance_preserves_zero_fraction_and_unknown(h, raw, remaining, synced, expected):
    acc = SimpleNamespace(auth_json=json.dumps({'balance': raw}),
                          balance_remain=remaining, balance_synced_at=synced)
    assert lease.xa.known_balance_of(acc) == expected


@pytest.mark.parametrize('bound', [False, True])
@pytest.mark.parametrize('balance', [0, -1])
def test_known_empty_balance_is_ineligible_even_for_owner(h, bound, balance):
    xa = lease.xa
    h.reset_pool([dict(auth=dict(key='synthetic-a', balance=balance)),
                  dict(auth=dict(key='synthetic-b', balance=1))])
    if bound:
        xa.sticky_set('balance-owner', 1)
    assert h.pick('balance-owner').id == 2
    assert {a.id for a in lease.gw._session_call(xa.usable)} == {2}


def test_unknown_default_zero_stays_eligible(h):
    h.reset_pool([dict(auth=dict(key='synthetic-a'), balance_remain=0)])
    assert h.pick().id == 1
    assert lease.xa.known_balance_of(h.account()) is None


@pytest.mark.parametrize('body,mode,expected', [
    (dict(input='synthetic'), 'responses', False),
    (dict(input=[dict(role='system', content='synthetic'), dict(role='user', content='synthetic')]), 'responses', False),
    (dict(input=[dict(role='user', content='synthetic'), dict(role='assistant', content='synthetic')]), 'responses', True),
    (dict(input=[dict(type='function_call_output', call_id='synthetic', output='synthetic')]), 'responses', True),
    (dict(input=[dict(type='item_reference', id='synthetic')]), 'responses', True),
    (dict(input=[dict(type='compaction', encrypted_content='synthetic')]), 'responses', True),
    (dict(messages=[dict(role='user', content='synthetic')]), 'chat', False),
    (dict(messages=[dict(role='assistant', content='synthetic')]), 'chat', True),
    (dict(input=[dict(role='assistant', content='synthetic')], messages=[]), 'responses', True),
    (dict(input=[dict(role=[], type=[])]), 'responses', True),
])
def test_context_is_derived_from_original_protocol_history(h, body, mode, expected):
    assert lease.gw._has_context(body, mode=mode) is expected


@pytest.mark.parametrize('identity', ['header', 'cache', 'fingerprint'])
@pytest.mark.parametrize('stream', [False, True])
def test_fresh_request_does_not_reuse_shared_owner(h, identity, stream):
    gw, xa = lease.gw, lease.xa
    h.reset_pool([dict(auth=dict(key='synthetic-a', balance=100)),
                  dict(auth=dict(key='synthetic-b', balance=1))])
    headers = {'x-session-id': 'synthetic-shared'} if identity == 'header' else {}
    body = dict(model='synthetic-model', stream=stream,
                input=[dict(role='user', content='synthetic-initial')])
    if identity == 'cache':
        body['prompt_cache_key'] = 'synthetic-shared'
    request = lease.request(headers)
    async def forward():
        h.sources.append(lease.Source(lease.wire(lease.event())))
        response = await gw._forward(request, '/v1/responses', body, mode='responses', api_key=h.key)
        if stream:
            await lease.consume(response)
        return response
    first = h.run(forward())
    assert first.headers['X-Xingchi-Account'] == '1'
    h.update(2, auth_json=json.dumps(dict(key='synthetic-b', balance=1000)))
    second = h.run(forward())
    assert second.headers['X-Xingchi-Account'] == '2'


def test_context_continuation_preserves_explicit_owner(h):
    xa = lease.xa
    h.reset_pool([dict(auth=dict(key='synthetic-a', balance=10)),
                  dict(auth=dict(key='synthetic-b', balance=1000))])
    xa.sticky_set(h.affinity('synthetic-context'), 1)
    body = dict(input=[dict(role='user', content='synthetic-initial'),
                       dict(role='assistant', content='synthetic-output'),
                       dict(role='user', content='synthetic-next')])
    response = h.run(h.forward(lease.Source(lease.wire(lease.event())), sid='synthetic-context', body=body))
    assert response.headers['X-Xingchi-Account'] == '1'


@pytest.mark.parametrize('reference', ['previous_response_id', 'conversation', 'conversation_id'])
def test_stateful_reference_keeps_existing_guard_and_owner(h, reference):
    """还原不了的引用照样拒绝，且**不动**号绑定：没发请求就没有成功可言。"""
    xa = lease.xa
    sid = 'synthetic-stateful'
    xa.sticky_set(h.affinity(sid), 1)
    original = xa._STICKY[h.affinity(sid)]
    response = h.run(h.forward(sid=sid, body={reference: 'synthetic-reference'}))
    assert response.status_code == 422
    assert json.loads(response.body)['error']['code'] == 'compaction_unsupported'
    assert h.opens == []
    assert xa._STICKY[h.affinity(sid)] == original


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('bound', [False, True])
def test_confirmed_zero_drop_rejects_late_terminal_and_releases_slot(h, stream, bound):
    xa = lease.xa
    h.reset_pool([{}, {}])
    sid = 'synthetic-zero-terminal'
    affinity = h.affinity(sid)
    if bound:
        xa.sticky_set(affinity, 1)
    async def check():
        source = lease.Source(lease.wire(lease.event()), block_read=not stream)
        if stream:
            response = await h.forward(source, stream=True, sid=sid)
        else:
            pending = lease.asyncio.create_task(h.forward(source, sid=sid))
            await lease.wait_until(source.read_entered.is_set)
        with xa.account_lock(1):
            h.update(1, auth_json=json.dumps(dict(key='synthetic-key-1', balance=0)),
                     balance_remain=0, balance_synced_at=datetime(2026, 1, 1))
            xa.sticky_drop_account(1)
        if stream:
            await lease.consume(response)
        else:
            source.read_continue.set()
            response = await pending
        assert response.status_code == 200
        assert len(h.opens) == 1
        assert xa.sticky_get(affinity) is None
        assert h.pick(affinity).id == 2
        assert xa.inflight_snapshot()['counts'] == {}
    h.run(check())


def test_zero_committed_after_candidate_snapshot_is_rechecked_before_hold(h):
    xa = lease.xa
    h.reset_pool([{}, {}])
    native = xa.list_accounts
    updated = []
    def listing(db, key=None):
        rows = native(db, key=key)
        if not updated:
            updated.append(True)
            with xa.account_lock(1):
                h.update(1, auth_json=json.dumps(dict(key='synthetic-key-1', balance=0)),
                         balance_remain=0, balance_synced_at=datetime(2026, 1, 1))
                xa.sticky_drop_account(1)
        return rows
    h.mp.setattr(xa, 'list_accounts', listing)
    acc, info, held = h.select()
    try:
        assert acc.id == 2
        assert xa.inflight_snapshot()['counts'] == {'2': 1}
    finally:
        if held is not None:
            held.release()


@pytest.mark.parametrize('identity', ['header', 'cache'])
def test_shared_fresh_identity_and_zero_drop_reject_older_terminal(h, identity):
    gw, xa = lease.gw, lease.xa
    h.reset_pool([{}, {}])
    headers = {'x-session-id': 'synthetic-shared'} if identity == 'header' else {}
    body = dict(model='synthetic-model', stream=True, input=[dict(role='user', content='synthetic')])
    if identity == 'cache':
        body['prompt_cache_key'] = 'synthetic-shared'
    affinity = gw._affinity_key_of(gw._session_key_of(lease.request(headers), body), h.key)
    async def forward():
        h.sources.append(lease.Source(lease.wire(lease.event())))
        return await gw._forward(lease.request(headers), '/v1/responses', body, mode='responses', api_key=h.key)
    async def check():
        older = await forward()
        with xa.account_lock(1):
            h.update(1, auth_json=json.dumps(dict(key='synthetic-key-1', balance=0)),
                     balance_remain=0, balance_synced_at=datetime(2026, 1, 1))
            xa.sticky_drop_account(1)
        newer = await forward()
        assert newer.headers['X-Xingchi-Account'] == '2'
        await lease.consume(newer)
        certified = xa._STICKY[affinity]
        await lease.consume(older)
        assert xa._STICKY[affinity] == certified
        assert xa.sticky_get(affinity) == 2
        assert len(h.opens) == 2
        assert xa.inflight_snapshot()['counts'] == {}
    h.run(check())


def test_fresh_allocation_stays_inside_authenticated_key_scope(h):
    h.reset_pool([dict(auth=dict(key='synthetic-a', balance=1)),
                  dict(auth=dict(key='synthetic-b', balance=1000))])
    h.key.account_id = 1
    with h.Session() as db:
        db.add(lease.ApiKey(id=h.key.id, key_hash='synthetic-key-hash',
                            account_id=1, status='active'))
        db.commit()
    response = h.run(h.forward(lease.Source(lease.wire(lease.event())), sid='synthetic-fresh'))
    assert response.headers['X-Xingchi-Account'] == '1'


@pytest.mark.parametrize('kind', ['response.failed', 'error'])
@pytest.mark.parametrize('stream', [False, True])
def test_balance_failure_terminal_invalidates_without_replay_or_numeric_zero(h, kind, stream):
    gw, xa = lease.gw, lease.xa
    h.reset_pool([{}, {}])
    sid = 'synthetic-balance-failure'
    xa.sticky_set(h.affinity(sid), 1)
    queued = []
    h.mp.setattr(gw, '_queue_balance_refresh', lambda aid: queued.append((aid, xa.inflight_snapshot()['counts'])))
    failure = (lease.event('failed', error=dict(code='INSUFFICIENT_BALANCE', message='synthetic balance error'))
               if kind == 'response.failed' else dict(type='error', code='INSUFFICIENT_BALANCE', message='synthetic balance error'))
    async def check():
        response = await h.forward(lease.Source(lease.wire(failure)), stream=stream, sid=sid)
        raw = await lease.consume(response) if stream else response.body
        assert b'INSUFFICIENT_BALANCE' in raw
        assert response.status_code == (200 if stream or kind == 'response.failed' else 502)
        assert len(h.opens) == 1
        assert xa.known_balance_of(h.account(1)) == 99
        assert xa.sticky_get(h.affinity(sid)) is None
        assert h.pick(h.affinity(sid)).id == 2
        assert not queued and xa.balance_failure_strikes(1) == 1
    h.run(check())


def test_balance_failure_queue_error_keeps_terminal_and_slot_cleanup(h):
    gw, xa = lease.gw, lease.xa
    lease.seed_balance_failure_strike()
    def rejected(_aid):
        raise RuntimeError('synthetic queue rejection')
    h.mp.setattr(gw, '_queue_balance_refresh', rejected)
    async def check():
        failure = lease.event('failed', error=dict(code='INSUFFICIENT_BALANCE', message='synthetic balance error'))
        response = await h.forward(lease.Source(lease.wire(failure)), stream=True)
        raw = await lease.consume(response)
        assert b'INSUFFICIENT_BALANCE' in raw
        assert len(h.opens) == 1 and xa.inflight_snapshot()['counts'] == {}
        assert h.pick() is None
    h.run(check())


def test_balance_unavailable_generation_cannot_be_cleared_by_old_observation(h):
    xa = lease.xa
    h.reset_pool([{}, {}])
    observed = xa.account_generation_of(1)
    acc, info, held = h.select('synthetic-generation')
    try:
        xa.note_balance_unavailable(1)
        first = xa.account_generation_of(1)
        xa.note_balance_unavailable(1)
        second = xa.account_generation_of(1)
        assert observed < first < second
        assert h.pick().id == 2
        with xa.account_lock(1):
            assert xa.account_generation_of(1) != observed
            h.update(1, auth_json=json.dumps(dict(key='synthetic-key-1', balance=100)))
            xa.clear_balance_unavailable(1)
        assert xa.account_generation_of(1) == second
        h.commit(acc, info, 'synthetic-generation')
        assert xa.sticky_get('synthetic-generation') is None
        assert h.pick().id == 2  # the still-held slot makes the idle peer rank first
        held.release()
        assert h.pick().id == 1  # once idle, the recovered higher-balance account ranks first
    finally:
        held.release()


def test_zero_invalidated_after_hold_switches_before_upstream_handoff(h):
    gw, xa = lease.gw, lease.xa
    h.reset_pool([{}, {}])
    native = gw._select_held_account
    selected = []
    def held(*args, **kwargs):
        result = native(*args, **kwargs)
        selected.append(result[0].id)
        if len(selected) == 1:
            with xa.account_lock(1):
                h.update(1, auth_json=json.dumps(dict(key='synthetic-key-1', balance=0)),
                         balance_remain=0, balance_synced_at=datetime(2026, 1, 1))
                xa.sticky_drop_account(1)
        return result
    h.mp.setattr(gw, '_select_held_account', held)
    response = h.run(h.forward(lease.Source(lease.wire(lease.event()))))
    assert response.headers['X-Xingchi-Account'] == '2'
    assert selected == [1, 2]
    assert [entry['key'] for entry in h.opens] == ['synthetic-key-2']
    assert xa.inflight_snapshot()['counts'] == {}
