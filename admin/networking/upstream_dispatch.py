"""Fairly stagger inference request starts while keeping streams concurrent."""
import asyncio
from collections import Counter, deque
import logging
import random
import threading
import time

from admin.config import settings
from admin import gateway_limits, request_metrics
from admin.security import GatewayRejected, recheck_key

_logger = logging.getLogger(__name__)
_lock = threading.Lock()
_queue = deque()
_lanes = {}
_rotation = {}
_counts = Counter()
_last_start = {}
_last_prune = 0.0
MAX_WAITERS = 512
MAX_WAITERS_PER_KEY = 32

# Each account has its own clock and fair API-key queue; streams stay concurrent.
_START = """
local t = redis.call('TIME')
local now = tonumber(t[1])*1000 + tonumber(t[2])/1000
local last = tonumber(redis.call('GET', KEYS[1]) or '0')
local delay = last + tonumber(ARGV[1]) - now
if delay > 0 then return math.ceil(delay) end
redis.call('SET', KEYS[1], tostring(now+tonumber(ARGV[2])), 'PX', math.max(120000, tonumber(ARGV[1])*2))
return 0
"""


def _claim(account_key, interval_ms):
    global _last_prune
    jitter_ms = random.uniform(0, min(15, interval_ms * .2))
    client = gateway_limits._redis_client()
    if client is not None:
        return int(client.eval(_START, 1, 'wb:gateway:{upstream}:' + account_key + ':last_start',
                               interval_ms, jitter_ms)) / 1000
    with _lock:
        now = time.monotonic()
        if now - _last_prune >= 60:
            for key, last in list(_last_start.items()):
                if now - last > 120:
                    del _last_start[key]
            _last_prune = now
        delay = _last_start.get(account_key, 0) + interval_ms / 1000 - now
        if delay > 0:
            return delay
        _last_start[account_key] = now + jitter_ms / 1000
        return 0


#: 排队期间的上下文（Key 复核 + 起步间隔）短缓存。
#:
#: 为什么必须有：`before_send` 里每个等待者每 0.5s 就调一次 `_context`，而
#: `_context` 每次**新建一个 SQLAlchemy Session 并查两次库**。队列上限 512 →
#: 512 × 2 次/秒 = 每秒上千个 Session，全部经 `to_thread` 压在默认执行器上。
#: 排队本身成了负载放大器：越堵越慢、越慢越堵，还把 DB 与线程池一起打满，
#: 连带**所有平台**变慢。
#:
#: 间隔是系统设置里的慢变量（`_interval_ms_cached` 已经用了 5s 缓存），
#: `recheck_key` 的语义是「排队期间 Key 被停用就拒」—— 2 秒的生效延迟可接受
#: （原本 0.5s 也不是强保证）。
_CONTEXT_CACHE: dict = {}
_CONTEXT_TTL = 2.0
_CONTEXT_LOCK = threading.Lock()


def _context(key_id):
    now = time.monotonic()
    with _CONTEXT_LOCK:
        hit = _CONTEXT_CACHE.get(key_id)
        if hit is not None and now - hit[0] < _CONTEXT_TTL:
            return hit[1]
    from admin.db import SessionLocal
    from admin.routing_policy import upstream_interval_ms
    with SessionLocal() as db:
        if key_id != 'anonymous':
            recheck_key(db, key_id)
        interval = upstream_interval_ms(db)
    with _CONTEXT_LOCK:
        # 定期 prune：Key 数量增长时别让这个 dict 无限长。
        if len(_CONTEXT_CACHE) > 512:
            for stale in [k for k, (at, _v) in _CONTEXT_CACHE.items()
                          if now - at > 60]:
                _CONTEXT_CACHE.pop(stale, None)
        _CONTEXT_CACHE[key_id] = (now, interval)
    return interval


def _busy(code, message, status=429):
    return GatewayRejected(status, {'error': {'message': message, 'type': 'gateway_busy',
                                             'code': code, 'source': 'gateway'}})


def _is_head(ticket):
    key_id = ticket['key_id']
    account = ticket['account']
    with _lock:
        lane = _lanes.get(account, {}).get(key_id)
        rotation = _rotation.get(account)
        return bool(rotation and rotation[0] == key_id and lane and lane[0] is ticket)


def _remove(ticket, *, granted=False):
    with _lock:
        try:
            _queue.remove(ticket)
        except ValueError:
            return
        key_id = ticket['key_id']
        account = ticket['account']
        lanes, rotation = _lanes[account], _rotation[account]
        lane = lanes.get(key_id)
        if lane:
            try:
                lane.remove(ticket)
            except ValueError:
                pass
            if not lane:
                lanes.pop(key_id, None)
                try:
                    rotation.remove(key_id)
                except ValueError:
                    pass
            elif granted and rotation and rotation[0] == key_id:
                rotation.rotate(-1)
        if not lanes:
            del _lanes[account]
            del _rotation[account]
        _counts[key_id] -= 1
        if not _counts[key_id]:
            del _counts[key_id]


def _wake_head(account):
    with _lock:
        rotation = _rotation.get(account)
        if rotation:
            lane = _lanes.get(account, {}).get(rotation[0])
            if lane:
                lane[0]['wake'].set()


