"""xingchi 平台的账号池服务：CRUD + 轮次计数 + 冷却。

## 一个「账号」在这里是什么

星驰是「站点账号 → 站点 key」两层：账号用来签到领额度、建 key；
真正打上游的是 key。所以 `auth_json` 里同时存两样：

    {
      "email": "...", "password": "...",
      "refresh_token": "rt_...",     # 续期用（一次性，刷新后立刻覆盖）
      "key": "sk-...",               # 打上游用
      "key_id": 173414,
      "group": "GPT公益", "group_id": 3
    }

## 轮次计数为什么落库

round_used 保留累计用量观察，不再作为健康账号的资格门禁。上下文接续优先复用
有效 owner；无上下文的新分配按余额与动态软水位选择。计数写入在账号锁内重读，
避免 detached 选号快照覆盖并发更新的 auth_json 字段。

`cool_until` / `status` 与已确认余额共同决定账号资格；默认零值的未知余额
不会被当成确认耗尽。选号路径每次都读库，临占槽前在账号锁内重读。
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
import weakref
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from admin.models import Account
from admin.platform.xingchi.inflight_events import INFLIGHT_EVENTS

logger = logging.getLogger("admin.platform.xingchi.accounts")

PLATFORM = "xingchi"

#: 累计轮次只保留观察与重置接口，不作为健康账号的资格门禁。
DEFAULT_ROUND_LIMIT = 100

#: 全局硬并发配置；缺配置代码默认 10，既有持久值继续优先。
XINGCHI_ACCOUNT_INFLIGHT = "XINGCHI_ACCOUNT_INFLIGHT"

#: 导入时从记录里认的字段（除幂等键 `email` 与展示字段 `user_id` 外的凭据/状态）。
_CREDENTIAL_KEYS = ("password", "refresh_token", "access_token", "key", "key_id",
                    "group", "group_id", "user_id", "balance")
#: system_settings 里存并发配置的 key（控制台可改，改完立刻生效）
INFLIGHT_SETTING_KEY = "xingchi:concurrency"

# 并发槽（进程内）。MiraiHub 是单进程单 worker，进程内计数就是全局真相；
# 重启归零可以接受 —— 槽只活在一次请求的生命周期内。
_INFLIGHT: dict[int, int] = {}
# 每个账号的在途租约时间戳，用于诊断和回收取消/异常路径遗留的槽位。
_INFLIGHT_LEASE: dict[int, list[tuple[object, float]]] = {}
#: 读-改-写必须原子：hold/release 会被多个线程（流式收尾、批处理）调用，
#: 不加锁会丢计数 —— 槽漏放或漏占，单号并发上限就被绕过。
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_REVISION = 0
# 会话粘性：sessionKey -> (account_id, monotonic 时间)
_STICKY: dict[str, tuple[int, float]] = {}
#: 同一会话在多长时间内继续落在同一个号上。
#:
#: 为什么从 30 分钟提到 2 小时（2026-12-09）：站点有**前缀缓存**，命中率取决于
#: 「同一个 key + 同样的前缀」。粘性一过期就换号，缓存立刻归零（实测命中率
#: 51% → 3%）。用户这边的会话经常停一小时以上再回来，30 分钟等于每次都冷启动。
#:
#: 换号不会因为这条变慢：号被冷却/余额耗尽时 `usable()` 会把它踢出候选，
#: 粘性只是「还有得选时优先选原来那个」。
_STICKY_TTL_S = 7200.0
_STICKY_TTL_ENV = "XINGCHI_STICKY_TTL"


def sticky_ttl() -> float:
    """生效的粘性窗口（秒）。环境变量可覆盖，坏值退回默认。"""
    import os as _os

    raw = (_os.environ.get(_STICKY_TTL_ENV) or "").strip()
    if not raw:
        return _STICKY_TTL_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _STICKY_TTL_S
    return value if 60.0 <= value <= 86400.0 else _STICKY_TTL_S


_STICKY_MAX = 10000
_STICKY_LOCK = threading.RLock()
_STICKY_ACTIVE: dict[tuple[str, int], int] = {}
_STICKY_INVALIDATION_GENERATION = 0
# Reuse account-lock identities instead of retaining session tombstones.
_ACCOUNT_DROP_GENERATIONS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
# Lock identities remain strongly owned by _ACCOUNT_LOCKS for the process.
# Retirement never removes/replaces a lock or resets an identity stamp.
_ACCOUNT_IDENTITIES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_ACCOUNT_IDENTITY_SEQUENCE = 0
# Explicit upstream depletion is eligibility evidence, not a numeric balance.
# It remains unavailable until a subsequent live positive observation commits.
_BALANCE_UNAVAILABLE: set[int] = set()
_BALANCE_PENDING: dict[int, set[int]] = {}
_BALANCE_PENDING_SEQUENCE = 0
# Explicit model-side depletion reports are counted per retired identity. The
# first report closes admission immediately; deeper confirmation is deferred
# until repeated independent evidence reaches the threshold.
_BALANCE_FAILURE_STRIKES: dict[int, tuple[int, int]] = {}
BALANCE_DEEP_CONFIRMATION_STRIKES = 2

# Defaults apply only when no persisted value or environment override exists.
BASE_INFLIGHT = 10
MAX_INFLIGHT = 10
DEFAULT_ACCOUNT_INFLIGHT = MAX_INFLIGHT
XINGCHI_BASE_INFLIGHT = "XINGCHI_BASE_INFLIGHT"
XINGCHI_MAX_INFLIGHT = "XINGCHI_MAX_INFLIGHT"
_base_cache: dict = {"value": None, "at": 0.0}


#: 每个账号一把 RLock。**所有 auth_json 的读改写都必须拿它**：
#: refresh_token 是一次性的，mark_used / refresh / checkin 交错时
#: 整列覆盖写会把新 token 覆盖成旧值，账号直接报废。
_ACCOUNT_LOCKS: dict[int, threading.RLock] = {}
_ACCOUNT_LOCKS_GUARD = threading.Lock()


def account_lock(account_id: int) -> threading.RLock:
    """返回该账号的进程内写锁（可重入，refresh 与调用方嵌套安全）。"""
    try:
        aid = int(account_id or 0)
    except (TypeError, ValueError):
        aid = 0
    with _ACCOUNT_LOCKS_GUARD:
        lock = _ACCOUNT_LOCKS.get(aid)
        if lock is None:
            lock = threading.RLock()
            _ACCOUNT_LOCKS[aid] = lock
        return lock


def _fresh(db, acc: Account) -> Account:
    """在写锁内重新读一次行，避免用选号时的 detached 快照覆盖新 token。

    `db.get()` 可能命中 identity map 的旧对象；MySQL 默认 REPEATABLE READ 下，
    不结束当前事务甚至看不到别的事务刚提交的新 token。所以先 rollback 结束
    旧快照，再 SELECT + refresh；重读失败时**抛错而不是退回旧对象** ——
    宁可这次计数/刷新失败，也不能用旧快照整列写回毁号。
    """
    if not getattr(acc, "id", None):
        return acc
    try:
        # 调用方在锁内、写之前调用；这里不应有需要保留的未提交业务写入。
        db.rollback()
        try:
            db.expire(acc)
        except Exception:  # noqa: BLE001 - detached / 测试桩
            pass
        fresh = db.get(Account, acc.id)
        if fresh is None:
            raise LookupError("account row disappeared")
        db.refresh(fresh)
        return fresh
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("账号写锁内重读失败，拒绝用旧快照写回") from exc

#: 并发配置的内存缓存（避免每个请求都读一次 settings）
_inflight_cache: dict = {"value": None, "at": 0.0}
_INFLIGHT_CACHE_S = 5.0
# Serialize settings and both cache publication paths.
_CONCURRENCY_LOCK = threading.RLock()


def _read_setting(db, key: str) -> dict:
    """读 system_settings 的一条 JSON 配置（读不到返回 {}）。"""
    try:
        from admin.models import SystemSetting

        row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if not row or not row.value:
            return {}
        return json.loads(row.value)
    except Exception:  # noqa: BLE001
        return {}


def _write_setting(db, key: str, value: dict) -> None:
    from admin.models import SystemSetting

    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    if row is None:
        row = SystemSetting(key=key, value=json.dumps(value, ensure_ascii=False))
        db.add(row)
    else:
        row.value = json.dumps(value, ensure_ascii=False)
    db.commit()


def configured_inflight() -> int:
    """控制台配的单号并发上限。环境变量优先（部署时想强制固定就用它）。"""
    with _CONCURRENCY_LOCK:
        import os

        env = (os.environ.get(XINGCHI_ACCOUNT_INFLIGHT) or "").strip()
        if env:
            try:
                return max(1, int(env))
            except ValueError:
                pass
        import time

        if _inflight_cache["value"] is not None and time.monotonic() - _inflight_cache["at"] < _INFLIGHT_CACHE_S:
            return int(_inflight_cache["value"])
        value = DEFAULT_ACCOUNT_INFLIGHT
        try:
            from admin.db import SessionLocal

            db = SessionLocal()
            try:
                cfg = _read_setting(db, INFLIGHT_SETTING_KEY)
                value = max(1, int(cfg.get("account_inflight") or DEFAULT_ACCOUNT_INFLIGHT))
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            value = DEFAULT_ACCOUNT_INFLIGHT
        _inflight_cache["value"] = value
        _inflight_cache["at"] = time.monotonic()
        return value


def set_configured_inflight(value: int) -> int:
    """保留旧入口的整数转换与至少 1 夹取；持久化共用原子读改写。"""
    value = max(1, int(value))
    _write_configured_concurrency({"account_inflight": value})
    return value


def _concurrency_setting(db) -> dict:
    """严格读取待修改的 JSON，读取失败时拒绝用空对象覆盖旧字段。"""
    from admin.models import SystemSetting

    row = db.query(SystemSetting).filter(SystemSetting.key == INFLIGHT_SETTING_KEY).first()
    cfg = json.loads(row.value) if row and row.value else {}
    if not isinstance(cfg, dict):
        raise ValueError("并发配置必须是 JSON 对象")
    return cfg


def _concurrency_receipt(cfg: dict) -> dict:
    """同时说明持久配置、调度有效值和真正参与覆盖的环境值。"""
    import os

    defaults = {"account_inflight": DEFAULT_ACCOUNT_INFLIGHT, "base_inflight": BASE_INFLIGHT}
    configured = {}
    for name, default in defaults.items():
        try:
            configured[name] = max(1, int(cfg.get(name) or default))
        except (TypeError, ValueError, OverflowError):
            configured[name] = default
    env = {}
    selected = {}
    for name, variable, fallback in (
        ("account_inflight", XINGCHI_ACCOUNT_INFLIGHT, configured["account_inflight"]),
        ("base_inflight", XINGCHI_BASE_INFLIGHT, configured["base_inflight"]),
        ("max_inflight", XINGCHI_MAX_INFLIGHT, MAX_INFLIGHT),
    ):
        raw = (os.environ.get(variable) or "").strip()
        value = None
        if raw:
            try:
                value = max(1, int(raw))
            except (TypeError, ValueError):
                pass
        env[name] = {"name": variable, "present": bool(raw),
                     "valid": value is not None, "value": value}
        selected[name] = fallback if value is None else value
    ceiling = selected["max_inflight"]
    return {
        **configured,
        "configured": configured,
        "persisted": {name: cfg.get(name) for name in defaults},
        "account_effective": min(selected["account_inflight"], ceiling),
        "base_effective": min(selected["base_inflight"], selected["account_inflight"], ceiling),
        "max_inflight": ceiling,
        "env_override": env["account_inflight"]["valid"],
        "base_env_override": env["base_inflight"]["valid"],
        "max_env_override": env["max_inflight"]["valid"],
        "env": env,
        "note": ("account_inflight/base_inflight 是持久配置，缺省时显示代码默认值；"
                 "可解析整数环境变量优先，并按现有规则夹取到至少 1。"
                 "base_effective 同时受全局硬值与 max_inflight 限制；"
                 "正单号覆盖优先于全局硬值，但仍受 max_inflight 限制。"
                 "只有明确提交硬值及 apply_to_all=true 才清除全部单号覆盖。"),
    }


def configured_concurrency() -> dict:
    """在同一配置锁下读取持久值及有效值，避免回执误称环境值为保存值。"""
    from admin.db import SessionLocal

    with _CONCURRENCY_LOCK:
        db = SessionLocal()
        try:
            return _concurrency_receipt(_concurrency_setting(db))
        finally:
            db.close()


def set_configured_concurrency(*, base_inflight: int | None = None,
                               account_inflight: int | None = None) -> dict:
    """只合入本次提供的字段；HTTP 字段已按原模型转换并限制为 1..50。"""
    changes = {name: value for name, value in (
        ("base_inflight", base_inflight), ("account_inflight", account_inflight)
    ) if value is not None}
    if not changes:
        raise ValueError("至少提供一个并发配置字段")
    if any(type(value) is not int or not 1 <= value <= 50 for value in changes.values()):
        raise ValueError("并发配置必须是 1 到 50 的整数")
    return _write_configured_concurrency(changes)


def _write_configured_concurrency(changes: dict) -> dict:
    """共用持久化接点；调用方先完成字段校验或旧入口归一。"""
    from admin.db import SessionLocal

    with _CONCURRENCY_LOCK:
        db = SessionLocal()
        try:
            cfg = _concurrency_setting(db)
            cfg.update(changes)
            _write_setting(db, INFLIGHT_SETTING_KEY, cfg)
            _inflight_cache.update(value=None, at=0.0)
            _base_cache.update(value=None, at=0.0)
            return _concurrency_receipt(cfg)
        finally:
            db.close()

def account_inflight_limit() -> int:
    """Return the effective global ceiling used by the picker."""
    return min(configured_inflight(), max_inflight())


def effective_inflight(acc: Account | None) -> int:
    """这个账号**实际**允许的在途请求数（= :func:`hard_cap`）。

    这里表示「硬上限」：动态水位（:func:`dynamic_target`）决定
    「这一轮该给到几路」，`hard_cap` 只决定「最多能到几路」。控制台展示的
    「生效值」因此也按硬上限展示。

    两层配置：

      · **统一设置**（`system_settings["xingchi:concurrency"]`）—— 全局默认，
        改一次所有账号立刻生效，**以后新注册的号也自动继承**（它们的
        `max_in_flight` 是 NULL，自然落到这一层），但被 `MAX_INFLIGHT` 封顶。
      · **单号覆盖**（`accounts.max_in_flight`）—— 只对个别号生效，
        给「这个号额度大/不想用太多」这种场景留口子。

    `max_in_flight = NULL` 跟随全局；`= N(>0)` 用 N；`= 0` 视为跟随全局
    （模型里 0 的历史语义是「不限」，这里不做无限并发，避免打爆上游）。
    """
    return hard_cap(acc)


def set_account_inflight(db, acc: Account, value: int | None) -> Account:
    """设置/清除单号覆盖。传 None 表示跟随全局。"""
    acc.max_in_flight = None if value is None else max(1, int(value))
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return acc


def clear_all_overrides(db) -> int:
    """把全部账号的单号覆盖清掉 —— 「统一设置」按下时用，表示所有号都跟全局。"""
    n = 0
    for acc in list_accounts(db):
        if acc.max_in_flight is not None:
            acc.max_in_flight = None
            db.add(acc)
            n += 1
    db.commit()
    return n


def inflight_of(account_id: int) -> int:
    with _INFLIGHT_LOCK:
        return _INFLIGHT.get(account_id, 0)


def inflight_age_s(account_id: int) -> float:
    """返回该账号最老在途租约年龄；没有租约时返回 0。"""
    now = time.monotonic()
    with _INFLIGHT_LOCK:
        leases = _INFLIGHT_LEASE.get(account_id) or []
        stamps = [lease[1] if isinstance(lease, tuple) and len(lease) == 2 else lease
                  for lease in leases]
        return max(0.0, now - min(stamps)) if stamps else 0.0


def reap_stale_inflight(max_age_s: float = 15 * 60) -> list[tuple[int, float]]:
    """回收超过上限的在途租约，返回 (account_id, age_seconds)。"""
    try:
        limit = float(max_age_s)
    except (TypeError, ValueError, OverflowError):
        limit = 15 * 60.0
    limit = max(1.0, limit)
    now = time.monotonic()
    dropped: list[tuple[int, float]] = []
    global _INFLIGHT_REVISION
    with _INFLIGHT_LOCK:
        for account_id, leases in list(_INFLIGHT_LEASE.items()):
            fresh = []
            for lease in leases:
                if isinstance(lease, tuple) and len(lease) == 2:
                    token, stamp = lease
                else:  # accept legacy/test counters that stored timestamps only
                    token, stamp = None, lease
                age = max(0.0, now - stamp)
                if age > limit:
                    dropped.append((account_id, age))
                else:
                    fresh.append((token, stamp))
            if fresh:
                _INFLIGHT_LEASE[account_id] = fresh
                _INFLIGHT[account_id] = len(fresh)
            else:
                _INFLIGHT_LEASE.pop(account_id, None)
                _INFLIGHT.pop(account_id, None)
        if dropped:
            _INFLIGHT_REVISION += len(dropped)
    if dropped:
        INFLIGHT_EVENTS.notify()
    return dropped


def inflight_snapshot() -> dict:
    """Copy the process-local sparse counts and revision atomically."""
    with _INFLIGHT_LOCK:
        return {"revision": _INFLIGHT_REVISION,
                "counts": {str(aid): int(n) for aid, n in _INFLIGHT.items() if n > 0}}


def hold_with_token(account_id: int) -> tuple[int, object]:
    """占用一个槽并返回不可复用的租约 token。"""
    global _INFLIGHT_REVISION
    token = object()
    with _INFLIGHT_LOCK:
        n = _INFLIGHT.get(account_id, 0) + 1
        _INFLIGHT[account_id] = n
        _INFLIGHT_LEASE.setdefault(account_id, []).append((token, time.monotonic()))
        _INFLIGHT_REVISION += 1
    INFLIGHT_EVENTS.notify()
    return n, token


def hold(account_id: int) -> int:
    """占用一个并发槽，返回占用后的在途数（兼容计数接口）。"""
    return hold_with_token(account_id)[0]


def release(account_id: int, token: object | None = None) -> None:
    global _INFLIGHT_REVISION
    with _INFLIGHT_LOCK:
        current = _INFLIGHT.get(account_id, 0)
        if current <= 0:
            return
        leases = _INFLIGHT_LEASE.get(account_id) or []
        if token is None:
            if not leases:
                return
            leases.pop(0)
        else:
            index = next((i for i, (lease_token, _stamp) in enumerate(leases)
                          if lease_token is token), None)
            # A reaped lease may finish later. It must not release a newer slot.
            if index is None:
                return
            leases.pop(index)
        n = current - 1
        if n <= 0:
            _INFLIGHT.pop(account_id, None)
            _INFLIGHT_LEASE.pop(account_id, None)
        else:
            _INFLIGHT[account_id] = n
            _INFLIGHT_LEASE[account_id] = leases
        _INFLIGHT_REVISION += 1
    INFLIGHT_EVENTS.notify()


def sticky_get(key: str) -> int | None:
    hit = _sticky_token(key)
    return hit[0] if hit is not None else None


def sticky_set(key: str, account_id: int) -> None:
    if not key:
        return
    import time

    with _STICKY_LOCK:
        if key not in _STICKY and len(_STICKY) >= _STICKY_MAX:
            # 先清过期项；仍满就丢最旧的一项，保证有界。
            now = time.monotonic()
            expired = [k for k, (_a, ts) in _STICKY.items()
                       if now - ts > sticky_ttl()]
            for k in expired:
                _STICKY.pop(k, None)
            if len(_STICKY) >= _STICKY_MAX:
                _STICKY.pop(next(iter(_STICKY)), None)
        _STICKY[key] = (account_id, time.monotonic())


def sticky_drop_account(account_id: int) -> int:
    """Invalidate the account even before its first cold binding exists."""
    global _STICKY_INVALIDATION_GENERATION
    with _STICKY_LOCK:
        _STICKY_INVALIDATION_GENERATION += 1
        _ACCOUNT_DROP_GENERATIONS[account_lock(account_id)] = _STICKY_INVALIDATION_GENERATION
        keys = [k for k, (a, _t) in _STICKY.items() if a == account_id]
        for k in keys:
            _STICKY.pop(k, None)
    return len(keys)


def account_generation_of(account_id: int) -> int:
    """Read an account invalidation token for a bounded balance observation."""
    with _STICKY_LOCK:
        return _ACCOUNT_DROP_GENERATIONS.get(account_lock(account_id), 0)


def account_identity_of(account_id: int) -> int:
    """Read the independent process-local stamp advanced only by retirement."""
    with _STICKY_LOCK:
        return _ACCOUNT_IDENTITIES.get(account_lock(account_id), 0)


def queue_balance_hint_if_current(account_id: int, expected_identity: int, queue_hint,
                                  *, minimum_failure_strikes: int = 0) -> bool:
    """Atomically validate and call only a prepared, nonblocking queue hint.

    The caller must resolve the metadata-only enqueue entry before this call.
    No account lock, DB, network, wait or general callback belongs here.
    """
    with _STICKY_LOCK:
        if (type(expected_identity) is not int or expected_identity < 0
                or account_identity_of(account_id) != expected_identity):
            return False
        if (minimum_failure_strikes > 0
                and balance_failure_strikes(account_id, expected_identity=expected_identity)
                < minimum_failure_strikes):
            return False
        queue_hint(account_id)
        return True


def _retire_identity_locked(account_id: int) -> int:
    """Retire while the caller already owns this account lock.

    Batch cleanup holds every target lock through its commit and drop, so
    re-acquiring here would split one ordered section into a nested section
    and let a test-visible drop run outside the batch order. Callers that do
    not own the lock must use `retire_account_identity`.
    """
    global _ACCOUNT_IDENTITY_SEQUENCE
    with _STICKY_LOCK:
        _ACCOUNT_IDENTITY_SEQUENCE += 1
        identity = _ACCOUNT_IDENTITY_SEQUENCE
        _ACCOUNT_IDENTITIES[account_lock(account_id)] = identity
        _BALANCE_PENDING.pop(account_id, None)
        _BALANCE_UNAVAILABLE.discard(account_id)
        _BALANCE_FAILURE_STRIKES.pop(account_id, None)
        sticky_drop_account(account_id)
        return identity


def retire_account_identity(account_id: int) -> int:
    """Retire only after a successful delete/disable commit under this lock."""
    with account_lock(account_id):
        return _retire_identity_locked(account_id)


def begin_balance_unavailable(account_id: int, *, expected_identity: int | None = None) -> int | None:
    """Gate immediately and record a strike for this account identity."""
    global _BALANCE_PENDING_SEQUENCE
    with _STICKY_LOCK:
        if expected_identity is not None and (type(expected_identity) is not int or expected_identity < 0
                or account_identity_of(account_id) != expected_identity):
            return None
        identity = account_identity_of(account_id)
        old_identity, count = _BALANCE_FAILURE_STRIKES.get(account_id, (identity, 0))
        if old_identity != identity:
            count = 0
        _BALANCE_FAILURE_STRIKES[account_id] = (identity, count + 1)
        _BALANCE_PENDING_SEQUENCE += 1
        token = _BALANCE_PENDING_SEQUENCE
        _BALANCE_PENDING.setdefault(account_id, set()).add(token)
        return token


def balance_failure_strikes(account_id: int, *, expected_identity: int | None = None) -> int:
    """Return strikes only for the current account identity."""
    with _STICKY_LOCK:
        identity = account_identity_of(account_id)
        if (expected_identity is not None
                and (type(expected_identity) is not int or expected_identity < 0
                     or identity != expected_identity)):
            return 0
        strike_identity, count = _BALANCE_FAILURE_STRIKES.get(account_id, (identity, 0))
        return count if strike_identity == identity else 0


def clear_balance_failure_strikes(account_id: int, *, expected_identity: int) -> bool:
    """Clear only the current identity's strikes after a valid success terminal."""
    with account_lock(account_id):
        with _STICKY_LOCK:
            if (type(expected_identity) is not int or expected_identity < 0
                    or account_identity_of(account_id) != expected_identity):
                return False
            current = _BALANCE_FAILURE_STRIKES.get(account_id)
            if current is not None and current[0] == expected_identity:
                _BALANCE_FAILURE_STRIKES.pop(account_id, None)
            return True


