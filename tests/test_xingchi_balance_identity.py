"""Native retirement stamps separate reused numeric account identities."""
from __future__ import annotations

import asyncio
import threading

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules


def failure():
    return lease.event('failed', error=dict(code='INSUFFICIENT_BALANCE', message='synthetic balance error'))


def replace_account(h, mode):
    xa = lease.xa
    uid = h.account().uid
    with h.Session() as db:
        result = xa.cleanup_inactive_accounts(db, [1], mode=mode)
        assert result['deleted' if mode == 'delete' else 'disabled'] == 1
    with h.Session() as db:
        current, created = xa.upsert(db, dict(
            email='synthetic-replacement@example.invalid' if mode == 'delete' else uid,
            key='synthetic-replacement-key', balance=88, status='active'))
        assert current.id == 1 and created is (mode == 'delete')
    return current


@pytest.mark.parametrize('mode', ['delete', 'disable'])
@pytest.mark.parametrize('stream', [False, True])
def test_old_terminal_cannot_close_retired_and_reused_account(h, mode, stream):
    gw, xa = lease.gw, lease.xa
    queued = []
    h.mp.setattr(gw, '_queue_balance_refresh', lambda aid: queued.append(aid))
    async def check():
        source = lease.Source(lease.wire(failure()), block_read=not stream)
        if stream:
            response = await h.forward(source, stream=True)
        else:
            task = asyncio.create_task(h.forward(source))
            await lease.wait_until(source.read_entered.is_set)
        replace_account(h, mode)
        if stream:
            raw = await lease.consume(response)
        else:
            source.read_continue.set()
            response = await task
            raw = response.body
        await lease.settle()
        assert b'INSUFFICIENT_BALANCE' in raw
        assert not xa.balance_unavailable(1) and not xa._BALANCE_PENDING
        assert queued == [] and h.pick().id == 1
        assert len(h.bill_calls) == len(h.usage_rows) == len(h.opens) == source.close_calls == 1
        assert xa.inflight_snapshot()['counts'] == {}
    h.run(check())


@pytest.mark.parametrize('mode', ['delete', 'disable'])
def test_retirement_clears_old_signals_and_preserves_new_identity_failures(h, mode):
    xa = lease.xa
    xa.note_balance_unavailable(1)
    old_pending = xa.begin_balance_unavailable(1)
    old_identity = xa.account_identity_of(1) if hasattr(xa, 'account_identity_of') else 0
    original_lock = xa.account_lock(1)
    try:
        replace_account(h, mode)
        assert not xa.balance_unavailable(1) and not xa._BALANCE_PENDING
        assert xa.balance_failure_strikes(1) == 0
        current_identity = xa.account_identity_of(1)
        assert current_identity > old_identity and xa.account_lock(1) is original_lock
        first = xa.begin_balance_unavailable(1, expected_identity=current_identity)
        assert xa.begin_balance_unavailable(1, expected_identity=old_identity) is None
        assert not xa.note_balance_unavailable(1, pending_token=old_pending, expected_identity=old_identity)
        assert xa._BALANCE_PENDING[1] == {first}
        generation = xa.account_generation_of(1)
        assert xa.note_balance_unavailable(1, pending_token=first, expected_identity=current_identity)
        changed = xa.account_generation_of(1)
        second = xa.begin_balance_unavailable(1, expected_identity=current_identity)
        xa.clear_balance_unavailable(1)
        assert xa.balance_unavailable(1) and xa._BALANCE_PENDING[1] == {second}
        assert xa.note_balance_unavailable(1, pending_token=second, expected_identity=current_identity)
        assert generation < changed < xa.account_generation_of(1)
        assert xa.account_identity_of(1) == current_identity
    finally:
        with xa._STICKY_LOCK:
            xa._BALANCE_PENDING.clear()


def test_failed_cleanup_commit_does_not_retire_or_clear_signals(h):
    xa = lease.xa
    identity = xa.account_identity_of(1)
    token = xa.begin_balance_unavailable(1, expected_identity=identity)
    def rejected_commit():
        raise RuntimeError('synthetic commit failure')
    try:
        with h.Session() as db:
            h.mp.setattr(db, 'commit', rejected_commit)
            with pytest.raises(RuntimeError, match='synthetic commit failure'):
                xa.cleanup_inactive_accounts(db, [1], mode='delete')
        assert h.account() is not None and xa.account_identity_of(1) == identity
        assert xa._BALANCE_PENDING[1] == {token}
    finally:
        xa.note_balance_unavailable(1, pending_token=token, expected_identity=identity)


