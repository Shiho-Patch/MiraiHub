"""Native account leases, affinity, stream cleanup, and billing integration."""
import asyncio
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from tests.helpers.native_sandbox import isolated_admin


@pytest.fixture(autouse=True)
def native_lease_modules(monkeypatch, tmp_path):
    with isolated_admin(monkeypatch, tmp_path) as modules:
        from admin.platform.xingchi.services import site_gate
        site_gate.reset()
        for name, relative in (
            ('admin.platform.xingchi', 'admin/platform/xingchi'),
            ('admin.platform.xingchi.services', 'admin/platform/xingchi/services'),
            ('admin.platform.xingchi.core', 'admin/platform/xingchi/core'),
        ):
            modules.package(name, relative)
        bindings = {
            'db_module': modules.get('admin.db'),
            'shared': modules.native('admin.platform.shared'),
            'gw': modules.native('admin.platform.xingchi.gateway'),
            'observe': modules.native('admin.platform.xingchi.observe'),
            'xa': modules.native('admin.platform.xingchi.services.accounts'),
        }
        models = modules.native('admin.models')
        for name in ('Account', 'ApiKey', 'SystemSetting'):
            bindings[name] = getattr(models, name)
        bindings['INFLIGHT_EVENTS'] = modules.native(
            'admin.platform.xingchi.inflight_events').INFLIGHT_EVENTS
        # These complete dependencies are exercised by dispatch and streaming.
        for name in ('admin.account_binding', 'admin.platform.xingchi.response_stream',
                     'admin.platform.xingchi.compaction', 'admin.platform.xingchi.core.client'):
            modules.native(name)
        for name, value in bindings.items():
            monkeypatch.setitem(globals(), name, value)
        try:
            yield
        finally:
            site_gate.reset()



def event(status='completed', **overrides):
    response = dict(id='synthetic-response', status=status, output=[],
                    usage=dict(input_tokens=7, output_tokens=3, total_tokens=10))
    response.update(overrides)
    return dict(type='response.' + status, response=response)


def seed_balance_failure_strike(account_id=1):
    """Model one prior real failure followed by a positive eligibility read."""
    identity = xa.account_identity_of(account_id)
    token = xa.begin_balance_unavailable(account_id, expected_identity=identity)
    assert token is not None
    assert xa.note_balance_unavailable(account_id, pending_token=token,
                                       expected_identity=identity)
    xa.clear_balance_unavailable(account_id)
    return identity


def wire(*events):
    return b''.join(b'data: ' + json.dumps(item).encode() + b'\n\n' for item in events)


class Source:
    def __init__(self, *chunks, block_read=False, block_close=False):
        self.chunks = list(chunks)
        self.read_entered, self.read_continue = threading.Event(), threading.Event()
        self.close_entered, self.close_continue = threading.Event(), threading.Event()
        self.block_read, self.block_close = block_read, block_close
        self.read_calls = self.close_calls = 0
        self.lock = threading.Lock()

    def read1(self, size):
        self.read_calls += 1
        self.read_entered.set()
        if self.block_read:
            assert self.read_continue.wait(15), 'synthetic read barrier timed out'
        with self.lock:
            item = self.chunks.pop(0) if self.chunks else b''
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.close_calls += 1
        self.close_entered.set()
        self.read_continue.set()
        if self.block_close:
            assert self.close_continue.wait(15), 'synthetic close barrier timed out'


async def wait_until(predicate, timeout=5):
    deadline = time.perf_counter() + timeout
    while not predicate():
        assert time.perf_counter() < deadline, 'bounded observation timed out'
        await asyncio.sleep(0.005)