async def before_send(scope, account_key):
    """Wait without holding a DB connection; cancellation always removes a ticket."""
    key_id = scope.get('_gateway_key_id')
    if key_id is None:
        key_id = 'anonymous'
    if not account_key:
        raise _busy('upstream_account_missing', '上游账号尚未确定', 503)
    ticket = {'key_id': key_id, 'account': account_key, 'wake': asyncio.Event()}
    with _lock:
        if len(_queue) >= MAX_WAITERS or _counts[key_id] >= MAX_WAITERS_PER_KEY:
            raise _busy('upstream_queue_full', '上游发车队列已满，请稍后重试')
        lanes = _lanes.setdefault(account_key, {})
        rotation = _rotation.setdefault(account_key, deque())
        lane = lanes.get(key_id)
        if lane is None:
            lane = lanes[key_id] = deque()
            rotation.append(key_id)
        lane.append(ticket)
        _queue.append(ticket)
        _counts[key_id] += 1
    started = time.monotonic()
    deadline = started + max(0, getattr(settings, 'GATEWAY_QUEUE_TIMEOUT', 90))
    checked = 0.0
    interval = 0
    #: 非队首等待者的轮询间隔：队首由 `_wake_head` 精确唤醒（发车节拍不受影响），
    #: 非队首只需要偶尔复核一次 Key/间隔。0.5s → 2s 把排队期的 DB 与线程池压力
    #: 再降一个数量级（512 等待者时差别是 1024 次/秒 vs 256 次/秒，且有 2s 缓存）。
    POLL = 2.0
    try:
        while True:
            ticket['wake'].clear()
            now = time.monotonic()
            head = _is_head(ticket)
            if head or now >= checked + POLL:
                interval = await gateway_limits._finish_thread(_context, key_id)
                checked = time.monotonic()
            if interval == 0:
                return
            if head:
                delay = await gateway_limits._finish_thread(_claim, account_key, interval)
                if delay <= 0:
                    _remove(ticket, granted=True)
                    _wake_head(account_key)
                    return
            else:
                delay = POLL
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _busy('upstream_queue_timeout', '等待上游发车超时，请稍后重试', 503)
            request_metrics.set_phase('upstream_dispatch_wait')
            try:
                await asyncio.wait_for(ticket['wake'].wait(), timeout=min(delay, remaining, .5))
            except asyncio.TimeoutError:
                pass
    except GatewayRejected:
        raise
    except Exception:
        _logger.exception('Upstream dispatch gate unavailable')
        raise _busy('upstream_dispatch_unavailable', '上游流量控制暂不可用，请稍后重试', 503) from None
    finally:
        _remove(ticket)
        _wake_head(account_key)
        request_metrics.add_stage('upstream_queue_wait', (time.monotonic() - started) * 1000)


#: 起步间隔（毫秒）的短缓存：`before_send_sync()` 在同步发送路径上，每次发送
#: 查一次库太贵；间隔是系统设置里的慢变量，5 秒足够跟上改动。
_INTERVAL_CACHE = {'at': 0.0, 'ms': 0}


def _interval_ms_cached(ttl: float = 5.0) -> int:
    now = time.monotonic()
    if _INTERVAL_CACHE['at'] and now - _INTERVAL_CACHE['at'] < ttl:
        return int(_INTERVAL_CACHE['ms'])
    ms = 0
    try:
        from admin.db import SessionLocal
        from admin.routing_policy import upstream_interval_ms
        with SessionLocal() as db:
            ms = max(0, int(upstream_interval_ms(db) or 0))
    except Exception:  # noqa: BLE001 - 读不到就按"不节流"走，绝不挡请求
        _logger.debug('起步间隔读取失败，按 0 处理', exc_info=True)
        ms = 0
    _INTERVAL_CACHE.update(at=now, ms=ms)
    return ms


def before_send_sync(account_key, *, max_wait: float = 2.0) -> float:
    """同步版**起步节流** —— 给走 urllib 的平台（目前是 Marvis）。

    ## 为什么需要它（2026-11-29）

    `before_send()` 是 async 的，只有 `admin.upstream_http` 那条异步发送路径会
    调。Marvis 走的是自己的同步 opener（`core/client.py::_opener().open()`），
    于是**每账号起步间隔对它完全没生效**：客户端一波重试/多开同时在途，几十条
    请求会在同一瞬间打到同一个号上 —— 该号该模型的当次预算被挤穿，上游回
    `3000100`，然后本地再拿「冷却」去兜，形成越限越死的放大环。

    这里复刻同一套节拍（`routing_policy.upstream_interval_ms` + `_claim()` 的
    每账号起跑时间戳），区别只是**阻塞 sleep**：调用方本来就在
    `asyncio.to_thread` 的工作线程里，不能 await。

    返回实际等待的毫秒数（0 = 没等）。任何异常都放行本次发送 —— 节流是
    保护手段，不是可用性前置条件。
    """
    if not account_key:
        return 0.0
    try:
        interval = _interval_ms_cached()
        if interval <= 0:
            return 0.0
        delay = _claim(str(account_key), interval)
        if delay <= 0:
            return 0.0
        delay = min(float(delay), max(0.0, float(max_wait)))
        if delay <= 0:
            return 0.0
        time.sleep(delay)
        return delay * 1000.0
    except Exception:  # noqa: BLE001 - 节流失败不能把请求挡死
        _logger.debug('同步起步节流不可用，放行本次发送', exc_info=True)
        return 0.0
