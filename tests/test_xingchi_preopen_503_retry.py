"""Bounded HTTP 503 recovery before a native upstream response is owned."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules


@pytest.fixture
def waits(h):
    state = SimpleNamespace(delays=[], action=None)

    async def sleep(delay):
        assert lease.xa.inflight_snapshot()['counts'] == {}
        assert not lease.xa._STICKY_ACTIVE
        state.delays.append(delay)
        if state.action is not None:
            await state.action()

    runtime = SimpleNamespace(**vars(asyncio))
    runtime.sleep = sleep
    h.mp.setattr(lease.gw, 'asyncio', runtime)
    return state


def fail(status=503, body='temporary upstream failure', *, retry_after=None):
    raise lease.gw.client.UpstreamError(status, body, retry_after=retry_after)


@pytest.mark.parametrize('pool_size', [1, 2])
@pytest.mark.parametrize('stream', [False, True])
def test_503_then_success_reenters_native_admission(h, waits, pool_size, stream):
    h.reset_pool([{} for _ in range(pool_size)])
    affinity = h.affinity()
    lease.xa.sticky_set(affinity, 1)
    original_binding = lease.xa._STICKY[affinity]
    selected = []
    native_select = lease.gw._select_held_account

    def select(exclude, session_key, observation, key=None, *, reuse_owner=True):
        selected.append((set(exclude), session_key, key))
        return native_select(exclude, session_key, observation, key, reuse_owner=reuse_owner)

    async def inspect_wait():
        assert lease.xa._STICKY[affinity] == original_binding
        assert all(h.account(aid).cool_until is None for aid in range(1, pool_size + 1))

    waits.action = inspect_wait
    h.mp.setattr(lease.gw, '_select_held_account', select)
    source = lease.Source(lease.wire(lease.event()))

    def opened(*args, **kwargs):
        if len(h.opens) == 1:
            fail()
        return source

    h.transport = opened

    async def check():
        response = await h.forward(stream=stream)
        if stream:
            await lease.consume(response)
        assert response.status_code == 200
        assert len(h.opens) == len(selected) == 2
        assert waits.delays == [0.25]
        assert all(exclude == set() and sid == affinity and key is h.key
                   for exclude, sid, key in selected)
        assert all(row['counts']['counts'] == {'1': 1} for row in h.opens)
        assert source.close_calls == 1 and len(h.bill_calls) == 1
        assert lease.xa.sticky_get(affinity) == 1

    h.run(check())


@pytest.mark.parametrize('pool_size', [1, 3])
def test_repeated_503_uses_only_existing_outer_budget(h, waits, pool_size):
    h.reset_pool([{} for _ in range(pool_size)])
    h.transport = lambda *args, **kwargs: fail()

    async def check():
        response = await h.forward()
        assert response.status_code == 503
        assert json.loads(response.body)['error']['code'] == 'upstream_error'
        assert len(h.opens) == lease.gw.MAX_ATTEMPTS == 3
        assert waits.delays == [0.25, 0.75] and sum(waits.delays) == 1
        assert all(h.account(aid).status == 'active' and h.account(aid).cool_until is None
                   for aid in range(1, pool_size + 1))
        assert not h.bill_calls

    h.run(check())


def test_cancellation_during_backoff_stops_later_open(h, waits):
    entered = None

    async def check():
        nonlocal entered
        entered = asyncio.Event()

        async def pause():
            entered.set()
            await asyncio.Event().wait()

        waits.action = pause
        h.transport = lambda *args, **kwargs: fail()
        task = asyncio.create_task(h.forward())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await lease.cancel(task)
        finally:
            if not task.done():
                await lease.cancel(task)
        assert len(h.opens) == 1 and waits.delays == [0.25]
        assert lease.xa.inflight_snapshot()['counts'] == {} and not h.bill_calls

    h.run(check())


@pytest.mark.parametrize('change', ['disabled', 'full', 'key_scope'])
def test_backoff_rechecks_eligibility_capacity_and_key_scope(h, waits, change):
    h.reset_pool([dict(max_in_flight=1), dict(max_in_flight=1)])
    h.key.account_ids = '[1]'
    held = []

    async def change_pool():
        if change == 'disabled':
            h.update(1, status='disabled')
        elif change == 'full':
            held.append(lease.gw._AccountLease(1, None))
        else:
            h.key.account_ids = '[2]'
            h.update(2, status='disabled')

    waits.action = change_pool
    h.transport = lambda *args, **kwargs: fail()

    async def check():
        try:
            response = await h.forward()
            assert response.status_code == 503
            assert json.loads(response.body)['error']['code'] == 'no_account'
            assert len(h.opens) == 1 and waits.delays == [0.25]
        finally:
            for owned in held:
                owned.release()

    h.run(check())


def test_backoff_can_reselect_another_eligible_account(h, waits):
    h.reset_pool([{}, {}])

    async def change_pool():
        h.update(1, status='disabled')

    waits.action = change_pool
    source = lease.Source(lease.wire(lease.event()))
    h.transport = lambda *args, **kwargs: fail() if len(h.opens) == 1 else source

    async def check():
        response = await h.forward()
        assert response.status_code == 200
        assert [row['key'] for row in h.opens] == ['synthetic-key-1', 'synthetic-key-2']
        assert waits.delays == [0.25] and h.account(1).cool_until is None

    h.run(check())


@pytest.mark.parametrize('status', [401, 402, 403])
def test_permanent_account_switch_keeps_existing_rules(h, waits, status):
    h.reset_pool([{}, {}])
    source = lease.Source(lease.wire(lease.event()))
    h.transport = lambda *args, **kwargs: fail(status) if len(h.opens) == 1 else source

    async def check():
        response = await h.forward()
        assert response.status_code == 200 and len(h.opens) == 2
        assert [row['key'] for row in h.opens] == ['synthetic-key-1', 'synthetic-key-2']
        assert h.account(1).cool_until is not None and h.account(2).cool_until is None
        assert waits.delays == []

    h.run(check())


def test_429_uses_site_gate_without_switching_accounts(h, waits):
    h.reset_pool([{}, {}])
    h.transport = lambda *args, **kwargs: fail(429)

    async def check():
        response = await h.forward()
        assert response.status_code == 429
        assert json.loads(response.body)['error']['code'] == 'rate_limit_exceeded'
        assert 15 <= int(response.headers['Retry-After']) <= 120
        assert len(h.opens) == 1 and waits.delays == []
        assert all(h.account(aid).status == 'active' and h.account(aid).cool_until is None
                   for aid in (1, 2))
        assert lease.xa.inflight_snapshot()['counts'] == {}
        response = await h.forward()
        assert response.status_code == 429 and len(h.opens) == 1

    h.run(check())


def test_429_honors_standard_retry_after_header_without_switching(h, waits):
    h.reset_pool([{}, {}])
    h.transport = lambda *args, **kwargs: fail(429, retry_after='37')

    async def check():
        response = await h.forward()
        assert response.status_code == 429
        assert 36 <= int(response.headers['Retry-After']) <= 38
        assert len(h.opens) == 1 and waits.delays == []
        assert all(h.account(aid).cool_until is None for aid in (1, 2))

    h.run(check())


def test_503_does_not_reenable_a_previously_failed_account(h, waits):
    h.reset_pool([{}, {}, {}])
    source = lease.Source(lease.wire(lease.event()))

    def opened(*args, **kwargs):
        if len(h.opens) == 1:
            fail(401)
        if len(h.opens) == 2:
            fail()
        return source

    h.transport = opened

    async def check():
        response = await h.forward()
        assert response.status_code == 200 and len(h.opens) == lease.gw.MAX_ATTEMPTS
        assert [row['key'] for row in h.opens] == [
            'synthetic-key-1', 'synthetic-key-2', 'synthetic-key-2']
        assert h.account(1).cool_until is not None and h.account(2).cool_until is None
        assert waits.delays == [0.75]

    h.run(check())


@pytest.mark.parametrize('body', [
    '{"code":"INSUFFICIENT_BALANCE"}',
    '{"error":{"code":"INSUFFICIENT_BALANCE"}}',
    '{"code":"INSUFFICIENT_BALANCE","error":{"code":"temporary"}}',
    '{"error":{"code":"INSUFFICIENT_BALANCE"},"padding":"' + 'x' * 20000 + '"}',
])
def test_structured_balance_failure_is_not_transient(h, waits, body):
    h.transport = lambda *args, **kwargs: fail(body=body)

    async def check():
        response = await h.forward()
        assert response.status_code == 503 and len(h.opens) == 1
        assert waits.delays == [] and h.account(1).cool_until is None

    h.run(check())


@pytest.mark.parametrize('body', ['x' * 20000, '[' * 2000 + '0' + ']' * 2000])
def test_unbounded_error_classification_is_not_replayed(h, waits, body):
    h.transport = lambda *args, **kwargs: fail(body=body)

    async def check():
        response = await h.forward()
        assert response.status_code == 503 and len(h.opens) == 1
        assert waits.delays == []

    h.run(check())


@pytest.mark.parametrize('status', [400, 500, 502, 504])
def test_other_http_errors_do_not_gain_transient_retries(h, waits, status):
    h.transport = lambda *args, **kwargs: fail(status)

    async def check():
        response = await h.forward()
        assert response.status_code == status and len(h.opens) == 1
        assert waits.delays == []

    h.run(check())


@pytest.mark.parametrize('body', [
    'INSUFFICIENT_BALANCE',
    '<html>INSUFFICIENT_BALANCE</html>',
    '{"error":{"message":"INSUFFICIENT_BALANCE"}}',
    '{"code":"temporary","error":"INSUFFICIENT_BALANCE"}',
    '{broken',
])
def test_transient_classification_uses_structured_code_only(h, waits, body):
    source = lease.Source(lease.wire(lease.event()))
    h.transport = lambda *args, **kwargs: fail(body=body) if len(h.opens) == 1 else source

    async def check():
        response = await h.forward()
        assert response.status_code == 200 and len(h.opens) == 2
        assert waits.delays == [0.25]

    h.run(check())


@pytest.mark.parametrize('mode', ['responses', 'chat'])
@pytest.mark.parametrize('fold', [False, True])
def test_503_preserves_body_model_session_and_existing_fold_policy(h, waits, mode, fold):
    body = dict(model='synthetic-model', prompt_cache_key='synthetic-cache',
                instructions='synthetic instruction')
    items = [dict(role='user', content='value-%d' % index) for index in range(30)]
    body['input' if mode == 'responses' else 'messages'] = items
    original = copy.deepcopy(body)
    if fold:
        h.mp.setenv('XINGCHI_COMPACT_TURNS', '18')
        h.mp.setenv('XINGCHI_COMPACT_TAIL_USERS', '1')
    source = lease.Source(lease.wire(lease.event()))
    h.transport = lambda *args, **kwargs: fail() if len(h.opens) == 1 else source

    async def check():
        response = await h.forward(body=body, mode=mode, sid='stable-session')
        assert response.status_code == 200 and len(h.opens) == 2
        assert h.opens[0]['body'] == h.opens[1]['body']
        assert h.opens[0]['body']['prompt_cache_key'] == body['prompt_cache_key']
        assert h.opens[0]['body']['model'] == body['model']
        assert body == original and waits.delays == [0.25]
        assert lease.xa.sticky_get(h.affinity('stable-session')) == 1

    h.run(check())


@pytest.mark.parametrize('last_status', [429, 503])
def test_400_tightening_keeps_existing_mixed_open_upper_bound(h, waits, last_status):
    h.reset_pool([{}, {}, {}])
    h.mp.setenv('XINGCHI_COMPACT_TURNS', '18')
    h.mp.setenv('XINGCHI_COMPACT_TAIL_USERS', '1')

    def opened(*args, **kwargs):
        fail(400, 'reached 12 turns') if len(h.opens) % 3 else fail(last_status)

    h.transport = opened

    async def check():
        response = await h.forward(body=dict(input=[
            dict(role='user', content='value-%d' % index) for index in range(18)]))
        counts = [lease.gw._count_model_turns(row['body']) for row in h.opens]
        if last_status == 429:
            assert response.status_code == 429
            assert json.loads(response.body)['error']['code'] == 'rate_limit_exceeded'
            assert 15 <= int(response.headers['Retry-After']) <= 120
            assert len(h.opens) == lease.gw.MAX_TIGHTEN + 1 == 3
            # 收紧预算的口径属于实现细节（旧：reported//2；新：reported-5 且必须下降），
            # 这里只守真正的不变量：首轮原样 18 轮，之后每轮严格下降且低于上游报的 12 轮，
            # 否则就等于「折完了还是超限」，下一轮必然再吃 400。
            assert counts[0] == 18
            assert counts[1] < counts[0] and counts[2] < counts[1]
            assert all(count < 12 for count in counts[1:])
            assert waits.delays == [] and len({row['key'] for row in h.opens}) == 1
            assert all(h.account(aid).cool_until is None for aid in (1, 2, 3))
        else:
            assert response.status_code == 503
            assert len(h.opens) == lease.gw.MAX_ATTEMPTS * (lease.gw.MAX_TIGHTEN + 1) == 9
            # 只守真正的不变量：首轮是原样的 18 轮；被上游报了「12 轮」之后，后续每一次
            # 重开的请求要么是新一轮的原样 18，要么已经收紧到 12 轮以内 —— 不允许出现
            # 「被拒过还继续发 12+ 轮」的中间态。具体收紧到 6 还是 7 属于预算口径细节。
            assert counts[0] == 18
            assert all(count == 18 or count < 12 for count in counts)
            assert waits.delays == [0.25, 0.75]
            assert len({row['key'] for row in h.opens}) == 1

    h.run(check())


def test_unknown_connect_failure_does_not_gain_transient_same_account_retry(h, waits):
    h.reset_pool([{}, {}, {}, {}])

    def opened(*args, **kwargs):
        raise OSError('synthetic connect failure')

    h.transport = opened

    async def check():
        response = await h.forward()
        assert response.status_code == 503 and len(h.opens) == lease.gw.MAX_ATTEMPTS
        assert len({row['key'] for row in h.opens}) == lease.gw.MAX_ATTEMPTS
        assert waits.delays == []

    h.run(check())


@pytest.mark.parametrize('ending', ['reset', 'eof', 'terminal'])
@pytest.mark.parametrize('stream', [False, True])
def test_read_or_terminal_boundary_never_reopens(h, waits, ending, stream):
    partial = lease.wire(dict(type='response.output_text.delta', delta='value'))
    chunks = ([partial, ConnectionResetError('synthetic reset')] if ending == 'reset' else
              [partial] if ending == 'eof' else
              [lease.wire(lease.event()), AssertionError('read after terminal')])
    source = lease.Source(*chunks)

    async def check():
        response = await h.forward(source, stream=stream)
        if stream:
            sent = []

            async def send(message):
                sent.append(message['type'])

            async def receive():
                await asyncio.Event().wait()

            await response(dict(type='http', asgi={'spec_version': '2.4'}), receive, send)
            assert sent[0] == 'http.response.start'
        assert len(h.opens) == 1 and waits.delays == []
        assert source.close_calls == 1 and len(h.bill_calls) == 1
        if ending == 'terminal':
            assert source.read_calls == 1

    h.run(check())
