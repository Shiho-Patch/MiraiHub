"""账号池运行态与流量治理原语（纯内存、线程安全、不碰数据库）。

为什么单独成模块
----------------
原实现把「防撞号窗口」放在 `accounts.last_picked_at` 上，**每次选号都要 commit 一次
数据库**；并发一高，选号本身就变成瓶颈，且用户/后台的任何写事务都会与之争锁。
本模块把这类「只在一瞬间有意义」的状态挪进进程内存，数据库只保留需要跨重启的
结果状态（冷却截止、连续失败计数、禁用）。

职责边界
--------
本模块负责：
  * 在途租约（单账号并发闸门，占满的号不参与选号）
  * 会话粘性路由（同一会话固定同一账号，TTL 滚动续期）
  * 防撞号窗口（同一账号在极短时间内不重复被选中）
  * WAF IP 级 fail-fast 闸门（多账号同时 403 = 出口 IP 被拦，继续轮转只会加重风控）
  * 轮转退避（指数 + 抖动）
  * 三因子加权随机选号（余额 / 快过期 / 闲置）
  * 会话键与轮级键提取

数据库（`accounts` 表）负责：冷却截止时间、熔断截止、连续失败计数、禁用状态。

借鉴来源（E:\\反代理\\workbuddy\\workbuddy2api-master）
-----------------------------------------------------
  internal/pool/pool.go       Acquire / Release 在途租约（CAS 计数 + 上限拒绝）
  internal/pool/pick.go       top5 短名单 + 三因子加权抽签 + 等权重洗牌 + 防撞号
  internal/server/backoff.go  500ms·2^n 封顶 8s 再 ±25% 抖动
  internal/server/wafip.go    60s 滑窗内不同账号命中 WAF 403 达阈值 → IP 级 fail-fast
  internal/session/session.go 粘性路由：快路径命中 / 失效重分配 / TTL / 绑定跟随成功号
  internal/session/ids.go     会话键与对话轮级键的提取口径
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import random
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Iterable

import logging

_log = logging.getLogger("admin.pool")

# ---------------------------------------------------------------------------
# 轮转退避：指数 + 抖动
# ---------------------------------------------------------------------------
#: 轮转退避基数（毫秒）。对齐官方 CLI 的 500ms 形态。
ROTATE_BACKOFF_BASE_MS = 500.0
#: 轮转退避封顶（毫秒）。轮转上限默认 3 次，实际等待序列 500ms / 1s。
ROTATE_BACKOFF_CAP_MS = 8000.0
#: 抖动比例（±25%）。目的是打散多请求同相位重试 —— WAF 频控按密度判罚，
#: 齐步走的退避会以固定周期再次聚团。
JITTER_FRACTION = 0.25

#: 防撞号窗口（秒）：同一账号在该窗口内不重复被选中。
MIN_PICK_GAP_S = 0.1
#: 短名单大小：先按权重取前 N 名，再在名单内加权抽签（避免单号垄断流量）。
TOP_N = 5

#: 权重参数（对齐 master 的 weightOf）。
CREDITS_WEIGHT = 10.0        # 余额占比权重
EXPIRING_WEIGHT = 8.0        # 快过期积分占比权重

# ---------------------------------------------------------------------------
# 活跃度回温（2026-11-05 按线上封号数据重做）
# ---------------------------------------------------------------------------
# 原实现是「闲置补偿」：每小时未使用 +0.5，封顶 +5 —— 也就是**越久没用越优先**。
# 线上复盘把这个方向证伪了：同一批 49 个号里被限制的 28 个总请求只有 785，
# 健康的 21 个是 9922（多 12 倍）；决定性变量不是请求量，而是
# 「沉默 6 天后突然激活」。上游抓的是账号行为模式，不是调用次数。
#
# 现在的模型：
#   * 24 小时内用过 → 满权重（正常轮转）
#   * 24h → 168h 线性衰减到 IDLE_MIN_FACTOR（越冷越难被选中）
#   * 超过 168h → 保持下限，**始终留一条缝**：完全不选它就会永远沉默，
#     下次被迫启用时仍然是「突然激活」，反而更危险
#   * 冷号被选中时，在途上限压到 1（见 PoolRuntime.limit_for），
#     把「回来就并发打满」变成涓流
IDLE_GRACE_HOURS = float(os.getenv("ADMIN_POOL_IDLE_GRACE_HOURS", "24") or 24)
IDLE_DECAY_HOURS = float(os.getenv("ADMIN_POOL_IDLE_DECAY_HOURS", "168") or 168)
IDLE_MIN_FACTOR = max(0.02, min(1.0, float(os.getenv("ADMIN_POOL_IDLE_MIN_FACTOR", "0.22") or 0.22)))
#: 超过该时长视为「冷号」，回温期只放 1 个在途请求
COLD_WARMUP_HOURS = float(os.getenv("ADMIN_POOL_COLD_WARMUP_HOURS", "72") or 72)
COLD_WARMUP_INFLIGHT = max(1, int(os.getenv("ADMIN_POOL_COLD_WARMUP_INFLIGHT", "1") or 1))

#: 兼容旧名字（外部脚本/测试可能引用）；新代码请用 activity_factor()。
IDLE_WEIGHT_PER_HOUR = 0.0
IDLE_WEIGHT_MAX = 0.0
#: 等权重判定容差：权重公式微调后不再位级相等，精确相等比较会让洗牌静默失效。
WEIGHT_EPSILON = 1e-9

#: WAF IP 级判定的滑动窗与激活时长（秒）。
WAF_IP_WINDOW_S = 60.0
#: 判定阈值：窗内「不同账号」命中 WAF 403 达到该数即判 IP 级拦截。
#: 取 2 —— 单号反复 403 归账号级软冷却管；两个不同号在 60s 内接连被拦已是 IP 级证据。
WAF_IP_THRESHOLD = 2


def jitter_ms(d: float, rand: random.Random | None = None) -> float:
    """给时长施加 ±JITTER_FRACTION 的均匀抖动；d<=0 原样返回（零等待不抖动）。"""
    if d <= 0:
        return 0.0
    r = rand or random
    factor = 1.0 + (r.random() * 2 - 1) * JITTER_FRACTION
    return max(0.0, d * factor)


def backoff_after_ms(n: int, rand: random.Random | None = None) -> float:
    """返回第 n 次轮转（0 基）前应等待的退避毫秒：base·2^n 封顶，再抖动。"""
    d = ROTATE_BACKOFF_BASE_MS
    if d <= 0:
        return 0.0
    for _ in range(max(0, n)):
        if d >= ROTATE_BACKOFF_CAP_MS:
            break
        d *= 2
    if d > ROTATE_BACKOFF_CAP_MS:
        d = ROTATE_BACKOFF_CAP_MS
    return jitter_ms(d, rand)


async def rotate_backoff_async(n: int) -> bool:
    """第 n 次轮转前等待退避。客户端断开时 asyncio.sleep 抛 CancelledError，
    由调用方的流式生成器自然终止（等价于 master 的 sleepCtx 返回 false）。"""
    d = backoff_after_ms(n) / 1000.0
    if d > 0:
        if os.getenv('WORKBUDDY_ANDROID') == '1':
            from admin import request_metrics
            with request_metrics.measure('retry_backoff'):
                await asyncio.sleep(d)
        else:
            await asyncio.sleep(d)
    return True


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RetryBudget:
    """Bound new attempts across models, without imposing a stream lifetime cap."""

    def __init__(self, attempts: int, window_seconds: float) -> None:
        self.limit = max(1, attempts)
        self.window = max(1.0, window_seconds)
        self.started = time.monotonic()
        self.used = 0

    def available(self) -> bool:
        return self.used < self.limit and time.monotonic() - self.started < self.window

    def consume(self) -> None:
        self.used += 1


def _as_utc(dt: datetime | None) -> datetime | None:
    """把可能带时区/不带的 datetime 统一成 naive UTC，便于比较。"""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


# ---------------------------------------------------------------------------
# 在途租约
# ---------------------------------------------------------------------------
#: 计数键的**命名空间前缀**，两类键永不互相污染：
#:   * "uid:<上游 uid>" —— 有上游身份（重复 uid 共享，代表同一个上游身份）；
#:   * "id:<本地主键>"  —— 没有上游 UID 的 fallback 身份。
#:
#: 必须分命名空间：否则字面量就是 "id:42" 的合法 UID 会与「uid 空、id=42」撞键，
#: 两个账号共用一份在途计数/闸门。加前缀后是 "uid:id:42" 与 "id:42"，不可能相等。
#:
#: 维护链路（account_health / ban_recheck / maintenance）也走 :func:`account_key`：
#: 未迁移时它们记的键与真实在途数不一致，drain 会「看不见」在途请求。
ACCOUNT_KEY_UID_PREFIX = "uid:"
ACCOUNT_KEY_ID_PREFIX = "id:"


class LeaseKey(str):
    """**计算出来的**租约键类型标记（"uid:<uid>" / "id:<id>"）。

    光靠前缀猜「这已经是键」有洞：原始 uid 恰好是 `"id:42"` 时会被当成 fallback
    键放行，与「uid 空、id=42」的账号撞键。类型不参与猜：`account_key()` /
    `normalize_key()` 返回 `LeaseKey`，`PoolRuntime.release` 只认类型；普通 str
    一律按旧式原始 uid 补 "uid:" 前缀（`"uid:id:42"`），永远进不了 fallback 命名空间。

    继承 `str` 是刻意的：日志、dict、f-string、比较全部透明，计数字典仍按字符串工作。
    """

    __slots__ = ()


def account_key(account: Any) -> LeaseKey | str:
    """账号在途租约的**身份键**（InFlight 的计数键）。

    不能直接用 `account.uid`：InFlight 对空键的语义是「不计数」，而调用侧过去
    一律写 `account.uid or ""`，于是所有空 UID 账号共用同一个空键、一起掉进旁路 ——
    并发无上限、永远显示「最闲」、释放也扣不回来。空 UID 在库里是真实存在的。

    口径（双命名空间，见 ACCOUNT_KEY_*_PREFIX）：

      * uid 非空      -> `"uid:<uid>"`（重复 UID 共享同一键，同 UID 的记录本就是
        同一个上游身份）；
      * uid 空、id 有 -> `"id:<id>"`：一账号一键、稳定、不共享；
      * 两者都空      -> `""`：保持「不计数」的旧语义。

    键对同一账号稳定，acquire / full / count / release 都过这个函数（或
    :func:`normalize_key`）就能自然对齐；返回值带 :class:`LeaseKey` 标记（空串除外）。
    """
    if account is None:
        return ""
    uid = getattr(account, "uid", None)
    if uid is not None:
        uid = str(uid)
        if uid:
            return LeaseKey(ACCOUNT_KEY_UID_PREFIX + uid)
    aid = getattr(account, "id", None)
    if aid is None or aid == "":
        return ""
    return LeaseKey(ACCOUNT_KEY_ID_PREFIX + str(aid))


def normalize_key(key: Any) -> LeaseKey | str:
    """把调用方给的 key 归一成计数键（**按类型**判断，不猜前缀）。

      * :class:`LeaseKey`（`account_key` / `PoolRuntime.key_for` 算出）—— 原样用；
      * 其它非空字符串 —— 视为旧式原始 uid（`POOL.release(acc.uid or "")` 这类
        调用点），补 "uid:" 前缀；`"id:42"` 会变成 `"uid:id:42"`，不会被误当成
        fallback 键；
      * None / 空串 —— `""`，即「不计数」的旧语义。

    于是按原始 uid 释放的调用点计数也能对上（不会只借不还），而 fallback 键只能
    由 `account_key` 产生。
    """
    if isinstance(key, LeaseKey):
        return key
    if key is None:
        return ""
    text = str(key)
    if not text:
        return ""
    return LeaseKey(ACCOUNT_KEY_UID_PREFIX + text)


class InFlight:
    """单账号在途请求计数：占满的账号不参与选号。

    为什么需要：粘性路由会把同一会话的请求都导向同一账号，加权选号也会倾向高余额
    账号 —— 两者叠加会让个别账号同时扛住大量长连接。上游按账号限速时，这种单号
    过载会直接表现为成片的 429/5xx，然后这些号被冷却，流量又整体挤到下几个号，
    形成雪崩。在途上限把并发摊平到整个池子上。

    上限 <=0 表示不限：计数仍然累加（供观测），但永不拒绝。

    ## 租约登记表与 TTL 兜底（2026-12-24）

    `_counts` 只是「当前有几路在途」，**谁占着没有登记**。只要有一条收尾路径没调到
    `release()`（任务被取消、生成器没关、中间件抛错、平台网关在取消后仍拿到租约），
    这个账号就**永久判满** —— 表现为「账号明明 active 且有余额却永远选不到」，
    只能重启。`MAX_IN_FLIGHT=3` 时泄漏三次这个号就彻底出局。

    现在每次 `acquire` 记一条到期时刻，`release` 销掉最早那条，并按 TTL 限频清扫：
    超期的租约直接回收（并发名额那边 `gateway_limits.reclaim_expired` 早就有兜底，
    账号在途这边一直缺）。
    """

    #: 租约最长持有时间（秒）。取「请求超时 × 2」与 600 的较大者：
    #: 正常长请求（深度思考模型可静默数分钟）绝不能被误回收，
    #: 而泄漏的租约最迟这么久之后自动归还。
    @staticmethod
    def _lease_ttl() -> float:
        try:
            from admin.config import settings

            timeout = float(getattr(settings, "GATEWAY_REQUEST_TIMEOUT", 300) or 300)
        except Exception:  # noqa: BLE001 - 读不到就按保守值
            timeout = 300.0
        return max(600.0, timeout * 2)

    #: 清扫间隔（秒）：只在 acquire 里限频做，避免每次选号都扫一遍。
    _SWEEP_INTERVAL = 5.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self._maintenance: set[str] = set()
        #: key -> 该 key 下每条在途租约的到期时刻（monotonic）。
        self._leases: dict[str, list[float]] = {}
        self._last_sweep = 0.0

    def acquire(self, uid: str, limit: int) -> bool:
        if not uid:
            return True
        with self._lock:
            self._sweep_locked()
            if uid in self._maintenance:
                return False
            cur = self._counts.get(uid, 0)
            if limit > 0 and cur >= limit:
                return False
            self._counts[uid] = cur + 1
            self._leases.setdefault(uid, []).append(
                time.monotonic() + self._lease_ttl())
            return True

    def release(self, uid: str) -> None:
        """释放一个名额；幂等减到 0（防重复释放扣成负数）。"""
        if not uid:
            return
        with self._lock:
            cur = self._counts.get(uid, 0)
            if cur <= 1:
                self._counts.pop(uid, None)
            else:
                self._counts[uid] = cur - 1
            # 销掉最早那条租约：没有它的话 TTL 清扫会把已经正常释放的名额
            # 再扣一次（把别人的在途名额扣掉）。
            deadlines = self._leases.get(uid)
            if deadlines:
                deadlines.pop(0)
                if not deadlines:
                    self._leases.pop(uid, None)
        from admin.capacity_queue import notify_capacity
        notify_capacity()

    def reclaim_expired(self) -> int:
        """立即清扫超期租约，返回回收的条数（观测 / 测试入口）。"""
        with self._lock:
            return self._sweep_locked(force=True)

    def _sweep_locked(self, *, force: bool = False) -> int:
        now = time.monotonic()
        if not force and now - self._last_sweep < self._SWEEP_INTERVAL:
            return 0
        self._last_sweep = now
        reclaimed = 0
        for uid, deadlines in list(self._leases.items()):
            keep = [deadline for deadline in deadlines if deadline > now]
            expired = len(deadlines) - len(keep)
            if expired:
                reclaimed += expired
                cur = self._counts.get(uid, 0)
                new = max(0, cur - expired)
                if new:
                    self._counts[uid] = new
                else:
                    self._counts.pop(uid, None)
                _log.warning(
                    "回收 %s 的 %d 条超期在途租约（TTL=%.0fs）："
                    "多半是取消/断连路径漏了 release()，该账号此前会被永久判满",
                    uid, expired, self._lease_ttl())
            if keep:
                self._leases[uid] = keep
            else:
                self._leases.pop(uid, None)
        return reclaimed

    def count(self, uid: str) -> int:
        with self._lock:
            return self._counts.get(uid, 0)

    def full(self, uid: str, limit: int) -> bool:
        if not uid:
            return False
        with self._lock:
            return uid in self._maintenance or (limit > 0 and self._counts.get(uid, 0) >= limit)

    def acquire_maintenance(self, uid: str, *, drain: bool = False) -> bool:
        """Reserve an idle identity while background work may rotate its token."""
        if not uid:
            return False
        with self._lock:
            if uid in self._maintenance or (not drain and self._counts.get(uid, 0)):
                return False
            self._maintenance.add(uid)
            return True

    def release_maintenance(self, uid: str) -> None:
        with self._lock:
            self._maintenance.discard(uid)
        from admin.capacity_queue import notify_capacity
        notify_capacity()

    def maintenance_count(self) -> int:
        with self._lock:
            return len(self._maintenance)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)


# ---------------------------------------------------------------------------
# 防撞号窗口
# ---------------------------------------------------------------------------
class RecentPick:
    """记录每个账号最近一次被选中的时刻，用于「N 毫秒内不重复选中」。

    放在内存而不是数据库：这个窗口只有 100ms 量级，落库既慢又没意义
    （原实现每次选号 commit 一次，高并发下选号本身成了瓶颈）。
    """

    def __init__(self, gap_s: float = MIN_PICK_GAP_S) -> None:
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._gap = gap_s

    def mark(self, uid: str) -> None:
        if not uid:
            return
        with self._lock:
            self._last[uid] = time.monotonic()

    def fresh(self, uid: str) -> bool:
        """该账号距上次选中是否已超过防撞号窗口。"""
        if not uid or self._gap <= 0:
            return True
        with self._lock:
            t = self._last.get(uid)
        if t is None:
            return True
        return (time.monotonic() - t) >= self._gap

    def prune(self, keep: int = 512) -> None:
        """防止长期运行后字典无限增长（只保留最近的若干条）。"""
        with self._lock:
            if len(self._last) <= keep:
                return
            items = sorted(self._last.items(), key=lambda kv: kv[1], reverse=True)
            self._last = dict(items[:keep])


# ---------------------------------------------------------------------------
# WAF IP 级闸门
# ---------------------------------------------------------------------------
class WafIpGate:
    """WAF 403 的 IP 级 fail-fast 状态机。

    背景：WAF 403 拦的是**网关出口 IP** 而非账号 —— 实测 xx 个账号 1 秒内全 403。
    账号级软冷却在这种场景下不够：轮转会把一次客户端请求放大 MaxRotate 倍，
    同一出口 IP 继续打上游只会加重风控。

    判定：窗口内「不同账号」命中 WAF 403 达到阈值即判定 IP 级拦截，激活一个窗口。
    激活期内新命中不续期（保守：不做主动探测，窗口自然解除）。
    单号反复 403 永不触发 —— 只数不同账号。
    """

    def __init__(self, window_s: float = WAF_IP_WINDOW_S,
                 threshold: int = WAF_IP_THRESHOLD) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, float] = {}
        self._until = 0.0
        self._window = window_s
        self._threshold = threshold

    def note(self, uid: str) -> bool:
        """记一次某账号的 WAF 403；返回记账后 IP 级拦截是否激活。"""
        now = time.monotonic()
        with self._lock:
            if now < self._until:
                return True  # 激活期内：不续期、不记账，自然解除
            self._hits[uid or "-"] = now
            self._hits = {u: t for u, t in self._hits.items()
                          if now - t <= self._window}
            if len(self._hits) >= self._threshold:
                self._until = now + self._window
                self._hits.clear()
                return True
            return False

    def active(self) -> bool:
        with self._lock:
            return time.monotonic() < self._until

    def remaining(self) -> int:
        with self._lock:
            return max(0, math.ceil(self._until - time.monotonic()))

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._until = 0.0


# ---------------------------------------------------------------------------
# 会话粘性路由
# ---------------------------------------------------------------------------
class StickyRouter:
    """同一会话（conversationId / metadata 键）尽量绑定同一账号。

    为什么重要（两个收益）：
      1. **上游前缀缓存不碎** —— 换号等于换一份服务端上下文缓存，多轮对话每次都
         重新计费、也更慢；
      2. **拟人** —— 真实用户的一次会话属于同一台设备/同一个账号；一次会话在号池里
         逐轮跳号，是很容易被识别的批量特征。

    实现要点（对齐 master 的 session.Router）：
      * 命中走快路径（轻量锁），未命中/失效才进入重分配；
      * 分配只认「当前可用」的账号，账号被限流/占满会自动重分配；
      * TTL 滚动续期，空闲即过期释放（纯内存，重启后自然重建）；
      * 请求成功后把会话**重绑到实际成功的账号**，让多轮收敛到稳定号。
    """

    def __init__(self, ttl_s: float = 1800.0, gc_interval_s: float = 300.0,
                 enabled: bool = True) -> None:
        self._lock = threading.Lock()
        self._bind: dict[str, tuple[str, float]] = {}  # key -> (uid, last_active)
        self._ttl = ttl_s
        self._gc = gc_interval_s
        self._enabled = enabled
        self._stop = False
        self._thread: threading.Thread | None = None

    # -- 生命周期 ---------------------------------------------------------
    def start_gc(self) -> None:
        """启动后台 GC（幂等）。进程退出时线程是 daemon，无需显式停止。"""
        if not self._enabled or self._thread is not None:
            return
        t = threading.Thread(target=self._gc_loop, daemon=True, name="wb-sticky-gc")
        self._thread = t
        t.start()

    def _gc_loop(self) -> None:
        while not self._stop:
            time.sleep(max(5.0, self._gc))
            try:
                self.gc_once()
            except Exception:
                pass

    def gc_once(self) -> int:
        now = time.monotonic()
        with self._lock:
            dead = [k for k, (_, t) in self._bind.items() if now - t > self._ttl]
            for k in dead:
                self._bind.pop(k, None)
            return len(dead)

    # -- 读写 -------------------------------------------------------------
    def resolve(self, key: str, available: set[str]) -> str | None:
        """返回该会话当前绑定的账号 uid；无效/已不可用则返回 None（调用方重分配）。"""
        if not self._enabled or not key:
            return None
        now = time.monotonic()
        with self._lock:
            ent = self._bind.get(key)
            if ent is None:
                return None
            uid, last = ent
            if now - last > self._ttl:
                self._bind.pop(key, None)
                return None
            if available and uid not in available:
                # 绑定号已冷却/占满/被禁用 → 解绑重分配
                self._bind.pop(key, None)
                return None
            self._bind[key] = (uid, now)  # 滚动续期
            return uid

    def bind(self, key: str, uid: str) -> None:
        """显式绑定（幂等覆盖）。供「粘性跟随最终成功号」使用。"""
        if not self._enabled or not key or not uid:
            return
        with self._lock:
            self._bind[key] = (uid, time.monotonic())

    def unbind(self, key: str) -> bool:
        """解除绑定（请求失败时调用，让该会话下次重新分配）。"""
        if not key:
            return False
        with self._lock:
            return self._bind.pop(key, None) is not None

    def count(self) -> int:
        with self._lock:
            return len(self._bind)

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return {k: v[0] for k, v in self._bind.items()}


# ---------------------------------------------------------------------------
# 三因子加权随机选号
# ---------------------------------------------------------------------------
def _weight(credits: int, expiring: int, max_credits: int,
            last_used: datetime | None, now: datetime) -> float:
    """单个候选的三因子权重（credits 比例 ×10 + 快过期占比 ×8 + 闲置补偿）。"""
    w = 1.0
    # 1. 余额占比。max_credits>0 才计入：全员 0 余额时该项无区分度。
    if max_credits > 0:
        w += float(max(0, credits)) / float(max_credits) * CREDITS_WEIGHT
    # 2. 快过期积分加成：官方赠送的奖励积分按批过期，不用就作废，
    #    所以「快过期占比」是一个独立的强权重项（与余额多少正交）。
    if credits > 0 and expiring > 0:
        w += float(min(expiring, credits)) / float(credits) * EXPIRING_WEIGHT
    # 3. 活跃度：**乘性**回温系数（不是加性补偿）。
    #    原来的 `+ min(hours*0.5, 5)` 会让「沉默 6 天」的号拿到 +5 —— 比
    #    余额因子（满值 10）的一半还多，等于主动把它推到最前面，正好复现
    #    上游判定的「沉默后突然激活」。改成乘法后，冷号只是在同等条件下
    #    更难被抽到，但不会因为余额高就永远抢不到。
    return w * activity_factor(last_used, now)


def _hours_since(value, now: datetime) -> float | None:
    ts = _as_utc(value)
    if ts is None:
        return None
    return max(0.0, (now - ts).total_seconds() / 3600.0)


def activity_factor(last_used, now: datetime | None = None,
                    created_at=None) -> float:
    """活跃度系数（0.02~1.0）。

    锚点优先用 `last_used_at`，没有则用 `created_at` —— 刚导入的号不算
    「沉默」，否则新号永远排不进来；两个都没有才按下限处理。
    """
    now = now or _now_utc()
    hours = _hours_since(last_used, now)
    if hours is None:
        hours = _hours_since(created_at, now)
    if hours is None:
        return IDLE_MIN_FACTOR
    if hours <= IDLE_GRACE_HOURS:
        return 1.0
    if hours >= IDLE_DECAY_HOURS:
        return IDLE_MIN_FACTOR
    span = max(1e-6, IDLE_DECAY_HOURS - IDLE_GRACE_HOURS)
    ratio = (hours - IDLE_GRACE_HOURS) / span
    return 1.0 - (1.0 - IDLE_MIN_FACTOR) * ratio


def is_cold(account: Any, now: datetime | None = None) -> bool:
    """是否处于「冷号回温期」（久未调用，需要限并发）。"""
    hours = _hours_since(getattr(account, "last_used_at", None), now or _now_utc())
    if hours is None:
        hours = _hours_since(getattr(account, "created_at", None), now or _now_utc())
    return hours is not None and hours >= COLD_WARMUP_HOURS


# ---------------------------------------------------------------------------
# 到期紧迫度：所有策略的**首要**排序依据
# ---------------------------------------------------------------------------
#: 「快到期的先用完」的紧迫度分级。数值越小越先被选中。
#:
#: 为什么把它做成独立于策略的**首要**键，而不是只塞进 weighted 的权重里：
#: 权重是概率倾斜 —— 一个 7 天内到期的号只是「更容易」被选中，而不是
#: 「一定先被选中」。只要池子里还有余额更高或更闲置的号，抽签就可能
#: 一直不选它，直到那批额度作废。典型表现：「还是优先把快到期的账号
#: 积分先用完才行」—— 这要求的是**严格优先**，不是倾向。
#:
#: 分级定义（与 admin/credits.urgency_rank 保持同一口径）：
#:   0 = 有 7 天内到期的剩余额度（再不烧就作废）
#:   1 = 有过期时间但还早（自然形成「离到期近的先走」）
#:   2 = 全部长期有效（没有作废风险，只用它兜底）
EXPIRY_RANK_SOON = 0
EXPIRY_RANK_DATED = 1
EXPIRY_RANK_EVERGREEN = 2

#: 判定「快过期」的窗口（天）。与 admin.credits.EXPIRING_SOON_DAYS 同值，
#: 官方套餐页按 7 天把额度标成橙色。这里不 import credits 是为了让 pool
#: 保持「纯内存、零依赖」的定位（它被高频路径调用，不该牵出 ORM/网络层）。
EXPIRING_SOON_DAYS = 7


def expiry_key(account: Any, now: datetime | None = None) -> tuple:
    """账号的到期紧迫度排序键：**越小越先被使用**。

    读取 `credits_expiring_soon` / `credits_soonest_expire_at` 两个列
    （由 `refresh_credits` 定时任务写入，见 admin/credits.py）。

    缺数据时的兜底：老库升级后这两个列可能还是空的。此时
    `credits_expiring_soon` 为 0 且 `credits_soonest_expire_at` 为 None，
    会被判成「长期有效」（rank 2）—— 排在最后。这是**刻意**的选择：
    把未知当成「没有作废风险」，最坏只是晚一点用它，
    而把未知当成「快过期了」会让调度去烧一个可能根本不紧急的号，
    反而耽误真正快过期的额度。
    """
    now = now or _now_utc()
    expiring_soon = int(getattr(account, "credits_expiring_soon", 0) or 0)
    if expiring_soon > 0:
        soonest = _as_utc(getattr(account, "credits_soonest_expire_at", None))
        ts = soonest.timestamp() if soonest is not None else float("inf")
        return (EXPIRY_RANK_SOON, ts)

    soonest = _as_utc(getattr(account, "credits_soonest_expire_at", None))
    if soonest is not None:
        return (EXPIRY_RANK_DATED, soonest.timestamp())
    return (EXPIRY_RANK_EVERGREEN, float("inf"))


def sort_by_expiry(cands: list[Any], *, now: datetime | None = None,
                   secondary=None) -> list[Any]:
    """按「到期紧迫度优先」排序候选账号，同级内用 `secondary` 决出先后。

    `secondary` 是 `key(account) -> tuple`；缺省时同级内按余额降序
    （余额多先走，让单个号的额度更可能被用干净）。
    """
    now = now or _now_utc()
    if secondary is None:
        def secondary(a):
            return (-int(getattr(a, "balance_remain", 0) or 0),)
    return sorted(cands, key=lambda a: (expiry_key(a, now), secondary(a)))


def weighted_pick(cands: list[dict], *, rand: random.Random | None = None,
                  now: datetime | None = None) -> dict | None:
    """三因子加权随机选号：先取 Top-N 短名单，再在名单内加权抽签。

    每个候选是 dict，需含：
        uid / credits / credits_expiring / last_used_at
        可选 expiry_rank（最小到期紧迫度键）—— 见 `pick_with_expiry_priority`

    为什么是「Top-N + 抽签」而不是直接按权重排序取第一：纯排序会让余额最高的号
    承担几乎全部流量（热点），且余额一旦回落就骤停；抽签是**概率倾斜**而非硬排序，
    能把流量摊开，同时保持「余额多/快过期/闲置久」的倾向。

    Top-N 截断的等权重陷阱：权重全等时按 uid 字典序截断，会让排序靠后的账号
    永远进不了短名单（实测出现过某号占 79/100 的惊群）。这里在检出并列时对
    候选做一次洗牌（用独立随机源，不影响注入源的确定性语义）。
    """
    if not cands:
        return None
    now = now or _now_utc()
    max_credits = 0
    for c in cands:
        max_credits = max(max_credits, int(c.get("credits") or 0))

    weighted = [
        (c, _weight(int(c.get("credits") or 0), int(c.get("credits_expiring") or 0),
                    max_credits, c.get("last_used_at"), now))
        for c in cands
    ]
    weighted.sort(key=lambda p: p[1], reverse=True)

    if len(weighted) > TOP_N:
        # 等权重洗牌：仅在存在并列时做，避免字典序截断造成饿死。
        eq = any(abs(w - weighted[0][1]) < WEIGHT_EPSILON for _, w in weighted[1:])
        if eq:
            # Use the same injected RNG as the final weighted draw.  Seeding a
            # fresh RNG from the clock for every call can repeat seeds on fast
            # loops and leaves one of the tied accounts outside the shortlist.
            # The module RNG is used for normal production calls.
            (rand or random).shuffle(weighted)
            weighted.sort(key=lambda p: p[1], reverse=True)
        weighted = weighted[:TOP_N]

    # 短名单内加权抽签
    total = 0.0
    for _, w in weighted:
        total += max(0.0, w)
    if total <= 0:
        return weighted[0][0]
    r = (rand or random).random() * total
    acc = 0.0
    for c, w in weighted:
        acc += max(0.0, w)
        if r < acc:
            return c
    return weighted[-1][0]


def expiry_weighted_pick(accounts, *, inflight=None, rand=None, now=None):
    """Sample every healthy account using reciprocal expiry ranks.

    Equal expiry keys share their average rank. Busy accounts keep a chance
    instead of being removed before ranking, so this remains a weighted mode.
    """
    ordered = sorted(accounts, key=lambda a: expiry_key(a, now))
    weights = []
    start = 0
    while start < len(ordered):
        end = start + 1
        key = expiry_key(ordered[start], now)
        while end < len(ordered) and expiry_key(ordered[end], now) == key:
            end += 1
        rank = (start + 1 + end) / 2
        for account in ordered[start:end]:
            busy = inflight.count(account_key(account)) if inflight else 0
            # 同一到期档内，再用活跃度调一次：久未调用的号权重更低，
            # 但它仍在**同一紧迫度档**里，不会抢掉「快过期要先烧」的位置。
            factor = activity_factor(getattr(account, "last_used_at", None), now,
                                     getattr(account, "created_at", None))
            weights.append(factor / (rank * (1 + busy)))
        start = end
    return (rand or random).choices(ordered, weights=weights, k=1)[0] if ordered else None


def pick_with_expiry_priority(cands: list[dict], *,
                              rand: random.Random | None = None,
                              now: datetime | None = None) -> dict | None:
    """先按到期紧迫度严格分级，再在**同级内**做三因子加权抽签。

    这是 `weighted` 策略的正确形态。原实现只在权重里给快过期积分加 8 分，
    属于概率倾斜：池子里只要还有余额更高/更闲置的号，抽签就可能一直不选
    那个快过期的号，直到额度作废。这里把「紧迫度」提成硬性分组 ——
    只要存在 7 天内到期的号，就在这批号里抽签，绝不会退回到其他号，
    因此「先用快过期的」从倾向变成了保证。

    每个候选 dict 需额外含 `expiry_rank`（`expiry_key(...)` 的结果）。
    缺省时全部判为「长期有效」，退化成原来的纯权重行为（向后兼容）。
    """
    if not cands:
        return None
    now = now or _now_utc()
    best_rank = min(_rank_of(c) for c in cands)
    tier = [c for c in cands if _rank_of(c) == best_rank]
    return weighted_pick(tier, rand=rand, now=now)


def _rank_of(cand: dict) -> tuple:
    """候选的紧迫度键；缺省视为「长期有效」（排在最后）。"""
    key = cand.get("expiry_rank")
    if isinstance(key, tuple) and key:
        return key
    return (EXPIRY_RANK_EVERGREEN, float("inf"))


# ---------------------------------------------------------------------------
# 会话键提取
# ---------------------------------------------------------------------------
def _text_of(content: Any) -> str:
    """把消息 content 归约成可签名的文本（纯文本 / parts 数组 / 其它）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text")
                if isinstance(t, str):
                    parts.append(t)
                elif item.get("type") == "image_url":
                    # 图片轮也要能签名，否则首图会话出现粘性盲区
                    parts.append("[image]")
        return "".join(parts)
    return ""


