"""平台实时流量统计（Redis 每日计数 + 最近请求环形缓冲）。

## 为什么不能靠 `usage_logs` 做实时面板

用量日志是**账本**：只记录真正打到上游的调用，准入拒绝、无号 503、
超时、客户端断开这些都没有账本行（也不该有 —— 它们不扣积分）。
但「实时流量」这个面板要看的就是这些结果，否则用户只看到
「日志里一堆超时 / 503 却没记录」（本次反馈的原话）。

## 为什么放 Redis、按天分键

  * 热路径每次 `/v1` 请求都要写一次，写库会与业务写入抢连接；
  * 数据只关心「今天 / 最近一小时」，天然可过期；
  * 按天分键 `wb:traffic:YYYYMMDD:<platform>`，TTL 3 天，
    不需要清理任务，也不会把内存/磁盘撑爆；
  * Redis 不可用时降级到进程内存（重启即丢，但不影响转发）。

## 记录的是「请求结果」而不是「上游调用」

字段：`requests / ok / error / timeout / last_at / last_status`。
`ok` 只看 HTTP < 400 且没有上游错误；超时单独计，方便一眼看出
「平台是在排队还是在报错」。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time

logger = logging.getLogger("admin.traffic")

PREFIX = "wb:traffic:"
RECENT_KEY = PREFIX + "recent"
#: 进行中的请求（hash: rid -> item）。**与 RECENT_KEY 分开存**是必须的：
#: 有序集合没法按成员内容精确删除，放进去就会出现「请求结束了、
#: 面板还显示进行中」的永久残留。这里用 hash，结束时 hdel 即清。
RUNNING_KEY = PREFIX + "running"
#: 每日计数保留 3 天（跨天排障够用，也不会无限增长）
DAY_TTL = 3 * 24 * 3600
#: 最近请求明细保留 1 小时
RECENT_TTL = 3600
#: 明细条数上限
RECENT_MAX = 300

_lock = threading.Lock()
_redis = None
_redis_ready = False
_memory_days: dict[str, dict[str, dict]] = {}
_memory_recent: list[tuple[float, dict]] = []
#: 内存兜底模式下的「进行中」请求（rid -> item）
_memory_running: dict[str, dict] = {}

# ---------------------------------------------------------------------------
# 写入队列（P6）：事件循环上的调用不再同步等 Redis
# ---------------------------------------------------------------------------
#
# `start` / `annotate` / `mark_stage` 由 TimingMiddleware、dispatch 在**事件循环
# 线程**上调用，每次都是 1~3 个同步 Redis 往返（`socket_timeout=1s`）。单 worker
# 下它们串行挡住所有流，Redis 抖一下就是全站首字 +1 秒。
#
# 现在：只有「已确认在用 Redis」且「调用方在事件循环线程上」时，写操作丢进一个
# 后台写线程按 FIFO 执行（顺序与原来完全一致）；内存模式 / 工作线程里的调用照旧
# 同步执行（本来就不阻塞事件循环）。读接口（`snapshot`）在工作线程里会先等队列
# 排空（最多 0.3 秒），读到的仍是自己刚写的数据。
# `ADMIN_TRAFFIC_QUEUE=0` 关闭，回到全同步。
import asyncio as _asyncio  # noqa: E402
import queue as _queue_mod  # noqa: E402

_QUEUE_ENABLED = (os.getenv("ADMIN_TRAFFIC_QUEUE", "1") or "1").strip() != "0"
_write_queue: "_queue_mod.Queue" = _queue_mod.Queue(maxsize=2048)
_writer_thread = None
_pending = 0
_pending_cond = threading.Condition()


def _on_event_loop() -> bool:
    try:
        _asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _offload(fn, *args, **kwargs) -> bool:
    """Never fall back to network I/O on the event loop, even at capacity."""
    global _writer_thread, _pending
    if not (_QUEUE_ENABLED and _on_event_loop()):
        return False
    with _pending_cond:
        if _writer_thread is None or not _writer_thread.is_alive():
            _writer_thread = threading.Thread(target=_writer_loop, name="traffic-writer",
                                              daemon=True)
            _writer_thread.start()
        _pending += 1
    try:
        _write_queue.put_nowait((fn, args, kwargs))
        return True
    except _queue_mod.Full:
        with _pending_cond:
            _pending -= 1
            _pending_cond.notify_all()
        return True  # Shed observation work instead of stalling inference.


def _writer_loop() -> None:
    global _pending
    while True:
        fn, args, kwargs = _write_queue.get()
        try:
            fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 - 统计写失败不影响任何东西
            logger.debug("traffic 队列写入失败", exc_info=True)
        finally:
            with _pending_cond:
                _pending -= 1
                if _pending <= 0:
                    _pending = 0
                    _pending_cond.notify_all()


def flush(timeout: float = 0.5) -> bool:
    """等写队列排空（读之前 / 测试用）。事件循环线程上直接返回，绝不阻塞。"""
    if _on_event_loop():
        return _pending == 0
    with _pending_cond:
        return _pending_cond.wait_for(lambda: _pending <= 0, timeout=max(0.0, timeout))


def _client():
    global _redis, _redis_ready
    with _lock:
        if _redis_ready:
            return _redis
        _redis_ready = True
        try:
            import redis

            from admin.config import settings

            _redis = redis.Redis.from_url(
                settings.REDIS_URL, decode_responses=True,
                socket_connect_timeout=1.0, socket_timeout=1.0, protocol=2)
            _redis.ping()
            logger.info("实时流量统计已接入 Redis")
        except TypeError:
            try:
                import redis

                from admin.config import settings

                _redis = redis.Redis.from_url(
                    settings.REDIS_URL, decode_responses=True,
                    socket_connect_timeout=1.0, socket_timeout=1.0)
                _redis.ping()
            except Exception as exc:  # noqa: BLE001
                _redis = None
                logger.warning("实时流量统计降级为内存（Redis 不可用：%s）", exc)
        except Exception as exc:  # noqa: BLE001
            _redis = None
            logger.warning("实时流量统计降级为内存（Redis 不可用：%s）", exc)
        return _redis


def _day() -> str:
    return time.strftime("%Y%m%d")


def _normalize(platform: str) -> str:
    """平台名统一成**对外平台 id**（带区后缀的那种）。

    这里**故意不合并到 storage**：同一产品的国内版与国际版是两个账号池、
    两份额度，合并成一行会把「国际版只有 1 个请求、国内版 47 个」混掉，
    平台健康条也就看不出是哪一区在失败。

    只做两件事：大小写归一；以及把**没有区信息的裸落库名**归到该产品
    唯一的对外 id（历史数据里曾经这么写过，否则会多出一行裸名）。
    """
    name = str(platform or "unknown").strip().lower() or "unknown"
    try:
        from admin.platform import registry

        # 裸落库名（没有区后缀）且该 storage 只有一个对外 id 时直接用它，
        # 这样不会与带区后缀的 id 并存成两行。
        spec = registry.get(name)
        if spec is None:
        # 裸落库名：registry 里只有区级 id，归到该产品的**默认区**，
        # 否则会和区级 id 一起在面板上出现多行同名平台。
            siblings = [sp for sp in registry.all_platforms()
                        if sp.storage() == name]
            if siblings:
                cn = next((sp for sp in siblings if sp.realm == "cn"), siblings[0])
                return cn.id
        elif spec.id == name and spec.realm:
            return spec.id
    except Exception:  # noqa: BLE001 - 反查失败按原值
        pass
    return name


#: 只记「真的会产生对话流量」的路径。
#:
#: 哨兵页看的是「谁在烧额度 / 谁在报错」，`/v1/models`、`/v1/balance`
#: 这类目录查询既不计费也不代表模型健康度，记进去纯属噪音 ——
#: 最近请求列表会被它们刷屏。
TRACKED_PATHS = frozenset({
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
    "/v1/messages/count_tokens",
})

#: 明确**不记**的路径（即使将来新增了别的 TRACKED，也优先排除这些）
SKIP_PATHS = frozenset({"/v1/models", "/v1/balance", "/v1/models/"})


def start(platform: str, *, model: str = "", path: str = "",
          at: float | None = None, key_label: str = "", client_ip: str = "") -> str:
    """**请求开始**时调一次，立刻在「最近请求」里出现一行 running。

    为什么需要它：原来只有 `record()`（请求结束）才写，一个跑 30 秒的任务
    前 28 秒面板上什么都看不到。这里在开始时先落一条 `outcome=running` 的占位，
    结束时由 `record()` 用同一个 `rid` 覆盖掉。

    ## 阶段（stage）

    一条请求在网关里是有先后顺序的，用户想知道「卡在哪一步」：

        received  -> 已到网关（刚收到请求）
        waiting   -> 已排队/选号（等可用账号、等准入）
        upstream  -> 已转发上游（等首个增量）
        streaming -> 上游已开始回数据
        done      -> 结束

    `start()` 落 `received`；`record()` 结束时写终态。
    中间阶段由 `mark_stage()` 更新（可选，不更新也不影响正确性）。

    返回 `rid`（请求标识），调用方把它传给 `record(..., rid=rid)`。
    绝不抛异常：统计坏了不能影响转发。
    """
    import uuid as _uuid

    rid = _uuid.uuid4().hex[:16]
    stamp = at if at is not None else time.time()
    if _offload(_start_impl, rid, platform, model=model, path=path, at=stamp,
                key_label=key_label, client_ip=client_ip):
        return rid
    _start_impl(rid, platform, model=model, path=path, at=stamp,
                key_label=key_label, client_ip=client_ip)
    return rid


def _start_impl(rid: str, platform: str, *, model: str = "", path: str = "",
                at: float | None = None, key_label: str = "", client_ip: str = "") -> None:
    try:
        platform = _normalize(platform)
        now = at if at is not None else time.time()
        item = {
            "ts": round(now, 3),
            "platform": platform,
            "outcome": "running",
            "stage": "received",
            "status": 0,
            "elapsed_ms": 0,
            "model": str(model or "")[:120],
            "path": str(path or "")[:80],
            "error": "",
            "rid": rid,
            # 下面两个是「谁在用、从哪来」——日志页原来缺这两列，
            # 用户看不出这条请求是哪个 Key 打的、哪个 IP 来的。
            "key_label": str(key_label or "")[:64],
            "client_ip": str(client_ip or "")[:64],
        }
        client = _client()
        if client is not None:
            try:
                pipe = client.pipeline()
                # ⚠️ **绝不能写进 RECENT_KEY**。
                #
                # RECENT_KEY 是有序集合（最近请求列表），成员是 JSON 串，
                # 只能按 score 或 rank 删，**没法按 rid 精确删除**。
                # 之前把 running 也 zadd 进去，`finish_running` 只 hdel 了
                # 哈希表 —— 于是 zset 里那条 running 永久残留，
                # 面板上「进行中」永远不消失（实测堆了 60 条）。
                #
                # 现在 running 只存独立哈希，`snapshot()` 读列表时临时合并，
                # 结束直接 hdel 就干净了。
                pipe.hset(RUNNING_KEY, rid, json.dumps(item, ensure_ascii=False))
                pipe.expire(RUNNING_KEY, RECENT_TTL)
                pipe.execute()
                return
            except Exception:  # noqa: BLE001
                logger.debug("running 写 Redis 失败", exc_info=True)
        with _lock:
            _memory_running[rid] = item
    except Exception:  # noqa: BLE001
        logger.debug("traffic start 失败", exc_info=True)


#: 阶段推进顺序（只允许往后走，不允许回退）
_STAGES = ("received", "waiting", "upstream", "streaming", "done")


def mark_stage(rid: str, stage: str) -> None:
    """更新进行中请求的阶段，让面板能显示「卡在哪一步」。

    只对还在 running 的记录生效；已结束（`record()` 写过）的不管。
    绝不抛异常。
    """
    if not rid or stage not in _STAGES:
        return
    if _offload(_mark_stage_impl, rid, stage):
        return
    _mark_stage_impl(rid, stage)


def _mark_stage_impl(rid: str, stage: str) -> None:
    try:
        client = _client()
        raw = None
        if client is not None:
            try:
                raw = client.hget(RUNNING_KEY, rid)
            except Exception:  # noqa: BLE001
                raw = None
        if raw is None:
            with _lock:
                item = _memory_running.get(rid)
                if item is None:
                    return
                item["stage"] = stage
                item["elapsed_ms"] = round((time.time() - float(item.get("ts") or 0)) * 1000, 1)
            return
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        item = json.loads(raw)
        if not isinstance(item, dict):
            return
        raw_stage = str(item.get("stage") or "")
        # 不回退：迟到的 mark_stage 不该把 streaming 打回 upstream
        if raw_stage in _STAGES and _STAGES.index(raw_stage) > _STAGES.index(stage):
            return
        item["stage"] = stage
        item["elapsed_ms"] = round((time.time() - float(item.get("ts") or 0)) * 1000, 1)
        if client is not None:
            client.hset(RUNNING_KEY, rid, json.dumps(item, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        logger.debug("traffic mark_stage 失败", exc_info=True)


def annotate(rid: str, **fields) -> None:
    """往**已经存在的** running 记录里补字段（不新建记录）。

    为什么需要：一条请求在网关里会穿过好几层中间件，每层都知道一点信息：
    外层（TimingMiddleware）知道 Key 与来源 IP，dispatch 层知道平台猜测，
    平台网关知道真实平台。以前每层都调 `start()` 各建一条 —— 后建的那条
    会覆盖 `scope["_wb_traffic_rid"]`，**先建的那条就再也没人收尾**，
    永久挂在面板上显示「已接收 / 选路中」。

    现在统一成：最外层建一次，后面各层只 `annotate` 补充信息。
    只允许改展示字段，不动 rid / ts（它们决定身份与排序）。
    """
    if not rid or not fields:
        return
    allowed = {"platform", "model", "key_label", "client_ip", "path", "stage"}
    patch = {k: v for k, v in fields.items() if k in allowed and v not in (None, "")}
    if not patch:
        return
    if _offload(_annotate_impl, rid, patch):
        return
    _annotate_impl(rid, patch)


def _annotate_impl(rid: str, patch: dict) -> None:
    try:
        client = _client()
        raw = None
        if client is not None:
            try:
                raw = client.hget(RUNNING_KEY, rid)
            except Exception:  # noqa: BLE001
                raw = None
        if raw is None:
            with _lock:
                item = _memory_running.get(rid)
                if item is None:
                    return
                item.update(patch)
            return
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        item = json.loads(raw)
        if not isinstance(item, dict):
            return
        item.update(patch)
        if client is not None:
            client.hset(RUNNING_KEY, rid, json.dumps(item, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        logger.debug("traffic annotate 失败", exc_info=True)


def finish_running(rid: str) -> None:
    """请求结束时清掉 running 占位（`record()` 会写入正式记录）。"""
    if not rid:
        return
    if _offload(_finish_running_impl, rid):
        return
    _finish_running_impl(rid)


def _finish_running_impl(rid: str) -> None:
    try:
        client = _client()
        if client is not None:
            client.hdel(RUNNING_KEY, rid)
        else:
            with _lock:
                _memory_running.pop(rid, None)
    except Exception:  # noqa: BLE001
        pass


def stale_running_seconds() -> float:
    """「进行中」记录超过这个岁数就判定为僵尸。

    为什么需要：`running` 只靠请求自己回来 `finish_running()` 清理。
    只要有一条路径没走到收尾（进程被 kill、任务被取消、stream 生成器
    没被关闭、早期版本的 bug），这条记录就会**永久**躺在 RUNNING_KEY 里：
    面板上一直显示「已接收 / 选路中」，`running` 计数只增不减。
    实测重启进程后仍然能看到一小时前的「进行中」—— 因为它存在 Redis 里。

    阈值取 `网关请求超时 + 120 秒`：网关自己会在 timeout 时强制取消任务，
    超过这个岁数还活着的记录一定是收尾丢了，不可能是真的在跑。
    """
    base = 300.0
    try:
        from admin.config import settings

        base = float(getattr(settings, "GATEWAY_REQUEST_TIMEOUT", 300) or 300)
    except Exception:  # noqa: BLE001 - 配置读不到就用默认
        pass
    return max(120.0, base + 120.0)


def prune_stale_running(items: list[dict] | None = None) -> int:
    """清掉僵尸「进行中」记录，返回清掉的条数。

    `items` 是调用方已经读出来的 running 列表（`snapshot()` 本来就要读一次
    HGETALL，复用它可以省掉一轮往返）。传 None 时自己读。
    绝不抛异常。
    """
    try:
        client = _client()
        if items is None:
            if client is not None:
                raw_items = client.hvals(RUNNING_KEY)
            else:
                with _lock:
                    raw_items = list(_memory_running.values())
            items = []
            for raw in raw_items:
                if isinstance(raw, dict):
                    items.append(raw)
                    continue
                try:
                    items.append(json.loads(raw))
                except Exception:  # noqa: BLE001
                    continue
        cutoff = time.time() - stale_running_seconds()
        stale = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                ts = float(item.get("ts") or 0)
            except (TypeError, ValueError):
                ts = 0.0
            # ts 缺失 / 明显是旧记录 → 一起清掉，否则它会永远留在列表里
            if ts and ts >= cutoff:
                continue
            rid = str(item.get("rid") or "")
            if rid:
                stale.append(rid)
        if not stale:
            return 0
        if client is not None:
            client.hdel(RUNNING_KEY, *stale[:200])
        else:
            with _lock:
                for rid in stale:
                    _memory_running.pop(rid, None)
        logger.info("清理僵尸 running 记录 %d 条", len(stale))
        return len(stale)
    except Exception:  # noqa: BLE001 - 清理失败不影响展示
        logger.debug("清理僵尸 running 失败", exc_info=True)
        return 0


def record(platform: str, *, outcome: str, status: int = 0,
           elapsed_ms: float = 0, model: str = "", path: str = "",
           error: str = "", at: float | None = None,
           rid: str = "", key_label: str = "", client_ip: str = "",
           stage: str = "") -> None:
    """记一次请求结果。**绝不抛异常**：统计坏了不能影响转发。

    `path` 不是对话端点时直接跳过 —— 口径见 `TRACKED_PATHS`。
    """
    if _offload(_record_impl, platform, outcome=outcome, status=status,
                elapsed_ms=elapsed_ms, model=model, path=path, error=error,
                at=(at if at is not None else time.time()), rid=rid,
                key_label=key_label, client_ip=client_ip, stage=stage):
        return
    if _pending:
        # 同步收尾前先等排队中的 start/annotate 落地，否则短请求可能先 hdel、
        # 后写 running，留下一条僵尸「进行中」。
        flush(0.2)
    _record_impl(platform, outcome=outcome, status=status, elapsed_ms=elapsed_ms,
                 model=model, path=path, error=error, at=at, rid=rid,
                 key_label=key_label, client_ip=client_ip, stage=stage)


def _record_impl(platform: str, *, outcome: str, status: int = 0,
                 elapsed_ms: float = 0, model: str = "", path: str = "",
                 error: str = "", at: float | None = None,
                 rid: str = "", key_label: str = "", client_ip: str = "",
                 stage: str = "") -> None:
    try:
        # ⚠️ **先清 running，再做任何过滤**。
        #
        # 原来这行在函数末尾，而上面两个 `return`（SKIP_PATHS / 不在
        # TRACKED_PATHS 的路径）会绕过它 —— 于是 `/v1/models`、
        # `/v1/balance` 这类"要统计但不在对话白名单里"的请求，
        # 每次都在 Redis 里留下一条永远不消失的「进行中」。
        # 实测：点几次模型列表，面板上就多几条「streaming」，越积越多。
        #
        # `finish_running` 是幂等的（HDEL），放最前面不会重复扣减。
        _finish_running_impl(rid) if rid else None
        platform = _normalize(platform)
        now = at if at is not None else time.time()
        status = int(status or 0)
        outcome = str(outcome or "")
        timed_out = outcome == "timeout" or status == 504
        # 「中断」= 响应已经开始（2xx 已发给客户端）但流没收完，客户端先断开了。
        #
        # 这是**客户端行为**，不是网关失败：用户按了停止、客户端拿够内容就挂断、
        # 或者工具调用已经拿到结果 —— 这些都会走到这里。以前一律算 error，
        # 面板上就出现「Loomy 306 次请求 · 306 失败」，而每一条的 status 都是 200。
        #
        # 单独计一个 interrupted：需要看「有多少条没跑完」时它还在，
        # 但不再污染失败率与红色失败数。
        interrupted = (not timed_out) and outcome == "interrupted" and 200 <= status < 400
        failed = (not timed_out) and (not interrupted) and (
            outcome not in ("completed", "ok") or status >= 400)
        # `error` 传的是 error_kind，成功请求会写 "success"/"ok"；
        # 它只用于「为什么失败」的展示，不该把成功记录染成失败色。
        kind = str(error or "").strip().lower()
        if kind in ("success", "ok", "none", "0"):
            kind = ""
        item = {
            "ts": round(now, 3),
            "platform": platform,
            "outcome": outcome or "completed",
            # 终态一律 done；失败/超时由 outcome 表达，不再靠 stage
            "stage": "done",
            "status": status,
            "elapsed_ms": round(float(elapsed_ms or 0), 1),
            "model": str(model or "")[:120],
            "path": str(path or "")[:80],
            "error": kind[:64],
            "key_label": str(key_label or "")[:64],
            "client_ip": str(client_ip or "")[:64],
        }
        if rid:
            item["rid"] = rid
        # 结束前的最后阶段由调用方给（比如上游已开始回数据就是 streaming），
        # 但结果记录本身统一按 done 展示 —— 这里只在没有 rid 时兜底用。
        del stage  # 保留参数位，避免调用方传了就报错
        day = _day()
        client = _client()
        if client is not None:
            try:
                key = "%s%s:%s" % (PREFIX, day, platform)
                pipe = client.pipeline()
                pipe.hincrby(key, "requests", 1)
                pipe.hincrby(key, "ok", 0 if (failed or timed_out) else 1)
                pipe.hincrby(key, "error", 1 if failed else 0)
                pipe.hincrby(key, "timeout", 1 if timed_out else 0)
                # 中断单独计数：不计失败，但也不能让它凭空消失
                pipe.hincrby(key, "interrupted", 1 if interrupted else 0)
                pipe.hset(key, mapping={"last_at": now, "last_status": status})
                pipe.expire(key, DAY_TTL)
                pipe.zadd(RECENT_KEY, {json.dumps(item, ensure_ascii=False): now})
                pipe.zremrangebyrank(RECENT_KEY, 0, -(RECENT_MAX + 1))
                pipe.expire(RECENT_KEY, RECENT_TTL)
                pipe.execute()
                return
            except Exception:  # noqa: BLE001 - 降级内存
                logger.debug("流量统计写 Redis 失败，改写内存", exc_info=True)
        with _lock:
            bucket = _memory_days.setdefault(day, {}).setdefault(platform, {
                "requests": 0, "ok": 0, "error": 0, "timeout": 0, "interrupted": 0,
                "last_at": 0, "last_status": 0})
            bucket["requests"] += 1
            if failed:
                bucket["error"] += 1
            elif timed_out:
                bucket["timeout"] += 1
            else:
                bucket["ok"] += 1
            if interrupted:
                bucket["interrupted"] += 1
            bucket["last_at"] = now
            bucket["last_status"] = status
            _memory_recent.append((now, item))
            cutoff = now - RECENT_TTL
            kept = [row for row in _memory_recent if row[0] >= cutoff][-RECENT_MAX:]
            _memory_recent[:] = kept
            # 只保留最近 3 天，防止长期运行累积
            for stale in list(_memory_days):
                if stale < time.strftime("%Y%m%d", time.localtime(now - DAY_TTL)):
                    _memory_days.pop(stale, None)
    except Exception:  # noqa: BLE001
        logger.debug("流量统计写入失败", exc_info=True)


#: 平台枚举缓存。注册表在进程内基本不变，而 `snapshot()` 会被多个面板/
#: 多标签页轮询 —— 每 2 秒重建一次列表纯属浪费。
_PLATFORM_IDS_TTL = 60.0
_platform_ids_cache: dict = {"ts": 0.0, "rows": []}

#: 快照短缓存（秒）。
#:
#: 为什么必须缓存：`/api/sentinel/traffic` 会被「平台网关」和「用量日志」
#: 两个面板各自轮询，前端还有 SSE。没有缓存时每次请求都要
#:   hgetall × N 平台 + scan_iter 全键空间 + zrangebyscore + hvals(running)
#: 线上数据量一大，3 秒一次的轮询就变成压死 Redis 和 uvicorn 的那根稻草。
#: 2 秒窗口：面板本来就是秒级刷新，肉眼看不出差别，但请求量能合并掉一大半。
_SNAPSHOT_TTL = float(os.getenv("ADMIN_TRAFFIC_CACHE_TTL", "2") or 2)
_snapshot_cache: dict = {}
_snapshot_lock = threading.Lock()


def _platform_ids() -> list[tuple[str, str]]:
    """`[(public_id, label)]`，按登记顺序（带 60 秒缓存）。"""
    now = time.time()
    cached = _platform_ids_cache
    if cached["rows"] and now - cached["ts"] < _PLATFORM_IDS_TTL:
        return cached["rows"]
    rows = _platform_ids_now()
    _platform_ids_cache.update(ts=now, rows=rows)
    return rows


def _platform_ids_now() -> list[tuple[str, str]]:
    try:
        from admin.platform import registry
        from admin.platform.loader import load_platforms

        load_platforms()
        return [(spec.id, spec.label) for spec in registry.all_platforms()]
    except Exception:  # noqa: BLE001 - 注册表坏了也要能出图，用默认平台兜底
        from admin.platform import registry as _registry

        spec = _registry.get(_registry.DEFAULT_PLATFORM)
        return [(spec.id if spec else _registry.DEFAULT_PLATFORM,
                 spec.label if spec else _registry.DEFAULT_PLATFORM)]


def snapshot(window: int = 3600) -> dict:
    """今日各平台计数 + 最近 `window` 秒的请求明细（带 2 秒合并缓存）。

    返回值是**深拷贝**：调用方（如 sentinel_router 按平台过滤）会就地改
    `platforms` / `recent` 字段，直接返回缓存对象会被改脏。
    """
    win = max(60, int(window))
    key = (_day(), win)
    # 读自己刚写的：工作线程里先等写队列排空（事件循环线程上不等）
    if _pending:
        flush(0.3)
    now = time.time()
    with _snapshot_lock:
        hit = _snapshot_cache.get(key)
        if hit and now - hit[0] < _SNAPSHOT_TTL:
            return copy.deepcopy(hit[1])
    data = _snapshot_now(win)
    with _snapshot_lock:
        # 只留最近几个窗口，避免长跑进程里无限增长
        if len(_snapshot_cache) > 6:
            for old in sorted(_snapshot_cache, key=lambda k: _snapshot_cache[k][0])[:3]:
                _snapshot_cache.pop(old, None)
        _snapshot_cache[key] = (time.time(), copy.deepcopy(data))
    return data


def _snapshot_now(window: int = 3600) -> dict:
    """今日各平台计数 + 最近 `window` 秒的请求明细。"""
    day = _day()
    since = time.time() - max(60, int(window))
    platforms = []
    totals = {"requests": 0, "ok": 0, "error": 0, "timeout": 0, "interrupted": 0}
    client = _client()
    rows: list[dict] = []
    recent: list[dict] = []
    #: 「进行中」的记录（只存在 RUNNING_KEY 哈希里，不占 RECENT_KEY）。
    running: list[dict] = []

    if client is not None:
        try:
            # ## 一次 pipeline 拿完（2026-12-09）
            #
            # 原来是「N 个平台各一次 hgetall + scan_iter + zrangebyscore +
            # hvals」，15 个平台就是 18 次往返；按 1 ms/次算，一次快照光
            # 网络就 18 ms。而这里读的全是互不依赖的键，没有任何理由串行。
            #
            # 现在：登记平台的 hgetall 全排进一条 pipeline，顺带把
            # zrangebyscore + hvals 也塞进去 —— 1 次往返。
            # 未登记平台必须等 SCAN 结果，所以在 SCAN 之后再补一条
            # pipeline（通常为空，不产生额外往返）。
            specs = _platform_ids()
            pipe = client.pipeline(transaction=False)
            for platform_id, _label in specs:
                pipe.hgetall("%s%s:%s" % (PREFIX, day, platform_id))
            # redis-py 的 withscores 返回 `(member, score)`；别把 score 当 JSON。
            pipe.zrangebyscore(RECENT_KEY, since, "+inf", withscores=True,
                               start=0, num=RECENT_MAX)
            pipe.hvals(RUNNING_KEY)
            answers = list(pipe.execute())
            width = len(specs)
            for (platform_id, label), data in zip(specs, answers[:width]):
                rows.append(_row(platform_id, label, data or {}))
            for entry in answers[width] or []:
                raw = entry[0] if isinstance(entry, (tuple, list)) else entry
                try:
                    recent.append(json.loads(raw))
                except Exception:  # noqa: BLE001
                    continue
            for raw in answers[width + 1] or []:
                try:
                    running.append(json.loads(raw))
                except Exception:  # noqa: BLE001
                    continue
            # 未登记过的平台（历史 / 手写 platform）也展示，避免数据凭空消失
            known = {row["platform"] for row in rows}
            unknown = []
            for key in client.scan_iter(match=PREFIX + day + ":*", count=100):
                platform_id = key.rsplit(":", 1)[-1]
                if platform_id not in known:
                    unknown.append(key)
            if unknown:
                pipe = client.pipeline(transaction=False)
                for key in unknown:
                    pipe.hgetall(key)
                for key, data in zip(unknown, pipe.execute()):
                    platform_id = key.rsplit(":", 1)[-1]
                    rows.append(_row(platform_id, platform_id, data or {}))
        except Exception:  # noqa: BLE001
            logger.debug("流量统计读 Redis 失败，回退内存", exc_info=True)
            rows, recent, running = [], [], []

    if not rows and not recent:
        with _lock:
            for platform_id, label in _platform_ids():
                rows.append(_row(platform_id, label,
                                 _memory_days.get(day, {}).get(platform_id, {})))
            recent = [item for ts, item in _memory_recent if ts >= since]

    # 合并归一后相同的平台（历史数据里裸名与区级 id 是两条 Redis key），
    # 否则面板会出现三行同名平台的 0%/100% 混合，看着像统计错了。
    merged: dict[str, dict] = {}
    for row in rows:
        key = _normalize(row.get("platform"))
        current = merged.get(key)
        if current is None:
            row = dict(row)
            row["platform"] = key
            merged[key] = row
            continue
        for field in ("requests", "ok", "error", "timeout", "interrupted"):
            current[field] = int(current.get(field) or 0) + int(row.get(field) or 0)
        if (row.get("last_at") or 0) > (current.get("last_at") or 0):
            current["last_at"] = row["last_at"]
            current["last_status"] = row.get("last_status")
    rows = list(merged.values())

    for row in rows:
        for field in totals:
            totals[field] += int(row.get(field) or 0)
    # **把「进行中」的请求合并进来**。放最前面，因为面板按时间倒序读，
    # 进行中的最新。Redis 侧已经在同一条 pipeline 里取到了；只有客户端
    # 全都是内存态（没接 Redis）时才读内存表。
    if client is None:
        with _lock:
            running = list(_memory_running.values())
    elif not running:
        # pipeline 失败（异常分支把 running 清空）时补一次，保持老行为：
        # 最近记录读不到不代表「进行中」也读不到。
        try:
            for raw in client.hvals(RUNNING_KEY):
                try:
                    running.append(json.loads(raw))
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            logger.debug("读 running 失败", exc_info=True)

    # **清僵尸**：早该结束却还挂在 running 里的记录（进程被 kill、任务被取消、
    # 生成器没关……）会永久占着面板的「进行中」并虚增计数。这里就地清掉，
    # 否则用户看到的是「一小时前的请求还在已接收」—— 以为网关卡死了。
    cutoff = time.time() - stale_running_seconds()
    alive: list[dict] = []
    stale_ids: list[str] = []
    for item in running:
        try:
            ts = float(item.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts and ts >= cutoff:
            alive.append(item)
        else:
            rid = str(item.get("rid") or "")
            if rid:
                stale_ids.append(rid)
    if stale_ids:
        try:
            if client is not None:
                client.hdel(RUNNING_KEY, *stale_ids[:200])
            else:
                with _lock:
                    for rid in stale_ids:
                        _memory_running.pop(rid, None)
            logger.info("清理僵尸 running 记录 %d 条（面板不再显示）", len(stale_ids))
        except Exception:  # noqa: BLE001
            logger.debug("清理僵尸 running 失败", exc_info=True)
    running = alive

    seen = {str(item.get("rid") or "") for item in recent if item.get("rid")}
    running = [r for r in running if str(r.get("rid") or "") not in seen]
    running.sort(key=lambda item: item.get("ts") or 0, reverse=True)

    # ---- 补齐展示字段（老记录 / 老版本写的记录）----
    #
    # 这些字段是后加的：改代码之前写进 Redis 的记录里没有 key_label /
    # client_ip / stage。前端拿到 None 就只能显示「—」，
    # 用户会觉得「字段又没了」。这里统一兜底，让新旧记录长得一样：
    #
    #   · stage    —— running 的老记录补 "received"（至少能看出「已接收」）
    #   · key_label / client_ip —— 缺了就给空串，前端显示 "—" 而不是 "undefined"
    for item in running:
        if not item.get("stage"):
            item["stage"] = "received"
        item.setdefault("key_label", "")
        item.setdefault("client_ip", "")
    for item in recent:
        if not item.get("stage"):
            # 已结束的记录统一是 done；失败/超时由 outcome 表达
            item["stage"] = "done"
        item.setdefault("key_label", "")
        item.setdefault("client_ip", "")

    # 进行中的永远排在正式记录之前
    merged_recent = running + sorted(
        recent, key=lambda item: item.get("ts") or 0, reverse=True)
    return {
        "day": day,
        "window_seconds": max(60, int(window)),
        "platforms": rows,
        "totals": totals,
        "recent": merged_recent[:120],
        "running": len(running),
        "storage": "redis" if client is not None else "memory",
        "now": time.time(),
    }


def _row(platform: str, label: str, data: dict) -> dict:
    def value(name):
        try:
            return int(float(data.get(name) or 0))
        except (TypeError, ValueError):
            return 0

    last_at = data.get("last_at") or 0
    try:
        last_at = float(last_at)
    except (TypeError, ValueError):
        last_at = 0
    return {
        "platform": platform,
        "label": label,
        "requests": value("requests"),
        "ok": value("ok"),
        "error": value("error"),
        "timeout": value("timeout"),
        # 2xx 但流没收完（客户端先断开）：不算失败，单独给个数
        "interrupted": value("interrupted"),
        "last_at": last_at,
        "last_status": value("last_status"),
    }


def reset() -> None:
    """清空统计（排障 / 测试用）。"""
    global _redis, _redis_ready
    client = _client()
    if client is not None:
        try:
            keys = list(client.scan_iter(match=PREFIX + "*", count=200))
            if keys:
                client.delete(*keys)
        except Exception:  # noqa: BLE001
            logger.debug("清空流量统计失败", exc_info=True)
    with _lock:
        _memory_days.clear()
        _memory_recent.clear()
        _memory_running.clear()
        # 快照有 2 秒缓存：不清掉的话「清零」之后面板还能看到旧数字，
        # 排障时会以为没生效（测试里也会串味）。
        _snapshot_cache.clear()
        _redis = None
        _redis_ready = False


def status() -> dict:
    return {"name": "traffic", "storage": "redis" if _client() is not None else "memory",
            "day": _day(), "recent": len(_memory_recent)}