async def cancel(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def settle():
    await wait_until(lambda: not gw._CLEANUP_TASKS)


def request(headers=None, body=None):
    payload = json.dumps(body or {}).encode()
    async def receive():
        return dict(type='http.request', body=payload, more_body=False)
    return Request(dict(type='http', http_version='1.1', method='POST', scheme='http',
                        path='/v1/responses', raw_path=b'/v1/responses', query_string=b'',
                        headers=[(k.lower().encode(), str(v).encode()) for k, v in (headers or {}).items()],
                        client=('127.0.0.1', 0), server=('127.0.0.1', 0)), receive)


class Harness:
    def __init__(self, monkeypatch, path):
        self.mp = monkeypatch
        self.engine = create_engine('sqlite:///' + path.as_posix(), connect_args={'check_same_thread': False})
        for table in (Account.__table__, ApiKey.__table__, SystemSetting.__table__):
            table.create(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.mp.setattr(db_module, 'SessionLocal', self.Session)
        self.mp.setattr(gw, 'SessionLocal', self.Session)
        self.writer = observe._writer
        self.routes, self.bill_calls, self.usage_rows, self.opens, self.sources, self.model_calls = [], [], [], [], [], []
        self.key = SimpleNamespace(id=101, platform='', account_id=None, account_ids='')
        self.mp.setattr(shared, 'key_row', lambda db, req: self.key)
        self.mp.setattr(shared, 'reasoning_effort_of_request', lambda req: '')
        self.mp.setattr(shared, 'record_usage', self.record_usage)
        native_bill = gw._bill
        def bill(*args, **kwargs):
            self.bill_calls.append(dict(account=args[1].id, usage=args[3], kwargs=copy.deepcopy(kwargs)))
            return native_bill(*args, **kwargs)
        self.mp.setattr(gw, '_bill', bill)
        self.native_open_stream = gw.client.open_stream
        self.mp.setattr(gw.client, 'open_stream', self.open_stream)
        self.mp.setattr(gw.client, 'list_models', self.list_models)
        self.transport = None
        for name in ('selection', 'lease_started', 'affinity_commit', 'lease_finished'):
            original = getattr(observe.RequestTrace, name)
            def capture(trace, *args, _name=name, _original=original, **kwargs):
                result = _original(trace, *args, **kwargs)
                self.routes.append(dict(trace=trace, method=_name, args=copy.deepcopy(args), after=trace._base()))
                return result
            self.mp.setattr(observe.RequestTrace, name, capture)
        self.reset_pool([{}])

    def reset_pool(self, rows):
        assert not xa.inflight_snapshot()['counts'], 'previous synthetic lease remained live'
        with self.Session() as db:
            db.query(Account).delete()
            db.query(ApiKey).delete()
            db.query(SystemSetting).delete()
            for index, settings in enumerate(rows, 1):
                values = dict(id=index, platform='xingchi', uid='synthetic-%d' % index, name='',
                              auth_json=json.dumps(dict(key='synthetic-key-%d' % index, balance=100-index)),
                              status='active', max_in_flight=None, balance_remain=0)
                settings = dict(settings)
                auth = settings.pop('auth', None)
                if auth is not None:
                    values['auth_json'] = json.dumps(auth)
                values.update(settings)
                db.add(Account(**values))
            db.commit()
        with xa._STICKY_LOCK:
            xa._STICKY.clear()
            xa._STICKY_ACTIVE.clear()
            xa._ACCOUNT_DROP_GENERATIONS.clear()
            xa._BALANCE_UNAVAILABLE.clear()
            xa._BALANCE_PENDING.clear()
            xa._BALANCE_FAILURE_STRIKES.clear()
            xa._STICKY_INVALIDATION_GENERATION = 0
        self.clear_cache()

    def clear_cache(self):
        for cache in (xa._inflight_cache, xa._base_cache):
            cache.update(value=None, at=0)

    def settings(self, values):
        with self.Session() as db:
            db.merge(SystemSetting(key=xa.INFLIGHT_SETTING_KEY, value=json.dumps(values)))
            db.commit()
        self.clear_cache()

    def account(self, aid=1):
        with self.Session() as db:
            return db.get(Account, aid)

    def update(self, aid=1, **values):
        with self.Session() as db:
            acc = db.get(Account, aid)
            for name, value in values.items():
                setattr(acc, name, value)
            db.commit()

    def select(self, sid='', trace=None, exclude=None, key=None):
        return gw._select_held_account(exclude or set(), sid, trace, key)

    def pick(self, sid='', **kwargs):
        with self.Session() as db:
            return xa.pick(db, session_key=sid, **kwargs)

    def record_usage(self, db, **kwargs):
        self.usage_rows.append(copy.deepcopy(kwargs))

    def open_stream(self, path, body, key, **kwargs):
        self.opens.append(dict(path=path, body=copy.deepcopy(body), key=key, counts=xa.inflight_snapshot()))
        if self.transport:
            return self.transport(path, body, key, **kwargs)
        assert self.sources, 'synthetic transport source not configured'
        return self.sources.pop(0)

    def list_models(self, key):
        self.model_calls.append(dict(key=key, counts=xa.inflight_snapshot()))
        return [dict(id='synthetic-model', object='model')]

    async def forward(self, source=None, *, stream=False, sid='case-session', mode='responses', body=None):
        if source is not None:
            self.sources.append(source)
        value = dict(model='synthetic-model', stream=stream)
        value.update(dict(messages=[dict(role='user', content='value')]) if mode == 'chat' else
                     dict(input=[dict(role='user', content='value')]))
        if body:
            value.update(body)
        return await gw._forward(request({'x-session-id': sid}), '/v1/responses', value, mode=mode, api_key=self.key)

    def affinity(self, sid='case-session'):
        return gw._affinity_key_of('sid:' + sid, self.key)

    def commit(self, acc, info, sid, state=None):
        gw._commit_affinity(sid, acc.id, state or dict(status='completed', terminal_received=True),
                            borrowed=info.get('affinity_borrowed', False), expected=info.get('affinity_token'),
                            selection_generation=info.get('affinity_selection_generation'))

    def run(self, coroutine):
        async def owned():
            try:
                return await coroutine
            finally:
                await settle()
        return asyncio.run(owned())

    @contextmanager
    def clock(self, value=100.0):
        original = sys.modules['time']
        controlled = SimpleNamespace(**{name: getattr(original, name) for name in dir(original) if not name.startswith('__')})
        now = [value]
        controlled.monotonic = lambda: now[0]
        with self.mp.context() as patch:
            patch.setitem(sys.modules, 'time', controlled)
            yield now


@pytest.fixture
def h(monkeypatch, tmp_path, native_lease_modules):
    for name in ('XINGCHI_ACCOUNT_INFLIGHT', 'XINGCHI_BASE_INFLIGHT', 'XINGCHI_MAX_INFLIGHT',
                 'XINGCHI_COMPACT_MODE', 'XINGCHI_COMPACT_MODE_FILE', 'XINGCHI_COMPACT_TURNS'):
        monkeypatch.delenv(name, raising=False)
    harness = Harness(monkeypatch, tmp_path / 'accounts.sqlite3')
    harness.output = tmp_path
    try:
        yield harness
    finally:
        try:
            assert xa.inflight_snapshot()['counts'] == {}, 'finite scenario leaked a held slot'
            assert not xa._STICKY_ACTIVE, 'finite scenario leaked an owner pin'
            assert not xa._BALANCE_PENDING, 'finite scenario left balance invalidation pending'
            assert not gw._CLEANUP_TASKS, 'finite scenario left a cleanup task'
        finally:
            harness.engine.dispose()


async def consume(response):
    return b''.join([chunk async for chunk in response.body_iterator])


def test_configuration_precedence(h):
    assert (xa.base_inflight(), xa.max_inflight(), xa.configured_inflight()) == (10, 10, 10)
    h.settings(dict(account_inflight=7, base_inflight=3))
    assert (xa.base_inflight(), xa.configured_inflight()) == (3, 7)
    h.mp.setenv('XINGCHI_ACCOUNT_INFLIGHT', '8')
    h.mp.setenv('XINGCHI_BASE_INFLIGHT', '5')
    h.mp.setenv('XINGCHI_MAX_INFLIGHT', '9')
    assert (xa.base_inflight(), xa.max_inflight(), xa.configured_inflight()) == (5, 9, 8)
    h.mp.setenv('XINGCHI_BASE_INFLIGHT', '50')
    assert xa.base_inflight() == 8
    h.mp.setenv('XINGCHI_MAX_INFLIGHT', '6')
    assert xa.base_inflight() == 6
    for name in ('XINGCHI_ACCOUNT_INFLIGHT', 'XINGCHI_BASE_INFLIGHT', 'XINGCHI_MAX_INFLIGHT'):
        h.mp.setenv(name, 'invalid')
    h.clear_cache()
    assert (xa.base_inflight(), xa.max_inflight(), xa.configured_inflight()) == (3, 10, 7)


def test_effective_hard_caps(h):
    h.settings(dict(account_inflight=2, base_inflight=1))
    h.reset_pool([dict(max_in_flight=value) for value in (None, 0, 8, 50, -1)])
    h.settings(dict(account_inflight=2, base_inflight=1))
    assert [xa.effective_inflight(h.account(i)) for i in (1, 2, 3, 4)] == [2, 2, 8, 10]
    assert {a.id for a in gw._session_call(xa.usable)} == {1, 2, 3, 4}
    assert xa.base_inflight() == 1


def test_dynamic_waterline_and_rank(h):
    h.reset_pool([dict(auth=dict(key='synthetic-a', balance=10.1, round_used=10000)),
                  dict(auth=dict(key='synthetic-b', balance=10.9))])
    h.settings(dict(base_inflight=4))
    assert h.pick().id == 2
    h.update(1, auth_json=json.dumps(dict(key='synthetic-a', balance=10.9, round_used=10000)),
             last_picked_at=datetime(2020, 1, 1))
    h.update(2, last_picked_at=datetime(2021, 1, 1))
    assert h.pick().id == 1
    h.update(2, last_picked_at=datetime(2020, 1, 1))
    assert h.pick().id == 1
    h.update(1, max_in_flight=1)
    xa.hold(1)
    for _ in range(4):
        xa.hold(2)
    assert xa.dynamic_target([h.account(1), h.account(2)]) == 5
    xa.hold(2)
    assert xa.dynamic_target([h.account(1), h.account(2)]) == 6
    xa.release(1)
    for _ in range(5):
        xa.release(2)


@pytest.mark.parametrize('setting,env,override,expected', [
    ({}, {}, None, 10),
    ({'base_inflight': 3}, {}, None, 3),
    ({'base_inflight': 3}, {'XINGCHI_BASE_INFLIGHT': '4'}, None, 4),
    ({'account_inflight': 3}, {}, None, 3),
    ({}, {'XINGCHI_ACCOUNT_INFLIGHT': '3'}, None, 3),
    ({}, {'XINGCHI_MAX_INFLIGHT': '3'}, None, 3),
    ({}, {}, 2, 2),
])
def test_soft_start_controls_real_ranked_admission(h, setting, env, override, expected):
    h.reset_pool([dict(max_in_flight=override), {}])
    h.settings(setting)
    for name, value in env.items():
        h.mp.setenv(name, value)
    leases = []
    try:
        selected = []
        for _ in range(expected + 1):
            acc, _info, lease = h.select()
            assert lease is not None
            selected.append(acc.id)
            leases.append(lease)
        assert selected[:2] == [1, 2]
        assert xa.inflight_snapshot()['counts'] == {
            '1': (expected + 2) // 2, '2': (expected + 1) // 2}
        assert h.opens == []
    finally:
        for lease in leases:
            lease.release()


def test_healthy_owner_precedence(h):
    h.reset_pool([dict(auth=dict(key='synthetic-a', balance=1, round_used=100000)),
                  dict(auth=dict(key='synthetic-b', balance=1000))])
    xa.sticky_set('owner', 1)
    for _ in range(4):
        xa.hold(1)
    state = {}
    assert h.pick('owner', selection_state=state).id == 1
    assert state['selection_reason'] == 'sticky_owner'
    for _ in range(4):
        xa.release(1)


def test_atomic_admission_24_threads(h):
    h.reset_pool([dict(max_in_flight=2), dict(max_in_flight=2)])
    barrier = threading.Barrier(24)
    def select():
        barrier.wait(timeout=5)
        return h.select()
    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(lambda _: select(), range(24)))
    leases = [lease for acc, info, lease in results if lease is not None]
    assert len(leases) == 4
    assert xa.inflight_snapshot()['counts'] == {'1': 2, '2': 2}
    assert len([acc for acc, info, lease in results if acc is None]) == 20
    assert h.opens == []
    for lease in leases:
        lease.release()


def test_full_pool_blocks_forward_and_models(h):
    h.update(max_in_flight=1)
    xa.sticky_set('unchanged', 1)
    before = dict(xa._STICKY)
    lease = gw._AccountLease(1, None)
    async def check():
        forward = await h.forward()
        models = await gw._models_response(h.key)
        assert forward.status_code == models.status_code == 503
        assert json.loads(forward.body)['error']['code'] == 'no_account'
        assert xa.inflight_of(1) == 1 and dict(xa._STICKY) == before
    h.run(check())
    assert h.opens == h.model_calls == []
    lease.release()


def test_late_reaped_lease_release_does_not_consume_replacement(h):
    stale = gw._AccountLease(1, None)
    with xa._INFLIGHT_LOCK:
        token, stamp = xa._INFLIGHT_LEASE[1][0]
        xa._INFLIGHT_LEASE[1][0] = (token, stamp - 20.0)
    dropped = xa.reap_stale_inflight(max_age_s=10.0)
    assert len(dropped) == 1 and dropped[0][0] == 1
    assert xa.inflight_of(1) == 0

    current = gw._AccountLease(1, None)
    stale.release()
    assert xa.inflight_of(1) == 1
    current.release()
    assert xa.inflight_of(1) == 0


def test_selection_failure_ownership(h):
    native_export = xa.export_record
    with h.mp.context() as patch:
        def rejected(acc):
            raise ValueError('synthetic export rejection')
        patch.setattr(xa, 'export_record', rejected)
        with pytest.raises(ValueError):
            h.select()
        assert xa.inflight_snapshot()['counts'] == {}
    native_session = h.Session
    class CloseFailure:
        def __init__(self):
            self.db = native_session()
        def __getattr__(self, name):
            return getattr(self.db, name)
        def close(self):
            self.db.close()
            raise RuntimeError('synthetic close rejection')
    revision = xa.inflight_snapshot()['revision']
    with h.mp.context() as patch:
        patch.setattr(gw, 'SessionLocal', CloseFailure)
        with pytest.raises(RuntimeError):
            h.select()
    assert xa.inflight_snapshot()['revision'] == revision + 2
    with h.mp.context() as patch:
        patch.setattr(xa, 'export_record', lambda acc: {**native_export(acc), 'key': ''})
        acc, info, lease = h.select()
        assert acc.id == 1 and lease is None and not info['key']
    assert xa.inflight_snapshot()['counts'] == {}


def test_active_owner_ttl_and_commit_order(h):
    async def check():
        with h.clock() as now:
            sid = h.affinity()
            xa.sticky_set(sid, 1)
            first = xa._STICKY[sid]
            source = Source(wire(event()))
            response = await h.forward(source, stream=True)
            now[0] += xa._STICKY_TTL_S + 1
            assert xa.sticky_get(sid) == 1
            assert xa._STICKY[sid] == first
            seen = []
            native = xa.sticky_commit
            def capture(key, aid, expected, **options):
                seen.append(xa._STICKY_ACTIVE.get((key, aid), 0))
                return native(key, aid, expected, **options)
            with h.mp.context() as patch:
                patch.setattr(xa, 'sticky_commit', capture)
                await consume(response)
            assert seen == [1] and xa._STICKY[sid][1] == now[0]
            assert not xa._STICKY_ACTIVE
    h.run(check())


def test_borrow_success_preserves_owner_tuple(h):
    h.reset_pool([dict(max_in_flight=1), dict(max_in_flight=1)])
    sid = h.affinity()
    xa.sticky_set(sid, 1)
    before = xa._STICKY[sid]
    owner = gw._AccountLease(1, None, affinity_key=sid)
    async def check():
        out = await h.forward(Source(wire(event())), stream=True, body=dict(input=[
            dict(role='user', content='synthetic-initial'),
            dict(role='assistant', content='synthetic-output'),
            dict(role='user', content='synthetic-next')]))
        assert out.headers['x-xingchi-account'] == '2'
        await consume(out)
        assert xa._STICKY[sid] == before
        assert xa.inflight_snapshot()['counts'] == {'1': 1}
    h.run(check())
    assert any(row['method'] == 'affinity_commit' and row['args'] == ('skipped_borrowed',) for row in h.routes)
    owner.release()


def test_borrow_failure_and_cancel_preserve_owner(h):
    h.reset_pool([dict(max_in_flight=1), dict(max_in_flight=1)])
    sid = h.affinity()
    xa.sticky_set(sid, 1)
    before = xa._STICKY[sid]
    owner = gw._AccountLease(1, None, affinity_key=sid)
    async def check():
        failed = await h.forward(Source(wire(event('failed', error=dict(code='synthetic_failure', message='failure')))), stream=True)
        await consume(failed)
        source = Source(block_read=True)
        response = await h.forward(source, stream=True)
        task = asyncio.create_task(consume(response))
        await wait_until(source.read_entered.is_set)
        await cancel(task)
        assert xa._STICKY[sid] == before and xa.inflight_snapshot()['counts'] == {'1': 1}
    h.run(check())
    owner.release()


def test_invalid_and_expired_owner_fallback(h):
    h.reset_pool([{}, {}])
    for expired in (False, True):
        with h.clock() as now:
            xa.sticky_set('fallback', 1)
            if expired:
                h.update(1, cool_until=None)
                now[0] += xa._STICKY_TTL_S + 1
            else:
                h.update(1, cool_until=datetime.utcnow() + timedelta(minutes=2))
            state = {}
            acc = h.pick('fallback', selection_state=state)
            assert state['selection_reason'] == ('owner_expired' if expired else 'owner_invalid')
            assert state['binding_token'] is None if expired else state['binding_token'][0] == 1
            assert xa.sticky_commit('fallback', acc.id, state['binding_token'],
                                    selection_generation=state['selection_generation'])
            assert xa.sticky_get('fallback') == acc.id


def test_unpin_does_not_renew_or_recreate(h):
    with h.clock() as now:
        for reason in ('failed', 'cancelled'):
            xa.sticky_set('idle', 1)
            before = xa._STICKY['idle']
            acc, info, lease = h.select('idle')
            now[0] += 2
            h.commit(acc, info, 'idle', dict(status=reason, terminal_received=False))
            lease.release()
            assert xa._STICKY['idle'] == before
        acc, info, lease = h.select('idle')
        xa.sticky_drop_account(1)
        lease.release()
        assert 'idle' not in xa._STICKY


def test_stream_and_nonstream_success_cas(h):
    async def check():
        with h.clock() as now:
            for stream in (False, True):
                sid = 'cas-' + str(stream)
                affinity = h.affinity(sid)
                xa.sticky_set(affinity, 1)
                source_old = Source(wire(event()), block_read=not stream)
                if stream:
                    older = await h.forward(source_old, stream=True, sid=sid)
                else:
                    older = asyncio.create_task(h.forward(source_old, sid=sid))
                    await wait_until(source_old.read_entered.is_set)
                now[0] += 1
                newer = await h.forward(Source(wire(event())), stream=stream, sid=sid)
                if stream:
                    await consume(newer)
                newest = xa._STICKY[affinity]
                now[0] += 1
                if stream:
                    await consume(older)
                else:
                    source_old.read_continue.set()
                    await older
                assert xa._STICKY[affinity] == newest
    h.run(check())


def test_cold_and_expired_selected_account_drop(h):
    for expired in (False, True):
        for action in ('drop', 'kill'):
            h.update(status='active')
            with h.clock() as now:
                sid = 'generation-' + str(expired) + action
                if expired:
                    xa.sticky_set(sid, 1)
                    now[0] += xa._STICKY_TTL_S + 1
                acc, info, lease = h.select(sid)
                assert info['affinity_token'] is None
                if action == 'drop':
                    xa.sticky_drop_account(acc.id)
                else:
                    gw._account_action(xa.kill, acc, 'synthetic invalidation')
                h.commit(acc, info, sid)
                lease.release()
                assert sid not in xa._STICKY


def test_generation_zero_unrelated_drop_and_legacy_signature(h):
    h.reset_pool([{}, {}])
    acc, info, lease = h.select('zero')
    assert info['affinity_selection_generation'] == 0
    xa.sticky_drop_account(2)
    h.commit(acc, info, 'zero')
    assert xa.sticky_get('zero') == acc.id
    lease.release()
    calls = []
    def legacy(key, aid, expected):
        calls.append((key, aid, expected))
        return True
    with h.mp.context() as patch:
        patch.setattr(xa, 'sticky_commit', legacy)
        gw._commit_affinity('legacy', 1, dict(status='completed', terminal_received=True))
    assert calls == [('legacy', 1, None)]


def test_models_success_and_error_share_lease(h):
    async def check():
        revision = xa.inflight_snapshot()['revision']
        out = await gw._models_response(h.key)
        assert out.status_code == 200 and h.model_calls[-1]['counts']['counts'] == {'1': 1}
        assert xa.inflight_snapshot()['revision'] == revision + 2
        seen = []
        def rejected(key):
            seen.append(xa.inflight_of(1))
            raise gw.client.UpstreamError(502, 'synthetic upstream failure')
        with h.mp.context() as patch:
            patch.setattr(gw.client, 'list_models', rejected)
            out = await gw._models_response(h.key)
        assert out.status_code == 502 and seen == [1]
        assert xa.inflight_snapshot()['revision'] == revision + 4
    h.run(check())


def test_models_cancel_holds_until_worker_finishes(h):
    h.update(max_in_flight=1)
    entered, resume = threading.Event(), threading.Event()
    def blocked(key):
        entered.set()
        assert resume.wait(10)
        return []
    async def check():
        with h.mp.context() as patch:
            patch.setattr(gw.client, 'list_models', blocked)
            task = asyncio.create_task(gw._models_response(h.key))
            await wait_until(entered.is_set)
            try:
                await cancel(task)
                assert xa.inflight_of(1) == 1
                assert h.select()[0] is None
            finally:
                resume.set()
            await wait_until(lambda: xa.inflight_of(1) == 0)
    h.run(check())


def test_late_selection_result_releases_owned_lease(h):
    entered, resume = threading.Event(), threading.Event()
    native = xa.export_record
    def blocked(acc):
        entered.set()
        assert resume.wait(10)
        return native(acc)
    async def check():
        with h.mp.context() as patch:
            patch.setattr(xa, 'export_record', blocked)
            task = asyncio.create_task(h.forward())
            await wait_until(entered.is_set)
            try:
                await cancel(task)
                assert xa.inflight_of(1) == 0
            finally:
                resume.set()
            await settle()
        assert xa.inflight_of(1) == 0 and h.opens == []
        assert xa.sticky_get(h.affinity()) is None
    h.run(check())


def test_late_open_result_is_closed_without_reopen(h):
    entered, resume = threading.Event(), threading.Event()
    source = Source(wire(event()))
    def blocked(path, body, key, **kwargs):
        entered.set()
        assert resume.wait(10)
        return source
    h.transport = blocked
    async def check():
        task = asyncio.create_task(h.forward())
        await wait_until(entered.is_set)
        try:
            await cancel(task)
            assert xa.inflight_of(1) == 0
        finally:
            resume.set()
        await wait_until(lambda: source.close_calls == 1)
        await settle()
        assert len(h.opens) == 1 and not h.bill_calls
        assert xa.sticky_get(h.affinity()) is None
    h.run(check())


def test_drain_and_relay_cancel_before_terminal(h):
    async def check():
        for stream in (False, True):
            source = Source(block_read=True)
            if stream:
                response = await h.forward(source, stream=True, sid='cancel-relay')
                task = asyncio.create_task(consume(response))
            else:
                task = asyncio.create_task(h.forward(source, sid='cancel-drain'))
            await wait_until(source.read_entered.is_set)
            await cancel(task)
            await settle()
            assert xa.inflight_of(1) == 0 and source.close_calls == 1
            assert xa.sticky_get(h.affinity('cancel-relay' if stream else 'cancel-drain')) is None
        assert len(h.opens) == 2
    h.run(check())


def test_owned_response_cancel_before_iteration(h):
    async def check():
        source = Source(wire(event()))
        response = await h.forward(source, stream=True)
        started = asyncio.Event()
        async def send(message):
            if message['type'] == 'http.response.start':
                started.set()
                await asyncio.Event().wait()
        async def receive():
            await asyncio.Event().wait()
        task = asyncio.create_task(response(dict(type='http', asgi={'spec_version': '2.4'}), receive, send))
        await asyncio.wait_for(started.wait(), 5)
        await cancel(task)
        assert source.read_calls == 0 and source.close_calls == 1
        assert xa.inflight_of(1) == 0 and len(h.bill_calls) == 1
        assert xa.sticky_get(h.affinity()) is None
    h.run(check())


def test_slow_source_close_releases_before_timeout(h):
    async def check():
        source = Source(wire(event()), block_close=True)
        response = await h.forward(source, stream=True)
        task = asyncio.create_task(consume(response))
        await wait_until(source.close_entered.is_set)
        try:
            assert xa.inflight_of(1) == 0
            assert len(h.bill_calls) == 1
            await asyncio.wait_for(asyncio.shield(task), 4.5)
            assert source.close_calls == 1 and gw._CLEANUP_TASKS
        finally:
            source.close_continue.set()
        await settle()
        assert source.close_calls == 1
    h.run(check())


def test_relay_wrapper_and_release_are_idempotent(h):
    async def check():
        source = Source(wire(event()))
        revision = xa.inflight_snapshot()['revision']
        response = await h.forward(source, stream=True)
        sent = []
        async def send(message):
            sent.append(message)
        async def receive():
            await asyncio.Event().wait()
        await response(dict(type='http', asgi={'spec_version': '2.4'}), receive, send)
        assert any(row['type'] == 'http.response.body' for row in sent)
        assert source.close_calls == len(h.bill_calls) == 1
        assert xa.inflight_snapshot()['revision'] == revision + 2
        assert xa.inflight_of(1) == 0
        await response._close_owned()
        assert response._finish_owned() is None
        assert xa.inflight_snapshot()['revision'] == revision + 2
        assert source.close_calls == len(h.bill_calls) == 1
    h.run(check())


def test_stream_billing_exactly_once_with_owned_state(h):
    async def check():
        success = await h.forward(Source(wire(event())), stream=True, sid='billing-terminal')
        await consume(success)
        assert success._finish_owned() is None
        blocked = Source(block_read=True)
        response = await h.forward(blocked, stream=True, sid='billing-cancel')
        task = asyncio.create_task(consume(response))
        await wait_until(blocked.read_entered.is_set)
        await cancel(task)
        assert response._finish_owned() is None
        assert len(h.bill_calls) == len(h.usage_rows) == 2
        assert h.bill_calls[0]['account'] == h.usage_rows[0]['account_id'] == 1
        assert h.bill_calls[0]['usage'] == dict(prompt_tokens=7, completion_tokens=3, total_tokens=10)
        assert h.bill_calls[1]['usage'] == {}
        assert all(row['deduct'] is False and row['charge_key'] is True for row in h.usage_rows)
        assert xa.sticky_get(h.affinity('billing-terminal')) == 1
        assert xa.sticky_get(h.affinity('billing-cancel')) is None
    h.run(check())


def test_nonstream_shared_sinks_and_truncation(h):
    async def check():
        native_drain, native_aggregate, native_commit = gw._drain, gw._aggregate, gw._commit_affinity
        stages = []
        def drain(*args, **kwargs):
            stages.append(('drain', kwargs['usage_sink'], kwargs['response_state']))
            return native_drain(*args, **kwargs)
        def aggregate(raw, body, mode, model, usage, state):
            stages.append(('aggregate', usage, state))
            return native_aggregate(raw, body, mode, model, usage, state)
        def commit(key, aid, state, **kwargs):
            stages.append(('commit', None, state))
            return native_commit(key, aid, state, **kwargs)
        completed = wire(event())
        failed = wire(event('failed', error=dict(code='synthetic_failure', message='failure')))
        fault = OSError('synthetic read failure')
        fault.partial = wire(event('failed', error=dict(code='synthetic_failure', message='failure'),
                                   usage=dict(input_tokens=2, output_tokens=0, total_tokens=2))) + b'data: {"type":'
        variants = [(Source(completed), True), (Source(failed), False), (Source(fault), False)]
        with h.mp.context() as patch:
            patch.setattr(gw, '_drain', drain)
            patch.setattr(gw, '_aggregate', aggregate)
            patch.setattr(gw, '_commit_affinity', commit)
            for index, (source, accepted) in enumerate(variants):
                before = len(h.bill_calls)
                out = await h.forward(source, sid='aggregate-%d' % index)
                recent = stages[-3:]
                assert [s[0] for s in recent] == ['drain', 'aggregate', 'commit']
                assert recent[0][1] is recent[1][1] is h.bill_calls[-1]['usage']
                assert recent[0][2] is recent[1][2] is recent[2][2]
                assert len(h.bill_calls) == before + 1
                assert (xa.sticky_get(h.affinity('aggregate-%d' % index)) == 1) is accepted
                if index == 2:
                    assert out.status_code == 200 and recent[2][2]['error_kind'] == 'synthetic_failure'
                    assert recent[2][2]['terminal_received'] and recent[2][2]['status'] == 'failed'
                    assert h.bill_calls[-1]['usage'] == dict(prompt_tokens=2, completion_tokens=0, total_tokens=2)
    h.run(check())


def test_terminal_acceptance_and_terminal_first_close(h):
    async def check():
        variants = [
            ('responses', event(), True),
            ('responses', event('incomplete', incomplete_details=dict(reason='max_output_tokens')), True),
            ('responses', event('failed', error=dict(code='synthetic_failure', message='failure')), False),
            ('responses', dict(type='response.completed', response=dict(status='failed')), False),
            ('responses', event(error=dict(code='synthetic_error', message='failure')), False),
            ('chat', event('incomplete', incomplete_details=dict(reason='unsupported_reason')), False),
        ]
        for index, (mode, terminal, accepted) in enumerate(variants):
            sid = 'predicate-%d' % index
            response = await h.forward(Source(wire(terminal)), stream=True, sid=sid, mode=mode)
            await consume(response)
            assert (xa.sticky_get(h.affinity(sid)) == 1) is accepted
        response = await h.forward(Source(wire(event())), stream=True, sid='terminal-first')
        first = await anext(response.body_iterator)
        assert b'response.completed' in first
        await response.body_iterator.aclose()
        assert xa.sticky_get(h.affinity('terminal-first')) == 1
        assert xa.inflight_of(1) == 0
    h.run(check())


def test_bounded_preopen_retry_and_send_guards(h):
    async def check():
        h.reset_pool([{}, {}, {}, {}])
        def switch(path, body, key, **kwargs):
            raise gw.client.UpstreamError(429, 'synthetic capacity error')
        h.transport = switch
        out = await h.forward()
        assert out.status_code == 429 and json.loads(out.body)['error']['code'] == 'rate_limit_exceeded'
        assert 15 <= int(out.headers['Retry-After']) <= 16
        assert len(h.opens) == 1
        assert xa.inflight_snapshot()['counts'] == {}
        # Clear the synthetic site-wide gate before unrelated transport checks.
        from admin.platform.xingchi.services import site_gate
        site_gate.reset()
        h.reset_pool([{}])
        h.opens.clear()
        h.transport = None
        body = dict(input=[dict(role='user', content='value-%d' % i) for i in range(18)], stream=True)
        def tighten(path, sent, key, **kwargs):
            if len(h.opens) == 1:
                raise gw.client.UpstreamError(400, 'reached 12 turns')
            return Source(wire(event()))
        h.transport = tighten
        with h.mp.context() as patch:
            patch.setenv('XINGCHI_COMPACT_TAIL_USERS', '1')
            source, sent = await gw._open_upstream_compaction('synthetic-key', body, 18, compact_mode='fold')
        source.close()
        assert 1 < len(h.opens) <= gw.MAX_TIGHTEN + 1
        assert len({row['key'] for row in h.opens}) == 1
        counts = [gw._count_model_turns(row['body']) for row in h.opens]
        # 收紧必须真降，且落进上游报的 12 轮以内；具体降到 6 还是 7 取决于预算口径
        # （旧实现 reported//2，新实现 reported-5），不是这条用例要守的契约。
        assert counts[1] < counts[0] and counts[1] < 12
        before = len(h.opens)
        with pytest.raises(gw.CompactionBlocked):
            await gw._open_upstream('synthetic-key', dict(input=[dict(role='user', content='value')], previous_response_id='synthetic-ref'))
        assert len(h.opens) == before
        h.transport = None
        before = len(h.opens)
        response = await h.forward(Source(OSError('synthetic interruption')), stream=True, sid='no-reopen')
        await consume(response)
        assert len(h.opens) == before + 1
    h.run(check())


@pytest.mark.parametrize('headers, expected', [
    ({'x-session-id': 'session', 'x-conversation-id': 'conversation', 'session_id': 'alias'}, 'sid:session'),
    ({'x-conversation-id': 'conversation', 'session_id': 'alias'}, 'sid:conversation'),
    ({'session_id': 'alias'}, 'sid:alias'),
    ({'Session_Id': '  alias  '}, 'sid:alias'),
    ({'x-session-id': ' ', 'x-conversation-id': 'conversation', 'session_id': 'alias'}, 'sid:conversation'),
    ({'x-session-id': '', 'x-conversation-id': ' ', 'session_id': 'alias'}, 'sid:alias'),
    ({'session_id': 'x' * 201}, 'sid:' + 'x' * 200),
    ({'session_id': ' '}, 'pck:synthetic-pck'),
    ({'idempotency-key': 'first'}, 'pck:synthetic-pck'),
    ({'idempotency-key': 'second'}, 'pck:synthetic-pck'),
])
def test_explicit_identity_priority_and_outbound_preservation(h, headers, expected):
    value = dict(input=[dict(role='user', content='value')], prompt_cache_key='synthetic-pck')
    assert gw._session_key_of(request(headers), value) == expected
    original = copy.deepcopy(value)
    sent = []
    async def check():
        source = Source(wire(event()))
        class Opener:
            def open(self, req, *, timeout):
                sent.append(dict(body=json.loads(req.data), headers=dict(req.header_items())))
                return source
        with h.mp.context() as patch:
            patch.setattr(gw.client, 'open_stream', h.native_open_stream)
            patch.setattr(gw.client, '_opener', lambda *args, **kwargs: Opener())
            out = await gw._forward(request(headers), '/v1/responses', value,
                                    mode='responses', api_key=h.key)
        assert out.status_code == 200
    h.run(check())
    assert value == original and sent[0]['body'] == original
    assert {name.lower() for name in sent[0]['headers']} == {
        'authorization', 'content-type', 'accept', 'user-agent', 'originator'}


@pytest.mark.parametrize('mode', ['responses', 'chat'])
def test_session_id_header_routing_survives_history_changes(h, mode):
    h.reset_pool([{}, {}])
    primary = h.key
    secondary = SimpleNamespace(id=102, platform='', account_id=None, account_ids='')
    for key, sid, aid in ((primary, 'shared', 2), (primary, 'other', 1), (secondary, 'shared', 1)):
        xa.sticky_set(gw._affinity_key_of('sid:' + sid, key), aid)
    field = 'messages' if mode == 'chat' else 'input'
    original = {field: [dict(role='user', content='original history'),
                        dict(role='assistant', content='previous reply'),
                        dict(role='user', content='next turn')], 'prompt_cache_key': 'shared-cache'}
    folded = copy.deepcopy(original)
    folded[field][0]['content'] = 'folded history'
    async def check():
        for key, sid, aid, body in ((primary, 'shared', 2, original), (primary, 'shared', 2, folded),
                                    (primary, 'other', 1, folded), (secondary, 'shared', 1, folded)):
            h.key = key
            h.sources.append(Source(wire(event())))
            before = copy.deepcopy(body)
            response = await gw._forward(request({'session_id': sid}), '/v1/responses', body,
                                         mode=mode, api_key=key)
            assert response.status_code == 200
            assert h.opens[-1]['key'] == 'synthetic-key-%d' % aid
            assert body == before
            assert xa.sticky_get(gw._affinity_key_of('sid:' + sid, key)) == aid
            assert xa.inflight_snapshot()['counts'] == {}
        assert len(h.bill_calls) == 4
    h.run(check())


def test_bounded_fallback_and_key_namespace(h):
    key = lambda body: gw._session_key_of(request(), body)
    body = dict(input=[dict(role='user', content='value'), dict(role='assistant', content='value'), 'ignored-a'])
    changed = copy.deepcopy(body)
    changed['input'][2] = 'ignored-b'
    assert key(body) == key(changed)
    assert key(dict(input=['x' * 128 + 'a'])) == key(dict(input=['x' * 128 + 'b']))
    assert key(dict(input=[{'n': ['a', 'b', 'c', 'd']}])) == key(dict(input=[{'n': ['a', 'b', 'c', 'e']}]))
    first = {str(i): 'value' for i in range(8)}
    assert key(dict(input=[dict(first, ninth='a')])) == key(dict(input=[dict(first, ninth='b')]))
    assert key(dict(input=[{'a': {'b': {'c': {'leaf': 'a'}}}}])) == key(dict(input=[{'a': {'b': {'c': {'leaf': 'b'}}}}]))
    assert gw._session_key_of(request({'x-session-id': 'x' * 201}), {}) == 'sid:' + 'x' * 200
    assert key(dict(prompt_cache_key='x' * 201)) == 'pck:' + 'x' * 200
    assert gw._affinity_key_of('sid:shared', SimpleNamespace(id=101)) != gw._affinity_key_of('sid:shared', SimpleNamespace(id=102))
    wrapper = SimpleNamespace(id=999, _key=SimpleNamespace(id=101))
    assert gw._affinity_key_of('sid:shared', wrapper) == 'key:101|sid:shared'
    assert gw._affinity_key_of('sid:shared', None) == 'key:0|sid:shared'
    assert gw._affinity_key_of('', None) == ''


def test_native_revision_sparse_snapshot_and_lock_boundary(h):
    observations = []
    native = INFLIGHT_EVENTS.notify
    def capture():
        acquired = xa._INFLIGHT_LOCK.acquire(blocking=False)
        if acquired:
            xa._INFLIGHT_LOCK.release()
        observations.append((acquired, xa.inflight_snapshot()))
        return native()
    before = xa.inflight_snapshot()['revision']
    with h.mp.context() as patch:
        patch.setattr(INFLIGHT_EVENTS, 'notify', capture)
        lease = gw._AccountLease(1, None)
        held = xa.inflight_snapshot()
        held['counts']['1'] = 99
        assert xa.inflight_snapshot() == dict(revision=before + 1, counts={'1': 1})
        lease.release()
        lease.release()
    assert observations == [(True, dict(revision=before + 1, counts={'1': 1})),
                            (True, dict(revision=before + 2, counts={}))]
    assert xa.inflight_snapshot() == dict(revision=before + 2, counts={})


def test_request_trace_actual_callers_and_writer_capture(h):
    async def check():
        h.reset_pool([dict(max_in_flight=1), dict(max_in_flight=1)])
        sid = h.affinity('trace-owner')
        xa.sticky_set(sid, 1)
        context = dict(input=[dict(role='user', content='synthetic-initial'),
                              dict(role='assistant', content='synthetic-output'),
                              dict(role='user', content='synthetic-next')])
        response = await h.forward(Source(wire(event())), stream=True, sid='trace-owner', body=context)
        await consume(response)
        owner = gw._AccountLease(1, None, affinity_key=sid)
        response = await h.forward(Source(wire(event())), stream=True, sid='trace-owner', body=context)
        await consume(response)
        owner.release()
        h.reset_pool([{}, {}])
        attempt = [0]
        def retry(path, body, key, **kwargs):
            attempt[0] += 1
            if attempt[0] == 1:
                raise gw.client.UpstreamError(401, 'synthetic account failure')
            return Source(wire(event()))
        h.transport = retry
        out = await h.forward(sid='trace-retry')
        assert out.status_code == 200
        assert all(type(row['trace']) is observe.RequestTrace for row in h.routes)
        responses = [job['data'] for job in h.writer.jobs if job['data']['kind'] == 'response']
        owner_row = next(row for row in responses if row.get('selection_reason') == 'sticky_owner')
        borrow_row = next(row for row in responses if row.get('selection_reason') == 'borrow_hard_full')
        retry_row = next(row for row in responses if row.get('attempts') == 2)
        assert owner_row['affinity_commit'] == 'committed' and owner_row['inflight_after'] == 0
        assert borrow_row['affinity_commit'] == 'skipped_borrowed' and borrow_row['inflight_after'] == 0
        assert retry_row['selected_account_id'] == 2 and retry_row['inflight_account_id'] == 2
        assert retry_row['affinity_commit'] == 'committed' and retry_row['inflight_after'] == 0
        for row in (owner_row, borrow_row, retry_row):
            trace = next(capture['trace'] for capture in h.routes if capture['trace'].trace_id == row['trace'])
            names = [capture['method'] for capture in h.routes if capture['trace'] is trace]
            assert all(name in names for name in ('selection', 'lease_started', 'affinity_commit', 'lease_finished'))
        h.reset_pool([{}, {}])
        trace = observe.RequestTrace('synthetic-stale', mode='responses', stream=True)
        acc, info, old = h.select('old-lease', trace=trace, exclude={2})
        acc, info, new = h.select('new-lease', trace=trace, exclude={1})
        before = trace._base()
        old.release()
        assert trace._base() == before
        new.release()
        trace.finish()
        serialized = json.dumps([job['data'] for job in h.writer.jobs])
        for forbidden in ('synthetic-key', 'synthetic-pck', 'binding_token', 'selection_generation', 'key:101|', 'sid:trace-owner'):
            assert forbidden not in serialized
        (h.output / 'routing-capture.json').write_text(json.dumps([job['data'] for job in h.writer.jobs], indent=2), encoding='utf-8')
    h.run(check())


def test_minimal_dependency_consumers_and_dispatch_auth_interface(h):
    async def check():
        before = xa.inflight_snapshot()['revision']
        response = await h.forward(mode='chat', body=dict(messages=[dict(role='user', content='value')], audio={}))
        assert response.status_code == 422 and not h.opens
        assert xa.inflight_snapshot()['revision'] == before
        text_response = event(output=[dict(id='synthetic-message', type='message', role='assistant', status='completed',
                                          content=[dict(type='output_text', text='value', annotations=[])])])
        response = await h.forward(Source(wire(text_response)), mode='chat', stream=True, sid='sentinel-text')
        raw = await consume(response)
        assert b'value' in raw and b'finish_reason' in raw
        assert xa.sticky_get(h.affinity('sentinel-text')) == 1
        fault = OSError('synthetic interruption')
        fault.partial = wire(event('failed', error=dict(code='synthetic_failure', message='failure'),
                                   usage=dict(input_tokens=2, output_tokens=0, total_tokens=2)))
        response = await h.forward(Source(fault), sid='sentinel-failure')
        assert response.status_code == 200
        assert h.bill_calls[-1]['usage'] == dict(prompt_tokens=2, completion_tokens=0, total_tokens=2)
        assert xa.sticky_get(h.affinity('sentinel-failure')) is None
        authenticated, consumed = [], []
        def authenticate(db, req, *, platform):
            authenticated.append((req, platform))
            return h.key
        async def forward(req, path, body, *, mode, api_key=None):
            consumed.append(('forward', api_key))
            return gw._err(200, 'synthetic', 'value')
        async def models(api_key=None):
            consumed.append(('models', api_key))
            return gw._err(200, 'synthetic', 'value')
        native_list = xa.list_accounts
        def list_accounts(db, key=None):
            consumed.append(('balance', key))
            return native_list(db, key=key)
        with h.mp.context() as patch:
            patch.setattr(shared, 'authenticate', authenticate)
            patch.setattr(gw, '_forward', forward)
            patch.setattr(gw, '_models_response', models)
            patch.setattr(xa, 'list_accounts', list_accounts)
            for path in ('/v1/responses', '/v1/models', '/v1/balance'):
                out = await gw.dispatch(request(body=dict(input='value')), path)
                assert out.status_code == 200
            assert [name for name, key in consumed] == ['forward', 'models', 'balance']
            assert all(key is h.key for name, key in consumed)
            assert all(platform == 'xingchi' for req, platform in authenticated)
            def internal(db, req, *, platform):
                return None
            patch.setattr(shared, 'authenticate', internal)
            await gw.dispatch(request(body=dict(input='value')), '/v1/responses')
            assert consumed[-1] == ('forward', None)
            rejection = shared.PlatformRejected(403, 'synthetic rejection', code='synthetic_rejected',
                                                headers={'X-Synthetic-Rejection': '1'})
            def rejected(db, req, *, platform):
                raise rejection
            patch.setattr(shared, 'authenticate', rejected)
            out = await gw.dispatch(request(body=dict(input='value')), '/v1/responses')
            assert out.status_code == 403 and out.headers['x-synthetic-rejection'] == '1'
            assert json.loads(out.body)['error']['code'] == 'synthetic_rejected'
    h.run(check())