def extract_session_key(body: dict) -> str:
    """从请求体提取会话级粘性键；找不到返回空串（绝不失败）。

    优先级（对齐 master session.ExtractKey）：
      1. metadata.conversation_id
      2. metadata.conversationId
      3. conversation_id
      4. conversationId
      5. prompt_cache_key（pi-ai 系客户端把会话 ID 放在这个 OpenAI 前缀缓存字段里）

    `metadata.user_id` **有意不作为粘性键**：它的粒度太粗 —— 一个用户的所有并行
    对话会被钉到同一个账号上，远粗于上游「对话级」的缓存边界，既浪费粘性收益
    又把单号压垮。
    """
    if not isinstance(body, dict):
        return ""
    meta = body.get("metadata")
    if isinstance(meta, dict):
        for k in ("conversation_id", "conversationId"):
            v = meta.get(k)
            if isinstance(v, str) and v:
                return v
    for k in ("conversation_id", "conversationId"):
        v = body.get(k)
        if isinstance(v, str) and v:
            return v
    pck = body.get("prompt_cache_key")
    if isinstance(pck, str) and pck:
        return pck
    return ""


def fallback_session_key(body: dict) -> str:
    """无会话标识的客户端（OpenAI 兼容协议）派生一个会话级稳定键。

    OpenAI 协议的请求体里既没有 conversationId 也没有 metadata，`extract_session_key`
    恒返回空串 —— 于是同一段连续对话在号池里逐请求换号，上游前缀缓存被打散、
    费用上升，多轮上下文也更慢。这里用**首条 user 消息文本的 sha256** 兜底：
    会话内历史不断追加，但首条 user 消息恒定 → 同会话恒同键；用户开新会话
    （首条消息不同）→ 自然换键。

    抑制条件（2026-11-09 修订）：请求体带 `metadata.user_id` 或顶层 `user_id`，
    且该值**不够细**时返回空串。判据见 :func:`_user_id_is_conversation_scoped`：
    Claude Code 等客户端的 `user_id` 形如 `user_<hash>_account_<uuid>_session_<uuid>`，
    是**会话级**的，直接拿来当粘性键既够细又比首条 prompt 更可靠，因此放行；
    只有那些把整个用户当粒度的粗 `user_id` 才继续抑制，避免把该用户的所有
    并行对话钉到同一账号。
    """
    if not isinstance(body, dict):
        return ""
    uid = _user_id_of(body)
    if uid:
        if not _user_id_is_conversation_scoped(uid):
            return ""
        # 会话级 user_id：本身即最准确的粘性键（与首条 prompt 派生相比
        # 不受「首条消息被压缩/改写」影响）
        digest = hashlib.sha256(uid.encode("utf-8", "replace")).hexdigest()
        return "u-" + digest[:16]
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        return ""
    first = ""
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "user":
            first = _text_of(m.get("content")).strip()
            break
    if not first:
        return ""
    digest = hashlib.sha256(first.encode("utf-8", "replace")).hexdigest()
    return "d-" + digest[:16]


