"""Bounded balance observations and low-balance checkin/draw maintenance.

The worker and the existing refresh task share one refresh reservation per account.
Reward actions share the existing reward service's single-flight slot and its
upstream opportunity checks. No blind-box or registration action is performed.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
import threading
import time

from admin.db import SessionLocal
from admin.models import Account, XingchiRewardState
from admin.platform.xingchi import switch as xswitch
from admin.platform.xingchi.services import accounts as xaccounts
from admin.platform.xingchi.services import rewards

logger = logging.getLogger('admin.platform.xingchi.balance')

REFRESH_TTL_SECONDS = 60.0
LOW_REWARD_INTERVAL_SECONDS = 300.0
ACCOUNT_BUDGET_SECONDS = 30.0
BATCH_BUDGET_SECONDS = 300.0
#: 一轮里「一个成功都没有」时的下次等待。默认的 60 秒是为了追余额变化；
#: 但当 47 个号全失败（上游连不上 / 被熔断）时，60 秒后又把 47 个号重打
#: 一遍毫无意义 —— 2026-12-09 13:51 那次熔断的「一直在请求」就是这么来的。
FAILURE_IDLE_SECONDS = 180.0
#: 闸门要求等待的上限（比这更久就用闸门自己的 retry_after）
MAX_IDLE_SECONDS = 600.0
# Indirection so tests (and any future budget test) can replace the clock
# without patching the global `time` module, which every thread shares.
_monotonic = time.monotonic
_sleep = time.sleep
_LOCK = threading.Lock()
_NEXT_REFRESH: dict[int, float] = {}
_LOW_NEXT: dict[int, float] = {}
_REQUESTED: set[int] = set()
_WAKE = threading.Event()
_WORKER = {'thread': None, 'cancel': None, 'lifecycle': None, 'token': None, 'pending': None}
_CURSOR = 0


class _Stopped(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _live_balance(value) -> float | None:
    """Only a finite upstream number is an observation; unknown has no fallback."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _age(value) -> float:
    if not isinstance(value, datetime):
        return float('inf')
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return (datetime.utcnow() - value).total_seconds()


def _active(acc) -> bool:
    return (acc is not None and acc.platform == xaccounts.PLATFORM
            and str(acc.status or '') == 'active')


