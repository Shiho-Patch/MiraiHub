"""Native maintenance, balance settlement, and retry interaction boundaries."""
from __future__ import annotations

import asyncio
from datetime import datetime
import importlib
import json
import threading
import time
from types import SimpleNamespace

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules


@pytest.fixture
def combined(h):
    rewards = importlib.import_module('admin.platform.xingchi.services.rewards')
    balance = importlib.import_module('admin.platform.xingchi.services.balance')
    lifecycle = importlib.import_module('admin.lifecycle')
    models = importlib.import_module('admin.models')
    for model in (models.XingchiRewardState, models.XingchiRewardEvent):
        model.__table__.create(h.engine)
    h.mp.setattr(rewards, 'SessionLocal', h.Session)
    h.mp.setattr(balance, 'SessionLocal', h.Session)
    state = lifecycle.Lifecycle()
    h.mp.setattr(lifecycle, '_SINGLETON', state)
    data = SimpleNamespace(h=h, balance=balance, rewards=rewards, lifecycle=state,
                           models=models, values={1: 88.8}, calls=[], before=None)
    with h.Session() as db:
        for row in db.query(lease.Account):
            auth = json.loads(row.auth_json)
            auth.update(access_token='synthetic-access-%d' % row.id,
                        refresh_token='synthetic-refresh-%d' % row.id)
            row.auth_json = json.dumps(auth)
            db.add(models.XingchiRewardState(account_id=row.id, last_run_at=datetime.utcnow()))
        db.commit()
    def upstream(path, *, method='GET', token='', body=None, **kwargs):
        data.calls.append(dict(path=path, method=method, token=token))
        if data.before:
            data.before(path, method)
        if path == '/api/v1/auth/refresh':
            return 200, dict(code=0, data=dict(access_token='synthetic-access-next',
                                              refresh_token='synthetic-refresh-next'))
        assert path.startswith('/api/v1/auth/me'), 'unexpected synthetic maintenance request'
        aid = int(token.rsplit('-', 1)[-1]) if token.rsplit('-', 1)[-1].isdigit() else 1
        return 200, dict(code=0, data=dict(balance=data.values[aid]))
    h.mp.setattr(rewards.pg, '_req', upstream)
    try:
        yield data
    finally:
        assert balance.stop(3), 'maintenance worker remained live'
        assert state.snapshot()['active_jobs'] == 0
        assert not rewards._INFLIGHT


def failure():
    return lease.event('failed', error=dict(code='INSUFFICIENT_BALANCE', message='synthetic balance error'))


def test_forced_balance_refresh_survives_busy_reward_slot(combined):
    c = combined
    with c.balance._LOCK:
        c.balance._REQUESTED.discard(1)
        c.balance._NEXT_REFRESH.pop(1, None)
    c.balance.queue_refresh(1)
    c.h.mp.setattr(c.rewards, '_acquire_slot', lambda _aid: False)

    result = c.balance.run_account(1)

    assert result['skipped'] == 'busy'
    assert c.balance._REQUESTED == {1}
    assert 1 not in c.balance._NEXT_REFRESH


@pytest.mark.parametrize('mode', ['responses', 'chat'])
@pytest.mark.parametrize('stream', [False, True])
def test_second_balance_error_queues_hint_then_worker_restores_eligibility(combined, mode, stream):
    c, h, xa = combined, combined.h, lease.xa
    h.update(balance_synced_at=datetime.utcnow())
    original_balance = json.loads(h.account().auth_json)['balance']
    async def check():
        response = await h.forward(lease.Source(lease.wire(failure())), stream=stream, mode=mode)
        raw = await lease.consume(response) if stream else response.body
        assert b'INSUFFICIENT_BALANCE' in raw and len(h.opens) == 1
        assert xa.inflight_snapshot()['counts'] == {} and not xa._BALANCE_PENDING
        assert xa.balance_unavailable(1) and c.calls == []
        assert c.balance._REQUESTED == set()
        assert xa.balance_failure_strikes(1) == 1
        assert json.loads(h.account().auth_json)['balance'] == original_balance
        assert xa.sticky_get(h.affinity()) is None
        # An independent positive live read restores admission but does not
        # erase the model-side failure strike.
        c.balance.queue_refresh(1)
        assert c.balance.run_account(1)['ok']
        assert not xa.balance_unavailable(1) and xa.balance_failure_strikes(1) == 1
        response = await h.forward(lease.Source(lease.wire(failure())), stream=stream, mode=mode)
        raw = await lease.consume(response) if stream else response.body
        assert b'INSUFFICIENT_BALANCE' in raw and len(h.opens) == 2
        assert xa.balance_unavailable(1) and c.balance._REQUESTED == {1}
        # The periodic frequency gate remains authoritative; model a due tick.
        with c.balance._LOCK:
            c.balance._NEXT_REFRESH.pop(1, None)
        c.lifecycle.mark_ready()
        assert c.balance.start()
        await lease.wait_until(lambda: not xa.balance_unavailable(1))
        assert json.loads(h.account().auth_json)['balance'] == 88.8
        assert h.pick().id == 1 and xa.sticky_get(h.affinity()) is None
        assert len(c.calls) == 2
        c.balance.queue_refresh(1)
        c.balance.queue_refresh(1)
        await asyncio.sleep(.03)
        assert len(c.calls) == 2 and c.balance._REQUESTED == {1}
        assert c.balance.stop(3)
    h.run(check())