def turn_key(body: dict) -> str:
    """派生「对话轮级」键：最后一条 user 消息的序号 + 文本摘要。

    用于向上游声明「本轮请求」的聚合身份：一次用户发送内的所有上游调用
    （tool call 多轮 / 换号重试 / 降级重发）body 里最后一条 user 消息恒定 → 同键；
    用户发下一条消息 → 换键。取**最后一条**而不是第一条，才对齐「对话轮」语义
    （取第一条会把整段会话的所有轮并进同一个键）。
    """
    if not isinstance(body, dict):
        return ""
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        return ""
    for i in range(len(msgs) - 1, -1, -1):
        m = msgs[i]
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        sig = _text_of(m.get("content"))
        if not sig:
            return ""  # 该消息无可签名内容：本轮不建立聚合键，不往前找
        digest = hashlib.sha256(sig.encode("utf-8", "replace")).hexdigest()
        return f"u{i}:{digest[:16]}"
    return ""


def session_key_for(body: dict) -> str:
    """会话级键：显式会话标识优先，其次首条 user 文本兜底。"""
    return extract_session_key(body) or fallback_session_key(body)


def stable_session_id(platform: str, account_id: object, body: dict,
                      *, prefix: str = "", size: int = 16) -> str:
    """派生**按账号稳定**的上游会话 id（同一账号同一对话 → 恒定值）。

    ## 为什么要它

    有几个平台的上游信封要求客户端自己带「会话/聊天 id」（Loomy 的
    `ChatId`、Qoder 的 `session_id`）。原来的实现是**每请求 `uuid4()`**：

    * 同一段对话的第二次请求在上游看来是**另一个会话** → 上游的前缀缓存
      永远命中不了（上下文要重算，首字延迟和费用都上去）；
    * 一个号在几分钟里「新建」几十个会话 —— 在风控眼里就是脚本行为。

    所以这里改成确定性派生：`sha256(平台 | 账号 | 会话键)`。
    会话键的取法见 `session_key_for()`，**每一层都是确定性的**：

      1. 客户端显式给的会话标识（`metadata.conversation_id` /
         `conversation_id` / `prompt_cache_key`）—— 原样参与哈希；
      2. 没有显式标识时取**首条 user 文本**的 sha256（同一段对话恒定）；
      3. 连消息都没有（探测/空请求）才退化成「每账号一个固定会话」。

    于是：同账号 + 同对话恒定；换号必然换 id（一个会话不会跨号乱串）；
    任何一种情况都**不会**退化成"每请求一个随机值"—— 那正是要修的病。

    注意 `size`：按上游 id 的形状给（Loomy 是 16 位十六进制，
    Qoder 的 `sess-` 后面留 24 位更保险），别一个长度套所有平台。
    """
    key = session_key_for(body) if isinstance(body, dict) else ""
    seed = "%s|%s|%s" % (platform or "", account_id or 0, key or "default")
    digest = hashlib.sha256(seed.encode("utf-8", "replace")).hexdigest()
    return (prefix or "") + digest[:max(8, int(size))]


