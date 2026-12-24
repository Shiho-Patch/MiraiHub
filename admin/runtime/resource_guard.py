"""进程级资源守卫：内存 / 线程耗尽**不是上游错误**。

## 为什么需要这个模块（2026-12-15 线上事故）

    08:27:01  INFO  Marvis 内容风控指纹改写 | rules_hit=3
    08:27:02  WARN  Marvis 调用失败 acc=542: MemoryError
    08:27:03  WARN  Marvis 调用失败 acc=591: MemoryError
    08:27:03  INFO  POST /v1/chat/completions 502
    08:27:03  ERROR Exception in thread wb-lifecycle-control:
                   RuntimeError: can't start new thread

三件事同一个根因：**进程内存被一条大请求打满**。但当时它们是分散处置的：

* `MemoryError` 落进 `_attempt()` 的 `except Exception` 兜底，被当成「上游
  调用异常」→ 换号重试。于是第二个号（acc=591）白挨一次同样的 `MemoryError`，
  还被 `exclude.add()` 写进本次请求的坏号名单 —— **进程内存问题被记成了
  账号问题**，日志里读起来像是两个号坏了。
* `can't start new thread` 抛在 `lifecycle_control._accept_loop` 里，没有
  兜底 → accept 线程直接终止，控制端点永久失联（重启 / 排空 / 退出指令
  全部收不到）。而且那一圈 `BoundedSemaphore` 的槽位已经扣掉了、`Thread`
  却没起来 → 槽位永不释放，8 个连接后端点彻底假死。

所以这里把「资源耗尽」抽成**一个可识别的类别**，供三层共用：

1. 识别 —— `is_resource_error()`：`MemoryError` / `can't start new thread` /
   `ENOMEM` 之类的 `OSError`。它们与账号、凭证、上游业务码全都无关。
2. 释放 —— `relieve()`：`gc.collect()`。大对象刚失败时引用还挂在 traceback
   上，主动回收往往能立刻腾出几百 MB。
3. 熔断 —— `note_exhaustion()` / `cooldown_remaining()`：短窗口内让**大请求**
   在入口就拿到 503 + `Retry-After`，小请求照常放行（否则一次内存尖峰会把
   整个网关停摆，比偶发 502 更糟）。
4. 预算 —— `over_budget()`：按「系统剩余可提交内存 × 比例」判断这条请求的
   预估峰值装不装得下，装不下就地 413/503，绝不硬撑到 `MemoryError`。

## 关于 `threading.stack_size()`

默认不动，但**建线程失败之后会降栈重试一次**（`start_daemon()`）。

2026-12-18 的读数值得记下来：

    11:27:03 RuntimeError: can't start new thread
             rss=210.6MB thread=18 剩余可提交=2.9MB

18 个线程离 Windows 的线程上限差着两三个数量级，2.9MB 也远够一次小分配 ——
所以失败点不在 Python 层，而在 `CreateThread` 要收的那一小笔**初始提交**：

* 默认栈是 PE 头给的 reserve（CPython 官方 x64 构建 1MB），reserve 确实不占
  提交、只占地址空间 —— 这一点老注释说得对；
* 但建线程**还要**提交 TEB、栈的首批页和 CRT 的 `_tiddata`，合计十几到几十 KB；
* commit limit 见底时 `MmChargeCommitment` 会直接拒，不管请求有多小，于是
  `_beginthreadex` 返回 0，Python 抛 `can't start new thread`。

所以姿势是：**默认不动栈**（深递归的 `json` / 正则解析确实吃栈，崩进程比
可恢复的 `MemoryError` 更糟），只在真撞上 `can't start new thread` 之后降栈
到 256KB **重试一次** —— 那一次把每个线程的初始提交从几十 KB 压到十几 KB，
在 commit 只剩几 MB 的窗口里就是「能过」和「不能过」的分界。

真正吃内存的是**请求体被反复序列化**，那个在 gateway 侧修（见 `_encode_body` /
`body_bytes` 的复用）。这里的开关只影响新建线程的栈，默认不动。
"""
from __future__ import annotations

import errno
import gc
import logging
import os
import sys
import threading
import time

logger = logging.getLogger("admin.resource_guard")