def balance_unavailable(account_id: int) -> bool:
    with _STICKY_LOCK:
        return account_id in _BALANCE_UNAVAILABLE or bool(_BALANCE_PENDING.get(account_id))


def note_balance_unavailable(account_id: int, *, pending_token: int | None = None,
                             expected_identity: int | None = None) -> bool:
    """Invalidate explicit depletion without inventing a numeric zero.

    Every distinct failure advances the generation, including when already
    unavailable, so a refresh opened before that failure cannot restore it.
    """
    with account_lock(account_id):
        with _STICKY_LOCK:
            if expected_identity is not None and (type(expected_identity) is not int or expected_identity < 0
                    or account_identity_of(account_id) != expected_identity):
                return False
            pending = _BALANCE_PENDING.get(account_id)
            if pending_token is not None and (not pending or pending_token not in pending):
                return False
            _BALANCE_UNAVAILABLE.add(account_id)
            sticky_drop_account(account_id)
            if pending_token is not None:
                pending.remove(pending_token)
                if not pending:
                    _BALANCE_PENDING.pop(account_id, None)
            return True


def clear_balance_unavailable(account_id: int) -> None:
    """Called under the account lock after a live positive balance commits.

    The caller must compare its pre-I/O account_generation_of token before
    writing. Clearing eligibility never rolls back a generation or binding.
    """
    with account_lock(account_id):
        with _STICKY_LOCK:
            _BALANCE_UNAVAILABLE.discard(account_id)