def test_old_positive_observation_cannot_clear_a_new_terminal_generation(combined):
    c, h, xa = combined, combined.h, lease.xa
    entered, resume = threading.Event(), threading.Event()
    results = []
    def block(path, method):
        entered.set()
        assert resume.wait(5)
    c.before = block
    worker = threading.Thread(target=lambda: results.append(c.balance.run_account(1)), daemon=True)
    worker.start()
    assert entered.wait(3)
    try:
        async def check():
            response = await h.forward(lease.Source(lease.wire(failure())))
            assert b'INSUFFICIENT_BALANCE' in response.body
            assert xa.balance_unavailable(1) and not c.balance._REQUESTED
        h.run(check())
    finally:
        resume.set()
        worker.join(5)
    assert not worker.is_alive() and results[0]['skipped'] == 'stale_generation'
    assert h.account().balance_synced_at is None
    assert json.loads(h.account().auth_json)['balance'] == 99
    assert xa.balance_unavailable(1) and c.balance._REQUESTED == {1}


def test_positive_commit_and_clear_cannot_remove_another_terminal_pending(combined):
    c, h, xa = combined, combined.h, lease.xa
    read_entered, read_resume = threading.Event(), threading.Event()
    note_entered, note_resume = threading.Event(), threading.Event()
    results = []
    native_note = xa.note_balance_unavailable
    def block(path, method):
        read_entered.set()
        assert read_resume.wait(5)
    c.before = block
    async def check():
        source = lease.Source(lease.wire(failure()))
        response = await h.forward(source, stream=True)
        native_note(1)
        worker = threading.Thread(target=lambda: results.append(c.balance.run_account(1)), daemon=True)
        worker.start()
        assert read_entered.wait(3)
        loop = asyncio.get_running_loop()
        native_submit = loop.run_in_executor
        def submit(executor, work, *args):
            if getattr(work, '__qualname__', '') == '_submit_balance_cleanup.<locals>.settle':
                def before_settle():
                    note_entered.set()
                    assert note_resume.wait(5)
                    return work(*args)
                return native_submit(executor, before_settle)
            return native_submit(executor, work, *args)
        h.mp.setattr(loop, 'run_in_executor', submit)
        operation = asyncio.create_task(lease.consume(response))
        try:
            await lease.wait_until(note_entered.is_set)
            assert xa.inflight_snapshot()['counts'] == {} and xa._BALANCE_PENDING
            read_resume.set()
            await lease.wait_until(lambda: not worker.is_alive())
            assert results[0]['ok']
            assert 1 not in xa._BALANCE_UNAVAILABLE and xa.balance_unavailable(1)
            assert h.pick() is None
            assert json.loads(h.account().auth_json)['balance'] == 88.8
        finally:
            read_resume.set()
            note_resume.set()
            await operation
            worker.join(3)
        assert xa.balance_unavailable(1) and not xa._BALANCE_PENDING
    h.run(check())