#: 总开关。0 = 关闭熔断与预算判断（识别与 gc 仍然生效，它们没有副作用）。
ENV_ENABLED = "MIRAIHUB_RESOURCE_GUARD"
#: 尖峰之后继续拒绝*大请求*的窗口（秒）。
ENV_COOLDOWN = "MIRAIHUB_RESOURCE_COOLDOWN_SECONDS"
#: 单条请求允许占用「剩余可提交内存」的比例。
ENV_BUDGET_RATIO = "MIRAIHUB_MEMORY_BUDGET_RATIO"
#: 请求体字节 → 预估内存峰值的放大倍数（见 gateway 的序列化链）。
ENV_AMPLIFICATION = "MIRAIHUB_BODY_MEMORY_AMPLIFICATION"
#: 线程栈大小（KB）。0 = 用解释器默认，不做任何修改。
ENV_THREAD_STACK_KB = "MIRAIHUB_THREAD_STACK_KB"
#: 资源不足时**在网关内部等多久**（秒）再决定报错。0 = 不等，立刻报错。
#:
#: 为什么要有这个：客户端的 harness 看到 4xx/5xx 常常直接把整轮打断（会话里
#: 只剩一句「继续」可以发），比慢十几秒糟得多。而内存紧张绝大多数是**瞬时**的
#: （并发的几条大请求跑完就释放），所以正确做法是网关自己等一会儿再发。
#:
#: 上限为什么不设 60：大多数 OpenAI 兼容客户端首字节超时在 30~60s。10 秒是
#: 「等得到大部分瞬时尖峰」与「给客户端留足余量」的折中 —— 等完还要把请求
#: 打完，上游本身也可能跑几十秒。
ENV_WAIT_SECONDS = "MIRAIHUB_RESOURCE_WAIT_SECONDS"

DEFAULT_COOLDOWN_SECONDS = 3.0
DEFAULT_BUDGET_RATIO = 0.55
DEFAULT_AMPLIFICATION = 4.0
DEFAULT_WAIT_SECONDS = 10.0

#: 熔断窗口内仍然放行的「小请求」上限。1 MiB 的 body 放大到 4 MiB，
#: 在任何一台能跑起本服务的机器上都不会是压垮进程的那一根稻草。
SMALL_REQUEST_BYTES = 1 << 20

#: `OSError` 里语义为「本机资源不够」的 errno。
#:
#: Windows 只稳定提供 `ENOMEM`；`ENFILE` / `EMFILE` 在 POSIX 上是句柄用尽，
#: 与线程 / 内存耗尽同一类处置（释放 + 熔断 + 立刻报错），所以一起收。
_RESOURCE_ERRNOS = frozenset(
    value for value in (
        getattr(errno, "ENOMEM", None),
        getattr(errno, "EAGAIN", None),
        getattr(errno, "ENFILE", None),
        getattr(errno, "EMFILE", None),
        getattr(errno, "ENOSPC", None),
    ) if isinstance(value, int)
)

#: `RuntimeError` 里代表「线程资源不够」的原文（CPython 的 `_thread` 抛出）。
_THREAD_EXHAUSTED_HINTS = (
    "can't start new thread",
    "can not start new thread",
    "unable to start new thread",
)

_LOCK = threading.Lock()
_COOLDOWN_UNTIL = 0.0
_COOLDOWN_KIND = ""
_COOLDOWN_COUNT = 0
_LAST_RELIEF_AT = 0.0
_INSTALLED = False


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def _env_on(name: str, default: bool = True) -> bool:
    raw = str(os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "off", "no", "disable", "disabled")


def _env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value < minimum or value > maximum:
        return default
    return value


def enabled() -> bool:
    return _env_on(ENV_ENABLED, True)


def cooldown_seconds() -> float:
    return _env_float(ENV_COOLDOWN, DEFAULT_COOLDOWN_SECONDS, 0.0, 600.0)


def wait_seconds() -> float:
    """资源不足时最多等多久（0 = 不等）。"""
    return _env_float(ENV_WAIT_SECONDS, DEFAULT_WAIT_SECONDS, 0.0, 120.0)


def budget_ratio() -> float:
    return _env_float(ENV_BUDGET_RATIO, DEFAULT_BUDGET_RATIO, 0.05, 1.0)


