"""Bounded native admission, invalidation ownership, and opaque history checks."""
from __future__ import annotations

import asyncio
import copy
import threading

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules


def failure():
    return lease.event('failed', error=dict(code='INSUFFICIENT_BALANCE', message='synthetic balance error'))


@pytest.mark.parametrize('stream', [False, True])
def test_terminal_releases_and_keeps_loop_live_while_account_writer_is_locked(h, stream):
    gw, xa = lease.gw, lease.xa
    lease.seed_balance_failure_strike()
    entered, unlock, released = threading.Event(), threading.Event(), threading.Event()
    counts, queued = [], []
    h.mp.setattr(gw, '_queue_balance_refresh', lambda aid: queued.append(aid))
    def holder():
        with xa.account_lock(1):
            entered.set()
            unlock.wait(2)
            counts.append(xa.inflight_snapshot()['counts'])
        released.set()
    worker = threading.Thread(target=holder, name='synthetic-account-writer', daemon=True)
    class LockedSource(lease.Source):
        def read1(self, size):
            if not entered.is_set():
                worker.start()
                assert entered.wait(2)
            return super().read1(size)
    async def check():
        async def consume_owned():
            response = await h.forward(LockedSource(lease.wire(failure())), stream=stream)
            raw = await lease.consume(response) if stream else response.body
            assert b'INSUFFICIENT_BALANCE' in raw and len(h.opens) == 1
        operation = asyncio.create_task(consume_owned())
        try:
            await lease.wait_until(lambda: bool(getattr(xa, '_BALANCE_PENDING', {})) or operation.done())
            assert entered.is_set() and not released.is_set()
            assert xa.inflight_snapshot()['counts'] == {}
            assert getattr(xa, '_BALANCE_PENDING', {}) and not queued
            await asyncio.sleep(0)
            assert not released.is_set()
        finally:
            unlock.set()
            await operation
    h.run(check())
    worker.join(2)
    assert not worker.is_alive()
    assert counts == [{}] and queued == [1]
    assert xa.inflight_snapshot()['counts'] == {}


def test_pending_gates_pick_models_old_commit_and_survives_positive_clear(h):
    gw, xa = lease.gw, lease.xa
    h.reset_pool([{}, {}])
    acc, info, held = h.select('synthetic-pending-owner')
    token = None
    try:
        token = xa.begin_balance_unavailable(1)
        generation = xa.account_generation_of(1)
        assert h.pick().id == 2
        assert {row.id for row in gw._session_call(xa.usable)} == {2}
        xa.clear_balance_unavailable(1)
        assert xa.balance_unavailable(1)
        assert not xa.sticky_commit('synthetic-pending-owner', 1, info['affinity_token'],
                                    selection_generation=info['affinity_selection_generation'])
        response = h.run(gw._models_response(api_key=h.key))
        assert response.status_code == 200
        assert [call['key'] for call in h.model_calls] == ['synthetic-key-2']
        assert xa.account_generation_of(1) == generation
    finally:
        held.release()
        if token is not None:
            xa.note_balance_unavailable(1, pending_token=token)


def test_pending_between_hold_and_handoff_prevents_old_upstream_open(h):
    gw, xa = lease.gw, lease.xa
    h.reset_pool([{}, {}])
    native, selected, tokens = gw._select_held_account, [], []
    def select(*args, **kwargs):
        result = native(*args, **kwargs)
        selected.append(result[0].id)
        if len(selected) == 1:
            try:
                tokens.append(xa.begin_balance_unavailable(1))
            except BaseException:
                result[2].release()
                raise
        return result
    h.mp.setattr(gw, '_select_held_account', select)
    try:
        response = h.run(h.forward(lease.Source(lease.wire(lease.event()))))
        assert response.headers['X-Xingchi-Account'] == '2'
        assert selected == [1, 2]
        assert [entry['key'] for entry in h.opens] == ['synthetic-key-2']
    finally:
        for token in tokens:
            xa.note_balance_unavailable(1, pending_token=token)


def test_pending_tokens_are_unique_and_each_writer_consumes_only_its_token(h):
    xa = lease.xa
    first, second = xa.begin_balance_unavailable(1), xa.begin_balance_unavailable(1)
    assert first != second
    baseline = xa.account_generation_of(1)
    xa.note_balance_unavailable(1)
    direct = xa.account_generation_of(1)
    assert baseline < direct and xa._BALANCE_PENDING[1] == {first, second}
    xa.note_balance_unavailable(1, pending_token=first)
    consumed = xa.account_generation_of(1)
    assert direct < consumed and xa._BALANCE_PENDING[1] == {second}
    xa.note_balance_unavailable(1, pending_token=first)
    xa.note_balance_unavailable(1, pending_token=second + 1)
    assert xa.account_generation_of(1) == consumed and xa._BALANCE_PENDING[1] == {second}
    xa.clear_balance_unavailable(1)
    assert xa.balance_unavailable(1)
    xa.note_balance_unavailable(1, pending_token=second)
    assert xa.account_generation_of(1) > consumed and not xa._BALANCE_PENDING