class _BalanceClient(rewards._RewardClient):
    """Reuse auth rotation, with short freshness gates around each request.

    Ordinary HTTP and draw delays never hold the account lock. A cleanup can
    finish while a request is in flight; its response is then discarded and no
    followup starts. A request already handed to the transport cannot be undone.
    The existing one-time token rotation keeps its established lock/write rule.
    """
    def __init__(self, db, acc, *, cancelled, deadline_monotonic):
        self.account_id = int(acc.id)
        with xaccounts.account_lock(self.account_id):
            fresh = xaccounts._fresh(db, acc)
            if not _active(fresh):
                raise _Stopped('inactive')
            identity = getattr(xaccounts, 'account_identity_of', None)
            self.account_identity = identity(self.account_id) if identity else None
            # A retirement cannot split the credential and identity snapshots.
            super().__init__(db, fresh, deadline_monotonic=deadline_monotonic)
        self.cancelled = cancelled
        self.observed_at = None
        self.observed_generation = None

    def _check_cancel(self):
        if self.cancelled():
            raise _Stopped('cancelled')
        if _monotonic() >= self.deadline_monotonic:
            raise _Stopped('budget_exceeded')

    def guard(self):
        self._check_cancel()
        with xaccounts.account_lock(self.account_id):
            identity = getattr(xaccounts, 'account_identity_of', None)
            if identity and identity(self.account_id) != self.account_identity:
                raise _Stopped('inactive')
            try:
                fresh = xaccounts._fresh(self._db, self._acc)
            except RuntimeError:
                # A deleted row must never be recreated from a detached object.
                self._db.rollback()
                if self._db.get(Account, self.account_id) is None:
                    raise _Stopped('inactive')
                raise
            if not _active(fresh):
                raise _Stopped('inactive')
            self._acc = fresh
        self._check_cancel()

    def _request_timeout(self):
        self._check_cancel()
        return min(45.0, self.deadline_monotonic - _monotonic())

    def _http(self, path, *, method, body, timeout=None):
        self.guard()
        remaining = self._request_timeout()
        timeout = min(timeout, remaining) if timeout is not None else remaining
        result = super()._http(path, method=method, body=body, timeout=timeout)
        self.guard()
        return result

    def _refresh_call(self, refresh_token):
        self.guard()
        # Once a one-time refresh is accepted, persist its returned credential
        # before observing cancellation. The inherited rotation owns that lock.
        return super()._refresh_call(refresh_token)

    def wait_between_requests(self, seconds):
        until = _monotonic() + seconds
        while True:
            self._check_cancel()
            remaining = until - _monotonic()
            if remaining <= 0:
                return
            _sleep(min(.05, remaining, self._request_timeout()))

    def read_balance(self, *, force=False):
        if self.balance_read and not force:
            return self.balance
        self.balance_read = True
        self.balance = None
        self.balance_confirmed = False
        with xaccounts.account_lock(self.account_id):
            self.guard()
            generation = getattr(xaccounts, 'account_generation_of', None)
            self.observed_generation = generation(self.account_id) if generation else None
        observed_at = datetime.utcnow()
        status, payload = self.call('/api/v1/auth/me?timezone=Asia%2FShanghai')
        data = payload.get('data') if isinstance(payload, dict) else None
        if status == 200 and payload.get('code') == 0 and isinstance(data, dict):
            self.balance = _live_balance(data.get('balance'))
            self.balance_confirmed = self.balance is not None
            if self.balance_confirmed:
                self.observed_at = observed_at
        return self.balance


def _persist_balance(db, client):
    client._check_cancel()
    with xaccounts.account_lock(client.account_id):
        client.guard()
        fresh = client._acc
        generation = getattr(xaccounts, 'account_generation_of', None)
        if generation and generation(client.account_id) != client.observed_generation:
            queue_refresh(client.account_id)
            return 'stale_generation'
        # A slower observation cannot overwrite another writer's newer result.
        synced = fresh.balance_synced_at
        if synced is not None:
            if synced.tzinfo is not None:
                synced = synced.astimezone(timezone.utc).replace(tzinfo=None)
            if synced > client.observed_at:
                return 'newer_observation'
        info = rewards._load_auth(fresh)
        info['balance'] = client.balance
        fresh.auth_json = json.dumps(info, ensure_ascii=False)
        fresh.balance_remain = int(round(client.balance))
        fresh.balance_total = fresh.balance_remain
        fresh.balance_synced_at = datetime.utcnow()
        db.add(fresh)
        db.commit()
        # Selection rechecks under the same account lock. Invalidation is only
        # published after the zero observation is durably visible.
        if client.balance == 0:
            xaccounts.sticky_drop_account(fresh.id)
        elif client.balance > 0:
            clear = getattr(xaccounts, 'clear_balance_unavailable', None)
            if clear:
                clear(fresh.id)
        return ''


def queue_refresh(account_id) -> None:
    """Queue a metadata-only hint; neither I/O nor TTL bypass happens here."""
    with _LOCK:
        _REQUESTED.add(int(account_id))
    _WAKE.set()


def _reward_due(db, aid):
    moment = _monotonic()
    with _LOCK:
        if moment < _LOW_NEXT.get(aid, 0):
            return False
        try:
            row = db.get(XingchiRewardState, aid)
        except Exception as exc:  # noqa: BLE001 - unknown eligibility cannot cause a POST
            db.rollback()
            logger.warning('星驰低余额奖励状态读取失败：%s', type(exc).__name__)
            return False
        if row is not None and _age(row.last_run_at) < LOW_REWARD_INTERVAL_SECONDS:
            return False
        _LOW_NEXT[aid] = moment + LOW_REWARD_INTERVAL_SECONDS
    return True


