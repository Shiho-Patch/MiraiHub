from __future__ import annotations

import asyncio
import ast
import gzip
import importlib
import json
try:
    BaseExceptionGroup
except NameError:  # pragma: no cover - Python < 3.11 compatibility
    class BaseExceptionGroup(BaseException):
        pass
from pathlib import Path
import threading
import types

import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import ClientDisconnect
from tests.xingchi_inflight_fixtures import inflight_runtime

REPO = Path(__file__).resolve().parents[1]

def api():
    return importlib.import_module('admin.platform.xingchi.routers.inflight')

def events():
    return importlib.import_module('admin.platform.xingchi.inflight_events')

def parse(frame):
    lines = frame.splitlines()
    return lines[0].removeprefix('event: '), json.loads(lines[1].removeprefix('data: '))

class Request:
    disconnected = False
    async def is_disconnected(self):
        return self.disconnected

def run(coro):
    async def bounded():
        result = await asyncio.wait_for(coro, 4)
        await asyncio.sleep(0)
        remaining = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
        assert remaining == []
        return result
    return asyncio.run(bounded(), debug=True)

@pytest.fixture(autouse=True)
def clean(monkeypatch, inflight_runtime):
    global accounts
    accounts = inflight_runtime
    accounts._INFLIGHT.clear()
    if hasattr(accounts, '_INFLIGHT_REVISION'):
        accounts._INFLIGHT_REVISION = 0
    from admin import lifecycle
    lifecycle._SINGLETON = lifecycle.Lifecycle(clock=lambda: 0)
    lifecycle._SINGLETON.mark_ready()
    if (REPO / 'admin/platform/xingchi/routers/inflight.py').exists():
        route = api()
        assert route.INFLIGHT_EVENTS is events().INFLIGHT_EVENTS is accounts.INFLIGHT_EVENTS
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
        monkeypatch.setattr(route, 'CHECK_SECONDS', .005)
        monkeypatch.setattr(route, 'COALESCE_SECONDS', .001)
    yield
    accounts._INFLIGHT.clear()
    if 'admin.platform.xingchi.inflight_events' in __import__('sys').modules:
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0

def test_atomic_snapshot_contract(monkeypatch):
    # Complete real accounts module, with its normal lock and model imported.
    assert accounts.__file__ == str(REPO / 'admin/platform/xingchi/services/accounts.py')
    assert accounts.inflight_snapshot() == {'revision': 0, 'counts': {}}
    probes = []
    def notify():
        assert accounts._INFLIGHT_LOCK.acquire(blocking=False)
        accounts._INFLIGHT_LOCK.release()
        probes.append(accounts.inflight_snapshot())
    monkeypatch.setattr(accounts.INFLIGHT_EVENTS, 'notify', notify)
    assert accounts.hold(7) == 1
    saved = accounts.inflight_snapshot()
    assert accounts.hold(7) == 2
    assert saved == {'revision': 1, 'counts': {'7': 1}}
    assert accounts.release(7) is None
    assert accounts.release(7) is None
    assert accounts.release(7) is None
    assert accounts.inflight_snapshot() == {'revision': 4, 'counts': {}}
    assert [p['revision'] for p in probes] == [1, 2, 3, 4]
    assert all(set(p) == {'revision', 'counts'} for p in probes)

def test_revision_and_counts_are_one_atomic_state():
    barrier = threading.Barrier(5)
    faults = []
    def worker():
        barrier.wait()
        for _ in range(300):
            accounts.hold(8)
            sample = accounts.inflight_snapshot()
            # With only this ID and hold/release alternating, rev-count parity
            # always agrees when captured under the same authority lock.
            if (sample['revision'] - sample['counts'].get('8', 0)) % 2:
                faults.append(sample)
            accounts.release(8)
    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads: t.start()
    barrier.wait()
    for t in threads: t.join(timeout=2)
    assert all(not t.is_alive() for t in threads)
    assert faults == []
    assert accounts.inflight_snapshot() == {'revision': 2400, 'counts': {}}

