"""常驻事件循环 + 持久 HTTP 客户端 + 并发闸门（供现签使用）。

## 为什么要有这一层

原来的现签路径每次都：新建 `httpx.AsyncClient`（首次 TLS 握手要重新
`ssl.load_verify_locations(certifi.where())`，实测 1104 ms）→ 起自己的事件
循环 → 用完销毁。整枚现签 1356 ms，其中真实网络只占 36~139 ms。

这一层把「与请求无关的常量」提到进程级：

* **共享 SSLContext** —— CA 库整个进程生命周期是常量，只 `load_verify_locations`
  一次。
* **常驻事件循环线程** —— 事件循环起一次就不再销毁。
* **持久 AsyncClient** —— 连接池跨请求复用，后续请求走 keep-alive。
* **`asyncio.Semaphore(8)`** —— 并发闸门挂在**常驻 loop 上**，是真正的并发签发，
  不是 fail-fast。第二个并发调用会**排队等**而不是失败。

## 语义不变

* 每枚设备串都是**现签现用**：调用即签发，没有预签缓存、没有复用。
* 签发失败只**回退**，不重试、不阻塞调用方请求。
* 快速路径（常驻 loop 可用）失败时，回退到旧的「线程 + asyncio.run」路径。

## 线程模型

* 一条 daemon 线程跑常驻 event loop。
* 调用方在**自己的**线程里用 `run_coroutine_threadsafe` 把协程投递过去，
  然后等结果 —— 调用方线程不阻塞事件循环线程，反之亦然。
* 闸门是 `asyncio.Semaphore`，所以并发调用在 loop 内**排队**，不会 fail-fast。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

#: 并发闸门容量。8 路并发签发都能进，不会因为「锁已占用」而 fail-fast。
_MAX_CONCURRENCY = 8

#: 投递到常驻 loop 的等待上限。超过就当快速路径不可用，回退旧路径。
_DISPATCH_TIMEOUT = 30.0


class _Runtime:
    """进程级现签运行时：常驻 loop + 持久 client + 并发闸门。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._client = None
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._client_factory = None
        self._ready = threading.Event()
        self._failed = False

    # -- 生命周期 ---------------------------------------------------------
    def start(self, client_factory) -> bool:
        """启动常驻 loop。返回是否成功启动（失败则调用方走旧路径）。"""
        with self._lock:
            if self._ready.is_set():
                return True
            if self._failed:
                return False
            self._client_factory = client_factory
            self._thread = threading.Thread(
                target=self._run_loop, name="qimei-runtime", daemon=True)
            self._thread.start()
        # 等 loop 起来（带超时，不无限等）
        if not self._ready.wait(timeout=10.0):
            with self._lock:
                self._failed = True
            logger.warning("现签常驻运行时启动超时，回退到一次性路径")
            return False
        return True

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._bootstrap(loop))
        except Exception:  # noqa: BLE001
            logger.exception("现签常驻运行时初始化失败")
            with self._lock:
                self._failed = True
            self._ready.set()
            return
        with self._lock:
            self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(self._close())
            except Exception:  # noqa: BLE001
                pass

    async def _bootstrap(self, loop) -> None:
        """在常驻 loop 上建 client 与闸门。"""
        factory = self._client_factory
        if factory is None:
            raise RuntimeError("现签客户端工厂未设置")
        self._client = factory()
        self._semaphore = asyncio.Semaphore(_MAX_CONCURRENCY)

    def warm_connection(self, url: str, headers: dict | None = None) -> bool:
        """预热到上游的 TLS 连接。

        只建 client 不够 —— 第一次真正发请求时还要付一次 TLS 握手
        （实测 45 ms）。这里先对上游发一个请求把连接建立起来，
        之后的第一枚现签就能直接走连接池。

        这是**同步**方法：它从调用方线程把协程投递到常驻 loop 上再等结果。
        """
        if not self.available:
            return False
        loop = self._loop
        future = asyncio.run_coroutine_threadsafe(
            self._warm_connection_inner(url, headers or {}), loop)
        try:
            return future.result(timeout=20.0)
        except Exception:  # noqa: BLE001
            return False

    async def _warm_connection_inner(self, url: str, headers: dict) -> bool:
        client = self._client
        if client is None:
            return False
        try:
            response = await client.get(url, headers=headers, timeout=15.0)
            await response.aclose()
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _close(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:  # noqa: BLE001
                pass

    # -- 使用 -------------------------------------------------------------
    @property
    def available(self) -> bool:
        return self._ready.is_set() and self._loop is not None and not self._failed

    def run(self, coro_factory) -> str:
        """在常驻 loop 上跑一个协程工厂，返回结果字符串。

        `coro_factory` 必须是一个**接受 client 参数的可调用对象**（返回协程），
        而不是协程本身 —— 协程对象只能 await 一次，跨线程投递时
        必须每次新建。
        """
        if not self.available:
            raise RuntimeError("现签常驻运行时不可用")
        loop = self._loop
        future = asyncio.run_coroutine_threadsafe(self._guarded(coro_factory), loop)
        try:
            return future.result(timeout=_DISPATCH_TIMEOUT)
        except asyncio.TimeoutError as exc:
            future.cancel()
            raise RuntimeError("现签常驻运行时超时") from exc

    async def _guarded(self, coro_factory) -> str:
        """在 loop 内过闸门。

        闸门是 `asyncio.Semaphore`：并发调用**排队**而不是失败。
        拿不到闸门（超时）时抛错，由调用方回退。
        """
        semaphore = self._semaphore
        if semaphore is None:
            raise RuntimeError("现签闸门未初始化")
        async with semaphore:
            client = self._client
            if client is None:
                raise RuntimeError("现签客户端未初始化")
            return await coro_factory(client)


#: 进程级单例。
_RUNTIME = _Runtime()

#: 预热是否已经起过（模块导入时自动预热）。用锁而不是 Event：
#: Event 没有 `acquire`，不能用它做「只让一个线程进入」的闸门。
_WARM_LOCK = threading.Lock()
_WARMED = False
#: 预热**完成**信号（无论成功失败）。`wait_ready` 等的是它。
_WARM_DONE = threading.Event()


def runtime() -> _Runtime:
    return _RUNTIME


def ensure_started(client_factory) -> bool:
    """确保常驻运行时已启动；已启动则直接返回 True。"""
    if _RUNTIME.available:
        return True
    return _RUNTIME.start(client_factory)


def wait_ready(timeout: float = 15.0) -> bool:
    """等后台预热完成（不触发预热，只等）。

    给生成服务启动时用：先让预热把 SSLContext / client / TLS 连接建好，
    再开始接请求，避免启动瞬间的请求抢跑而回退到子进程路径。
    """
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if _WARM_DONE.is_set() and _RUNTIME.available:
            return True
        time.sleep(0.05)
    return _RUNTIME.available and _WARM_DONE.is_set()


def warm_up(client_factory, *, generate_fn=None, warm_url=None,
            warm_headers=None) -> None:
    """后台预热：建 SSLContext、client、TLS 连接，并做一次现签。

    失败只记日志，不影响服务启动 —— 首请求会走正常路径（可能慢一次）。
    结束时一定设置 `_WARM_DONE`，让 `wait_ready` 能等到。
    """
    global _WARMED
    with _WARM_LOCK:
        if _WARMED:
            return
        _WARMED = True
    try:
        started = ensure_started(client_factory)
        if not started:
            logger.warning("现签预热：常驻运行时未就绪")
            return
        if warm_url:
            try:
                ok = _RUNTIME.warm_connection(warm_url, warm_headers)
                logger.info("现签预热：TLS 连接预热 %s", "就绪" if ok else "未成功")
            except Exception as exc:  # noqa: BLE001
                logger.info("现签预热：TLS 连接预热未成功：%s: %r",
                            type(exc).__name__, exc)
        if generate_fn is not None:
            # 预热本身只是让首请求不吃冷启动；失败一次不影响服务。
            # 这里重试一次：模块导入阶段（`start_warm_up()` 由 import 触发）
            # 与 `_load_fast_path()` 可能并发，第一次容易撞上模块尚未就绪。
            last_error = None
            for attempt in (1, 2):
                try:
                    started_at = time.perf_counter()
                    generate_fn()
                    logger.info("现签预热完成，耗时 %.1f ms（第 %d 次）",
                                (time.perf_counter() - started_at) * 1000, attempt)
                    last_error = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    if attempt == 1:
                        time.sleep(0.5)
            if last_error is not None:
                # 用 %r 而不是 %s：异常文本里可能含 % 号，直接拼进日志的
                # 格式串会让 logging 的 % 格式化抛「not all arguments
                # converted」，把真正的异常盖掉。
                logger.info("现签预热的一次签发未成功（不影响服务）：%s: %r",
                            type(last_error).__name__, last_error)
                logger.debug("现签预热异常详情", exc_info=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("现签预热未成功（不影响服务）：%s: %r",
                       type(exc).__name__, exc)
        logger.debug("现签预热异常详情", exc_info=True)
    finally:
        # 无论成功失败都要放行：`wait_ready` 等的是「预热跑完了」，
        # 不是「预热成功了」。预热失败时服务照常启动，首请求慢一次而已。
        _WARM_DONE.set()


def start_background_warm_up(client_factory, *, generate_fn=None,
                             warm_url=None, warm_headers=None) -> threading.Thread:
    """在后台线程里做预热，不阻塞模块导入。"""
    thread = threading.Thread(
        target=warm_up, args=(client_factory,),
        kwargs={"generate_fn": generate_fn, "warm_url": warm_url,
                "warm_headers": warm_headers},
        name="qimei-warmup", daemon=True)
    thread.start()
    return thread