@pytest.mark.parametrize('stream', [False, True])
def test_real_token_rotation_lock_does_not_hold_terminal_lease_or_loop(combined, stream):
    c, h, xa, gw = combined, combined.h, lease.xa, lease.gw
    entered, resume = threading.Event(), threading.Event()
    auth = json.loads(h.account().auth_json)
    auth.pop('access_token')
    h.update(auth_json=json.dumps(auth))
    def block(path, method):
        if path == '/api/v1/auth/refresh':
            entered.set()
            assert resume.wait(5)
    c.before = block
    async def check():
        source = lease.Source(lease.wire(failure()), block_read=not stream)
        if stream:
            response = await h.forward(source, stream=True)
        else:
            operation = asyncio.create_task(h.forward(source))
            await lease.wait_until(source.read_entered.is_set)
        c.lifecycle.mark_ready()
        assert c.balance.start()
        await lease.wait_until(entered.is_set)
        if stream:
            operation = asyncio.create_task(lease.consume(response))
        else:
            source.read_continue.set()
        try:
            await lease.wait_until(lambda: bool(xa._BALANCE_PENDING))
            assert xa.inflight_snapshot()['counts'] == {}
            assert c.lifecycle.snapshot()['active_jobs'] == 1
            assert gw._CLEANUP_TASKS and not c.balance._REQUESTED
            ticks = 0
            for _ in range(3):
                await asyncio.sleep(.005)
                ticks += 1
            assert ticks == 3 and not resume.is_set()
            operation.cancel()
            await asyncio.sleep(0)
            assert not any(item.cancelled() for item in gw._CLEANUP_TASKS)
        finally:
            resume.set()
            try:
                await operation
            except asyncio.CancelledError:
                pass
            await lease.settle()
        assert not xa._BALANCE_PENDING and len(h.opens) == 1
        assert c.balance.stop(3)
        info = json.loads(h.account().auth_json)
        assert info['refresh_token'] == 'synthetic-refresh-next'
    h.run(check())


@pytest.mark.parametrize('live,expected', [(0, 2), (None, 1), (.4, 1)])
def test_real_refresh_distinguishes_zero_unknown_and_fractional_eligibility(combined, live, expected):
    c, h, xa = combined, combined.h, lease.xa
    with h.Session() as db:
        db.add(lease.Account(id=2, platform='xingchi', uid='synthetic-2', status='active',
                            auth_json=json.dumps(dict(key='synthetic-key-2', balance=.3))))
        db.commit()
    c.values[1] = live
    xa.sticky_set('synthetic-owner', 1)
    result = c.balance.run_account(1)
    assert h.pick('synthetic-owner').id == expected
    assert result['ok'] is (live is not None)
    if live == 0:
        assert xa.sticky_get('synthetic-owner') is None and h.account().balance_synced_at is not None
    elif live is None:
        assert h.account().balance_synced_at is None
        assert json.loads(h.account().auth_json)['balance'] == 99
    else:
        assert h.account().balance_remain == 0 and xa.known_balance_of(h.account()) == .4


@pytest.mark.parametrize('pool_size', [1, 2])
def test_503_wait_rechecks_real_zero_refresh_before_the_next_open(combined, pool_size):
    c, h, xa, gw = combined, combined.h, lease.xa, lease.gw
    if pool_size == 2:
        with h.Session() as db:
            db.add(lease.Account(id=2, platform='xingchi', uid='synthetic-2', status='active',
                                auth_json=json.dumps(dict(key='synthetic-key-2', balance=1))))
            db.commit()
    delays = []
    async def sleep(delay):
        assert xa.inflight_snapshot()['counts'] == {}
        delays.append(delay)
        c.values[1] = 0
        assert (await asyncio.to_thread(c.balance.run_account, 1))['ok']
    runtime = SimpleNamespace(**vars(asyncio))
    runtime.sleep = sleep
    h.mp.setattr(gw, 'asyncio', runtime)
    def opened(*args, **kwargs):
        if len(h.opens) == 1:
            raise gw.client.UpstreamError(503, 'synthetic transient failure')
        return lease.Source(lease.wire(lease.event()))
    h.transport = opened
    async def check():
        response = await h.forward()
        assert response.status_code == (200 if pool_size == 2 else 503)
        assert [row['key'] for row in h.opens] == ['synthetic-key-1'] + (['synthetic-key-2'] if pool_size == 2 else [])
        assert delays == [.25] and h.account().cool_until is None
        assert xa.inflight_snapshot()['counts'] == {}
    h.run(check())


def test_503_cancel_and_worker_shutdown_keep_separate_owned_resources(combined):
    c, h, xa, gw = combined, combined.h, lease.xa, lease.gw
    entered, resume = threading.Event(), threading.Event()
    def block(path, method):
        entered.set()
        assert resume.wait(5)
    c.before = block
    async def sleep(delay):
        assert xa.inflight_snapshot()['counts'] == {}
        c.lifecycle.mark_ready()
        assert c.balance.start()
        await lease.wait_until(entered.is_set)
        await asyncio.Event().wait()
    runtime = SimpleNamespace(**vars(asyncio))
    runtime.sleep = sleep
    h.mp.setattr(gw, 'asyncio', runtime)
    def opened(*args, **kwargs):
        raise gw.client.UpstreamError(503, 'synthetic transient failure')
    h.transport = opened
    async def check():
        operation = asyncio.create_task(h.forward())
        try:
            await lease.wait_until(entered.is_set)
            await lease.cancel(operation)
            assert len(h.opens) == 1 and xa.inflight_snapshot()['counts'] == {}
            assert c.lifecycle.snapshot()['active_jobs'] == 1
            c.lifecycle.begin('shutdown', 'synthetic-shutdown')
            assert not c.balance.stop(0)
        finally:
            resume.set()
            assert c.balance.stop(3)
        assert h.account().balance_synced_at is None and len(c.calls) == 1
    h.run(check())