def _has_user_id(body: dict) -> bool:
    """body 是否携带用户维度标识（metadata.user_id 或顶层 user_id）。"""
    meta = body.get("metadata")
    if isinstance(meta, dict):
        v = meta.get("user_id")
        if isinstance(v, str) and v:
            return True
    v = body.get("user_id")
    return isinstance(v, str) and bool(v)


def _user_id_of(body: dict) -> str:
    """取 body 里的用户维度标识；没有返回空串。

    优先 `metadata.user_id`，其次顶层 `user_id` —— 与 :func:`_has_user_id`
    的判定顺序一致，避免两处判断打架。
    """
    if not isinstance(body, dict):
        return ""
    meta = body.get("metadata")
    if isinstance(meta, dict):
        v = meta.get("user_id")
        if isinstance(v, str) and v:
            return v
    v = body.get("user_id")
    return v if isinstance(v, str) else ""


#: Claude Code 一类客户端的会话级 user_id 形态：
#:   user_<16位hex>_account_<uuid>_session_<uuid>
#: 会话部分是一段 UUID，即**每次对话一个新值**，粒度正好等于上游的前缀缓存边界。
_CLAUDE_USER_ID_RE = re.compile(
    r"^user_[0-9a-fA-F]+_account_[0-9a-fA-F-]+_session_[0-9a-fA-F-]+$"
)