def sticky_count() -> int:
    with _STICKY_LOCK:
        return len(_STICKY)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _load(acc: Account) -> dict:
    try:
        return json.loads(acc.auth_json or "{}")
    except Exception:  # noqa: BLE001
        return {}


def _save(db, acc: Account, data: dict) -> None:
    acc.auth_json = json.dumps(data, ensure_ascii=False)
    db.add(acc)
    db.commit()


def round_limit() -> int:
    import os

    try:
        return max(1, int(os.environ.get("XINGCHI_ROUND_LIMIT") or DEFAULT_ROUND_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_ROUND_LIMIT


def list_accounts(db, key=None) -> list[Account]:
    query = db.query(Account).filter(Account.platform == PLATFORM).order_by(Account.id)
    if key is not None:
        # 与其它平台同一口径：Key 的 platform / account_id / account_ids
        # 都是硬约束；公共 Key 也不能碰别的 Key 独占的号。
        from admin.account_binding import scope_accounts

        query = scope_accounts(query, key=key)
    return list(query)


def usable(db, key=None) -> list[Account]:
    """可参与分配的账号：健康且有硬并发余量，不按新分配软水位过滤。"""
    return [acc for acc in _eligible(db, key=key)
            if inflight_of(acc.id) < hard_cap(acc)]


def pick(db, *, exclude: set[int] | None = None, session_key: str = "",
         key=None, selection_state: dict | None = None, reuse_owner: bool = True) -> Account | None:
    """选号：上下文接续可复用绑定，新分配按余额和动态水位排序。

    选择规则：

      1. 候选 = `usable()`（active / 不在冷却熔断 / 有 key / 未到硬上限）
         去掉 `exclude`；
      2. reuse_owner 且已有绑定仍在候选内则直接返回；确认耗尽不可复用；
      3. 否则水位 `target = dynamic_target(候选)`，只保留
         `inflight_of(id) < min(target, hard_cap(acc))` 的号；
      4. 剩下的按余额降序取第一个。绑定号硬满或不可用时仍按此规则回落；
         只有硬满时通过 `selection_state` 标记临时借号，借号成功也不迁移原绑定。

    `session_key` 由调用方给出（已按认证 Key 隔离的内部会话键），只用于本地
    账号亲和，不改变上游会话字段或观察关联。选号本身不创建或改写绑定。
    `key` 是本次调用的 API Key：传入后按 platform / account_id / account_ids
    收窄候选池，避免任意 Key 借用别人的独占号。

    本函数不写库；原子准入由调用方的 `_ACCOUNT_PICK_LOCK`、账号锁内重读
    与紧随其后的 `hold()` 保证（见 `gateway._select_held_account`）。
    """
    exclude = exclude or set()
    # Capture invalidation before the binding or candidate snapshot is read.
    # Observation samples this same read and never renews the TTL.
    with _STICKY_LOCK:
        selection_generation = _STICKY_INVALIDATION_GENERATION
        previous_binding = _STICKY.get(session_key) if session_key else None
        binding_token = _sticky_token(session_key) if session_key else None
    if selection_state is not None:
        selection_state.update(
            binding_token=binding_token, borrowed=False,
            selection_generation=selection_generation,
            selection_reason=("owner_expired" if previous_binding is not None
                              and binding_token is None else "cold"),
            owner_account_id=(previous_binding[0] if previous_binding else None),
            selected_account_id=None,
        )
    eligible = [a for a in _eligible(db, key=key) if a.id not in exclude]
    cands = [a for a in eligible if inflight_of(a.id) < hard_cap(a)]
    if not cands:
        if selection_state is not None:
            selection_state["selection_reason"] = "no_capacity"
        return None
    # A shared client/cache identity does not make an independent prompt a
    # continuation. Keep the token for terminal CAS, but bypass its owner.
    sticky_id = binding_token[0] if binding_token is not None and reuse_owner else None
    if not reuse_owner and selection_state is not None:
        selection_state.update(selection_reason="cold", owner_account_id=None)
    if sticky_id is not None:
        bound = next((a for a in cands if a.id == sticky_id), None)
        if bound is not None:
            if selection_state is not None:
                selection_state.update(selection_reason="sticky_owner",
                                       selected_account_id=bound.id)
            return bound
        if selection_state is not None:
            borrowed = any(a.id == sticky_id for a in eligible)
            selection_state.update(borrowed=borrowed,
                                   selection_reason=("borrow_hard_full" if borrowed
                                                     else "owner_invalid"))
    target = dynamic_target(cands)
    if target <= 0:
        if selection_state is not None:
            selection_state["selection_reason"] = "no_capacity"
        return None
    ready = [a for a in cands if inflight_of(a.id) < min(target, hard_cap(a))]
    if not ready:
        if selection_state is not None:
            selection_state["selection_reason"] = "no_capacity"
        return None
    ready.sort(key=_pick_rank)
    if selection_state is not None:
        selection_state["selected_account_id"] = ready[0].id
    return ready[0]


def mark_used(db, acc: Account) -> None:
    """Record cumulative use under the account lock; healthy owners stay bound."""
    if acc is None or not getattr(acc, "id", None):
        return
    try:
        with account_lock(acc.id):
            fresh = _fresh(db, acc)
            info = _load(fresh)
            info["round_used"] = int(info.get("round_used") or 0) + 1
            info["last_used_at"] = _now().isoformat(timespec="seconds")
            fresh.last_picked_at = _now()
            _save(db, fresh, info)
    except Exception:  # noqa: BLE001 - 记账失败不能把已成功的上游响应变成 500
        logger.warning("星驰 mark_used 计数失败（不影响本次转发）", exc_info=True)


def reset_round(db, acc: Account) -> None:
    info = _load(acc)
    info["round_used"] = 0
    _save(db, acc, info)


def reactivate(db, acc: Account) -> Account:
    """登录抓取 / 重新登录成功后显式恢复账号（用户动作，不是自动复活）。"""
    if acc is None or not getattr(acc, "id", None):
        return acc
    with account_lock(acc.id):
        fresh = _fresh(db, acc)
        fresh.status = "active"
        fresh.cool_until = None
        fresh.cool_kind = ""
        fresh.breaker_until = None
        fresh.last_err_msg = ""
        db.add(fresh)
        db.commit()
        return fresh


def reset_all_rounds(db) -> int:
    n = 0
    for acc in list_accounts(db):
        info = _load(acc)
        if int(info.get("round_used") or 0) != 0:
            info["round_used"] = 0
            _save(db, acc, info)
            n += 1
    with _STICKY_LOCK:
        _STICKY.clear()
    return n


def cooldown(db, acc: Account, minutes: int, reason: str = "") -> None:
    acc.cool_until = _now() + timedelta(minutes=max(1, minutes))
    acc.cool_kind = "soft_rate"
    acc.last_err_at = _now()
    acc.last_err_msg = (reason or "")[:250]
    db.add(acc)
    db.commit()
    sticky_drop_account(acc.id)


def cooldown_seconds(db, acc: Account, seconds: float, reason: str = "") -> int:
    """Apply a bounded second-grained soft cooldown and return its duration."""
    try:
        value = float(seconds)
    except (TypeError, ValueError, OverflowError):
        value = 1.0
    value = max(0.0, min(600.0, value))
    acc.cool_until = _now() + timedelta(seconds=value)
    acc.cool_kind = "soft_rate"
    acc.last_err_at = _now()
    acc.last_err_msg = (reason or "")[:250]
    db.add(acc)
    db.commit()
    sticky_drop_account(acc.id)
    return int(value)


def kill(db, acc: Account, reason: str = "") -> None:
    acc.status = "disabled"
    acc.last_err_msg = (reason or "")[:250]
    db.add(acc)
    db.commit()
    sticky_drop_account(acc.id)


class _ImportRecordError(ValueError):
    """Safe import classification; never carries record values or DB parameters."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _provided(value) -> bool:
    # Importing an incomplete backup must not erase stored credentials.
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _first_nonempty(record: dict, names: tuple[str, ...]) -> str:
    for name in names:
        value = record.get(name)
        if _provided(value):
            return str(value).strip()
    return ""


def upsert(db, record: dict) -> tuple[Account, bool]:
    """Import by platform/email; preserve existing status and fresh credentials."""
    email = str(record.get("email") or "").strip()
    if not email:
        raise _ImportRecordError("missing_identity")
    # Validate before assigning ORM fields: a later good row must never commit
    # a failed row's dirty auth_json. Keep the existing finite number -> int rule.
    balance = None
    if _provided(record.get("balance")):
        try:
            number = float(record["balance"])
            if not math.isfinite(number):
                raise ValueError
            balance = int(number)
        except (TypeError, ValueError, OverflowError):
            raise _ImportRecordError("invalid_balance") from None
    acc = db.execute(
        select(Account).where(Account.platform == PLATFORM, Account.uid == email)
    ).scalar_one_or_none()
    created = acc is None
    if created:
        acc = Account(platform=PLATFORM, uid=email, name=email, auth_json="{}")

    def apply() -> Account:
        fresh = acc if created else _fresh(db, acc)
        info = _load(fresh)
        for key in _CREDENTIAL_KEYS:
            if _provided(record.get(key)):
                info[key] = record[key]
        # Shared raw exports serialize auth_json, not export_record().
        info["email"] = email
        fresh.auth_json = json.dumps(info, ensure_ascii=False)
        if balance is not None:
            fresh.balance_remain = fresh.balance_total = balance
        if created and record.get("status"):
            fresh.status = record["status"]
        elif not created and record.get("status") == "active" and (
                _load(fresh).get("site_status") == "banned"):
            # 边封边蹬的 disable 是可逆停用：它把 status 置 disabled 并打上
            # site_status=banned，之后同 uid 重新导入/建号就是「恢复这个号」。
            # 只认这条明确的可逆标记；其它停用原因（手工禁用、熔断）不被
            # 一条掉 status=active 的导入记录悄悄复活。
            fresh.status = "active"
            info.pop("site_status", None)
            info.pop("ban_reason", None)
            fresh.auth_json = json.dumps(info, ensure_ascii=False)
        db.add(fresh)
        db.commit()
        return fresh

    if created:
        acc = apply()
    else:
        with account_lock(acc.id):
            acc = apply()
    db.refresh(acc)
    return acc, created


def _records_of(text: str) -> list[dict]:
    """One parsing source for Xingchi service and shared async job totals.

    Invalid items retain their logical record position with safe placeholders.
    Async supplies its chunk offset separately; input cannot spoof an error index.
    """
    body = (text or "").strip()
    if not body:
        return []

    def item_of(value, error: str = "invalid_record") -> dict:
        return dict(value) if isinstance(value, dict) else {"__parse_error__": error}

    try:
        parsed = json.loads(body)
    except (ValueError, TypeError, RecursionError):
        parsed = None
    else:
        if isinstance(parsed, dict):
            for name in ("accounts", "items"):
                if isinstance(parsed.get(name), list):
                    return [item_of(row) for row in parsed[name]]
            return [item_of(parsed)]
        if isinstance(parsed, list):
            return [item_of(row) for row in parsed]
        return [item_of(parsed)]

    items = []
    for line in body.splitlines():
        line = line.strip().rstrip(",")
        if not line or line in ("[", "]"):
            continue
        try:
            row = json.loads(line)
        except (ValueError, TypeError, RecursionError):
            items.append(item_of(None, "invalid_json"))
        else:
            items.append(item_of(row))
    return items


def import_batch(db, text: str, *, probe: bool = False,
                 workers: int = 8, on_progress=None, _record_offset: int = 0) -> dict:
    """Import JSON/object/wrapped/JSONL records without network probing.

    probe/workers retain the caller signature; imports never probe upstream.
    """
    items = _records_of(text)
    total = len(items)
    added = updated = failed = 0
    errors: list[str] = []
    if not items:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0,
                "total": 0, "errors": ["没有解析出任何账号记录（应为 JSONL 或 JSON 数组）"]}
    for index, item in enumerate(items, 1):
        position = index + (_record_offset if type(_record_offset) is int and _record_offset >= 0 else 0)
        if "__parse_error__" in item:
            failed += 1
            if len(errors) < 20:
                category = "invalid_json" if item["__parse_error__"] == "invalid_json" else "invalid_record"
                errors.append("第 %d 条格式错误（%s）" % (position, category))
        else:
            try:
                _account, created = import_record(db, item)
                if created:
                    added += 1
                else:
                    updated += 1
            except Exception as exc:  # noqa: BLE001 - isolate every failed row
                failed += 1
                try:
                    db.rollback()
                except Exception:  # noqa: BLE001
                    pass
                if len(errors) < 20:
                    code = exc.code if isinstance(exc, _ImportRecordError) else "import_failed"
                    errors.append("第 %d 条导入失败（%s）" % (position, code))
        if on_progress is not None:
            try:
                on_progress(index, total, "")
            except TypeError:
                try:
                    on_progress(index, total)
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001 - callback failure is not an import failure
                pass
    return {"ok": failed == 0, "added": added, "updated": updated,
            "failed": failed, "total": total, "errors": errors}


def _record_of(item: dict) -> dict:
    """Normalize aliases while retaining upstream account/key-id/key-only input."""
    if not isinstance(item, dict):
        raise _ImportRecordError("invalid_record")
    record = dict(item)
    for name, aliases in (
        ("key", ("key", "upstream_key", "api_key", "apiKey")),
        ("refresh_token", ("refresh_token", "refreshToken")),
        ("access_token", ("access_token", "accessToken")),
    ):
        value = _first_nonempty(record, aliases)
        if value:
            record[name] = value
        else:
            record.pop(name, None)
    email = _first_nonempty(record, ("email", "account", "uid"))
    if not email:
        key_id = record.get("key_id")
        if _provided(key_id):
            email = "xingchi-key-%s" % str(key_id).strip()
        elif record.get("key"):
            # Preserve upstream identity and idempotence; no hash migration here.
            email = "xingchi-key-%s" % record["key"]
        else:
            raise _ImportRecordError("missing_identity")
    record["email"] = email
    return record


def import_record(db, record: dict) -> tuple[Account, bool]:
    """Single safe import boundary shared by service, AccountOps and manual HTTP."""
    try:
        return upsert(db, _record_of(record))
    except Exception as exc:  # noqa: BLE001 - never expose DB exception parameters
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        code = exc.code if isinstance(exc, _ImportRecordError) else "import_failed"
        raise _ImportRecordError(code) from None


def export_record(acc: Account) -> dict:
    info = _load(acc)
    return {
        "email": acc.uid,
        "password": info.get("password"),
        "refresh_token": info.get("refresh_token"),
        "access_token": info.get("access_token"),
        "key": info.get("key"),
        "key_id": info.get("key_id"),
        "group": info.get("group"),
        "group_id": info.get("group_id"),
        "balance": acc.balance_remain,
        "round_used": int(info.get("round_used") or 0),
        "status": acc.status,
    }


def configured_base_inflight() -> int:
    """控制台配的**软并发起点**（每号先铺到几路）。env 优先。"""
    with _CONCURRENCY_LOCK:
        import os

        env = (os.environ.get(XINGCHI_BASE_INFLIGHT) or "").strip()
        if env:
            try:
                return max(1, int(env))
            except ValueError:
                pass
        import time

        if _base_cache["value"] is not None and time.monotonic() - _base_cache["at"] < _INFLIGHT_CACHE_S:
            return int(_base_cache["value"])
        value = BASE_INFLIGHT
        try:
            from admin.db import SessionLocal

            db = SessionLocal()
            try:
                cfg = _read_setting(db, INFLIGHT_SETTING_KEY)
                value = max(1, int(cfg.get("base_inflight") or BASE_INFLIGHT))
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            value = BASE_INFLIGHT
        _base_cache["value"] = value
        _base_cache["at"] = time.monotonic()
        return value

def _env_int(name: str, default: int) -> int:
    """读一个正整数环境变量；缺省/坏值都回落到默认值（不抛错）。"""
    import os

    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default

def max_inflight() -> int:
    """单号硬上限（也是水位天花板）。env `XINGCHI_MAX_INFLIGHT` 优先。"""
    return max(1, _env_int(XINGCHI_MAX_INFLIGHT, MAX_INFLIGHT))

def base_inflight() -> int:
    """水位起点：控制台「软并发起点」/ env `XINGCHI_BASE_INFLIGHT`，不超过硬上限。"""
    return max(1, min(configured_base_inflight(), max_inflight(),
                      configured_inflight()))

def hard_cap(acc: Account | None) -> int:
    """这个账号的**硬上限** —— `usable()` 的过滤线，不是本轮的分配额。

    优先级：

      1. **单号覆盖**（`accounts.max_in_flight`）—— `> 0` 就优先采用，
         但仍夹在 `max_inflight()` 绝对天花板内；`1` 就只放 1 路，`0`/`NULL` 走动态；
      2. **全局天花板** —— `min(MAX_INFLIGHT, 控制台统一并发值)`。
         控制台值默认 10（`DEFAULT_ACCOUNT_INFLIGHT`），所以默认就是 10；
         管理员把统一并发压到 N(>1) 时，水位最多抬到 N；
         环境变量 `XINGCHI_ACCOUNT_INFLIGHT` 仍按旧语义优先于控制台值。

    单号覆盖优先于统一设置，但不能超过 `max_inflight()` 绝对硬天花板。
    因此设置覆盖 50、绝对天花板为 10 时，实际有效上限为 10。
    """
    ceiling = max_inflight()
    if acc is not None:
        override = getattr(acc, "max_in_flight", None)
        try:
            override = int(override) if override is not None else 0
        except (TypeError, ValueError):
            override = 0
        if override > 0:
            return min(override, ceiling)
    try:
        configured = int(configured_inflight())
    except Exception:  # noqa: BLE001 - 配置读失败不能把号池锁死
        configured = ceiling
    if configured <= 0:
        return ceiling
    return max(1, min(ceiling, configured))

def _sticky_token(key: str) -> tuple[int, float] | None:
    """Read a live binding snapshot; the existing tuple is also its CAS token."""
    if not key:
        return None
    import time

    with _STICKY_LOCK:
        hit = _STICKY.get(key)
        if hit is None:
            return None
        acc_id, ts = hit
        if (time.monotonic() - ts > sticky_ttl()
                and not _STICKY_ACTIVE.get((key, acc_id), 0)):
            _STICKY.pop(key, None)
            return None
        return hit

def sticky_pin(key: str, account_id: int) -> bool:
    """Suspend idle expiry while the existing owner is actually in flight."""
    if not key:
        return False
    with _STICKY_LOCK:
        hit = _STICKY.get(key)
        if hit is None or hit[0] != account_id:
            return False
        item = (key, account_id)
        _STICKY_ACTIVE[item] = _STICKY_ACTIVE.get(item, 0) + 1
        return True

def sticky_unpin(key: str, account_id: int) -> None:
    """Release only liveness; never recreate a dropped binding or renew TTL."""
    with _STICKY_LOCK:
        item = (key, account_id)
        remaining = _STICKY_ACTIVE.get(item, 0) - 1
        if remaining > 0:
            _STICKY_ACTIVE[item] = remaining
        else:
            _STICKY_ACTIVE.pop(item, None)

def sticky_commit(key: str, account_id: int, expected: tuple[int, float] | None,
                  *, selection_generation: int | None = None) -> bool:
    """Commit success only while the selection's binding snapshot is current.

    A newer success, expiry observed by another request, cooldown or deletion
    must not be undone by an older in-flight request completing later. The
    optional selection generation also protects cold/fallback requests whose
    selected account had no binding when it was invalidated.
    """
    if not key:
        return False
    with _STICKY_LOCK:
        if balance_unavailable(account_id):
            return False
        if selection_generation is not None:
            if type(selection_generation) is not int or selection_generation < 0:
                return False
            dropped_at = _ACCOUNT_DROP_GENERATIONS.get(account_lock(account_id), 0)
            if dropped_at > selection_generation:
                return False
        if _STICKY.get(key) != expected:
            return False
        sticky_set(key, account_id)
        return True


def parse_balance(value) -> float | None:
    """Parse one finite site-credit amount; absence is distinct from zero."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def known_balance_of(acc: Account | None) -> float | None:
    """Return a known balance without treating the default integer zero as live.

    A finite auth_json.balance is authoritative, including an explicit zero.
    Legacy nonzero integer snapshots remain usable. The integer column's
    default zero means unknown unless a successful upstream sync is recorded.
    """
    if acc is None:
        return None
    raw = parse_balance(_load(acc).get("balance"))
    if raw is not None:
        return raw
    fallback = parse_balance(getattr(acc, "balance_remain", None))
    if fallback is not None and (fallback != 0 or getattr(acc, "balance_synced_at", None) is not None):
        return fallback
    return None


def balance_of(acc: Account | None) -> float:
    """账号余额（选号排序键，数值越大越先用）。

    优先 `auth_json.balance` —— 站点返回的是浮点余额（如 298.43），`Account`
    的 Integer 列会把它截断，拿整数列排序会在几十上百块的差距上排错序。
    没写 `balance` 时回退 `balance_remain`，再回退 0。
    """
    known = known_balance_of(acc)
    return known if known is not None else 0.0


def _epoch(value) -> float:
    """把 `last_picked_at` 归一成可比较的 epoch 秒；None/坏值当「很久以前」。"""
    if value is None:
        return 0.0
    try:
        return float(value.timestamp())
    except (AttributeError, OverflowError, OSError, ValueError):
        return 0.0

def _pick_rank(acc: Account) -> tuple:
    """新分配排序键：先铺开低负载账号，再按余额和新鲜度排序。"""
    return (
        inflight_of(acc.id),
        -balance_of(acc),
        _epoch(getattr(acc, "last_picked_at", None)),
        int(acc.id or 0),
    )

def dynamic_target(accounts) -> int:
    """当前这批账号的**水位**：这一层每个号该分到几路并发。

    算法：对当前 eligible 账号集合取 `min(inflight)`；

      * `min < BASE_INFLIGHT` → `target = BASE_INFLIGHT`（先铺到配置的软起点，默认 10）；
      * 否则 → `target = min(MAX_INFLIGHT, min + 1)`（一层一层往上抬）。

    显式软起点为 4 时，会按 `4,4,4,4 → 5,5,5,5 → … → 10` 逐层抬升；默认先铺到 10。
    `pick()` 里再用
    `min(target, hard_cap(acc))` 逐号夹一次，单号覆盖 `max_in_flight=1` 的号
    就只放 1 路。

    已经**顶到自己硬上限**的号不参与取 min：否则一个覆盖 1 的号会把水位永远
    钉在 2（它最高只到 1），余额高的号就再也抬不上去。全部号都顶到上限时
    返回 0，`pick()` 据此返回 None（池子真的满了）。
    """
    base, ceiling = base_inflight(), max_inflight()
    levels: list[int] = []
    for acc in accounts or ():
        cap = hard_cap(acc)
        if cap <= 0:
            continue
        cur = inflight_of(acc.id)
        if cur >= cap:
            continue  # 顶到自己的上限：不再参与水位，避免拉低整池
        levels.append(cur)
    if not levels:
        return 0
    low = min(levels)
    if low < base:
        return base
    return min(ceiling, low + 1)


def _dispatch_eligible(acc: Account, now: datetime) -> bool:
    if acc.status != "active":
        return False
    if acc.cool_until and acc.cool_until > now:
        return False
    if acc.breaker_until and acc.breaker_until > now:
        return False
    if acc.max_in_flight is not None and acc.max_in_flight < 0:
        return False
    if not _load(acc).get("key"):
        return False
    if balance_unavailable(acc.id):
        return False
    balance = known_balance_of(acc)
    return balance is None or balance > 0


def revalidate_selection(db, acc: Account) -> Account | None:
    """Re-read a candidate under account_lock before its slot is held."""
    try:
        fresh = _fresh(db, acc)
    except RuntimeError as exc:
        if isinstance(exc.__cause__, LookupError):
            return None
        raise
    return fresh if _dispatch_eligible(fresh, _now()) else None


def _eligible(db, key=None) -> list[Account]:
    """当前 Key 可用的健康账号；未知余额不等于已确认耗尽。"""
    now = _now()
    return [acc for acc in list_accounts(db, key=key) if _dispatch_eligible(acc, now)]


def _exclusion_reason(acc: Account, *, now: datetime | None = None,
                      limit: int | None = None) -> str:
    """Explain why one account is absent from the dispatch candidate set."""
    now = now or _now()
    if getattr(acc, "status", "") != "active":
        return "状态不是 active"
    if getattr(acc, "cool_until", None) and acc.cool_until > now:
        return "冷却中（还剩 %.0f 秒）" % max(0.0, (acc.cool_until - now).total_seconds())
    if getattr(acc, "breaker_until", None) and acc.breaker_until > now:
        return "熔断中（还剩 %.0f 秒）" % max(0.0, (acc.breaker_until - now).total_seconds())
    if not _load(acc).get("key"):
        return "还没有 API Key（注册后没建成功，去「补建 API Key」）"
    if balance_unavailable(getattr(acc, "id", 0)):
        return "余额已确认不可用"
    info = _load(acc)
    try:
        if limit is not None and int(info.get("round_used") or 0) >= int(limit):
            return "本轮轮次用完了（%s/%s）" % (int(info.get("round_used") or 0), int(limit))
    except (TypeError, ValueError):
        pass
    cap = hard_cap(acc)
    current = inflight_of(getattr(acc, "id", 0))
    if current >= cap:
        return "并发槽满（%d/%d，最久已占 %.0f 秒）" % (
            current, cap, inflight_age_s(getattr(acc, "id", 0)))
    known = known_balance_of(acc)
    if known is not None and known <= 0:
        return "余额已用尽（%.2f）" % known
    return ""


def pool_report(db, key=None) -> dict:
    """Return bounded per-account eligibility diagnostics for admin/API use."""
    accounts = list_accounts(db, key=key)
    limit = round_limit()
    items = []
    for acc in accounts:
        reason = _exclusion_reason(acc, now=_now(), limit=limit)
        items.append({"id": acc.id, "usable": not bool(reason),
                      "blocked_by": reason, "inflight": inflight_of(acc.id),
                      "inflight_age_s": round(inflight_age_s(acc.id), 1)})
    return {"total": len(accounts),
            "usable": sum(1 for item in items if item["usable"]),
            "inflight_total": sum(item["inflight"] for item in items),
            "inflight_cap": sum(hard_cap(acc) for acc in accounts),
            "round_limit": limit, "items": items}
# ---------------------------------------------------------------------------
# 边封边蹬（自动补号）
# ---------------------------------------------------------------------------
#: 配置写在 system_settings，控制台「星驰公益站 → 边封边蹬」读写
AUTOFILL_SETTING_KEY = "xingchi:autofill"

_AUTOFILL_DEFAULTS: dict = {
    "enabled": False,          # 默认关：要人工在控制台点开才会自动建号
    "target": 10,              # 维持多少个**真实可用**的号
    "max_per_round": 10,       # 单次最多补几个
    "min_interval_s": 300,     # 两次补号的最小间隔（防止站点清号时无脑刷）
    "cleanup_inactive": True,  # 边封边蹬同时清理被上游停用的号
    "cleanup_mode": "disable", # disable=标停用（可逆）/ delete=直接删
    "last_register_at": 0.0,   # 上次建号时间戳（内部用）
}

_AUTOFILL_LIMITS = {
    "target": (1, 200),
    "max_per_round": (1, 50),
    "min_interval_s": (0, 86400),
}


def _normalize_autofill(cfg: dict) -> dict:
    out = dict(_AUTOFILL_DEFAULTS)
    out.update({k: v for k, v in (cfg or {}).items() if v is not None})
    out["enabled"] = bool(out.get("enabled"))
    for key, (low, high) in _AUTOFILL_LIMITS.items():
        try:
            value = int(out.get(key))
        except (TypeError, ValueError):
            value = _AUTOFILL_DEFAULTS[key]
        out[key] = max(low, min(high, value))
    mode = str(out.get("cleanup_mode") or "disable").strip().lower()
    out["cleanup_mode"] = mode if mode in ("disable", "delete") else "disable"
    out["cleanup_inactive"] = bool(out.get("cleanup_inactive", True))
    try:
        out["last_register_at"] = float(out.get("last_register_at") or 0.0)
    except (TypeError, ValueError):
        out["last_register_at"] = 0.0
    return out


def get_autofill_config(db) -> dict:
    """读「边封边蹬」配置；缺项用默认值补齐，越界值就地纠正。"""
    return _normalize_autofill(_read_setting(db, AUTOFILL_SETTING_KEY))


def set_autofill_config(db, patch: dict) -> dict:
    """改配置（只覆盖传入字段）。控制台改完立刻生效，不用重启。"""
    cfg = get_autofill_config(db)
    for key in _AUTOFILL_DEFAULTS:
        if key in (patch or {}):
            cfg[key] = patch[key]
    cfg = _normalize_autofill(cfg)
    _write_setting(db, AUTOFILL_SETTING_KEY, cfg)
    return cfg


def touch_autofill_register_at(db) -> None:
    """记下「本轮尝试过建号」的时间（节流用，成功失败都记）。"""
    import time as _time

    cfg = get_autofill_config(db)
    cfg["last_register_at"] = _time.time()
    _write_setting(db, AUTOFILL_SETTING_KEY, cfg)


def probe_usability(db, *, timeout: float = 12.0, workers: int = 3) -> dict:
    """真实探活：拿每个 active 号的 key 打一次上游 `/v1/models`。

    `usable()` 只看 DB 字段（status / cool_until / round_used / inflight）——
    账号被上游标成 `USER_INACTIVE` 时它**依然算可用**。补号判断必须用这个函数，
    否则号全废了池子还显示「满员」，永远不会触发补号。
    """
    from concurrent.futures import ThreadPoolExecutor

    from admin.platform.xingchi.core import client as xclient

    accs = [a for a in list_accounts(db) if a.status == "active"]

    def _one(acc):
        info = _load(acc)
        key = info.get("key") or ""
        if not key:
            return acc.id, "no_key"
        try:
            xclient.list_models(key, timeout=timeout)
            return acc.id, "ok"
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            return acc.id, "inactive" if "USER_INACTIVE" in text else f"error:{text[:60]}"

    if not accs:
        return {"total": 0, "usable": 0, "inactive": 0, "details": {},
                "inactive_ids": [], "no_key_ids": []}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(_one, accs))
    details: dict = {}
    inactive_ids: list[int] = []
    no_key_ids: list[int] = []
    for acc_id, tag in results:
        details[tag] = details.get(tag, 0) + 1
        if tag == "inactive":
            inactive_ids.append(acc_id)
        elif tag == "no_key":
            no_key_ids.append(acc_id)
    return {
        "total": len(accs),
        "usable": details.get("ok", 0),
        "inactive": details.get("inactive", 0),
        "details": details,
        "inactive_ids": inactive_ids,
        "no_key_ids": no_key_ids,
    }


def cleanup_inactive_accounts(db, account_ids, *, mode: str = "disable") -> dict:
    """清理被上游停用（或压根没有 key）的号。

    `mode="disable"`（默认，可逆）：标 `disabled` + `site_status=banned`，
        `usable()` 立刻不再把它放进候选；
    `mode="delete"`：直接从库里删掉，号池不会越攒越长。

    只动传进来的 id；按固定顺序持有账号锁，重读后单批提交。
    """
    from contextlib import ExitStack

    ids = {int(i) for i in (account_ids or [])}
    if not ids:
        return {"mode": mode, "disabled": 0, "deleted": 0, "accounts": []}
    touched: list[dict] = []
    with ExitStack() as locks:
        for account_id in sorted(ids):
            locks.enter_context(account_lock(account_id))
        # 探活可能已在同一 Session 中读取旧行；先结束旧快照，再重读全部目标。
        # 此时尚未产生清理写入，避免逐号 rollback 丢掉同批前面的修改。
        db.rollback()
        db.expire_all()
        with db.no_autoflush:
            accounts = [acc for acc in list_accounts(db) if acc.id in ids]
        for acc in accounts:
            touched.append({"id": acc.id, "email": acc.uid})
            if mode == "delete":
                db.delete(acc)
                continue
            acc.status = "disabled"
            try:
                info = _load(acc)
                info["site_status"] = "banned"
                info["ban_reason"] = "上游 USER_INACTIVE（边封边蹬探活）"
                acc.auth_json = json.dumps(info, ensure_ascii=False)
            except Exception:  # noqa: BLE001 - 字段坏了也别挡清理
                pass
        db.commit()
        # 仅在持久化成功后使账号粘性资源失效。所有目标账号锁仍由本批次持有，
        # 所以直接推进身份，不再重入 account_lock（否则清理的 drop 会落到
        # 批次顺序之外，两个重叠批次还会各自再走一遍收尾）。
        for item in touched:
            _retire_identity_locked(item["id"])
    return {
        "mode": mode,
        "disabled": 0 if mode == "delete" else len(touched),
        "deleted": len(touched) if mode == "delete" else 0,
        "accounts": touched,
    }