@pytest.mark.parametrize('history,scoped,expected', [(False, False, 2), (True, False, 1), (False, True, 1)])
def test_real_refresh_changes_fresh_rank_but_preserves_context_and_key_scope(combined, history, scoped, expected):
    c, h, xa = combined, combined.h, lease.xa
    with h.Session() as db:
        db.add(lease.Account(id=2, platform='xingchi', uid='synthetic-2', status='active',
                            auth_json=json.dumps(dict(key='synthetic-key-2', balance=1,
                                access_token='synthetic-access-2', refresh_token='synthetic-refresh-2'))))
        db.commit()
    sid = 'synthetic-shared'
    response = h.run(h.forward(lease.Source(lease.wire(lease.event())), sid=sid))
    assert response.headers['X-Xingchi-Account'] == '1'
    c.values[2] = 1000
    assert c.balance.run_account(2)['ok']
    if scoped:
        h.key.account_ids = '[1]'
    body = dict(input=[dict(role='user', content='synthetic-input')])
    if history:
        body['input'].extend([dict(role='assistant', content='synthetic-output'),
                              dict(role='user', content='synthetic-next')])
    response = h.run(h.forward(lease.Source(lease.wire(lease.event())), sid=sid, body=body))
    assert response.headers['X-Xingchi-Account'] == str(expected)
    assert len(h.opens) == 2
    rejected = h.run(h.forward(body=dict(previous_response_id='synthetic-reference')))
    assert rejected.status_code == 422 and len(h.opens) == 2


def test_real_zero_refresh_rejects_old_success_terminal_without_reopen(combined):
    c, h, xa = combined, combined.h, lease.xa
    async def check():
        response = await h.forward(lease.Source(lease.wire(lease.event())), stream=True)
        c.values[1] = 0
        assert (await asyncio.to_thread(c.balance.run_account, 1))['ok']
        await lease.consume(response)
        assert xa.sticky_get(h.affinity()) is None and len(h.opens) == 1
        assert xa.inflight_snapshot()['counts'] == {}
    h.run(check())


def test_cancelled_stream_late_terminal_queues_real_worker_without_reopening(combined):
    c, h, xa = combined, combined.h, lease.xa
    lease.seed_balance_failure_strike()
    source = lease.Source(lease.wire(failure()), block_read=True)
    async def check():
        response = await h.forward(source, stream=True)
        operation = asyncio.create_task(lease.consume(response))
        await lease.wait_until(source.read_entered.is_set)
        operation.cancel()
        try:
            await operation
        except asyncio.CancelledError:
            pass
        await lease.settle()
        assert xa.balance_unavailable(1) and not xa._BALANCE_PENDING
        assert c.balance._REQUESTED == {1} and c.calls == []
        assert xa.inflight_snapshot()['counts'] == {}
        assert source.close_calls == len(h.opens) == len(h.bill_calls) == 1
        c.lifecycle.mark_ready()
        assert c.balance.start()
        await lease.wait_until(lambda: not xa.balance_unavailable(1))
        assert json.loads(h.account().auth_json)['balance'] == 88.8
        assert len(c.calls) == len(h.opens) == len(h.bill_calls) == 1
        assert c.balance.stop(3)
    h.run(check())


def test_cleanup_and_normal_reinsert_reject_old_balance_observation(combined):
    c, h, xa = combined, combined.h, lease.xa
    def replace(path, method):
        with h.Session() as db:
            assert xa.cleanup_inactive_accounts(db, [1], mode='delete')['deleted'] == 1
        with h.Session() as db:
            row, created = xa.upsert(db, dict(email='synthetic-new@example.invalid',
                key='synthetic-new-key', access_token='synthetic-new-access', balance=7))
            assert created and row.id == 1
    c.before = replace
    result = c.balance.run_account(1)
    assert result['skipped'] == 'inactive'
    assert h.account().uid == 'synthetic-new@example.invalid'
    assert h.account().balance_synced_at is None and h.account().balance_remain == 7
    assert json.loads(h.account().auth_json)['access_token'] == 'synthetic-new-access'
