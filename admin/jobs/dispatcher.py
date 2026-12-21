"""按平台轮流派发，等待中的任务只保留 ID。数据库认领和到期复核由 runner 完成。"""
import logging
import os
import threading
from collections import OrderedDict
from datetime import datetime

from sqlalchemy import or_

from admin import jobrunner
from admin.db import SchedulerSessionLocal, _SCHEDULER_POOL, _SCHEDULER_OVERFLOW
from admin.models import Schedule
from admin.platform.registry import spec_for_storage, get, DEFAULT_PLATFORM

_log = logging.getLogger(__name__)
_lock = threading.Condition()
_pending = OrderedDict()
_active = set()


def worker_limit():
    try:
        requested = int(os.getenv("ADMIN_SCHEDULER_WORKERS", "3"))
    except ValueError:
        requested = 3
    # 保留认领和账号子任务所需的连接，不能让所有工作线程同时占满池。
    return max(1, min(requested, _SCHEDULER_POOL + _SCHEDULER_OVERFLOW - 2, 12))


def dispatch_due(db, now, run, stopped):
    rows = db.query(Schedule.id, Schedule.platform).filter(
        Schedule.enabled == 1,
        or_(Schedule.next_run_at.is_(None), Schedule.next_run_at <= now)
    ).order_by(Schedule.next_run_at, Schedule.id).all()
    db.rollback()
    groups = {}
    for sid, platform in rows:
        platform = platform or DEFAULT_PLATFORM
        spec = get(platform) or spec_for_storage(platform)
        if not spec or not spec.enabled:
            continue
        groups.setdefault(spec.storage(), []).append(sid)
    with _lock:
        for key in list(_pending):
            if key not in groups:
                del _pending[key]
        for key, ids in groups.items():
            if key not in _active:
                _pending[key] = ids
        count = _start_locked(run, stopped)
    return dict(due=len(rows), dispatched=count, reason="ok" if rows else "idle")


def _start_locked(run, stopped):
    count = 0
    while _pending and len(_active) < worker_limit() and not stopped():
        lease = jobrunner.take_job_lease()
        if lease is None:
            break
        platform, ids = _pending.popitem(last=False)
        sid = ids.pop(0)
        _active.add(platform)
        try:
            threading.Thread(target=_execute, args=(run, stopped, platform, sid, ids, lease),
                             daemon=True, name=f"schedule-{platform}").start()
        except Exception:
            _active.remove(platform)
            jobrunner.release_job_lease(lease)
            raise
        count += 1
    return count


def _execute(run, stopped, platform, sid, rest, lease):
    try:
        if not stopped() and not jobrunner.admission_closed():
            with SchedulerSessionLocal() as session:
                row = session.get(Schedule, sid)
                if row is not None:
                    session.commit()
                    run(row, session, datetime.utcnow())
    except Exception:
        _log.exception("后台任务失败 id=%s", sid)
    finally:
        jobrunner.release_job_lease(lease)
        with _lock:
            _active.discard(platform)
            _lock.notify_all()
            if rest and not stopped():
                _pending[platform] = rest
            _start_locked(run, stopped)

def drain():
    """独立进程停机时等待已认领任务释放连接；未执行任务仍保留在数据库。"""
    with _lock:
        _pending.clear()
        _lock.wait_for(lambda: not _active)
