"""单 worker 运行器：封口 -> 排空 -> 停服 -> 退出码。

为什么不再直接 uvicorn.run(app)
-------------------------------
uvicorn 自己的 SIGTERM 处理只做"停止监听 + 取消在途 task"，谁也不知道这次
退出是用户点的重启、还是进程被人杀了。计划任务 3 要求：

    starting -> ready -> draining(封口) -> stopping(归零) -> 退出

并且"归零"必须是业务侧真实计数（由 admin/lifecycle.py 维护），不能在秒表到
点时靠 terminate 收场。所以这里显式持有 uvicorn.Server，把"什么时候
server.should_exit = True"握在自己手里：

1. 运行器建好**仅本机**控制端点（admin/lifecycle_control.py），再开始接业务；
2. 收到 BEGIN（Web 路由或父进程）就封口，然后 await lifecycle.wait_empty()；
3. 归零后（且原 HTTP 重启响应已写出）才在 Uvicorn 自己的事件循环里设置
   server.should_exit = True，让 Uvicorn 正常走完 lifespan shutdown；
4. 退出码说明这次退出的性质：正常停止 0、受理的计划重启 75、其余异常沿用
   原错误码（Uvicorn 启动失败仍是 3）。

没有任何"自动强退"秒表。FORCE 目前仅投递取消意图，运行器仍需确认真实
归零；业务中断与持有进程的父进程收尾另有各自合同。父进程（桌面壳 / main.py
监督器）按退出码与 IPC 回执决定要不要开下一代。
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import logging
import os
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn

from admin import lifecycle_control as control

#: 本进程没有控制台（supervisor 用 CREATE_NO_WINDOW 拉起）。它起的每个控制台
#: 子进程（tasklist / taskkill / node / 平台探针）如果不带隐藏标志，Windows 会
#: 各分配一个新控制台 —— 现场表现就是「启动时窗口一直闪」。
#: 装在这里而不是 `admin/__init__.py`：包初始化阶段提前导入会打乱 asyncio 的
#: 导入顺序（实测 `import asyncio` 报 `base_events is not defined`），而这里是
#: asyncio / uvicorn 都已就绪、业务模块即将导入的位置，时机正合适。
try:
    from admin import subprocess_quiet as _subprocess_quiet

    _subprocess_quiet.install()
except Exception:  # noqa: BLE001 - 补丁装不上不能挡住 worker 启动
    pass

logger = logging.getLogger("admin.managed_worker")

#: 停止排空的兜底秒数：到点仍未归零就强制收尾。0 表示关掉（永不强退）。
STOP_WATCHDOG_ENV = "WB_STOP_WATCHDOG"
DEFAULT_STOP_WATCHDOG = 30.0

#: 排空进度日志的间隔（秒）；0 表示不打印。粘贴日志时最缺的就是"还在等什么"。
DRAIN_PROGRESS_ENV = "WB_DRAIN_PROGRESS"
DEFAULT_DRAIN_PROGRESS = 5.0

#: uvicorn 关停时等"连接都关完"的上限（秒）。None 会变成无限等待 —— 一个
#: 客户端占着 keep-alive 不放手，进程就永远停在 pid 还在、端口不听的中间态。
GRACEFUL_ENV = "WB_SHUTDOWN_GRACE"
DEFAULT_GRACEFUL = 10.0

#: 排空上限（秒）：用户主动停/重启时等业务归零的最长时间，0 = 不限。
#: 实测一个长任务（星驰奖励启动补跑，47 个账号逐个打上游）能让 `--stop`
#: 卡满一分钟以上，用户除了强杀没有任何办法 —— 这就是它存在的理由。
DRAIN_TIMEOUT_ENV = "ADMIN_SHUTDOWN_DRAIN_TIMEOUT"
DEFAULT_DRAIN_TIMEOUT = 15.0

#: 信号停止（Ctrl+C / SIGTERM）的排空上限（秒），默认比上面更短。
#: 按 Ctrl+C 的人是在当下就要它停，跟后台点 --stop 不是同一种耐心。
SIGNAL_DRAIN_ENV = "WB_SIGNAL_DRAIN_TIMEOUT"
DEFAULT_SIGNAL_DRAIN = 8.0


def _graceful_timeout(value):
    """`--timeout-graceful-shutdown` 的默认值：有界，不让关停无限等。

    优先级：显式命令行参数 → 后台面板（`SHUTDOWN_GRACE`）→ `.env` 的
    `WB_SHUTDOWN_GRACE` → 10 秒。`None` 会让 uvicorn 无限等"连接都关完"，
    一个不撒手的 keep-alive 就能把进程卡在"pid 还在、端口不听"。
    """
    if value is not None:
        return value
    seconds = _tuning("SHUTDOWN_GRACE", GRACEFUL_ENV, DEFAULT_GRACEFUL)
    return int(seconds) if seconds > 0 else None


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _tuning(attr: str, env_name: str, default: float) -> float:
    """读一项可运行时调整的参数：面板覆盖 → .env → 代码默认值。

    面板保存的值由 `admin.runtime_settings.apply_overrides()` 写进 settings
    单例（lifespan startup 里执行）。停服相关参数是在**真正要停的时候**才读，
    所以这里拿到的一定是最新值 —— 不用为了改一个超时重开进程。
    """
    try:
        from admin.runtime_settings import tuning

        return float(tuning(attr, _env_float(env_name, default)))
    except Exception:  # noqa: BLE001 - 读不到就走环境变量
        return _env_float(env_name, default)

#: 正常停止（用户点了停止/退出，或收到 SIGTERM）。
EXIT_OK = 0
#: 受理的计划重启/更新：由持有 Popen 的拉起方决定是否开下一代。
EXIT_PLANNED_RESTART = 75
#: 运行器自身失败（不是 Uvicorn 的启动失败码）。
EXIT_FAILURE = 1

#: 进程内"当前运行器"引用，供测试与诊断读取真实 server / 快照。
_ACTIVE: "ManagedWorker | None" = None


def _run_with_loop_factory(coro, factory):
    """`asyncio.run(coro, loop_factory=...)`，兼容 Python < 3.12。

    `loop_factory` 是 3.12 才加的 kwarg，本仓库要跑在 3.10 / 3.11 上（生产机
    就是 3.10）。旧写法用 `try: asyncio.run(...) except TypeError:` 兜底，有两
    个毛病：

    1. 3.10 上每次启动都会真的抛一次 TypeError，异常上下文被带进新建的循环，
       连接断开时刷出来的 `Exception in callback` 里就挂着
       `run() got an unexpected keyword argument 'loop_factory'`，看着像根因，
       其实只是兜底路径的残留；
    2. 如果协程**自己**抛 TypeError，也会被当成"版本不支持"重跑一遍 —— 同一份
       serve() 被执行两次。

    所以这里按版本分支，兜底路径照抄 3.12 `asyncio.run` 的收尾顺序：取消剩余
    task、关异步生成器、关默认线程池、关循环。少一步就会留下线程/任务把进程
    卡在退出上（"关闭卡半天"的另一半原因）。
    """
    if sys.version_info >= (3, 12):
        return asyncio.run(coro, loop_factory=factory)
    return _run_legacy(coro, factory)


def _run_legacy(coro, factory):
    """3.12 以下：重实现 `asyncio.run` 的等价语义（含完整收尾）。"""
    loop = factory() if factory is not None else asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(coro)
        finally:
            _cancel_pending(loop)
            for closing in (loop.shutdown_asyncgens,):
                if callable(closing):
                    try:
                        loop.run_until_complete(closing())
                    except Exception:  # noqa: BLE001 - 收尾失败不覆盖退出结果
                        pass
            shutdown_default = getattr(loop, "shutdown_default_executor", None)
            if callable(shutdown_default):
                try:
                    loop.run_until_complete(shutdown_default())
                except Exception:  # noqa: BLE001 - 线程池里已经是别人在退
                    pass
    finally:
        asyncio.set_event_loop(None)
        try:
            loop.close()
        except Exception:  # noqa: BLE001 - 已经关了就算了
            pass


def _cancel_pending(loop) -> None:
    """取消循环里还在跑的 task，并给它们一次跑完取消的机会。"""
    try:
        tasks = [task for task in asyncio.all_tasks(loop) if not task.done()]
    except RuntimeError:
        return
    if not tasks:
        return
    for task in tasks:
        task.cancel()
    try:
        loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
    except Exception:  # noqa: BLE001 - 收尾阶段不允许再抛
        pass


def _harden_proactor_transports() -> None:
    """补上 3.10 proactor 收尾里的一处漏收（Windows 10054 刷屏的根因）。

    `_ProactorBasePipeTransport._call_connection_lost` 的 finally 是：

        if hasattr(self._sock, 'shutdown') and self._sock.fileno() != -1:
            self._sock.shutdown(socket.SHUT_RDWR)   # ← 对端已 RST 时抛 10054
        self._sock.close()
        ...
        server._detach()
        self._called_connection_lost = True

    对端强制断开时 shutdown() 抛 ConnectionResetError，后面三行全部被跳过：
    套接字不 close（fd 泄漏）、asyncio server 不 detach、`_called_connection_lost`
    一直是 False。表现为每次断连刷一条

        Exception in callback ... _call_connection_lost(None)

    并且积压的连接让 uvicorn 关停时一直等不到"连接都关完了"。这里把异常吃掉
    并把剩下的收尾补完。
    """
    if os.name != "nt":
        return
    try:
        from asyncio import proactor_events
    except Exception:  # noqa: BLE001 - 非 proactor 实现
        return
    cls = getattr(proactor_events, "_ProactorBasePipeTransport", None)
    if cls is None or getattr(cls, "_wb_hardened", False):
        return
    original = cls._call_connection_lost

    def _call_connection_lost(self, exc):
        try:
            original(self, exc)
        except (ConnectionResetError, ConnectionAbortedError, OSError):
            # 收尾容错：写到这里说明 shutdown() 失败，把剩下的自己收干净。
            try:
                sock = getattr(self, "_sock", None)
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self._sock = None
            except Exception:  # noqa: BLE001
                pass
            server = getattr(self, "_server", None)
            if server is not None:
                try:
                    server._detach()
                except Exception:  # noqa: BLE001
                    pass
                self._server = None
            self._called_connection_lost = True
            self._closing = True

    _call_connection_lost._wb_wrapped = True
    cls._call_connection_lost = _call_connection_lost
    cls._wb_hardened = True


def _harden_accept_loop() -> None:
    """让监听套接字扛住"accept 完成前客户端就 RST"（Windows 上真会打死服务）。

    CPython 3.10 `BaseProactorEventLoop._start_serving` 里的 accept 循环是：

        try:
            conn, addr = f.result()        # ← 客户端 RST 时抛 OSError(64)
            ...建 transport...
            f = self._proactor.accept(sock)
        except OSError:
            if sock.fileno() != -1:
                self.call_exception_handler(...)
                sock.close()               # ← 把**监听套接字**关了，还不再挂 accept

    也就是说，一个连上来就断的客户端（扫描器、反代的健康探测、被掐断的
    客户端）会让服务"进程还在、端口不再接受连接"：健康检查连不上，控制台
    看着还在运行，重启也换不回来 —— 这就是现场那种"没有任何服务在听，
    但登记说它在跑"的局面之一。

    这里用同签名实现替换：OSError 只降级成日志 + 重新挂 accept，监听套接字
    只在循环关闭或套接字真的没了的时候才关。
    """
    if os.name != "nt":
        return
    try:
        from asyncio import exceptions as asyncio_exceptions
        from asyncio import proactor_events
    except Exception:  # noqa: BLE001 - 非 proactor 实现
        return
    loop_cls = getattr(proactor_events, "BaseProactorEventLoop", None)
    if loop_cls is None or getattr(loop_cls, "_wb_accept_hardened", False):
        return
    if not hasattr(loop_cls, "_start_serving"):
        return

    def _start_serving(self, protocol_factory, sock, sslcontext=None, server=None,
                       backlog=100, ssl_handshake_timeout=None,
                       ssl_shutdown_timeout=None):
        def loop(f=None):
            try:
                if f is not None:
                    conn, addr = f.result()
                    if self.is_closed():
                        try:
                            conn.close()
                        except Exception:  # noqa: BLE001
                            pass
                        return
                    protocol = protocol_factory()
                    if sslcontext is not None:
                        # `ssl_shutdown_timeout` 是 3.11 才加进
                        # `_make_ssl_transport` 的：3.10 传了会 TypeError。所以只在
                        # 上游真给了值（3.11+ 的 `Server._start_serving` 才会传）时才带上，
                        # 3.10 保持原样，两代都能起 TLS。
                        ssl_kwargs = {"ssl_handshake_timeout": ssl_handshake_timeout}
                        if ssl_shutdown_timeout is not None:
                            ssl_kwargs["ssl_shutdown_timeout"] = ssl_shutdown_timeout
                        self._make_ssl_transport(
                            conn, protocol, sslcontext, server_side=True,
                            extra={"peername": addr}, server=server, **ssl_kwargs)
                    else:
                        self._make_socket_transport(
                            conn, protocol, extra={"peername": addr}, server=server)
                if self.is_closed():
                    return
                f = self._proactor.accept(sock)
            except OSError as exc:
                # 关键差异：不再 sock.close()，而是记一笔然后重新挂 accept。
                if self.is_closed() or sock.fileno() == -1:
                    try:
                        sock.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return
                logger.debug("accept 失败，继续监听（%s）", exc)
                try:
                    self.call_soon(loop)
                except RuntimeError:
                    return
                return
            except asyncio_exceptions.CancelledError:
                try:
                    sock.close()
                except Exception:  # noqa: BLE001
                    pass
                return
            self._accept_futures[sock.fileno()] = f
            f.add_done_callback(loop)

        self.call_soon(loop)

    _start_serving._wb_wrapped = True
    loop_cls._start_serving = _start_serving
    loop_cls._wb_accept_hardened = True


def _install_quiet_exception_handler(loop) -> None:
    """吞掉"对端重置"级别的 transport 噪音，其余异常照旧交给默认处理器。

    这些不是运行器的问题：连接被客户端/反代掐断时，proactor 回调里会抛
    ConnectionResetError/ConnectionAbortedError，一条断连一条 traceback，
    真正的错误反而看不见了。
    """
    if loop is None or getattr(loop, "_wb_quiet_handler", False):
        return
    default_handler = loop.get_exception_handler()

    def handler(active_loop, context):
        exc = context.get("exception")
        message = str(context.get("message") or "")
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            logger.debug("忽略断连噪音：%s", message)
            return
        if "connection_lost" in message and isinstance(exc, OSError):
            logger.debug("忽略 transport 收尾噪音：%s", message)
            return
        if ("Accept failed" in message or "accept" in message.lower()) and isinstance(exc, OSError):
            # 监听套接字已经由 _harden_accept_loop 保住，这里只降噪。
            logger.debug("忽略 accept 噪音：%s（%s）", message, exc)
            return
        if default_handler is not None:
            default_handler(active_loop, context)
        else:
            active_loop.default_exception_handler(context)

    loop.set_exception_handler(handler)
    loop._wb_quiet_handler = True


def active_runner() -> "ManagedWorker | None":
    """返回本进程正在运行的运行器（没有则 None）。值不是凭据。"""
    return _ACTIVE


def _default_lifecycle():
    """默认取 admin.lifecycle 的进程单例（任务 1 交付）。"""
    from admin.lifecycle import get_lifecycle

    return get_lifecycle()


@dataclass(eq=False)
class _DrainContext:
    local: control.LocalControl
    lifecycle: object
    instance_id: str | None
    operation_id: str
    epoch: object = None
    token: object = field(default_factory=object)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    valid: bool = True
    rearm: bool = False
    failures: int = 0
    last_failure: tuple[str, type, str] | None = None


class ManagedWorker:
    """持有 uvicorn.Server 的运行器本体。"""

    def __init__(self, app, *, host: str, port: int, lifecycle=None,
                 control_dir: Path | None = None, instance_id: str | None = None,
                 authkey: bytes | None = None, proxy_headers: bool = False,
                 log_level: str = "info", timeout_graceful_shutdown: int | None = None,
                 loop: str = "asyncio", http: str = "h11", ws: str = "none",
                 log_config=None, access_log: bool = False,
                 supervised: bool = False) -> None:
        self.app = app
        self.host = host
        self.port = port
        self.lifecycle = lifecycle
        self.control_dir = Path(control_dir) if control_dir is not None else None
        self.instance_id = instance_id
        self.authkey = bytes(authkey) if authkey else None
        self.supervised = bool(supervised)
        timeout_graceful_shutdown = _graceful_timeout(timeout_graceful_shutdown)
        self.config = uvicorn.Config(
            app, host=host, port=port, loop=loop, http=http, ws=ws, lifespan="on",
            proxy_headers=proxy_headers, log_level=log_level, log_config=log_config,
            access_log=access_log, timeout_graceful_shutdown=timeout_graceful_shutdown,
        )
        # 显式持有：注册、监控、封口、should_exit 都由本运行器掌握。
        self.server = uvicorn.Server(self.config)
        self.local: control.LocalControl | None = None
        self.control_server: control.WorkerControlServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._exit_action: str | None = None
        self._stop_requested = False
        #: 每次受理独有上下文；同字符串的后续操作也不能沿用旧观察结果。
        self._drain_context: _DrainContext | None = None
        self._drain_tasks: set[asyncio.Task] = set()
        self._watching_op: str | None = None
        self._watch_task: asyncio.Task | None = None
        self.drained = False
        #: 停止排空的兜底定时器（loop.call_later 句柄，None 表示没挂）。
        self._stop_watchdog = None
        #: 排空进度日志的定时器句柄。
        self._progress_handle = None
        #: 本次排空开始的时刻，只用于日志里的"已等待 N 秒"。
        self._drain_started = 0.0

    # -- 公开信息 -----------------------------------------------------------
    @property
    def instance(self) -> str | None:
        return self.instance_id

    @property
    def planned_restart(self) -> bool:
        return self._exit_action in control.PLANNED_ACTIONS

    # -- 运行 ---------------------------------------------------------------
    def run(self) -> int:
        """同步入口：在独立事件循环里跑完 Uvicorn，然后返回退出码。"""
        global _ACTIVE
        _ACTIVE = self
        try:
            return _run_with_loop_factory(
                self.serve(), self.config.get_loop_factory())
        except SystemExit as exc:
            code = exc.code
            logger.info("Uvicorn 以 SystemExit(%r) 结束", code)
            return code if isinstance(code, int) else EXIT_FAILURE
        except KeyboardInterrupt:  # 处理器还没装好就被 Ctrl+C：仍算正常停止
            return EXIT_OK
        except Exception:
            logger.exception("运行器异常退出")
            return EXIT_FAILURE
        finally:
            _ACTIVE = None

    async def serve(self) -> int:
        global _ACTIVE
        _ACTIVE = self
        self._loop = asyncio.get_running_loop()
        # 两件事，都是"让退出不再卡住/不再刷屏"的前置：
        # 1) 3.10 的 proactor 收尾在 10054 上会半途而废（fd + 服务器计数都不收）；
        # 2) 断连噪音不该盖住真正的错误。
        _harden_proactor_transports()
        _harden_accept_loop()
        _install_quiet_exception_handler(self._loop)
        lifecycle = self._resolve_lifecycle()
        self.lifecycle = lifecycle
        instance = (self.instance_id or control.read_control_env().instance_id
                    or secrets.token_hex(16))
        self.instance_id = instance
        # 让同一进程里的 app（admin/server.py 的 lifespan）用同一个代号 reset()。
        os.environ[control.INSTANCE_ENV] = instance

        # 让 lifecycle 自己的快照也说真话：容器/无人监督部署 can_restart=False。
        # （GET /api/app/lifecycle 直接读 lifecycle，不经过 LocalControl。）
        set_restart_available = getattr(lifecycle, "set_restart_available", None)
        if callable(set_restart_available):
            try:
                set_restart_available(self.supervised)
            except Exception:  # noqa: BLE001
                logger.exception("设置 can_restart 能力失败（忽略）")

        self.local = control.LocalControl(
            lifecycle, instance_id=instance, can_restart=self.supervised,
            on_sealed=self._on_sealed, on_force=self._on_force, on_resume=self._on_resume,
        )
        self.local.attach_loop(self._loop)
        control.set_local_control(self.local)

        if self.control_dir is not None and self.authkey is not None:
            # 端点必须早于业务：父进程/Web 在首个请求到达时就该能问到状态。
            self.control_server = control.WorkerControlServer(
                self.control_dir, self.authkey, self.local.dispatch)
            self.control_server.start()

        # Uvicorn 在 serve() 内部用 self.handle_exit 安装信号处理器；
        # 换成我们的桥，首次 SIGTERM/SIGINT 只投递"正常停止"，重复回调幂等。
        self.server.handle_exit = self._signal_bridge

        try:
            await self.server.serve()
        finally:
            self._cancel_stop_watchdog()
            self._cancel_progress()
            if self.control_server is not None:
                self.control_server.stop()
                self.control_server = None
            self._retire_drain(self._drain_context)
            tasks = tuple(self._drain_tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            control.clear_local_control(self.local)
        return self._exit_code()

    def _resolve_lifecycle(self):
        if self.lifecycle is not None:
            return self.lifecycle
        try:
            return _default_lifecycle()
        except ImportError as exc:
            raise RuntimeError(
                "缺少 admin.lifecycle（任务 1 的交付）：请显式传入 lifecycle=，"
                "或先实现该模块") from exc

    # -- 封口与排空 ---------------------------------------------------------
    @staticmethod
    def _current_instance(local, lifecycle) -> str | None:
        # Lifecycle 的锁内属性不依赖 snapshot 的观测是否暂时失败。
        # 兼容仅提供 snapshot 的实现，但不把 runner 的外部别名当权威代号。
        instance = getattr(lifecycle, "instance_id", None)
        if instance is None:
            instance = local.current_instance_id()
        return instance if isinstance(instance, str) and instance else None

    def _owns_drain(self, ctx: _DrainContext) -> bool:
        owned = (ctx.valid and self._drain_context is ctx
                and self._drain_context.token is ctx.token
                and self.local is ctx.local and self.lifecycle is ctx.lifecycle
                and ctx.local.lifecycle is ctx.lifecycle)
        if not owned:
            return False
        try:
            generation = getattr(ctx.lifecycle, "_readiness_token", None)
            epoch = generation() if callable(generation) else None
            return (not callable(generation) or epoch is not None) and ctx.epoch == epoch
        except Exception:  # noqa: BLE001 - 无法确认代次时不拥有退出权
            return False

    def _retire_drain(self, ctx: _DrainContext | None) -> None:
        if ctx is None:
            return
        ctx.valid = False
        ctx.rearm = False
        ctx.changed.set()
        self._cancel_progress()
        if ctx.task is not None and not ctx.task.done():
            ctx.task.cancel()
        if self._drain_context is ctx:
            self._drain_context = None
            self._watch_task = None
            self._watching_op = None

    # -- 有界退出 -----------------------------------------------------------
    def _refresh_shutdown_grace(self) -> None:
        """停服前把「等旧连接关闭」的上限刷新成面板里的值。

        为什么不能只读一次：`uvicorn.Config` 是在 `__init__` 里定死的，而面板
        保存的值要到 lifespan startup 才由 `apply_overrides()` 写进 settings ——
        中间隔着整个启动过程。只读一次的话，面板里改 `SHUTDOWN_GRACE` 永远不
        生效（改了没反应，比没有这个开关更糟）。

        uvicorn 是在 shutdown 阶段才读 `config.timeout_graceful_shutdown`，所以
        在置 `should_exit` 之前刷新就够了，且不影响任何在途请求。

        没被面板覆盖时**不动**：命令行 `--timeout-graceful-shutdown` 是更硬的
        约定（父进程/容器可能刻意指定），不该被一个默认值盖掉。
        """
        try:
            from admin.runtime_settings import override_of

            overridden, value = override_of("SHUTDOWN_GRACE")
        except Exception:  # noqa: BLE001 - 读不到就保留原值
            return
        if not overridden:
            return
        try:
            seconds = float(value or 0)
        except (TypeError, ValueError):
            return
        self.config.timeout_graceful_shutdown = int(seconds) if seconds > 0 else None
        logger.warning("停服：等连接关闭上限按面板设置刷新为 %s 秒",
                       int(seconds) if seconds > 0 else "不等待")

    def _begin_shutdown(self, *, force: bool) -> None:
        """统一的收尾入口：静音探针 → 决定等不等连接 → 让 uvicorn 开始关。

        `force=True` 表示"不再等任何连接"（用户第二次按 Ctrl+C、或排空兜底
        到点）：把 `timeout_graceful_shutdown` 直接置 0。

        为什么要在这里 mute 事件循环探针：关停阶段主线程本来就会长时间停在
        `GetQueuedCompletionStatus` 等 IOCP（没有业务事件，只有定时器），
        探针会把它报成「事件循环卡死 13.5 秒」—— 而那时全站正在关闭，这句
        告警只会让人以为又出新故障了。
        """
        try:
            from admin import loop_watch

            loop_watch.mute("shutdown")
        except Exception:  # noqa: BLE001 - 探针静音失败不影响关停
            pass
        self._cancel_stop_watchdog()
        self._cancel_progress()
        if force:
            try:
                self.config.timeout_graceful_shutdown = 0
            except Exception:  # noqa: BLE001
                pass
        else:
            self._refresh_shutdown_grace()
        # 两个开关都要拨：should_exit 让 uvicorn 开始走 shutdown，
        # force_exit 让它不再等"连接都关完"。lifespan 的关闭顺序照旧执行。
        self.server.force_exit = force or bool(getattr(self.server, "force_exit", False))
        self.server.should_exit = True

    def _emergency_exit(self, signum: int) -> None:
        """第二次停止信号：立刻退，不再排空、不再等连接。

        第一次信号是"请你体面地停"（排空、等在途请求收尾）；第二次是"我现在
        就要它停"。通用约定（uvicorn / gunicorn / systemd 的 SIGINT 连按）都
        是这个语义，而原来这里印的是「重复的停止信号已忽略（幂等）」—— 用户
        越急越没用，只能去任务管理器强杀。
        """
        logger.warning("收到第 %d 次停止信号（%s）：立即退出，不再等待在途请求",
                       2, signum)
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._apply_emergency_exit)
        except RuntimeError:
            pass

    def _apply_emergency_exit(self) -> None:
        self.drained = False
        self._retire_drain(self._drain_context)
        if self._exit_action is None:
            self._exit_action = "stop"
        self._begin_shutdown(force=True)
        logger.warning("已强制收尾：不等待在途请求与连接，直接进入关闭流程")

    def _cancel_stop_watchdog(self) -> None:
        handle = self._stop_watchdog
        self._stop_watchdog = None
        if handle is not None:
            try:
                handle.cancel()
            except Exception:  # noqa: BLE001 - 定时器已经随循环收走
                pass

    def _cancel_progress(self) -> None:
        handle = self._progress_handle
        self._progress_handle = None
        if handle is not None:
            try:
                handle.cancel()
            except Exception:  # noqa: BLE001
                pass

    def _arm_stop_watchdog(self, signum: int) -> None:
        """停止被受理之后挂一个有界兜底：排空到点不归零就强制收尾。

        为什么需要它：`_watch_drain` 等的是业务**真实**计数归零，而一个卡死的
        长连接（客户端不读、上游不吐字节）可以让这个等待永不到头 —— 用户只能
        在控制台连按 Ctrl+C，看到"重复的停止信号已忽略"，然后等下去。这里给
        一个看得见、可配置的上限，到点自己收尾，不留一个只能强杀的进程。
        """
        if self._stop_watchdog is not None:
            return
        timeout = _tuning("STOP_WATCHDOG", STOP_WATCHDOG_ENV, DEFAULT_STOP_WATCHDOG)
        if timeout <= 0:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            self._stop_watchdog = loop.call_later(
                timeout, self._stop_watchdog_fire, signum)
        except RuntimeError:
            self._stop_watchdog = None

    def _stop_watchdog_fire(self, signum: int) -> None:
        self._stop_watchdog = None
        if not self._stop_requested:
            return
        try:
            timeout = _tuning("STOP_WATCHDOG", STOP_WATCHDOG_ENV, DEFAULT_STOP_WATCHDOG)
        except Exception:  # noqa: BLE001 - 日志字段都取不到也要能退
            timeout = DEFAULT_STOP_WATCHDOG
        snapshot = {}
        try:
            if self.local is not None:
                snapshot = self.local.snapshot() or {}
        except Exception:  # noqa: BLE001 - 只是日志字段
            snapshot = {}
        logger.warning(
            "停止已等待 %.1f 秒仍未归零（剩余 %s 个请求、%s 个后台任务，"
            "operation_id=%s，信号 %s）：强制收尾，不再等下去",
            timeout,
            snapshot.get("active_requests"), snapshot.get("active_jobs"),
            snapshot.get("operation_id"), signum)
        self.drained = False
        self._begin_shutdown(force=True)

    def _arm_progress(self, ctx: _DrainContext) -> None:
        """排空期间定期打一行"还在等什么"，避免控制台静默几十秒。"""
        if self._progress_handle is not None:
            return
        interval = _tuning("DRAIN_PROGRESS", DRAIN_PROGRESS_ENV, DEFAULT_DRAIN_PROGRESS)
        if interval <= 0:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        def tick():
            self._progress_handle = None
            if not self._owns_drain(ctx):
                return
            snapshot = {}
            try:
                snapshot = ctx.lifecycle.snapshot() or {}
            except Exception:  # noqa: BLE001 - 日志字段
                snapshot = {}
            logger.warning(
                "仍在排空：剩余 %s 个请求、%s 个后台任务（阶段 %s，已等待 %.0f 秒，"
                "operation_id=%s）",
                snapshot.get("active_requests"), snapshot.get("active_jobs"),
                snapshot.get("phase"),
                max(0.0, time.monotonic() - self._drain_started),
                snapshot.get("operation_id"))
            try:
                self._progress_handle = loop.call_later(interval, tick)
            except RuntimeError:
                self._progress_handle = None

        try:
            self._progress_handle = loop.call_later(interval, tick)
        except RuntimeError:
            self._progress_handle = None

    def _ensure_drain_task(self, ctx: _DrainContext) -> None:
        if not self._owns_drain(ctx):
            return
        task = ctx.task
        if task is not None and not task.done():
            # 若此任务正处理取消，callback 的意图须保留到其子 waiter 收净。
            ctx.rearm = True
            return
        ctx.rearm = False
        task = asyncio.ensure_future(self._watch_drain(ctx))
        ctx.task = task
        self._watch_task = task
        self._drain_tasks.add(task)
        task.add_done_callback(lambda finished: self._drain_finished(ctx, finished))

    def _drain_finished(self, ctx: _DrainContext, task: asyncio.Task) -> None:
        self._drain_tasks.discard(task)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.error("排空观察任务异常结束，未授权停服",
                             exc_info=(type(error), error, error.__traceback__))
        if ctx.task is task and self._owns_drain(ctx):
            self._watch_task = None
            if task.cancelled() and ctx.rearm:
                self._ensure_drain_task(ctx)

    def _arm_drain(self, operation_id: str, instance_id: str | None):
        local, lifecycle = self.local, self.lifecycle
        if (local is None or lifecycle is None or local.lifecycle is not lifecycle
                or local.operation_id() != operation_id):
            return None
        try:
            generation = getattr(lifecycle, "_readiness_token", None)
            epoch = generation() if callable(generation) else None
            if callable(generation) and epoch is None:
                raise RuntimeError("排空代次未知")
        except Exception:  # noqa: BLE001
            self._retire_drain(self._drain_context)
            logger.exception("受理排空时未能确认代次，保持封口")
            return None
        ctx = self._drain_context
        if not (ctx is not None and self._owns_drain(ctx)
                and ctx.operation_id == operation_id and ctx.instance_id == instance_id):
            self._retire_drain(ctx)
            ctx = _DrainContext(local, lifecycle, instance_id, operation_id, epoch=epoch)
            self._drain_context = ctx
            self._watching_op = operation_id
            self.drained = False
            self._drain_started = time.monotonic()
            self._arm_progress(ctx)
        ctx.changed.set()
        self._ensure_drain_task(ctx)
        return ctx

    def _on_sealed(self, action: str, operation_id: str, source: str) -> None:
        """受理成功（已封口）：在同一个事件循环里开始观察排空。"""
        local, lifecycle = self.local, self.lifecycle
        if local is None or local.effective_action() != action:
            return
        try:
            instance = self._current_instance(local, lifecycle)
        except Exception:  # noqa: BLE001 - 无身份只可保持观察，不能授权退出
            logger.exception("受理排空时未能确认代号，保持封口")
            instance = None
        if self._arm_drain(operation_id, instance) is None:
            return
        self._exit_action = action
        logger.warning("已受理排空动作 action=%s operation_id=%s source=%s",
                       action, operation_id, source)

    def _drain_state(self, ctx: _DrainContext):
        if not self._owns_drain(ctx) or ctx.local.operation_id() != ctx.operation_id:
            return None
        if ctx.instance_id is None:
            raise RuntimeError("排空代号未知")
        if self._current_instance(ctx.local, ctx.lifecycle) != ctx.instance_id:
            return None
        snapshot = ctx.lifecycle.snapshot()
        if not isinstance(snapshot, dict):
            raise RuntimeError("排空快照不可判别")
        if (snapshot.get("instance_id") != ctx.instance_id
                or snapshot.get("operation_id") != ctx.operation_id):
            raise RuntimeError("排空快照身份不可确认")
        action = ctx.local.effective_action()
        if action not in ("upgrade_hold", "stop", "restart", "update"):
            raise RuntimeError("排空动作不可判别")
        if (snapshot.get("action") != action
                and not (snapshot.get("action") == "upgrade_hold" and action == "stop")):
            raise RuntimeError("排空动作不一致")
        if (snapshot.get("phase") not in ("draining", "stopping")
                or (action == "upgrade_hold" and snapshot.get("phase") != "draining")):
            raise RuntimeError("排空阶段不可判别")
        return action, snapshot

    @staticmethod
    def _require_zero(snapshot) -> None:
        values = (snapshot.get("active_requests"), snapshot.get("active_jobs"))
        if not all(type(value) is int and value == 0 for value in values):
            raise RuntimeError("排空计数尚未确认双零")

    async def _wait_drain_or_change(self, ctx: _DrainContext, awaitable) -> bool:
        waiter = asyncio.ensure_future(awaitable)
        changed = asyncio.ensure_future(ctx.changed.wait())
        try:
            done, _ = await asyncio.wait((waiter, changed),
                                         return_when=asyncio.FIRST_COMPLETED)
            if changed in done:
                return False
            await waiter
            return True
        finally:
            for child in (waiter, changed):
                if not child.done():
                    child.cancel()
            await asyncio.gather(waiter, changed, return_exceptions=True)

    def _drain_deadline(self, action: str | None, operation_id: str = ""):
        """这一轮排空最多等多久；`None` 表示不限（只有 upgrade_hold 配得上）。

        为什么用户主动停/重启要设上限：等的是业务**真实**归零，而一个长任务
        （实测是星驰奖励启动补跑，47 个账号逐个打上游）能让这个等待跑满一分钟
        以上 —— 用户在控制台看到的只有"正在排空 · 已等待 55 秒"，没有任何
        可以做的事。到点如实记录"仍未归零 + 谁没还租约"，然后照常走 lifespan
        收尾，不谎报已排空。

        信号停止（Ctrl+C / SIGTERM）用**更短**的上限：那是用户当下就要它停，
        和在后台点的 --stop 不是同一种耐心。连按第二次会走 `_emergency_exit`，
        直接不等。

        预排空（upgrade_hold）不设上限：它不是"要退出"，而是"等这一轮做完再
        换代码"，等得起，也不该被一个超时提前腰斩。
        """
        if action == "upgrade_hold":
            return None
        if str(operation_id or "").startswith("signal-"):
            seconds = _tuning("SIGNAL_DRAIN_TIMEOUT", SIGNAL_DRAIN_ENV,
                              DEFAULT_SIGNAL_DRAIN)
        else:
            seconds = _tuning("SHUTDOWN_DRAIN_TIMEOUT",
                              "ADMIN_SHUTDOWN_DRAIN_TIMEOUT",
                              DEFAULT_DRAIN_TIMEOUT)
        if seconds <= 0:
            return None
        return time.monotonic() + seconds

    @staticmethod
    def _describe_leases(lifecycle) -> str:
        """把未释放的租约摊开：种类 + 短 id。日志里没有这行就查不出是谁。"""
        try:
            leases = lifecycle.active_leases()
        except Exception:  # noqa: BLE001 - 诊断取不到不能影响收尾
            return "（租约明细不可用）"
        if not leases:
            return "（已无未释放租约）"
        counts: dict[str, int] = {}
        for item in leases:
            counts[item["kind"]] = counts.get(item["kind"], 0) + 1
        detail = "、".join("%s×%d" % (kind, count) for kind, count in sorted(counts.items()))
        ids = "、".join("%s:%s" % (item["kind"], item["id"]) for item in leases[:6])
        return "%s（%s）" % (detail, ids)

    async def _wait_empty_bounded(self, ctx: _DrainContext, deadline):
        """等归零，但不超过 deadline；超时抛 `asyncio.TimeoutError`。"""
        if deadline is None:
            return await self._wait_drain_or_change(ctx, ctx.lifecycle.wait_empty())
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError
        return await self._wait_drain_or_change(
            ctx, asyncio.wait_for(ctx.lifecycle.wait_empty(), remaining))

    async def _watch_drain(self, ctx: _DrainContext) -> None:
        """wait 成功和当前严格零缺一不可；故障保持封口并允许后续控制唤醒。"""
        deadline = None
        while self._owns_drain(ctx):
            # 先清通知，再读取当前状态，避免吞掉读状态之后到达的 commit/force。
            ctx.changed.clear()
            stage = "snapshot"
            try:
                if self._drain_state(ctx) is None:
                    return
                action = ctx.local.effective_action()
                if deadline is None and action != "upgrade_hold":
                    deadline = self._drain_deadline(action, ctx.operation_id)
                stage = "wait_empty"
                try:
                    complete = await self._wait_empty_bounded(ctx, deadline)
                except asyncio.TimeoutError:
                    # 到点了还没归零：如实记录，然后照常收尾。
                    state = self._drain_state(ctx)
                    self.drained = False
                    if state is not None:
                        logger.warning(
                            "排空超时：%s 秒内未归零（剩余 %s 个请求、%s 个后台任务），"
                            "不再等待，按当前状态收尾。未释放的租约：%s",
                            _tuning("SHUTDOWN_DRAIN_TIMEOUT",
                                    "ADMIN_SHUTDOWN_DRAIN_TIMEOUT", DEFAULT_DRAIN_TIMEOUT),
                            state[1].get("active_requests"), state[1].get("active_jobs"),
                            self._describe_leases(ctx.lifecycle))
                        self._exit_action = state[0]
                        self._refresh_shutdown_grace()
                        self.server.should_exit = True
                    else:
                        logger.warning("排空超时且状态不可判别，按当前动作收尾：%s",
                                       self._describe_leases(ctx.lifecycle))
                        self.server.should_exit = True
                    return
                state = self._drain_state(ctx)
                if state is None:
                    return
                if not complete:
                    continue
                stage = "snapshot"
                action, snapshot = state
                self._require_zero(snapshot)
                self.drained = True
                if action == "upgrade_hold":
                    ctx.failures = 0
                    ctx.last_failure = None
                    # 不使用 LocalControl 跨操作共享的 committed/resumed Event。
                    await ctx.changed.wait()
                    continue
                # 最终动作/身份/计数均来自当前上下文，才允许进入原 stopping 顺序。
                state = self._drain_state(ctx)
                if state is None:
                    return
                self._require_zero(state[1])
                if state[0] not in ("stop", "restart", "update"):
                    continue
                mark_stopping = getattr(ctx.lifecycle, "mark_stopping", None)
                if callable(mark_stopping):
                    try:
                        mark_stopping()
                    except Exception:  # noqa: BLE001 - 保留阶段标记的兼容行为
                        logger.exception("mark_stopping 失败（忽略）")
                state = self._drain_state(ctx)
                if state is None:
                    return
                self._require_zero(state[1])
                stage = "response_gate"
                complete = await self._wait_drain_or_change(ctx, ctx.local.wait_response_gate())
                state = self._drain_state(ctx)
                if state is None:
                    return
                if not complete:
                    continue
                stage = "snapshot"
                action, snapshot = state
                self._require_zero(snapshot)
                if action not in ("stop", "restart", "update"):
                    continue
                self._exit_action = action
                # 真正要退了：把面板里的关停上限刷新进来（详见该方法注释）。
                self._refresh_shutdown_grace()
                self.server.should_exit = True
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 观测失败不是停服授权
                if not self._owns_drain(ctx):
                    return
                self.drained = False
                failure = (stage, type(exc), str(exc))
                if ctx.last_failure != failure:
                    logger.warning("排空观测失败，尚未确认归零（%s）；保持封口并重试",
                                   stage, exc_info=True)
                    ctx.last_failure = failure
                delay = (0.5, 1.0, 2.0, 5.0)[min(ctx.failures, 3)]
                ctx.failures += 1
                await self._wait_drain_or_change(ctx, asyncio.sleep(delay))

    def _on_force(self, operation_id: str, instance_id: str, first: bool) -> None:
        local, lifecycle = self.local, self.lifecycle
        if local is None or local.operation_id() != operation_id:
            return
        try:
            current = self._current_instance(local, lifecycle)
        except Exception:  # noqa: BLE001
            logger.exception("强制取消回调未能确认当前代，保持封口")
            return
        if current is None or instance_id != current:
            return
        # F0：保留取消意图并唤醒/确保观察者，不绕过零证明，不隐式提交 hold。
        self._arm_drain(operation_id, current)
        logger.warning("受理强制取消意图，仍需确认排空 operation_id=%s instance_id=%s first=%s",
                       operation_id, instance_id, first)

    def _on_resume(self, operation_id: str, instance_id: str) -> None:
        ctx = self._drain_context
        if ctx is None or not self._owns_drain(ctx) or ctx.operation_id != operation_id:
            return
        try:
            current = self._current_instance(ctx.local, ctx.lifecycle)
        except Exception:  # noqa: BLE001
            logger.exception("撤销回调未能确认当前代，等待观察者重验")
            return
        if (current != ctx.instance_id
                or (instance_id or current) not in (current, ctx.local.instance_id)):
            return
        self._retire_drain(ctx)
        self.drained = False
        self._exit_action = None
        logger.warning("预排空已撤销 operation_id=%s instance_id=%s",
                       operation_id, instance_id)

    # -- 信号 ---------------------------------------------------------------
    def _signal_bridge(self, signum: int, frame) -> None:
        """uvicorn 会把本函数装成 SIGTERM/SIGINT 处理器（见 Server.capture_signals）。

        只做两件事：记下"用户要停"，把真正的处理投递到事件循环。重复回调
        （连按两次 Ctrl+C、父进程重复发信号）保持幂等：绝不置 force_exit。
        """
        self._request_stop(signum)

    def _request_stop(self, signum: int) -> None:
        if self._stop_requested:
            # 第二次：用户已经等不下去了。原来这里打的是"重复信号已忽略（幂等）"，
            # 结果是越急越没用 —— 只能去任务管理器强杀。改成立刻退。
            self._emergency_exit(signum)
            return
        self._stop_requested = True
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._schedule_stop_intent, signum)
        except RuntimeError:
            pass

    def _schedule_stop_intent(self, signum: int) -> None:
        asyncio.ensure_future(self._stop_intent(signum))

    async def _stop_intent(self, signum: int) -> None:
        local = self.local
        if local is None:
            self._stop_requested = False
            return
        snapshot = local.snapshot()
        if snapshot.get("operation_id"):
            # 先到先得：已受理的操作（例如 Web 重启）不被信号改成 stop。
            logger.info("已有进行中的操作 %s，信号 stop 不覆盖", snapshot.get("operation_id"))
            return
        receipt = local.begin("stop", "signal-" + secrets.token_hex(8), None, source="signal")
        if not receipt.get("ok"):
            logger.warning("信号 stop 未获受理：%s", receipt.get("reason"))
            # 没有受理任何操作才允许下一次人工信号重试；不自动强退或循环重试。
            if not local.snapshot().get("operation_id"):
                self._stop_requested = False
            return
        # 受理了才挂兜底：排空到点不归零就自己收尾，别让人只能强杀进程。
        self._arm_stop_watchdog(signum)

    # -- 退出码 -------------------------------------------------------------
    def _exit_code(self) -> int:
        if self._exit_action in control.PLANNED_ACTIONS:
            return EXIT_PLANNED_RESTART
        return EXIT_OK


def serve(app, *, host: str, port: int, lifecycle=None, control_dir: Path | None = None,
          instance_id: str | None = None, proxy_headers: bool = False,
          log_level: str = "info", timeout_graceful_shutdown: int | None = None,
          loop: str = "asyncio", http: str = "h11", ws: str = "none",
          log_config=None, access_log: bool = False, authkey: bytes | None = None,
          supervised: bool | None = None) -> int:
    """跑一代 worker，返回退出码（契约第 4 节）。

    control_dir / authkey / instance_id / supervised 缺省时从进程环境读取
    （父进程用 lifecycle_control.prepare_control_secrets() 准备）。
    """
    env = control.read_control_env()
    if control_dir is None:
        control_dir = env.control_dir
    if authkey is None:
        authkey = env.authkey
    if supervised is None:
        supervised = env.supervised
    runner = ManagedWorker(
        app, host=host, port=port, lifecycle=lifecycle, control_dir=control_dir,
        instance_id=instance_id, authkey=authkey, proxy_headers=proxy_headers,
        log_level=log_level, timeout_graceful_shutdown=timeout_graceful_shutdown,
        loop=loop, http=http, ws=ws, log_config=log_config, access_log=access_log,
        supervised=supervised,
    )
    return runner.run()


def _load_app(target: str):
    """加载 "module:attribute" 形式的 ASGI 应用。"""
    module_name, _, attribute = target.partition(":")
    if not module_name or not attribute:
        raise SystemExit(f"--app 必须写成 module:attribute，收到 {target!r}")
    module = importlib.import_module(module_name)
    try:
        return getattr(module, attribute)
    except AttributeError as exc:
        raise SystemExit(f"{module_name} 里没有 {attribute}") from exc


def main(argv: list[str] | None = None) -> int:
    """CLI：供容器 / 脚本在不带父进程监督器时启动单 worker。

        python -m admin.managed_worker --host H --port P [--app admin.server:app]
            [--control-dir DIR] [--proxy-headers] [--log-level info]
            [--timeout-graceful-shutdown N]
    """
    parser = argparse.ArgumentParser(
        prog="python -m admin.managed_worker",
        description="单 worker 运行器：封口 -> 排空 -> 停服 -> 退出码",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--app", default="admin.server:app")
    parser.add_argument("--control-dir", default=None,
                        help="私有控制目录（默认按端口与实例派生）")
    parser.add_argument("--instance-id", default=None)
    parser.add_argument("--proxy-headers", action="store_true")
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--timeout-graceful-shutdown", type=int, default=None)
    parser.add_argument("--no-control", action="store_true",
                        help="不建控制端点（容器里由平台替换进程时）")
    args = parser.parse_args(argv)

    if not args.no_control and not control.read_control_env().enabled:
        instance = args.instance_id or secrets.token_hex(16)
        args.instance_id = instance
        directory = (Path(args.control_dir) if args.control_dir else
                     control.default_control_dir("%s-%s" % (args.port, instance[:8])))
        # 自己跑没有人会拉起下一代：standalone 的 can_restart 必须是 False，
        # 由平台（容器/systemd）替换进程。
        os.environ.update(control.prepare_control_secrets(
            directory, instance_id=instance, supervised=False))

    app = _load_app(args.app)
    return serve(
        app, host=args.host, port=args.port, proxy_headers=args.proxy_headers,
        log_level=args.log_level, timeout_graceful_shutdown=args.timeout_graceful_shutdown,
        # CLI 保持原来 "uvicorn admin.server:app ..." 入口的默认：loop/http/ws
        # 交给 Uvicorn 自动选择，访问日志照旧打开。
        loop="auto", http="auto", ws="auto",
        log_config=uvicorn.config.LOGGING_CONFIG, access_log=True,
    )


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    sys.exit(main())