def _user_id_is_conversation_scoped(uid: str) -> bool:
    """判断一个 user_id 是否细到「会话级」，可以安全地当粘性键。

    ## 为什么要区分

    `metadata.user_id` 的粒度因客户端而异：

    * 细 —— Claude Code 写成 `user_…_account_…_session_<uuid>`，**每次对话不同**。
      这种拿来当粘性键最准：同一对话恒定、不同对话天然分开，正是想要的粒度。
    * 粗 —— 有的客户端只放一个用户标识（邮箱、固定用户名、`u_123`）。
      拿它当粘性键会把该用户的**所有并行对话**钉到同一个账号上：
      既压垮单个号，又浪费粘性收益（并行对话本就该分散）。

    只有细的那种才放行。判据是显式的结构化形态，不做「看起来像 UUID」这种
    模糊猜测 —— 猜错会把粗粒度 ID 误判成细的，就是上面第二种的后果。
    """
    if not isinstance(uid, str) or not uid:
        return False
    return bool(_CLAUDE_USER_ID_RE.match(uid))


# ---------------------------------------------------------------------------
# 进程级单例
# ---------------------------------------------------------------------------
class PoolRuntime:
    """把上面几个运行态原语收拢成一个单例，供路由层统一取用。"""

    def __init__(self) -> None:
        self.inflight = InFlight()
        self.recent = RecentPick()
        self.waf = WafIpGate()
        self.sticky = StickyRouter()

    def configure(self, *, max_in_flight: int, sticky_enabled: bool,
                  sticky_ttl_s: float, sticky_gc_s: float) -> None:
        """按配置装配（启动时调用一次）。"""
        self.max_in_flight = max_in_flight
        self.sticky = StickyRouter(ttl_s=sticky_ttl_s, gc_interval_s=sticky_gc_s,
                                   enabled=sticky_enabled)
        if sticky_enabled:
            self.sticky.start_gc()

    max_in_flight: int = 0

    def key_for(self, account: Any) -> str:
        """该账号的在途计数键（见 :func:`account_key`）。

        所有「按账号」的在途查询都必须经过它，别再用 `account.uid or ""` ——
        空 UID 账号会因此共用同一个空键，一起绕过闸门。
        """
        return account_key(account)

    def available(self, accounts: Iterable[Any]) -> list[Any]:
        """Exclude full or maintenance-reserved identities, even without a cap."""
        return [a for a in accounts
                if not self.inflight.full(self.key_for(a), self.limit_for(a))]

    def limit_for(self, account: Any) -> int:
        value = getattr(account, "max_in_flight", None)
        base = max(0, int(self.max_in_flight if value is None else value))
        if base <= 0:
            return base
        # 冷号回温：久未调用的账号先只放 1 个在途。
        # 这是抗「沉默后突然激活」的**兜底闸门** —— 即使选号策略把它选中，
        # 也不会瞬间并发打满；等它重新有了连续调用，自然回到正常上限。
        if is_cold(account):
            return min(base, COLD_WARMUP_INFLIGHT)
        return base

    def acquire_account(self, account: Any) -> bool:
        return self.inflight.acquire(self.key_for(account), self.limit_for(account))

    def acquire(self, uid: str) -> bool:
        # `uid` 既可能是 LeaseKey（key_for 算好的键），也可能是原始 uid 字符串：
        # 前者原样用，后者按原始 uid 语义补 "uid:" 前缀（见 normalize_key）。
        return self.inflight.acquire(normalize_key(uid),
                                     getattr(self, "max_in_flight", 0) or 0)

    def release(self, target: Any) -> None:
        """释放在途名额。`target` 可以是账号对象，也可以是原始计数键（uid / "id:<id>"）。

        计数键必须与 acquire 用的键**完全一致**，否则空 UID 账号会「借了不还」：
        它按 "id:<id>" 记账，却在空串上释放，计数永远回不到 0（账号被永久判满）。
        因此本方法接受账号对象（`release(account)`，走 key_for），也继续接受字符串：
        :class:`LeaseKey`（如 `POOL.key_for(account)` 的返回值）原样用；
        **普通字符串一律按旧式原始 uid 处理**，由 :func:`normalize_key` 补 "uid:" 前缀
        —— 注意这意味着 `release("id:42")` 释放的是 `"uid:id:42"`，而不是 fallback
        账号的 `"id:42"`。空串仍是空操作。

        识别靠类型、不靠前缀：字符串前缀无法区分「算好的键」与「恰好像键的合法 uid」。

        幂等：非法/空键、以及重复释放都只做一次减法（见 InFlight.release）。
        """
        if isinstance(target, str):
            key = normalize_key(target)
        else:
            key = self.key_for(target)
        self.inflight.release(key or "")

    def status(self) -> dict:
        return {
            "inflight": self.inflight.snapshot(),
            "sticky_bindings": self.sticky.count(),
            "waf_ip_blocked": self.waf.active(),
            "waf_ip_remaining_s": self.waf.remaining(),
        }


POOL = PoolRuntime()


def _json_probe(body_bytes: bytes) -> dict:
    """把原始请求体解析成 dict；失败返回空 dict（会话键提取绝不抛异常）。"""
    if not body_bytes:
        return {}
    try:
        obj = json.loads(body_bytes)
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}