def amplification() -> float:
    return _env_float(ENV_AMPLIFICATION, DEFAULT_AMPLIFICATION, 1.0, 64.0)


# ---------------------------------------------------------------------------
# 识别
# ---------------------------------------------------------------------------
def is_resource_error(exc: BaseException) -> bool:
    """这个异常是不是「本进程资源不够」？

    只认三类，**宁可漏认不可错认**：

    * `MemoryError` —— 分配失败；
    * `RecursionError` —— 栈耗尽（同族：当前线程的栈空间不够了）；
    * `RuntimeError("can't start new thread")` / 资源类 `OSError`。

    刻意**不**收 `asyncio.TimeoutError`、`OSError("connection reset")` 之类：
    那些是网络问题，换号 / 重试是有意义的，混进来会让正常重试被误停。
    """
    if isinstance(exc, (MemoryError, RecursionError)):
        return True
    if isinstance(exc, RuntimeError):
        text = str(exc).lower()
        return any(hint in text for hint in _THREAD_EXHAUSTED_HINTS)
    if isinstance(exc, OSError):
        return getattr(exc, "errno", None) in _RESOURCE_ERRNOS
    return False


# ---------------------------------------------------------------------------
# 内存观测
# ---------------------------------------------------------------------------
def _win_memory() -> tuple[int | None, int | None]:
    """(可用物理内存, 可用提交内存)。取不到返回 (None, None)。"""
    try:
        import ctypes

        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullAvailPhys), int(status.ullAvailPageFile)
    except Exception:  # noqa: BLE001 - 观测绝不冒泡
        pass
    return None, None