def run_account(account_id, *, cancelled=None, deadline_monotonic=None) -> dict:
    """Observe one active account and maintain confirmed balances at most 50.

    Failures consume the same 60-second reservation as successes. Low reward
    checks are at most once per five minutes, including unsuccessful checks.
    Every operation has a remaining timeout inside the 30-second account budget.
    """
    aid = int(account_id)
    result = {'account_id': aid, 'ok': False, 'skipped': '', 'balance': None,
              'rewards_checked': False, 'drawn': 0,
              'checkin': {'status': 'skipped', 'amount': 0, 'reason': ''}}
    moment = _monotonic()
    with _LOCK:
        if moment < _NEXT_REFRESH.get(aid, 0):
            result['skipped'] = 'throttled'
            return result
        reservation = moment + REFRESH_TTL_SECONDS
        _NEXT_REFRESH[aid] = reservation
        requested = aid in _REQUESTED
        _REQUESTED.discard(aid)
    if not rewards._acquire_slot(aid):
        with _LOCK:
            if _NEXT_REFRESH.get(aid) == reservation:
                _NEXT_REFRESH.pop(aid, None)
            if requested:
                _REQUESTED.add(aid)
        result['skipped'] = 'busy'
        return result
    db = None
    try:
        db = SessionLocal()
        acc = db.get(Account, aid)
        if not _active(acc):
            raise _Stopped('inactive')
        if not requested and _age(acc.balance_synced_at) < REFRESH_TTL_SECONDS:
            result['skipped'] = 'throttled'
            return result
        deadline = moment + ACCOUNT_BUDGET_SECONDS
        if deadline_monotonic is not None:
            deadline = min(deadline, float(deadline_monotonic))
        client = _BalanceClient(db, acc, cancelled=cancelled or (lambda: False),
                                deadline_monotonic=deadline)
        client.guard()
        if not client.ensure_access():
            client.guard()
            result['skipped'] = ('credential_persist_failed'
                if client.credential_persist_failed else 'need_login')
            return result
        live = client.read_balance()
        if live is None:
            result['skipped'] = 'balance_unknown'
            return result
        events, errors = [], []
        detail = rewards._empty_result(aid, 'balance')
        if live <= rewards.LOW_BALANCE_THRESHOLD and _reward_due(db, aid):
            result['rewards_checked'] = True
            now = rewards._site_now()
            status, amount, why = rewards._do_checkin(
                db, client, acc, aid, 'balance', now, detail, events)
            result['checkin'] = {'status': status, 'amount': amount, 'reason': why}
            if status == 'failed':
                errors.append('checkin_failed')
            rewards._do_draws(client, aid, rewards.MAX_DRAWS_PER_RUN,
                              detail, events, errors)
            result['drawn'] = sum(item.get('status') == 'ok'
                                  for item in detail['draw_items'])
            # Even a successful checkin new_balance can predate the draw result.
            # Never persist the pre-reward balance if this readback fails.
            live = client.read_balance(force=True)
        client.guard()
        if live is None or not client.balance_confirmed:
            result['skipped'] = 'balance_unknown'
            return result
        persist_skip = _persist_balance(db, client)
        if persist_skip:
            result['skipped'] = persist_skip
            return result
        result['balance'] = live
        if result['rewards_checked']:
            with xaccounts.account_lock(aid):
                client.guard()
                rewards._save_state(db, aid, {
                    'day': detail['day'], 'checkin_status': result['checkin']['status'],
                    'checkin_amount': result['checkin']['amount'],
                    'last_run_at': datetime.utcnow(),
                    'last_error': 'reward_action_failed' if errors else ''})
                rewards._save_events(db, aid, detail['day'], events)
        result['ok'] = not errors
        if errors:
            result['error'] = 'reward_action_failed'
        return result
    except _Stopped as exc:
        result['skipped'] = exc.reason
        return result
    except Exception as exc:  # noqa: BLE001 - maintenance never breaks requests
        if db is not None:
            db.rollback()
        logger.warning('星驰余额维护失败：%s', type(exc).__name__)
        result['error'] = 'balance_maintenance_failed'
        return result
    finally:
        if db is not None:
            db.close()
        rewards._release_slot(aid)


