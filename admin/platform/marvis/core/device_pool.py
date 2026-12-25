"""一次性设备串的预热池 —— 纯协议、可云端部署，不依赖客户端 / DLL / 虚拟机。

## 为什么需要「池」而不是「每次现生成」

2026-12-25 实测（真号 + 真上游，同一账号 acc 不变）：

    · 同一枚 qimei36 只有**前 2 条**请求 200，第 3 条固定
      `403 {"code":4100404,"msg":"请求被风控拦截"}`（等 180 秒也不恢复）；
    · 每请求换一枚新 qimei36 时，20 条连发 **20/20 全 200**（0 秒间隔）；
    · 客户端自己也是这个命：`qimei_debug_*.log` 里 qimei.dll 只返回一枚
      静态设备串，所以真机登录后第一条能出字、之后就一直「当前环境有误」。

也就是说：设备串是**消耗品**，一枚只够一两条请求。于是「每个请求现生成一枚」
是唯一正确的形态 —— 但现生成一次要 0.3~1.4 秒（`snowflake.qq.com/ola/v2` 往返），
直接放进请求路径会把首字节时间拖长一倍。这里的池就是为了把这段时间**挪出**
请求路径：后台线程按需预先签好一批，请求来了直接取。

## 协议（纯代码）

`qimei_generate.py` → RSA + AES-128-CBC + TEA 双反馈打一个包，
POST 到 `https://snowflake.qq.com/ola/v2`，服务端回 36 位 qimei36。
全过程只有 HTTP + 密码学，没有 DLL、没有 Wine、没有 Windows 依赖，
Linux 容器里同样跑（`requirements.txt` 里的 `httpx` + `cryptography` 就够）。

## 开关与容量

| 变量 | 默认 | 作用 |
|---|---|---|
| `MARVIS_QIMEI_PER_REQUEST` | 开 | 请求路径改为「每次取一枚新设备串」；`0` 关闭 |
| `MARVIS_DEVICE_POOL_SIZE` | 6 | 池的目标深度（预热枚数） |
| `MARVIS_DEVICE_POOL_REFILLERS` | 2 | 后台补货线程数 |
| `MARVIS_DEVICE_POOL_WAIT` | 1.5 | 取不到时最多等多久（秒），超时就地现签 |
| `MARVIS_DEVICE_MINT_TIMEOUT` | 10 | 单次签发的硬上限（秒），超时视为失败 |

池深 6 + 单次 0.4 秒 ≈ 能吸收每秒约 12 条的突发；长期速率由补货线程决定，
补货线程数 × (1 / 单次耗时) 就是这台机器的设备串产能上限。

## 失败口径

**任何异常都不向上抛到「整站不可用」**：池空且现签失败时，`take()` 返回空串，
调用方（`endpoints._signing_device`）回退真值表里的老设备 —— 那条请求大概率
4100404，但其余请求照常，不会因为生成器抖动把整个平台打成 503。
"""
from __future__ import annotations

import collections
import logging
import os
import threading
import time

log = logging.getLogger("admin.platform.marvis.device_pool")

#: 池深度默认值。取 6 是因为「一台机器的设备串产能」比延迟更值得留余量：
#: 6 枚预热 ≈ 0.4s × 6 / 2 线程 ≈ 1.2 秒就能填满。
DEFAULT_SIZE = 6
#: 后台补货线程数。上游签发是 HTTPS 往返（IO 密集），2 条线程足够；
#: 调高只会在生成器被限流时多出一些失败。
DEFAULT_REFILLERS = 2
#: `take()` 的等待上限（秒）。池空时先等补货，等不到就地现签。
DEFAULT_WAIT = 1.5
#: 单次签发硬上限（秒）。`QIMEI_GEN_TIMEOUT` 是命令/HTTP 层的超时，
#: 这里再兜一层，防止线程卡死把请求一起拖住。
DEFAULT_MINT_TIMEOUT = 10.0
#: 记住最近多少枚已发出的设备串，用于去重（服务端理论上不会重复，但重复
#: 一次就等于「同一台设备被用两次」，代价是 403，所以宁可多记一会儿）。
SEEN_LIMIT = 4096