def test_first_frame_changes_zero_clear_and_reconnect():
    async def case():
        stream = api().inflight_frames(Request())
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
        assert parse(await anext(stream)) == ('inflight', {'revision': 0, 'counts': {}})
        accounts.hold(11)
        assert parse(await anext(stream))[1] == {'revision': 1, 'counts': {'11': 1}}
        accounts.release(11)
        assert parse(await anext(stream))[1] == {'revision': 2, 'counts': {}}
        await stream.aclose()
        accounts.hold(11)
        reconnect = api().inflight_frames(Request())
        assert parse(await anext(reconnect))[1] == {'revision': 3, 'counts': {'11': 1}}
        await reconnect.aclose()
        accounts.release(11)
    run(case())

def test_arm_before_snapshot_mutation_cannot_be_lost(monkeypatch):
    original = accounts.inflight_snapshot
    mutated = False
    def racing_snapshot():
        nonlocal mutated
        if not mutated:
            mutated = True
            accounts.hold(9)
        return original()
    monkeypatch.setattr(accounts, 'inflight_snapshot', racing_snapshot)
    async def case():
        stream = api().inflight_frames(Request())
        assert parse(await anext(stream))[1]['counts'] == {'9': 1}
        accounts.hold(9)
        assert parse(await anext(stream))[1]['counts'] == {'9': 2}
        await stream.aclose()
        accounts.release(9); accounts.release(9)
    run(case())

def test_burst_is_latest_snapshot_and_one_pending_wakeup(monkeypatch):
    async def case():
        stream = api().inflight_frames(Request())
        await anext(stream)
        sub = next(iter(events().INFLIGHT_EVENTS.subscribers))
        calls = []
        real = sub.loop.call_soon_threadsafe
        def counted(*args, **kwargs):
            calls.append(args)
            return real(*args, **kwargs)
        monkeypatch.setattr(sub.loop, 'call_soon_threadsafe', counted)
        def burst():
            for _ in range(400): accounts.hold(4)
        workers = [threading.Thread(target=burst) for _ in range(3)]
        for t in workers: t.start()
        for t in workers: t.join(timeout=2)
        assert all(not t.is_alive() for t in workers)
        assert len(calls) == 1
        assert sub.pending is True
        assert not any(isinstance(v, (list, dict)) for v in vars(sub).values())
        assert parse(await anext(stream))[1]['counts'] == {'4': 1200}
        await stream.aclose()
        for _ in range(1200): accounts.release(4)
    run(case())

def test_default_limit_and_saturation_unavailable(monkeypatch):
    assert events().INFLIGHT_EVENTS.limit == 16
    async def case():
        hub = events().InflightEvents(limit=2)
        monkeypatch.setattr(api(), 'INFLIGHT_EVENTS', hub)
        first = api().inflight_frames(Request()); second = api().inflight_frames(Request())
        await anext(first); await anext(second)
        rejected = api().inflight_frames(Request())
        assert parse(await anext(rejected)) == ('unavailable', {'retry': True})
        with pytest.raises(StopAsyncIteration): await anext(rejected)
        assert len(hub.subscribers) == 2
        await first.aclose(); await second.aclose()
        assert len(hub.subscribers) == 0
    run(case())

def test_unconsumed_response_and_prestart_cancel_do_not_subscribe():
    async def case():
        response = await api().inflight_stream(Request(), True)
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
        await response.body_iterator.aclose()
        task = asyncio.create_task(anext(api().inflight_frames(Request())))
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
    run(case())

def test_cancellation_waiting_and_request_disconnect_cleanup():
    async def case():
        request = Request(); stream = api().inflight_frames(request)
        await anext(stream)
        waiter = asyncio.create_task(anext(stream))
        await asyncio.sleep(.001)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError): await waiter
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
        stream = api().inflight_frames(request)
        await anext(stream)
        request.disconnected = True
        with pytest.raises(StopAsyncIteration): await anext(stream)
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
    run(case())