def run_all(*, cancelled=None, budget_seconds=BATCH_BUDGET_SECONDS) -> dict:
    """Visit a rotating active-account batch; a large pool resumes next tick.

    ## 闸门命中就整轮退出（2026-12-09）

    余额巡检每秒/每分钟一轮地遍历全部账号。站点限流或控制面熔断时，
    `_req` 会把每个请求都就地拦下 —— 一次上游都不打，但 47 个账号仍然
    会被挨个「走一遍」，每个再吃一次 0.6 秒重试退避、刷两条日志。
    表现就是日志里那串 `account=494/495/…`，看着像在狂打，其实全是空转。

    所以每处理一个账号前先问一次闸门，命中就停，剩下的留给下一轮。
    """
    global _CURSOR
    cancelled = cancelled or (lambda: False)
    deadline = _monotonic() + max(0.0, min(BATCH_BUDGET_SECONDS, float(budget_seconds)))
    with SessionLocal() as db:
        ids = sorted(acc.id for acc in xaccounts.list_accounts(db) if _active(acc))
    with _LOCK:
        for state in (_NEXT_REFRESH, _LOW_NEXT):
            for aid in set(state).difference(ids):
                state.pop(aid, None)
        _REQUESTED.intersection_update(ids)
        cursor = _CURSOR
    ids = [aid for aid in ids if aid > cursor] + [aid for aid in ids if aid <= cursor]
    results = []
    paused = None
    for aid in ids:
        if cancelled() or _monotonic() >= deadline:
            break
        paused = _gate_paused()
        if paused:
            break
        results.append(run_account(aid, cancelled=cancelled, deadline_monotonic=deadline))
        with _LOCK:
            _CURSOR = aid
    ignored = {'throttled', 'busy', 'inactive', 'cancelled', 'budget_exceeded',
               'newer_observation', 'stale_generation'}
    return {'ok': sum(item['ok'] for item in results),
            'failed': sum(not item['ok'] and item['skipped'] not in ignored
                          for item in results),
            'total': len(ids), 'deferred': max(0, len(ids) - len(results)),
            'skipped': (paused or {}).get('reason', ''),
            'retry_after': (paused or {}).get('retry_after'),
            'results': results}


def _gate_paused() -> dict | None:
    """站点闸门是否生效；抽成函数便于测试 monkeypatch。"""
    try:
        from admin.platform.xingchi.services import site_gate
        return site_gate.paused()
    except Exception:  # noqa: BLE001 - 闸门故障不能挡住正常巡检
        return None


def _idle_seconds(batch: dict) -> float:
    """这一轮跑完之后该等多久再下一轮（纯函数，便于测试）。

    | 情况 | 等待 |
    |---|---|
    | 闸门命中（限流 / 控制面熔断） | 按闸门给的 `retry_after`，封顶 600s |
    | 整轮零成功、且有真失败（连不上） | 180s —— 别拿同一个出口接着撞 |
    | 其余 | 60s（追余额变化的默认节奏） |
    """
    base = REFRESH_TTL_SECONDS
    if batch.get('skipped'):
        try:
            wait = float(batch.get('retry_after') or 0.0)
        except (TypeError, ValueError):
            wait = 0.0
        return max(base, min(MAX_IDLE_SECONDS, wait or base))
    try:
        ok = int(batch.get('ok') or 0)
        failed = int(batch.get('failed') or 0)
    except (TypeError, ValueError):
        return base
    if ok == 0 and failed > 0:
        return max(base, FAILURE_IDLE_SECONDS)
    return base