def _env_float(name: str, default: float) -> float:
    try:
        value = float((os.environ.get(name) or "").strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _env_int(name: str, default: int) -> int:
    try:
        value = int(float((os.environ.get(name) or "").strip()))
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


class DevicePool:
    """线程安全的设备串预热池。

    `mint` 可注入（测试用假生成器，不碰网络）；不注入时走
    `qimei_assign.generate_real_qimei()` —— 也就是进程内纯 Python 生成器。
    """

    def __init__(self, mint=None, *, size: int | None = None,
                 refillers: int | None = None, wait: float | None = None,
                 mint_timeout: float | None = None):
        self._mint_fn = mint
        self._size = size
        self._refillers = refillers
        self._wait = wait
        self._mint_timeout = mint_timeout
        self._lock = threading.Condition()
        self._devices: collections.deque[str] = collections.deque()
        self._seen: collections.deque[str] = collections.deque(maxlen=SEEN_LIMIT)
        self._threads: list[threading.Thread] = []
        self._started = False
        self._stopped = False
        # 统计
        self._minted = 0
        self._mint_fail = 0
        self._served = 0
        self._inline = 0
        self._waited = 0
        self._last_error = ""
        self._mint_ms_total = 0.0
        self._last_mint_ms = 0.0

    # -- 配置（每次读环境变量，改完不用重启池） --------------------------------
    @property
    def size(self) -> int:
        return self._size if self._size is not None else max(
            1, _env_int("MARVIS_DEVICE_POOL_SIZE", DEFAULT_SIZE))

    @property
    def refillers(self) -> int:
        value = (self._refillers if self._refillers is not None else
                 _env_int("MARVIS_DEVICE_POOL_REFILLERS", DEFAULT_REFILLERS))
        return max(1, value)

    @property
    def wait(self) -> float:
        return (self._wait if self._wait is not None else
                _env_float("MARVIS_DEVICE_POOL_WAIT", DEFAULT_WAIT))

    @property
    def mint_timeout(self) -> float:
        return (self._mint_timeout if self._mint_timeout is not None else
                _env_float("MARVIS_DEVICE_MINT_TIMEOUT", DEFAULT_MINT_TIMEOUT))

    # -- 生命周期 -----------------------------------------------------------
    def start(self) -> None:
        """不再预热：上游要求「qimei36 刚申请就要用上」。

        2026-12-25 实测（对齐 magpie-marvis-2api 0.4.4）：后台预签、放几秒再
        发的设备串会被上游判不新鲜（4100404）；现生成立刻用则 5 个账号
        连发全 200。所以补货线程一律不启动，`take()` 每次同步现签。
        """
        with self._lock:
            if self._started or self._stopped:
                return
            self._started = True
        log.info("设备串池已切为「现签现用」模式（不预热、不缓存）")

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            self._devices.clear()
            self._lock.notify_all()

    def reset(self) -> None:
        """测试用：清空状态并停线程。"""
        self.stop()
        with self._lock:
            self._started = False
            self._stopped = False
            self._threads = []
            self._seen.clear()
            self._minted = self._mint_fail = self._served = 0
            self._inline = self._waited = 0
            self._last_error = ""
            self._mint_ms_total = self._last_mint_ms = 0.0

    # -- 取用 ---------------------------------------------------------------
    def take(self) -> str:
        """现签一枚**从未用过**的设备串并立刻返回（失败返回空串，绝不抛异常）。

        上游规则是「qimei36 刚申请就要用上」，所以这里**不**从预热队列取、
        **不**等待补货，直接 `_mint_bounded()` 同步签一枚给本次请求。
        """
        self.start()
        value = self._mint_bounded()
        if not value:
            return ""
        with self._lock:
            # 现签也可能撞上「同一枚」——服务端重复一枚就等于同一台机器又来
            # 一次，发出去必然 403，所以宁可返回空串让调用方回退。
            if value in self._seen:
                self._record_failure("生成器返回了已用过的设备串：%r" % value[:16])
                return ""
            self._seen.append(value)
            self._inline += 1
            self._served += 1
        return value

    def _take_legacy_prewarmed(self) -> str:
        """历史预热路径（已停用，仅留作对照）：等待后台补货或从队列出队。"""
        deadline = time.monotonic() + self.wait
        with self._lock:
            while self._devices:
                value = self._devices.popleft()
                if value and value not in self._seen:
                    self._seen.append(value)
                    self._served += 1
                    self._lock.notify_all()          # 通知补货线程「有位了」
                    return value
            # 池空：等一次补货
            while not self._devices and not self._stopped:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._waited += 1
                self._lock.wait(remaining)
            while self._devices:
                value = self._devices.popleft()
                if value and value not in self._seen:
                    self._seen.append(value)
                    self._served += 1
                    self._lock.notify_all()
                    return value
        # 还没等到：就地现签（有硬超时），保证「生成器慢」不等于「这次必失败」
        value = self._mint_bounded()
        if value:
            # 现签也可能撞上「同一枚」——服务端重复一枚就等于同一台机器又来
            # 一次，发出去必然 403，所以这里宁可返回空串让调用方回退。
            if value in self._seen:
                self._record_failure("生成器返回了已用过的设备串：%r" % value[:16])
                return ""
            with self._lock:
                self._inline += 1
                self._seen.append(value)
                self._served += 1
            return value
        return ""

    # -- 内部 ---------------------------------------------------------------
    def _mint(self) -> str:
        if self._mint_fn is not None:
            return str(self._mint_fn() or "").strip().lower()
        from .qimei_assign import generate_real_qimei

        return str(generate_real_qimei() or "").strip().lower()

    def _mint_bounded(self) -> str:
        """在一枚一次性线程里签发，最多等 `mint_timeout` 秒。"""
        outcome: dict = {}

        def worker():
            started = time.perf_counter()
            try:
                outcome["value"] = self._mint()
                outcome["ms"] = (time.perf_counter() - started) * 1000.0
            except BaseException as exc:  # noqa: BLE001 - 统一转成「没拿到」
                outcome["error"] = exc
                outcome["ms"] = (time.perf_counter() - started) * 1000.0

        thread = threading.Thread(target=worker, daemon=True,
                                  name="marvis-device-mint")
        thread.start()
        thread.join(self.mint_timeout)
        if thread.is_alive():
            self._record_failure("签发超时（>%.0fs）" % self.mint_timeout)
            return ""
        error = outcome.get("error")
        if error is not None:
            self._record_failure("%s: %s" % (type(error).__name__, str(error)[:160]))
            return ""
        value = str(outcome.get("value") or "").strip().lower()
        if not self._valid(value):
            self._record_failure("签发结果形态非法：%r" % value[:48])
            return ""
        self._record_success(float(outcome.get("ms") or 0.0))
        return value

    def _record_success(self, elapsed_ms: float) -> None:
        with self._lock:
            self._minted += 1
            self._last_mint_ms = elapsed_ms
            self._mint_ms_total += elapsed_ms

    def _record_failure(self, reason: str) -> None:
        with self._lock:
            self._mint_fail += 1
            self._last_error = reason

    @staticmethod
    def _valid(value: str) -> bool:
        """qimei36 形态：36 位 hex，第 24~27 位是格式标记 `3000`。

        这两条是上游的硬判据（`core/device.py` 里记了实测样本），
        形态不对的串发出去必被判非法，不如在这里就丢掉。
        """
        if len(value) != 36:
            return False
        try:
            bytes.fromhex(value)
        except ValueError:
            return False
        return value[24:28] == "3000"

    def _refill_loop(self) -> None:
        backoff = 1.0
        while True:
            with self._lock:
                while (not self._stopped and len(self._devices) >= self.size):
                    self._lock.wait(1.0)
                if self._stopped:
                    return
            value = self._mint_bounded()
            if not value:
                # 生成器抖动：退避一会儿再来，不要把上游打爆
                time.sleep(min(backoff, 30.0))
                backoff = min(backoff * 2, 30.0)
                continue
            backoff = 1.0
            with self._lock:
                if self._stopped:
                    return
                if value not in self._seen and value not in self._devices:
                    self._devices.append(value)
                    self._lock.notify_all()

    # -- 观测 ---------------------------------------------------------------
    def stats(self) -> dict:
        with self._lock:
            depth = len(self._devices)
            avg = (self._mint_ms_total / self._minted) if self._minted else 0.0
            return {
                "started": self._started,
                "stopped": self._stopped,
                "depth": depth,
                "target": self.size,
                "refillers": self.refillers,
                "minted": self._minted,
                "mint_fail": self._mint_fail,
                "served": self._served,
                "inline": self._inline,
                "waited": self._waited,
                "last_mint_ms": round(self._last_mint_ms, 1),
                "avg_mint_ms": round(avg, 1),
                "last_error": self._last_error,
            }


#: 进程级单例。`endpoints` / `client` 都只从这里取设备串。
_POOL: DevicePool | None = None
_POOL_LOCK = threading.Lock()


def pool() -> DevicePool:
    global _POOL
    if _POOL is None:
        with _POOL_LOCK:
            if _POOL is None:
                _POOL = DevicePool()
    return _POOL


def take() -> str:
    """取一枚新设备串（失败返回空串）。"""
    return pool().take()


def stats() -> dict:
    """给控制台 / 自检看的状态快照。"""
    return pool().stats()