def test_subscription_close_idempotent_and_closed_loop_discard():
    async def case():
        hub = events().InflightEvents()
        sub = hub.subscribe(); sub.close(); sub.close()
        assert len(hub.subscribers) == 0
        dead = hub.subscribe()
        class ClosedLoop:
            def call_soon_threadsafe(self, *args): raise RuntimeError('loop closed')
        dead.loop = ClosedLoop()
        hub.notify()
        assert len(hub.subscribers) == 0
    run(case())

def test_queued_wakeup_stays_single_across_arm_and_resample(monkeypatch):
    async def case():
        hub = events().InflightEvents()
        sub = hub.subscribe()
        callbacks = []
        class DeferredLoop:
            def call_soon_threadsafe(self, callback): callbacks.append(callback)
        sub.loop = DeferredLoop()
        hub.notify()
        assert len(callbacks) == 1
        sub.arm()
        # A new mutation after arm is covered by the already reserved callback.
        hub.notify()
        assert len(callbacks) == 1
        callbacks.pop()()
        assert sub.event.is_set() and sub.pending
        sub.arm()
        hub.notify()
        assert len(callbacks) == 1
        sub.arm()
        callbacks.pop()()
        assert not sub.event.is_set()  # stale notification adds no false data
        sub.close()
    run(case())

@pytest.mark.parametrize('blocking_kind', ['http.response.start', 'http.response.body'])
def test_actual_response_slow_send_deadline_and_cleanup(monkeypatch, blocking_kind):
    monkeypatch.setattr(api(), 'SEND_TIMEOUT_SECONDS', .01)
    async def case():
        response = await api().inflight_stream(Request(), True)
        sent = []
        async def send(message):
            sent.append(message['type'])
            if message['type'] == blocking_kind: await asyncio.Event().wait()
        with pytest.raises(asyncio.TimeoutError): await response.stream_response(send)
        assert blocking_kind in sent
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
    run(case())

def test_send_cancellation_propagates_and_finally_closes():
    async def case():
        response = await api().inflight_stream(Request(), True)
        async def send(message):
            if message['type'] == 'http.response.body': raise asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError): await response.stream_response(send)
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
    run(case())

def test_native_response_disconnect_listener_cancels_and_closes():
    async def case():
        response = await api().inflight_stream(Request(), True)
        body_sent = asyncio.Event()
        async def send(message):
            if message['type'] == 'http.response.body': body_sent.set()
        async def receive():
            await body_sent.wait()
            return {'type': 'http.disconnect'}
        await response({'type': 'http', 'asgi': {'version': '3.0'}}, receive, send)
        assert body_sent.is_set()
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
    run(case())

def test_idle_heartbeat_then_reauth_uses_synthetic_clock(monkeypatch):
    clock = [0.]
    monkeypatch.setattr(api(), 'time', types.SimpleNamespace(monotonic=lambda: clock[0]))
    async def case():
        stream = api().inflight_frames(Request())
        assert parse(await anext(stream))[0] == 'inflight'
        clock[0] = 15
        assert await anext(stream) == ': keepalive\n\n'
        clock[0] = 1800
        assert parse(await anext(stream)) == ('reauth', {})
        with pytest.raises(StopAsyncIteration): await anext(stream)
    run(case())

def test_draining_old_and_new_streams_end_without_business_lease():
    from admin import lifecycle
    async def case():
        stream = api().inflight_frames(Request())
        await anext(stream)
        state = lifecycle.get_lifecycle()
        state.begin('restart', 'synthetic-drain')
        assert parse(await anext(stream)) == ('draining', {'retry': False})
        with pytest.raises(StopAsyncIteration): await anext(stream)
        stream = api().inflight_frames(Request())
        assert parse(await anext(stream)) == ('draining', {'retry': False})
        with pytest.raises(StopAsyncIteration): await anext(stream)
        assert state.snapshot()['active_requests'] == 0
        assert state.try_admit('request') is None
    run(case())