def _can_start(lifecycle, token):
    return (lifecycle._readiness_matches(token, phase='starting')
            or lifecycle._readiness_matches(token, phase='ready'))


def _launch_worker(lifecycle, token):
    """Launch under _LOCK; a pending generation starts only after old cleanup."""
    cancel = threading.Event()

    def stopped():
        return (cancel.is_set() or lifecycle.cancel_requested
                or not lifecycle._readiness_matches(token, phase='ready'))

    def runner():
        try:
            while not cancel.is_set():
                if lifecycle._readiness_token() != token:
                    return
                if lifecycle._readiness_matches(token, phase='starting'):
                    if cancel.wait(.05):
                        return
                    continue
                if stopped():
                    return
                lease = lifecycle.try_admit('job')
                if lease is None:
                    return
                batch = {}
                try:
                    if not stopped():
                        batch = run_all(cancelled=stopped) or {}
                except Exception as exc:  # noqa: BLE001 - retry on the next bounded tick
                    logger.warning('星驰余额维护批次失败：%s', type(exc).__name__)
                finally:
                    lifecycle.finish(lease)
                if cancel.is_set():
                    return
                # 等多久取决于这一轮的结果：默认 60 秒追余额；被闸门拦下或
                # 整轮零成功（上游连不上）时要退得更久，否则就是「每分钟把
                # 47 个号重打一遍」——看起来像在狂请求，实际全是失败。
                idle = _idle_seconds(batch)
                if idle > REFRESH_TTL_SECONDS:
                    logger.info('星驰余额巡检下一轮延后 %.0fs（%s）',
                                idle, batch.get('skipped') or '本轮无成功')
                if cancel.wait(idle):
                    return
                _WAKE.clear()
        finally:
            with _LOCK:
                if _WORKER['thread'] is threading.current_thread():
                    pending = _WORKER['pending']
                    _WORKER.update(thread=None, cancel=None, lifecycle=None, token=None, pending=None)
                    if pending is not None and _can_start(*pending):
                        try:
                            _launch_worker(*pending)
                        except Exception as exc:  # noqa: BLE001 - no work survives a failed launch
                            logger.warning('星驰余额维护接续失败：%s', type(exc).__name__)

    thread = threading.Thread(target=runner, name='xingchi-balance', daemon=True)
    _WAKE.clear()
    _WORKER.update(thread=thread, cancel=cancel, lifecycle=lifecycle, token=token, pending=None)
    try:
        thread.start()
    except Exception:
        _WORKER.update(thread=None, cancel=None, lifecycle=None, token=None, pending=None)
        raise
    return True


def start() -> bool:
    """Start or queue the latest generation without overlapping worker batches."""
    from admin.lifecycle import get_lifecycle

    if xswitch.disabled():
        # 总闸关着就别起线程：否则它会先把 61 个号摸一遍再逐个撞 45 秒超时。
        logger.info("星驰余额维护未启动：平台已关闭（switch）")
        return False
    lifecycle = get_lifecycle()
    token = lifecycle._readiness_token()

    with _LOCK:
        if not _can_start(lifecycle, token):
            return False
        current = _WORKER['thread']
        if current is not None and current.is_alive():
            pending = lifecycle, token
            if ((_WORKER['lifecycle'] is lifecycle and _WORKER['token'] == token)
                    or _WORKER['pending'] == pending):
                return False
            _WORKER['pending'] = pending
            _WORKER['cancel'].set()
            _WAKE.set()
            return True
        return _launch_worker(lifecycle, token)


def stop(timeout_seconds=1.0) -> bool:
    """Cancel future operations; an in-flight HTTP call retains its job lease."""
    with _LOCK:
        _WORKER['pending'] = None
        cancel, thread = _WORKER['cancel'], _WORKER['thread']
        if cancel is not None:
            cancel.set()
        _WAKE.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(max(0.0, min(5.0, float(timeout_seconds))))
    return thread is None or not thread.is_alive()