@pytest.mark.parametrize('stream', [False, True])
def test_cancellation_cannot_cancel_submitted_balance_writer(h, stream):
    gw, xa = lease.gw, lease.xa
    lease.seed_balance_failure_strike()
    assert callable(getattr(gw, '_submit_balance_cleanup', None))
    entered, unlock, queued = threading.Event(), threading.Event(), []
    h.mp.setattr(gw, '_queue_balance_refresh', lambda aid: queued.append(aid))
    def holder():
        with xa.account_lock(1):
            entered.set()
            assert unlock.wait(5)
    worker = threading.Thread(target=holder, name='synthetic-account-writer', daemon=True)
    class LockedSource(lease.Source):
        def read1(self, size):
            if not entered.is_set():
                worker.start()
                assert entered.wait(2)
            return super().read1(size)
    async def check():
        async def consume_owned():
            response = await h.forward(LockedSource(lease.wire(failure())), stream=stream)
            if stream:
                await lease.consume(response)
        task = asyncio.create_task(consume_owned())
        try:
            await lease.wait_until(lambda: bool(getattr(xa, '_BALANCE_PENDING', {})))
            task.cancel()
            await asyncio.sleep(0.02)
            assert xa.inflight_snapshot()['counts'] == {}
            assert gw._CLEANUP_TASKS and not any(item.cancelled() for item in gw._CLEANUP_TASKS)
            assert not queued
        finally:
            unlock.set()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await lease.settle()
        assert queued == [1] and xa.balance_unavailable(1)
        assert not xa._BALANCE_PENDING
    h.run(check())
    worker.join(2)
    assert not worker.is_alive()


@pytest.mark.parametrize('phase', ['aggregate', 'drain'])
def test_cancelled_nonstream_owns_already_certified_or_late_terminal(h, phase):
    gw, xa = lease.gw, lease.xa
    lease.seed_balance_failure_strike()
    entered, resume, queued = threading.Event(), threading.Event(), []
    h.mp.setattr(gw, '_queue_balance_refresh', lambda aid: queued.append(aid))
    native = getattr(gw, '_' + phase)
    def blocked(*args, **kwargs):
        if phase == 'drain':
            entered.set()
            assert resume.wait(5)
        result = native(*args, **kwargs)
        if phase == 'aggregate':
            entered.set()
            assert resume.wait(5)
        return result
    h.mp.setattr(gw, '_' + phase, blocked)
    async def check():
        task = asyncio.create_task(h.forward(lease.Source(lease.wire(failure()))))
        await lease.wait_until(entered.is_set)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            resume.set()
        await lease.settle()
        assert queued == [1] and xa.balance_unavailable(1)
        assert not xa._BALANCE_PENDING and xa.inflight_snapshot()['counts'] == {}
        assert len(h.opens) == 1
    h.run(check())


@pytest.mark.parametrize('stream', [False, True])
def test_queue_failure_preserves_terminal_and_bills_once(h, stream):
    gw, xa = lease.gw, lease.xa
    lease.seed_balance_failure_strike()
    def reject(_aid):
        raise RuntimeError('synthetic queue failure')
    h.mp.setattr(gw, '_queue_balance_refresh', reject)
    async def check():
        response = await h.forward(lease.Source(lease.wire(failure())), stream=stream)
        raw = await lease.consume(response) if stream else response.body
        assert b'INSUFFICIENT_BALANCE' in raw
        assert len(h.bill_calls) == len(h.usage_rows) == 1
        assert xa.inflight_snapshot()['counts'] == {} and not getattr(xa, '_BALANCE_PENDING', {})
    h.run(check())


@pytest.mark.parametrize('fault', ['note', 'submit'])
@pytest.mark.parametrize('stream', [False, True])
def test_failed_settlement_stays_closed_without_terminal_or_lease_loss(h, fault, stream):
    gw, xa = lease.gw, lease.xa
    lease.seed_balance_failure_strike()
    expected_generation = xa.account_generation_of(1)
    queued = []
    h.mp.setattr(gw, '_queue_balance_refresh', lambda aid: queued.append(aid))
    h.mp.setattr(gw, '_get_balance_refresh_hint', lambda: gw._queue_balance_refresh, raising=False)
    if fault == 'note':
        def reject_note(*args, **kwargs):
            raise RuntimeError('synthetic writer failure')
        h.mp.setattr(xa, 'note_balance_unavailable', reject_note)
    else:
        native = gw._submit_balance_cleanup
        def reject_submit(*args, **kwargs):
            def unavailable(*args, **kwargs):
                raise RuntimeError('synthetic executor failure')
            with h.mp.context() as patch:
                patch.setattr(asyncio.get_running_loop(), 'run_in_executor', unavailable)
                return native(*args, **kwargs)
        h.mp.setattr(gw, '_submit_balance_cleanup', reject_submit)
    async def check():
        response = await h.forward(lease.Source(lease.wire(failure())), stream=stream)
        raw = await lease.consume(response) if stream else response.body
        await lease.settle()
        assert b'INSUFFICIENT_BALANCE' in raw and len(h.opens) == 1
        assert queued == [1] and xa.inflight_snapshot()['counts'] == {}
        assert xa.balance_unavailable(1) and xa._BALANCE_PENDING
        assert xa.account_generation_of(1) == expected_generation and h.pick() is None
        assert not gw._CLEANUP_TASKS
        expected_bills = 0 if fault == 'submit' and stream else 1
        assert len(h.bill_calls) == len(h.usage_rows) == expected_bills
        with xa._STICKY_LOCK:
            xa._BALANCE_PENDING.clear()
    h.run(check())