def _proc_memory() -> tuple[int | None, int | None]:
    """Linux: (MemAvailable, SwapFree + MemAvailable)。"""
    values: dict[str, int] = {}
    try:
        with open("/proc/meminfo", encoding="ascii", errors="ignore") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                if key in ("MemAvailable", "SwapFree"):
                    values[key] = int(rest.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        return None, None
    avail = values.get("MemAvailable")
    if avail is None:
        return None, None
    return avail, avail + (values.get("SwapFree") or 0)


def memory_pressure() -> dict:
    """两路内存指标的原始读数，**分开报，不合并**。

    2026-12-18 排障踩的坑：`available_bytes()` 取的是两者的较小值，日志却
    统一写成「剩余可提交」—— 而那一刻真正卡住的是物理内存（脚本核对时
    `Committed Bytes` 还有 5.6GB 余量）。读数会把人直接引到 pagefile 上。

    返回 `{"phys": ..., "commit": ..., "available": ..., "source": "phys"|"commit"|""}`。
    """
    if sys.platform == "win32":
        avail_phys, avail_commit = _win_memory()
    else:
        avail_phys, avail_commit = _proc_memory()
    candidates = [(name, value) for name, value in
                  (("phys", avail_phys), ("commit", avail_commit))
                  if isinstance(value, int) and value > 0]
    if not candidates:
        return {"phys": avail_phys, "commit": avail_commit,
                "available": None, "source": ""}
    source, smallest = min(candidates, key=lambda item: item[1])
    return {"phys": avail_phys, "commit": avail_commit,
            "available": smallest, "source": source}


def available_bytes() -> int | None:
    """当前还能提交多少内存（字节）。

    取「可用物理内存」与「可用提交内存」的**较小值**：`MemoryError` 来自
    分配器，而分配器看的是提交额度，不是物理空闲页 —— 只看物理内存会在
    页面文件被别的进程吃掉时高估。

    想知道到底是哪一路见底，用 `memory_pressure()`：这个函数故意只返回一个
    数，是为了让「预算判断」有个单一阈值；日志与诊断必须走分路的那份。
    """
    return memory_pressure()["available"]


def rss_bytes() -> int | None:
    """本进程常驻内存。优先用 `admin.process_memory`，它有三档降级。"""
    try:
        from admin import process_memory

        value, _source = process_memory._rss_bytes()  # noqa: SLF001 - 有意复用
        return value
    except Exception:  # noqa: BLE001
        pass
    try:
        import ctypes

        class _COUNTERS(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]

        counters = _COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if ctypes.windll.psapi.GetProcessMemoryInfo(
                ctypes.windll.kernel32.GetCurrentProcess(),
                ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize)
    except Exception:  # noqa: BLE001
        pass
    return None


def thread_count() -> int:
    try:
        return threading.active_count()
    except Exception:  # noqa: BLE001
        return -1


# ---------------------------------------------------------------------------
# 释放与熔断
# ---------------------------------------------------------------------------
def relieve(force: bool = False) -> int:
    """主动回收：`gc.collect()`，返回回收的对象数。

    大请求失败的那一刻，刚分配的 `str` / `bytes` / dict 还挂在异常 traceback
    上；`gc.collect()` 之后它们往往能立刻释放 —— 这是「同一个 502 之后小请求
    还能继续跑」和「整个进程雪崩」的分界。

    1 秒内重复调用会被合并（`force=True` 时不受限）：一次尖峰里连着 3 个
    请求失败，没必要各扫一遍全堆。
    """
    global _LAST_RELIEF_AT
    now = time.time()
    with _LOCK:
        if not force and (now - _LAST_RELIEF_AT) < 1.0:
            return 0
        _LAST_RELIEF_AT = now
    try:
        return int(gc.collect())
    except Exception:  # noqa: BLE001
        return 0


def note_exhaustion(kind: str = "memory", detail: str = "") -> float:
    """记一次资源耗尽，返回熔断窗口剩余秒数（0 = 未开启）。"""
    global _COOLDOWN_UNTIL, _COOLDOWN_KIND, _COOLDOWN_COUNT
    window = cooldown_seconds()
    with _LOCK:
        _COOLDOWN_COUNT += 1
        _COOLDOWN_KIND = str(kind or "memory")
        if window > 0:
            _COOLDOWN_UNTIL = max(_COOLDOWN_UNTIL, time.time() + window)
        remaining = max(0.0, _COOLDOWN_UNTIL - time.time())
    pressure = memory_pressure()
    logger.error(
        "进程资源耗尽 kind=%s 第 %d 次：%s | rss=%s thread=%d "
        "剩余 phys=%s commit=%s（瓶颈=%s）"
        " → 已 gc，%.1fs 内只放行小请求（不换号、不记账号失败）",
        _COOLDOWN_KIND, _COOLDOWN_COUNT, (detail or "-")[:200],
        _fmt_mb(rss_bytes()), thread_count(),
        _fmt_mb(pressure["phys"]), _fmt_mb(pressure["commit"]),
        pressure["source"] or "-", remaining)
    return remaining


def cooldown_remaining() -> float:
    with _LOCK:
        return max(0.0, _COOLDOWN_UNTIL - time.time())


def cooldown_kind() -> str:
    with _LOCK:
        return _COOLDOWN_KIND


def clear() -> None:
    """清掉熔断窗口（测试 / 排障 / 手动恢复用）。"""
    global _COOLDOWN_UNTIL, _COOLDOWN_KIND, _COOLDOWN_COUNT
    with _LOCK:
        _COOLDOWN_UNTIL = 0.0
        _COOLDOWN_KIND = ""
        _COOLDOWN_COUNT = 0


def _fmt_mb(value: int | None) -> str:
    return "-" if not isinstance(value, int) or value <= 0 else "%.1fMB" % (value / 1048576.0)


# ---------------------------------------------------------------------------
# 预算
# ---------------------------------------------------------------------------
def peak_estimate(payload_bytes: int) -> int:
    """这条请求在网关里的预估内存峰值（字节）。"""
    if payload_bytes <= 0:
        return 0
    return int(payload_bytes * amplification())


def over_budget(payload_bytes: int) -> tuple[bool, dict]:
    """这条请求装得下吗？返回 (是否超预算, 诊断信息)。

    判据：`预估峰值 > 剩余可提交内存 × 比例`。
    取不到可用内存时一律返回 False（不拦）—— 观测失败不能变成拒绝服务。
    """
    info = {
        "payload_bytes": int(payload_bytes or 0),
        "peak_bytes": peak_estimate(int(payload_bytes or 0)),
        "available_bytes": available_bytes(),
        "rss_bytes": rss_bytes(),
        "ratio": budget_ratio(),
    }
    avail = info["available_bytes"]
    if not enabled() or not avail or info["payload_bytes"] <= 0:
        info["budget_bytes"] = None
        return False, info
    budget = int(avail * budget_ratio())
    info["budget_bytes"] = budget
    return info["peak_bytes"] > budget, info


def blocked_now(payload_bytes: int) -> tuple[bool, float, dict]:
    """当前是否该就地拒绝这条请求。

    两种拒绝：

    * 熔断窗口内 **且** 这是个大请求 —— 刚爆过一次，别再用同样大的请求去撞；
    * 预算不够 —— 装不下就是装不下，硬撑只会变成 `MemoryError` + 502。

    小请求在熔断窗口内照常放行：一次尖峰不该让整个网关停摆。
    """
    remaining = cooldown_remaining()
    info: dict = {"cooldown_remaining": remaining,
                  "cooldown_kind": cooldown_kind()}
    if remaining > 0 and int(payload_bytes or 0) > SMALL_REQUEST_BYTES:
        info["reason"] = "cooldown"
        return True, remaining, info
    over, budget_info = over_budget(payload_bytes)
    info.update(budget_info)
    if over:
        info["reason"] = "budget"
        return True, max(remaining, 3.0), info
    return False, remaining, info


# ---------------------------------------------------------------------------
# 安全建线程
# ---------------------------------------------------------------------------
def _wait_plan(started: float, timeout: float, delay: float) -> tuple[float, float]:
    """下一次睡多久、还剩多少预算。返回 (这一步睡多久, 剩余秒数)。"""
    remaining = timeout - (time.time() - started)
    if remaining <= 0:
        return 0.0, 0.0
    return min(delay, remaining), remaining


def wait_ready(payload_bytes: int, timeout: float | None = None) -> tuple[bool, float, dict]:
    """**同步**等待：直到这条请求装得下，或者把预算等完。

    返回 `(是否可以继续, 实际等待秒数, 最后一次诊断)`。

    ## 为什么要等，而不是立刻回 503

    客户端的 harness 看到错误常常直接把这一轮掐掉（用户能做的只有再发一句
    「继续」）。而网关内存紧张几乎都是**瞬时**的：并发的几条长对话跑完，
    几十 MB 到几百 MB 立刻回来。等 1~3 秒就能过，比让对话断掉划算得多。

    退避从 0.4s 起步、×1.6 增长、封顶 3s：既不会把刚释放的内存瞬间又抢空，
    也不会在最坏情况下只试两次就放弃。

    `timeout <= 0` 时完全不等待（保持「立刻报错」的老行为，便于排障与测试）。
    """
    budget = wait_seconds() if timeout is None else float(timeout)
    started = time.time()
    if budget <= 0:
        blocked, _retry, info = blocked_now(payload_bytes)
        return (not blocked), 0.0, info
    # 先回收一次：等待的前提是「有人会把内存还回来」，自己先还一部分。
    relieve(force=True)
    delay = 0.4
    info: dict = {}
    while True:
        blocked, _retry, info = blocked_now(payload_bytes)
        if not blocked:
            return True, time.time() - started, info
        step, remaining = _wait_plan(started, budget, delay)
        if step <= 0:
            return False, time.time() - started, info
        time.sleep(step)
        delay = min(delay * 1.6, 3.0)


async def wait_ready_async(payload_bytes: int, timeout: float | None = None, *,
                           is_disconnected=None) -> tuple[bool, float, dict]:
    """`wait_ready()` 的异步版：用 `asyncio.sleep`，不占事件循环线程。

    `is_disconnected` 是个 async 可调用（通常是 `request.is_disconnected`）：
    客户端已经走了就没必要继续等 —— 等到了也没有人要这份响应。
    """
    import asyncio

    budget = wait_seconds() if timeout is None else float(timeout)
    started = time.time()
    if budget <= 0:
        blocked, _retry, info = blocked_now(payload_bytes)
        return (not blocked), 0.0, info
    relieve(force=True)
    delay = 0.4
    info: dict = {}
    while True:
        blocked, _retry, info = blocked_now(payload_bytes)
        if not blocked:
            return True, time.time() - started, info
        step, _remaining = _wait_plan(started, budget, delay)
        if step <= 0:
            return False, time.time() - started, info
        await asyncio.sleep(step)
        if is_disconnected is not None:
            try:
                if await is_disconnected():
                    info = dict(info)
                    info["aborted"] = "client_disconnected"
                    return False, time.time() - started, info
            except Exception:  # noqa: BLE001 - 断连探测失败就当还连着
                pass
        delay = min(delay * 1.6, 3.0)


#: 建线程失败后重试时用的栈大小（字节）。见模块头部「关于 threading.stack_size()」。
_RETRY_STACK_BYTES = 256 * 1024
_STACK_LOCK = threading.Lock()


def _start_with_stack(thread: threading.Thread, bytes_: int) -> None:
    """在指定栈大小下 `start()` 一个线程，结束后立刻还原全局值。"""
    with _STACK_LOCK:
        try:
            previous = threading.stack_size()
        except Exception:  # noqa: BLE001 - 取不到就按 0（解释器默认）还原
            previous = 0
        try:
            threading.stack_size(int(bytes_))
        except (ValueError, RuntimeError):
            # 平台不接受这个值：退化成普通 start，不改变原有的失败语义。
            thread.start()
            return
        try:
            thread.start()
        finally:
            try:
                threading.stack_size(previous)
            except (ValueError, RuntimeError):
                pass


def start_daemon(target, *, name: str = "", args: tuple = (),
                 kwargs: dict | None = None) -> threading.Thread | None:
    """起一个 daemon 线程；**创建失败返回 None，绝不抛。**

    给「accept 循环」这类一旦抛异常就永久失联的地方用：线程没起来是可以
    报错重试的事，不该让调用方（以及它守护的整个服务）跟着死。

    失败时先**降栈重试一次**再认输：commit 见底那一刻，默认 reserve 带来的
    十几到几十 KB 初始提交就是批不下来的那一笔（2026-12-18 那条
    `thread=18` 的告警）。
    """
    label = name or "wb-worker"
    thread = threading.Thread(target=target, args=args, kwargs=kwargs or {},
                              name=label, daemon=True)
    try:
        thread.start()
        return thread
    except BaseException as exc:  # noqa: BLE001 - 含 RuntimeError / MemoryError
        if not is_resource_error(exc):
            logger.warning("创建线程失败 name=%s: %s", label, type(exc).__name__)
            return None
        retry = threading.Thread(target=target, args=args, kwargs=kwargs or {},
                                 name=label + "-lowstack", daemon=True)
        try:
            _start_with_stack(retry, _RETRY_STACK_BYTES)
        except BaseException:  # noqa: BLE001 - 重试也没戏，走熔断
            note_exhaustion("thread", "创建线程 %s 失败：%s" % (label, exc))
            return None
        logger.warning("线程创建失败后降栈重试成功 name=%s stack=%dKB",
                       label, _RETRY_STACK_BYTES // 1024)
        return retry


# ---------------------------------------------------------------------------
# 快照与安装
# ---------------------------------------------------------------------------
def snapshot() -> dict:
    """观测快照（挂到诊断接口用）。"""
    with _LOCK:
        count = _COOLDOWN_COUNT
    return {
        "enabled": enabled(),
        "rss_bytes": rss_bytes(),
        "available_bytes": available_bytes(),
        "memory": memory_pressure(),
        "threads": thread_count(),
        "cooldown_remaining": round(cooldown_remaining(), 2),
        "cooldown_kind": cooldown_kind(),
        "exhaustions": count,
        "cooldown_seconds": cooldown_seconds(),
        "budget_ratio": budget_ratio(),
        "amplification": amplification(),
    }


def install() -> None:
    """进程启动时调一次（幂等）。

    只做两件事：记住「已安装」，以及——**仅当显式配置**时——设置线程栈大小。
    默认不改栈：见模块头部「为什么不用 threading.stack_size()」。
    """
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True
    raw = str(os.environ.get(ENV_THREAD_STACK_KB) or "").strip()
    if raw:
        try:
            kilobytes = int(float(raw))
        except (TypeError, ValueError):
            kilobytes = 0
        if kilobytes > 0:
            try:
                threading.stack_size(kilobytes * 1024)
                logger.info("线程栈已设置为 %d KB（%s）", kilobytes, ENV_THREAD_STACK_KB)
            except (ValueError, RuntimeError) as exc:
                logger.warning("设置线程栈失败（忽略）：%s", exc)
    if not enabled():
        logger.info("资源守卫已按 %s 关闭（识别与 gc 仍生效）", ENV_ENABLED)