def gzip_middleware(app):
    # Use the unchanged production class definition, without server startup.
    tree = ast.parse((REPO / 'admin/server.py').read_text(encoding='utf-8'))
    node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'ApiGZipMiddleware')
    namespace = {'gzip': gzip}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(REPO / 'admin/server.py'), 'exec'), namespace)
    return namespace['ApiGZipMiddleware'](app, minimum_size=0)

async def asgi_request(app, *, path='/api/xingchi/inflight/stream', method='GET',
                       headers=(), query=b'', on_body=None, send_hook=None):
    scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'},
             'http_version': '1.1', 'method': method, 'scheme': 'http', 'path': path,
             'raw_path': path.encode(), 'root_path': '', 'query_string': query,
             'headers': list(headers), 'client': ('synthetic-client', 1), 'server': ('synthetic', 80)}
    messages = []
    first = True
    async def receive():
        nonlocal first
        if first:
            first = False
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        await asyncio.Event().wait()
    async def send(message):
        messages.append(dict(message))
        if send_hook: await send_hook(message)
        if on_body and message['type'] == 'http.response.body' and message.get('body'):
            on_body(message['body'])
    await app(scope, receive, send)
    return messages

def real_parent_app():
    parent = importlib.import_module('admin.platform.xingchi.routers.accounts')
    app = FastAPI()
    app.include_router(parent.router)
    return app

@pytest.mark.parametrize('blocking_kind', ['http.response.start', 'http.response.body'])
def test_full_asgi_response_slow_transport_cleanup(monkeypatch, blocking_kind):
    from admin import security
    monkeypatch.setattr(security, 'verify_admin_token', lambda *args, **kwargs: {'sub': 'synthetic-admin'})
    monkeypatch.setattr(api(), 'SEND_TIMEOUT_SECONDS', .01)
    async def case():
        async def blocked(message):
            if message['type'] == blocking_kind: await asyncio.Event().wait()
        with pytest.raises((asyncio.TimeoutError, BaseExceptionGroup, ClientDisconnect)) as caught:
            await asgi_request(real_parent_app(), headers=[(b'x-admin-token', b'valid')], send_hook=blocked)
        def leaves(error):
            if isinstance(error, BaseExceptionGroup):
                return [leaf for child in error.exceptions for leaf in leaves(child)]
            if isinstance(error, ClientDisconnect):
                assert isinstance(error.__context__, asyncio.TimeoutError)
                return [error.__context__]
            return [error]
        errors = leaves(caught.value)
        assert len(errors) == 1 and isinstance(errors[0], asyncio.TimeoutError)
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
    run(case())

@pytest.mark.parametrize('query', [b'', b'token=valid', b'ticket=valid', b'jwt=valid'])
def test_real_auth_rejects_anonymous_and_query_credentials(monkeypatch, query):
    from admin import security
    monkeypatch.setattr(security, 'verify_admin_token', lambda *a, **k: (_ for _ in ()).throw(AssertionError('query not consulted')))
    async def case():
        messages = await asgi_request(real_parent_app(), query=query)
        assert messages[0]['status'] == 401
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
    run(case())

@pytest.mark.parametrize('headers,expected', [([(b'x-admin-token', b'valid')], [('valid', True)]),
    ([(b'cookie', b'admin_session=valid')], [('valid', True)]),
    ([(b'x-admin-token', b'expired'), (b'cookie', b'admin_session=valid')], [('expired', True), ('valid', True)])])