@pytest.mark.parametrize('item', [
    dict(role='user', content='synthetic', encrypted_content='synthetic'),
    dict(role='user', content='synthetic', summary=[]),
    dict(role='user', content='synthetic', history=[]),
    dict(role='unknown', content='synthetic'),
    dict(type='unknown', role='user', content='synthetic'),
    dict(role='user', content=[dict(type='unknown', text='synthetic')]),
    dict(role='user', content=[dict(type='input_text', text='synthetic', encrypted_content='synthetic')]),
    dict(role='user', content=[dict(type='input_text', text=dict(history=[]))]),
    dict(role='user', content=[dict(type='image_url', image_url=dict(url='synthetic', history=[]))]),
    dict(role='user', content=[dict(type='file', file=dict(file_id='synthetic', history=[]))]),
    dict(role='user', content=[dict(type='input_image', image_url=dict(history=[]))]),
])
def test_opaque_message_retains_owner_without_rewriting_body(h, item):
    gw, xa = lease.gw, lease.xa
    h.reset_pool([{}, dict(auth=dict(key='synthetic-key-2', balance=1000))])
    sid = 'synthetic-opaque'
    xa.sticky_set(h.affinity(sid), 1)
    body = dict(input=[item])
    original = copy.deepcopy(body)
    assert gw._has_context(body)
    response = h.run(h.forward(lease.Source(lease.wire(lease.event())), sid=sid, body=body))
    assert response.headers['X-Xingchi-Account'] == '1'
    assert body == original and h.opens[0]['body']['input'] == original['input']


@pytest.mark.parametrize('content,mode', [
    ('synthetic', 'responses'),
    ([dict(type='input_text', text='synthetic')], 'responses'),
    ([dict(type='input_image', image_url='data:image/png;base64,AA==')], 'responses'),
    ([dict(type='input_file', file_id='synthetic-file')], 'responses'),
    ([dict(type='input_file', file_url='https://example.invalid/synthetic')], 'responses'),
    ([dict(type='text', text='synthetic'), dict(type='image_url', image_url=dict(url='data:image/png;base64,AA==', detail='low'))], 'chat'),
    ([dict(type='file', file=dict(file_data='synthetic', filename='synthetic.txt'))], 'chat'),
])
def test_supported_single_user_input_stays_fresh(h, content, mode):
    field = 'messages' if mode == 'chat' else 'input'
    body = {field: [dict(role='system', content='synthetic'), dict(role='user', content=content)]}
    original = copy.deepcopy(body)
    assert not lease.gw._has_context(body, mode=mode)
    assert body == original


def test_cancelled_stream_late_terminal_has_one_cleanup_owner(h):
    gw, xa = lease.gw, lease.xa
    lease.seed_balance_failure_strike()
    captured, queued, releases = [], [], []
    native_capture, native_release = gw._capture_response_event, gw._AccountLease.release
    def capture(event, usage, state):
        before = dict(state)
        native_capture(event, usage, state)
        if before.get('client_closed') and state.get('terminal_received'):
            captured.append(dict(state))
    def release(held):
        releases.append(held.account_id)
        return native_release(held)
    h.mp.setattr(gw, '_capture_response_event', capture)
    h.mp.setattr(gw._AccountLease, 'release', release)
    h.mp.setattr(gw, '_queue_balance_refresh', lambda aid: queued.append(aid))
    source = lease.Source(lease.wire(failure()), block_read=True)
    async def check():
        response = await h.forward(source, stream=True)
        task = asyncio.create_task(lease.consume(response))
        await lease.wait_until(source.read_entered.is_set)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await lease.settle()
        assert captured and captured[0]['error']['code'] == 'INSUFFICIENT_BALANCE'
        assert queued == [1] and xa.balance_unavailable(1)
        assert not xa._BALANCE_PENDING and xa.inflight_snapshot()['counts'] == {}
        assert releases == [1] and source.close_calls == 1
        assert len(h.bill_calls) == len(h.usage_rows) == len(h.opens) == 1
        assert not gw._CLEANUP_TASKS
    h.run(check())