def test_submitted_old_writer_rechecks_identity_after_account_lock(h):
    gw, xa = lease.gw, lease.xa
    queued = []
    h.mp.setattr(gw, '_queue_balance_refresh', lambda aid: queued.append(aid))
    async def check():
        identity = xa.account_identity_of(1)
        current_pending = None
        try:
            with xa.account_lock(1):
                token = xa.begin_balance_unavailable(1, expected_identity=identity)
                future = gw._submit_balance_cleanup(1, token, expected_identity=identity)
                replace_account(h, 'delete')
                current_identity = xa.account_identity_of(1)
                current_pending = xa.begin_balance_unavailable(1, expected_identity=current_identity)
            await future
            await lease.settle()
            assert queued == [] and xa._BALANCE_PENDING[1] == {current_pending}
            assert 1 not in xa._BALANCE_UNAVAILABLE
        finally:
            if current_pending is not None:
                xa.note_balance_unavailable(1, pending_token=current_pending, expected_identity=current_identity)
    h.run(check())


def test_executor_rejection_does_not_queue_a_retired_identity(h):
    gw, xa = lease.gw, lease.xa
    queued = []
    h.mp.setattr(gw, '_queue_balance_refresh', lambda aid: queued.append(aid))
    h.mp.setattr(gw, '_get_balance_refresh_hint', lambda: gw._queue_balance_refresh, raising=False)
    async def check():
        identity = xa.account_identity_of(1)
        token = xa.begin_balance_unavailable(1, expected_identity=identity)
        replace_account(h, 'delete')
        def unavailable(*args, **kwargs):
            raise RuntimeError('synthetic executor failure')
        with h.mp.context() as patch:
            patch.setattr(asyncio.get_running_loop(), 'run_in_executor', unavailable)
            assert gw._submit_balance_cleanup(1, token, expected_identity=identity) is None
        assert not queued and not xa.balance_unavailable(1) and not gw._CLEANUP_TASKS
    h.run(check())


def test_invalid_or_missing_request_identity_cannot_gate_current_account(h):
    gw, xa = lease.gw, lease.xa
    state = dict(terminal_received=True, error=dict(code='INSUFFICIENT_BALANCE'))
    for identity in (None, True, -1, '0'):
        assert not gw._invalidate_balance_failure(1, dict(state), expected_identity=identity)
    for identity in (True, -1, '0'):
        assert xa.begin_balance_unavailable(1, expected_identity=identity) is None
        assert not xa.note_balance_unavailable(1, expected_identity=identity)
    assert not xa.balance_unavailable(1) and not xa._BALANCE_PENDING


def test_executor_rejection_identity_check_and_hint_are_linearized(h):
    gw, xa = lease.gw, lease.xa
    lease.seed_balance_failure_strike()
    checked, retirement_attempted, retired = threading.Event(), threading.Event(), threading.Event()
    native_identity, native_sticky = xa.account_identity_of, xa._STICKY_LOCK
    observed, failures = [], []
    local = threading.local()
    main_thread = threading.current_thread()
    class ObservedSticky:
        def __enter__(self):
            if threading.current_thread() is worker:
                retirement_attempted.set()
            native_sticky.acquire()
            local.depth = getattr(local, 'depth', 0) + 1
            return self
        def __exit__(self, *args):
            local.depth -= 1
            native_sticky.release()
    def retire():
        try:
            assert checked.wait(5)
            replace_account(h, 'delete')
        except BaseException as exc:
            failures.append(type(exc).__name__)
        finally:
            retired.set()
    worker = threading.Thread(target=retire, name='synthetic-account-retirement', daemon=True)
    def identity(account_id):
        value = native_identity(account_id)
        if threading.current_thread() is main_thread and not checked.is_set():
            checked.set()
            assert retirement_attempted.wait(5)
        return value
    def hint(account_id):
        held = bool(getattr(local, 'depth', 0))
        if not held:
            assert retired.wait(5)
        observed.append((held, native_identity(account_id)))
    async def check():
        expected = native_identity(1)
        token = xa.begin_balance_unavailable(1, expected_identity=expected)
        h.mp.setattr(xa, '_STICKY_LOCK', ObservedSticky())
        h.mp.setattr(xa, 'account_identity_of', identity)
        h.mp.setattr(gw, '_queue_balance_refresh', hint)
        h.mp.setattr(gw, '_get_balance_refresh_hint', lambda: hint, raising=False)
        def unavailable(*args, **kwargs):
            raise RuntimeError('synthetic executor failure')
        worker.start()
        try:
            with h.mp.context() as patch:
                patch.setattr(asyncio.get_running_loop(), 'run_in_executor', unavailable)
                assert gw._submit_balance_cleanup(1, token, expected_identity=expected) is None
        finally:
            checked.set()
            worker.join(5)
        assert not worker.is_alive() and not failures
        assert retirement_attempted.is_set() and retired.is_set()
        assert observed == [(True, expected)]
        assert native_identity(1) > expected and not xa.balance_unavailable(1)
        assert not xa._BALANCE_PENDING and not gw._CLEANUP_TASKS
    h.run(check())