def test_real_parent_auth_headers_cookie_bind_and_stream_headers(monkeypatch, headers, expected):
    from admin import security, lifecycle
    calls = []
    def verify(token, request=None, require_bind=False):
        calls.append((token, require_bind))
        assert request.url.path == '/api/xingchi/inflight/stream'
        if token != 'valid': raise HTTPException(401, 'synthetic invalid')
        return {'sub': 'synthetic-admin'}
    monkeypatch.setattr(security, 'verify_admin_token', verify)
    async def case():
        app = real_parent_app()
        routes = [r for r in api().router.routes if getattr(r, 'path', None) == '/inflight/stream']
        assert len(routes) == 1 and routes[0].methods == {'GET'}
        assert routes[0].dependant.dependencies[0].call is security.require_admin
        state = lifecycle.get_lifecycle()
        def body(frame):
            assert state.snapshot()['active_requests'] == 0
            if frame.startswith(b'event: inflight'): state.begin('restart', 'synthetic-drain')
        wrapped = lifecycle.LifecycleMiddleware(gzip_middleware(app), state)
        messages = await asgi_request(wrapped, headers=[*headers, (b'accept-encoding', b'gzip')], on_body=body)
        assert messages[0]['status'] == 200
        actual = dict(messages[0]['headers'])
        assert actual[b'cache-control'] == b'no-store'
        assert actual[b'x-accel-buffering'] == b'no'
        assert actual[b'content-type'].startswith(b'text/event-stream')
        assert b'content-encoding' not in actual and b'content-length' not in actual
        assert b'access-control-allow-origin' not in actual
        frames = [m['body'].decode() for m in messages if m['type'] == 'http.response.body' and m.get('body')]
        assert [parse(frame)[0] for frame in frames] == ['inflight', 'draining']
        assert messages[-1].get('more_body') is False
        assert calls == expected
        blocked = await asgi_request(wrapped, path='/api/business')
        assert blocked[0]['status'] == 503
    run(case())

@pytest.mark.parametrize('headers,status', [([(b'x-admin-token', b'invalid')], 401),
                                          ([(b'cookie', b'admin_session=invalid')], 401),
                                          ([(b'cookie', b'admin_session=forbidden')], 403)])
def test_real_auth_failed_handshake_has_no_subscribers(monkeypatch, headers, status):
    from admin import security
    def verify(token, **kwargs): raise HTTPException(403 if token == 'forbidden' else 401, 'synthetic rejection')
    monkeypatch.setattr(security, 'verify_admin_token', verify)
    async def case():
        messages = await asgi_request(real_parent_app(), headers=headers)
        assert messages[0]['status'] == status
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
    run(case())

def test_exact_lifecycle_exemption_and_head_no_subscription():
    from admin import lifecycle
    path = '/api/xingchi/inflight/stream'
    for method in ('GET', 'HEAD'):
        assert lifecycle.is_drain_exempt(path, method)
        assert lifecycle.is_drain_exempt(path + '/', method)
    for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        assert not lifecycle.is_drain_exempt(path, method)
    for suffix in ('/child', 'ing', '/../concurrency'):
        assert not lifecycle.is_drain_exempt(path + suffix, 'GET')
    async def case():
        lifecycle.get_lifecycle().begin('restart', 'synthetic-drain')
        app = lifecycle.LifecycleMiddleware(real_parent_app(), lifecycle.get_lifecycle())
        messages = await asgi_request(app, method='HEAD')
        assert messages[0]['status'] == 405
        assert len(events().INFLIGHT_EVENTS.subscribers) == 0
    run(case())

def test_full_shared_serializer_helper_effective_limit_and_failure(monkeypatch):
    shared = importlib.import_module('admin.routers.accounts')
    monkeypatch.setattr(accounts, 'configured_inflight', lambda: 1)
    a = types.SimpleNamespace(id=4, platform='XiNgChI', max_in_flight=27)
    accounts.hold(4)
    assert shared._xingchi_inflight_fields(a) == {'inflight': 1, 'inflight_limit': 10}
    a.max_in_flight = None
    assert shared._xingchi_inflight_fields(a) == {'inflight': 1, 'inflight_limit': 1}
    a.max_in_flight = 0
    assert shared._xingchi_inflight_fields(a)['inflight_limit'] == 1
    a.platform = 'workbuddy'
    assert shared._xingchi_inflight_fields(a) == {}
    a.platform = 'xingchi'
    monkeypatch.setattr(accounts, 'effective_inflight', lambda _: (_ for _ in ()).throw(ValueError('synthetic')))
    assert shared._xingchi_inflight_fields(a) == {}
    accounts.release(4)

def test_real_list_serializer_keeps_pagination_filters_summary_other_fields(monkeypatch):
    shared = importlib.import_module('admin.routers.accounts')
    from admin import models
    from admin.platform import scope, shared as platform_shared
    a = models.Account(id=5, platform='xingchi', name='synthetic', uid='', enterprise_id='', domain='',
                       auth_json='{}', status='active', balance_total=2, balance_remain=1, max_in_flight=12)
    calls = []
    class Query:
        def all(self): return [a]
        def with_entities(self, *args): return self
        def scalar(self): return 1
        def offset(self, n): calls.append(('offset', n)); return self
        def limit(self, n): calls.append(('limit', n)); return self
    db = types.SimpleNamespace(query=lambda model: Query())
    monkeypatch.setattr(scope, 'from_request', lambda request: ('xingchi', 'synthetic-realm'))
    monkeypatch.setattr(scope, 'filter_accounts', lambda query, *args: calls.append(('scope', args[-2:])) or query)
    monkeypatch.setattr(platform_shared, 'list_page_params', lambda request: {'search': 'needle', 'status': 'active', 'sort': 'id', 'min_credits': 0, 'max_credits': 2, 'paginated': True, 'page': 2, 'page_size': 3})
    monkeypatch.setattr(platform_shared, 'apply_account_filters', lambda query, model, **kwargs: calls.append(('filter', kwargs)) or query)
    monkeypatch.setattr(platform_shared, 'account_order', lambda query, *args: query)
    monkeypatch.setattr(platform_shared, 'summarize_accounts_sql', lambda *args: {'synthetic-summary': 1})
    monkeypatch.setattr(shared, '_active_model_limits', lambda *args: {})
    for name, fields in [('_gateway_fields', {'gateway-marker': 1}), ('_credit_fields', {'credit-marker': 2}), ('_token_fields', {'token-marker': 3})]:
        monkeypatch.setattr(shared, name, lambda *args, _fields=fields: dict(_fields))
    accounts.hold(5)
    result = shared.list_accounts(types.SimpleNamespace(query_params={}), True, db)
    assert result['items'][0]['inflight'] == 1 and result['items'][0]['inflight_limit'] == 10
    for key in ('gateway-marker', 'credit-marker', 'token-marker', 'synthetic_device'): assert key in result['items'][0]
    assert {k: result[k] for k in result if k != 'items'} == {'summary': {'synthetic-summary': 1}, 'paginated': True, 'total': 1, 'page': 2, 'page_size': 3}
    assert ('offset', 3) in calls and ('limit', 3) in calls
    assert len([c for c in calls if c[0] == 'scope']) == 2
    assert [c[1]['status'] for c in calls if c[0] == 'filter'] == ['active', '']
    accounts.release(5)

def test_admission_default_and_account_override_use_hard_cap(monkeypatch):
    monkeypatch.setattr(accounts, '_inflight_cache', {'value': None, 'at': 0})
    assert accounts.configured_inflight() == 10
    assert accounts.effective_inflight(types.SimpleNamespace(max_in_flight=27)) == 10
    assert accounts.effective_inflight(types.SimpleNamespace(max_in_flight=None)) == 10

def test_actual_asgi_hold_release_projection_needs_no_sql_or_upstream(monkeypatch):
    from admin import security
    monkeypatch.setattr(security, 'verify_admin_token', lambda *args, **kwargs: {'sub': 'synthetic-admin'})
    async def case():
        from admin import lifecycle
        frames = []
        def body(raw):
            event, payload = parse(raw.decode())
            frames.append((event, payload))
            if len(frames) == 1: accounts.hold(21)
            elif len(frames) == 2: accounts.release(21)
            elif len(frames) == 3: lifecycle.get_lifecycle().begin('restart', 'synthetic-drain')
        messages = await asgi_request(real_parent_app(), headers=[(b'x-admin-token', b'valid')], on_body=body)
        assert [payload.get('counts') for event, payload in frames[:3]] == [{}, {'21': 1}, {}]
        assert [event for event, payload in frames] == ['inflight', 'inflight', 'inflight', 'draining']
        assert messages[-1].get('more_body') is False
    run(case())
