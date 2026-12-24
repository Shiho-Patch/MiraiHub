#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""main.py — 一键拉起 MiraiHub（单端口单进程部署）。

本项目对外只暴露「一个端口」即可：
  - 管理后台前端（index.html）与后端 API：http://127.0.0.1:8790/admin
  - 对外共享的托管网关（带 Key 校验 / 配额 / 用量记账）：http://127.0.0.1:8790/v1/chat/completions、/v1/models
  - 内嵌的独立网关 converter（本机桌面登录态直连，额外支持 /v1/responses、/v1/messages、/v1/balance）：
        http://127.0.0.1:8790/v1 (多平台网关)

（若你确实需要独立运行 converter 在 8787，直接 `python converter.py --desensitize` 即可，与本脚本互不冲突。）

子进程输出实时 tee 到控制台 + logs/ 日志；Ctrl+C / 关闭终端优雅关闭。

用法:
  python main.py                  # 默认：让服务跑到最新（有实例就换代，没有就拉起）。
                                  # 在终端里敲时是**前台常驻**：worker 日志实时显示在
                                  # 这个窗口，Ctrl+C 停止（先排空在途请求）。
                                  # .env / 代码改动用它就生效。
  python main.py --detach         # 同上，但后台拉起、等到就绪就还回命令行（不占窗口）
  python main.py --logs           # 不启动不重启，只在本窗口跟随 logs\admin.log
  python main.py --serve          # 前台常驻启动（守护脚本 / systemd 用；手动调试看日志）
  python main.py --port 8790
  python main.py --host 127.0.0.1
  python main.py --status         # 查看本部署所有者状态（加 --json 供脚本解析）
  python main.py --stop           # 停止本部署：先排空在途请求，不强杀
  python main.py --restart        # 与默认等价（兼容旧脚本，可不用写）
  python main.py --force          # 启动时强制接管端口（会中断在途工作）

进程角色:
  本脚本是"进程所有者/监督器"：用 python -m admin.managed_worker 启动**一个**
  worker，登记自己的 pid、启动身份、工作目录、端口、仅本机控制端点与本代信息，
  再按 worker 的真实退出码决定要不要开下一代（计划重启 75 不退避，其它码沿用
  原崩溃退避）。信号处理器只记录意图，真正的关闭与清理只由 finalize 做一次。

端口占用处理:
  默认模式**不会**结束任何进程：已有活的所有者时请求它正常换代（旧代排空退出后
  才开新一代），并以新代就绪为返回条件。所有者被杀而孩子还活着时，
  只要它支持控制协议，就先请求它正常排空、确认端口释放再接管；没有协议或归属
  不清的旧实例一律保留，并打印手动处置方式。只有显式 --force 才结束占用者。

环境变量（可选，覆盖默认；部署务必设置）:
  ADMIN_PORT / ADMIN_HOST
  ADMIN_JWT_SECRET  : 生产务必覆盖为 >=32 字节随机串（默认是弱密钥，会报警）
  ADMIN_USERNAME / ADMIN_PASSWORD     : 后台登录凭据（**必填**，无默认值；未配置则登录 503）
  CONVERTER_DESENSITIZE / CONVERTER_LOG : 内嵌网关的脱敏开关与日志路径
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import secrets
import signal
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable  # 用运行本脚本的同一个解释器（venv / 系统都可）
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)


def _install_console_utf8() -> None:
    """把本进程的控制台与标准流统一到 UTF-8（Windows 必做）。

    现场症状：Windows 控制台默认 CP936。子进程（supervisor / worker）把日志写进
    `logs\\service.out.log` 时用的是**本地编码**，而本进程按 UTF-8 读回来转发到
    当前窗口 —— 中文整段变成 `���˿ڷ��������У�` 这种乱码，关键启动日志根本
    没法看。这里两头一起治：

    1. 控制台输出码页切到 65001（本进程打印的中文才不会被 CP936 吞掉）；
    2. `sys.stdout/stderr` 重新绑定为 UTF-8（写文件/管道时字节一致）。

    子进程那一半由 `_child_env()` 注入 `PYTHONIOENCODING` / `PYTHONUTF8` 保证。
    全部失败也不能挡住启动，所以整段吞异常。
    """
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.SetConsoleOutputCP(65001)
            kernel32.SetConsoleCP(65001)
        except Exception:  # noqa: BLE001 - 没有控制台 / ctypes 不可用都无所谓
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            reconfigure = getattr(stream, "reconfigure", None)
            if callable(reconfigure):
                reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 只影响显示，不影响启动
            pass


def _install_child_no_window() -> None:
    """本进程没有控制台时，给所有子进程默认加 `CREATE_NO_WINDOW`。

    现场症状：启动时 cmd 黑框一闪一闪。根因是「无控制台的进程再起控制台子进程」
    —— Windows 会给每个子进程（`icacls` / `netstat` / `powershell` / 平台探针）
    分配一个新控制台窗口。`admin/managed_worker.py` 已经给 worker 装了一份同样的
    补丁（`admin/subprocess_quiet.py`），但**监督器自己**（`python main.py --serve`，
    由后台拉起、没有控制台）没装：它导入 `admin.lifecycle_control`，后者在建控制
    目录时会跑 `icacls`，于是每次换代都闪一下。

    这里刻意**不 import admin**（`admin/__init__.py` 会把平台模块树拉进来，而
    启动器必须在依赖自检之前保持零业务依赖），所以自己打一份等价补丁。

    只改缺省值：显式传了 `creationflags` 的调用只是被按位或上标志，行为不变。
    当前进程**有**控制台（人在 cmd 里直接跑）时不装 —— 那时子进程继承控制台，
    本来就不闪，装了反而可能把子进程的调试输出藏起来。
    `WB_CHILD_CONSOLE=1` 可强制不装（需要看子进程窗口时用）。
    """
    if os.name != "nt":
        return
    if os.getenv("WB_CHILD_CONSOLE"):
        return
    flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if not flag:
        return
    try:
        if sys.stdout is not None and sys.stdout.isatty():
            return  # 有控制台：子进程继承，不会新开窗口
    except Exception:  # noqa: BLE001 - 判断不了就按无控制台处理（宁可安静）
        pass

    original_popen = subprocess.Popen
    original_run = subprocess.run
    original_call = subprocess.call

    class _NoWindowPopen(original_popen):  # type: ignore[misc,valid-type]
        """必须是**类**，不能是函数：`asyncio.windows_utils.Popen` 在导入期就写
        `class Popen(subprocess.Popen)`。把它换成函数会直接
        `TypeError: function() argument 'code' must be code, not str` ——
        监督器随后 import uvicorn/asyncio 就崩，表现为「启动即缺依赖」。
        """

        def __init__(self, *args, **kwargs):
            kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | flag
            super().__init__(*args, **kwargs)

    def _with_flag(kwargs: dict) -> dict:
        kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | flag
        return kwargs

    def _run(*args, **kwargs):
        return original_run(*args, **_with_flag(kwargs))

    def _call(*args, **kwargs):
        return original_call(*args, **_with_flag(kwargs))

    subprocess.Popen = _NoWindowPopen  # type: ignore[misc]
    subprocess.run = _run              # type: ignore[assignment]
    subprocess.call = _call            # type: ignore[assignment]


#: 越早越好：`_load_control()` 一旦导入 admin，平台模块与 icacls 就可能起子进程。
_install_console_utf8()
_install_child_no_window()


#: 运行目录覆盖点（多实例 / 回归测试）：登记文件与每代控制端点都放这里下面。
RUN_DIR_ENV = "WB_RUN_DIR"
#: 单 worker 应用目标的覆盖点（回归测试用合成应用；生产不要设置）。
APP_TARGET_ENV = "WB_APP_TARGET"
DEFAULT_APP_TARGET = "admin.server:app"
#: 单 worker 运行器模块（任务 3 的交付）。
WORKER_MODULE = "admin.managed_worker"

#: 退出码：脚本据此区分"已就绪 / 正在切换 / 没有所有者 / 暂时问不到 / 归属不清"。
EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_MISSING_DEPS = 2
EXIT_PORT_FOREIGN = 3
EXIT_BUSY = 4
EXIT_NO_OWNER = 5
EXIT_UNREACHABLE = 6
EXIT_UNMANAGED = 7
EXIT_REFUSED = 8
#: 与 admin/managed_worker.EXIT_PLANNED_RESTART 对齐：受理的计划重启。
PLANNED_RESTART_CODE = 75

REGISTRY_NAME = "owner.json"
GENERATION_NAME = "generation.json"
SUPERVISOR_DIR_NAME = "supervisor"
#: 孩子状态的轮询间隔（只影响快照新鲜度，绝不触发任何进程处置）。
CHILD_POLL_INTERVAL = 0.5
#: 孤儿排空的默认等待上限（秒）：给足时间，到点只放弃接管、不强杀。
ORPHAN_DRAIN_WAIT = 90.0

#: admin.lifecycle_control 延迟到"依赖自检之后"再导入：admin 包的初始化会加载
#: 平台模块，缺依赖时必须在 execv 之前就发现，而不是在 import 期崩掉。
control = None  # type: ignore[assignment]


def _load_control():
    """把 admin.lifecycle_control 绑定到模块级 control（幂等）。"""
    global control
    if control is None:
        from admin import lifecycle_control as module

        control = module
    return control


def _load_dotenv() -> None:
    """尽早把项目根目录的 .env 注入到 os.environ。

    必须在下面的部署安全检查之前执行：此前这些检查读的是「尚未加载 .env」的
    环境，于是即使 .env 里已经配好了 ADMIN_JWT_SECRET / ADMIN_USERNAME /
    ADMIN_PASSWORD，启动时依然会打印「未设置强 ADMIN_JWT_SECRET」「未配置
    ADMIN_USERNAME / ADMIN_PASSWORD」这类**误导性告警**，让人误以为配置丢了。
    （子系统自身会加载 .env，所以这只是虚惊一场，但足够让人排查半天。）
    """
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_file)
        return
    except Exception:
        pass
    # 没装 python-dotenv 时退化为一个极简解析器（够用：KEY=VALUE，忽略注释）
    try:
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass


_load_dotenv()


def _dotenv_snapshot(env_file: Path | None = None) -> dict:
    """把 .env 读成「文件里的最新值」字典（不是进程里那份旧快照）。

    为什么需要它：worker 的环境来自 supervisor 的 os.environ，而 supervisor
    启动时已经 `_load_dotenv()` 过一次，且 python-dotenv 默认**不覆盖**已有
    变量。于是改了 .env 里某个已经存在的键，`--restart` 换代后新 worker 拿到的
    仍是旧值 —— 现场表现就是「重启过了，配置还是没变」。
    这里单独把文件读一遍，只用于给孩子进程，不动 supervisor 自己的 os.environ。
    """
    path = env_file or (ROOT / ".env")
    if not path.is_file():
        return {}
    try:
        from dotenv import dotenv_values

        parsed = dotenv_values(path)
        return {str(k): str(v) for k, v in parsed.items()
                if k and v is not None}
    except Exception:  # noqa: BLE001 - 没装 python-dotenv 就退回极简解析
        pass
    values: dict = {}
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k:
                values[k] = v
    except Exception:  # noqa: BLE001 - 读不到就当没有，用父进程快照兜底
        return {}
    return values


def _child_env(extra: dict | None = None) -> dict:
    """新代 worker 的环境：父进程快照 → .env 最新值 → 本代控制密钥（最后覆盖）。

    顺序不能换：控制密钥必须压过任何同名环境变量，.env 必须压过 supervisor
    启动时的旧快照。返回的是新 dict，调用方改它不会污染本进程。
    """
    env = os.environ.copy()
    env.update(_dotenv_snapshot())
    # 子进程的 stdout/stderr 会被重定向到 logs\*.log（不是控制台），此时 Python 按
    # **本地编码**（CP936）写字节，而父进程按 UTF-8 读回来转发 —— 中文整段乱码。
    # 强制 UTF-8 让「写日志的一方」和「读日志的一方」字节一致。
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def _load_env_sync_module():
    """加载 `admin/env_sync.py` 并注册进 `sys.modules`。

    两个约束让这里不能简写成一句话：

    1. 不能用 `import admin.env_sync` —— 那会执行 `admin/__init__.py`，把整个
       平台模块树拉进来，正好踩在"依赖自检之前"的雷区上（缺依赖时本来应该由
       `_interpreter_with_deps` 先接管）；
    2. `exec_module` 之前**必须**把模块放进 `sys.modules`。`dataclasses` 在
       处理 `field(default_factory=...)` 时会做
       `sys.modules.get(cls.__module__).__dict__`，没注册就是
       `'NoneType' object has no attribute '__dict__'`。
    """
    import importlib.util

    name = "wb_env_sync"
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name, ROOT / "admin" / "env_sync.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("admin/env_sync.py 不可加载")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def _sync_env_sections(dry_run: bool = False) -> list:
    """把 `.env.example` 里带 `# @new` 标记的新增分节补进 `.env`。

    为什么要有这一步：`.env.example` 是模板，存量部署的 `.env` 早就建好了。
    升级之后新加的开关（`WB_SCHEDULER_INPROC`、`ADMIN_SHUTDOWN_DRAIN_TIMEOUT`…）
    在用户的 `.env` 里根本不存在 —— 代码里的 `os.getenv(..., 默认值)` 会兜住
    功能，但用户永远不知道有这个开关存在。这里把缺失的分节**注释形式**追加
    进去：看得见、可取消注释、不会替用户做决定。

    范围只限带 `# @new` 的分节：整份模板比用户 `.env` 多十几节，全搬过去会把
    8KB 的配置灌成 22KB 注释墙，用户第一反应是"你们把我配置改了"。

    `dry_run=True` 只算差异不落盘 —— `--status` 之类不该顺手改人家文件。
    """
    example = ROOT / ".env.example"
    if not example.is_file():
        return []
    try:
        module = _load_env_sync_module()
        result = module.sync_best_effort(ROOT / ".env", example,
                                         label=".env", dry_run=dry_run)
        return list(result.added_sections) if result is not None else []
    except Exception:  # noqa: BLE001 - 补齐失败绝不能挡住启动
        return []


#: 启动前不落盘，只记下"有哪些新增分节等着写"：查状态/停止不该改用户的 .env。
_ENV_PENDING = _sync_env_sections(dry_run=True)

_PRINT_LOCK = threading.Lock()


def _log(msg: str) -> None:
    """安全打印：绝不因为控制台编码问题把整个监督进程搞崩。

    真实事故：Windows 控制台默认 GBK，`print("❌ ...")` 抛
    `UnicodeEncodeError: 'gbk' codec can't encode character '\\u274c'`。
    而 `_log` 是**监督进程**用来报告「子进程已退出」的关键路径 ——
    它一崩，父进程直接退出，uvicorn 子进程变成孤儿：
    端口还在监听，但已经没人管它，表现为**服务无响应且日志不再增长**，
    排查时极难看出真正原因（报错只写在 stderr 里）。

    所以这里显式按 UTF-8 写 stdout，失败再退到「替换不可编码字符」，
    保证日志功能永远不会反过来杀死进程。
    """
    with _PRINT_LOCK:
        try:
            print(msg, flush=True)
        except (BrokenPipeError, OSError):
            # 控制台/管道被对方关掉（守护脚本 -Once 退出、终端关窗口、
            # 宝塔回收子进程的 stdout）时写日志会抛 OSError。这里必须吞掉：
            # 让"打日志"把监督进程本身弄死，比丢一行日志严重得多
            # （表现为服务突然没人管、登记文件留在原地）。
            return
        except UnicodeEncodeError:
            # 退路 1：按 UTF-8 直接写底层 buffer（绕过控制台编码）
            try:
                buf = getattr(sys.stdout, "buffer", None)
                if buf is not None:
                    buf.write((msg + "\n").encode("utf-8", "replace"))
                    buf.flush()
                    return
            except Exception:
                pass
            # 退路 2：替换掉编不了的字符，至少把信息打出来
            try:
                enc = getattr(sys.stdout, "encoding", None) or "utf-8"
                print(msg.encode(enc, "replace").decode(enc, "replace"), flush=True)
            except Exception:
                pass


def _pump(stream, log_path: Path, tag: str) -> None:
    """把子进程输出实时打到控制台并写入日志文件（类 tee，文本模式）。

    ⚠️ **这个函数一旦停止读取，整个服务就会「僵死」** —— 必须永不退出。

    原理：子进程的 stdout 是一根**管道**（PIPE）。管道缓冲区满了以后，
    子进程再写就会**阻塞在 write 上**；而 uvicorn 的 access log 是在
    事件循环里打的，于是「打日志」这一步把事件循环冻住：
    端口还在监听、进程 CPU 归零、**任何请求（连 404 路由）都不再返回**。
    实测就是这样：`admin.log` 停在某一刻不再增长，全站随后无响应。

    原实现把整个 `for` 循环包在一个 `try/except: pass` 里 —— 只要写入
    控制台或日志文件抛一次异常（最典型是 Windows GBK 控制台遇到中文/emoji
    的 `UnicodeEncodeError`），**读取线程直接结束**，管道再没人排空，
    子进程随即卡死。而 `pass` 让这件事连一行痕迹都没留下。

    现在的做法：读循环绝不因为「写失败」而退出 —— 写不进去就丢弃该行，
    继续排空管道。宁可丢日志，也不能让服务僵死。
    """
    lf = None
    try:
        lf = open(log_path, "a", encoding="utf-8")
    except Exception:
        lf = None
    try:
        for raw in iter(stream.readline, ""):
            if not raw:
                break
            # 1) 控制台回显：失败不算事，接着读
            try:
                _log(f"[{tag}] {raw.rstrip()}")
            except Exception:
                pass
            # 2) 落盘：失败也不算事，接着读
            if lf is not None:
                try:
                    lf.write(raw)
                    lf.flush()
                except Exception:
                    try:
                        lf.close()
                    except Exception:
                        pass
                    lf = None       # 之后只排空管道，不再尝试写盘
    finally:
        # 无论如何都要把管道读到 EOF：这是保证子进程不被写阻塞的最后一道保险。
        try:
            for _ in iter(stream.readline, ""):
                pass
        except Exception:
            pass
        if lf is not None:
            try:
                lf.close()
            except Exception:
                pass


# 运行后台所需的核心依赖；当前解释器缺任一即尝试切换到带依赖的虚拟环境。
_REQUIRED_DEPS = ["pymysql", "uvicorn", "fastapi", "redis", "sqlalchemy"]


def _interpreter_with_deps() -> str | None:
    """返回带全部依赖的 python 解释器路径。

    优先用当前解释器；若缺包，则回退到项目内 .venv/venv 或本机 managed venv。
    都找不到返回 None（调用方给出安装提示后退出）。
    """
    try:
        import importlib
        for m in _REQUIRED_DEPS:
            importlib.import_module(m)
        return sys.executable
    except Exception:
        pass
    candidates = [
        ROOT / ".venv" / "Scripts" / "python.exe",
        ROOT / "venv" / "Scripts" / "python.exe",
        ROOT / ".venv" / "bin" / "python",
        ROOT / "venv" / "bin" / "python",
        Path(r"C:\Users\Administrator\.workbuddy\binaries\python\envs\default\Scripts\python.exe"),
    ]
    for c in candidates:
        if not c.exists():
            continue
        try:
            probe_flags: dict = {}
            if os.name == "nt":
                probe_flags["creationflags"] = getattr(
                    subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run(
                [str(c), "-c", "import " + ", ".join(_REQUIRED_DEPS)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                **probe_flags,
            )
            return str(c)
        except Exception:
            continue
    return None


def _local_ipv4_addresses() -> set[str]:
    """本机所有 IPv4 地址（判断 `ADMIN_HOST` 填的是不是本机的一张网卡）。

    与 `admin.env_guard.local_bind_addresses()` 同一套做法，但**在这里重写一份**：
    `main.py` 是启动器，越少 import 业务包越好（`admin.config` 会在导入时读 .env
    并建数据目录，启动器只想做纯字符串判断）。两份实现都只做「枚举本机地址」，
    逻辑短且无状态，不存在两套语义。
    """
    import socket

    addresses: set[str] = {"127.0.0.1"}
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 53))
            addresses.add(probe.getsockname()[0])
        finally:
            probe.close()
    except Exception:  # noqa: BLE001 - 没网也会走到这里
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addresses.add(info[4][0])
    except Exception:  # noqa: BLE001
        pass
    return {item for item in addresses if item and item != "0.0.0.0"}


def _env_flag(name: str) -> bool:
    return (os.getenv(name, "") or "").strip().lower() in ("1", "true", "yes", "on")


def _prod_host_allowed(host: str) -> bool:
    """`APP_ENV=prod` 下这个监听地址能不能用。

    四条合法路径（2026-12-02 补后两条）：

      1. 回环 —— 只有 nginx 反代进来，最紧的形态；
      2. 本机某张网卡的**具体地址**（如 192.168.0.155）—— 局域网直连，
         只在那一张网卡上监听，比 0.0.0.0 窄；
      3. `0.0.0.0` / `::` + `ADMIN_ALLOW_LAN=1` —— 既要本机回环也要内网；
      4. `0.0.0.0` / `::` + `ADMIN_DOCKER_PORTMAP_LOOPBACK=1` —— 容器部署，
         端口只发布到宿主回环（与 `admin.env_guard` 同一判据）。

    原来的实现只认第 1 条，于是「内网要连 /v1」这件事**只能靠把整站改成 dev**
    才能做到 —— 顺带把 app-source（任意目录递归读）/ restore / restart 一起放开。
    这类「要么锁死要么全开」的开关最容易把人逼到全开。
    """
    if host in ("127.0.0.1", "::1", "localhost"):
        return True
    if host in ("0.0.0.0", "::"):
        return _env_flag("ADMIN_ALLOW_LAN") or _env_flag("ADMIN_DOCKER_PORTMAP_LOOPBACK")
    return host in _local_ipv4_addresses()


def _resolve_host_port(args) -> tuple[str, int]:
    """解析监听地址/端口。

    **优先级：显式命令行 > 环境变量(.env) > 默认值。**

    原实现写成 `os.getenv("ADMIN_PORT", str(args.port))` —— 环境变量优先，
    于是 `.env` 里的 `ADMIN_PORT=8790` 会**吞掉** `--port 58634`，
    命令行上写的端口被静默忽略、仍然去起 8790：接管逻辑随即杀掉线上实例。
    实测中这造成过两次线上服务被误停（用 `--port` 起测试实例时）。
    命令行是操作者的**当次明确意图**，必须压过配置文件里的常驻值。
    """
    # **默认监听 `::`（双栈）而不是 `0.0.0.0`**：
    #   `0.0.0.0` 只绑 IPv4，客户端把 `localhost` 解析成 `::1` 时
    #   会报 `error sending request for url (http://127.0.0.1:8790/...)`。
    #   `::` 在 Windows/Linux 上默认双栈，同时接受 IPv4 与 IPv6。
    #   想只绑 IPv4 时显式传 `--host 0.0.0.0` 即可。
    #
    # **生产**：默认只绑 127.0.0.1；要局域网直连就显式声明（见 `_prod_host_allowed`）。
    app_env = (os.getenv("APP_ENV", "dev") or "dev").strip().lower()
    is_prod = app_env == "prod"
    default_host = "127.0.0.1" if is_prod else "::"
    host = args.host if args.host is not None else os.getenv("ADMIN_HOST", default_host)
    if is_prod and not _prod_host_allowed(host):
        raise SystemExit(
            "[main] APP_ENV=prod 时 ADMIN_HOST 不可用（当前 %s）。四种合法写法：\n"
            "  1) 127.0.0.1                    只允许 nginx 反代进来（默认）\n"
            "  2) 192.168.x.x                  只在这张网卡上监听（局域网直连，推荐）\n"
            "  3) 0.0.0.0 + ADMIN_ALLOW_LAN=1  回环 + 内网都要\n"
            "  4) 0.0.0.0 + ADMIN_DOCKER_PORTMAP_LOOPBACK=1  容器部署\n"
            "改 .env 后重启；局域网访问还要放行防火墙端口。" % host)
    if args.port is not None:
        port = int(args.port)
    else:
        port = int(os.getenv("ADMIN_PORT", "8790"))
    return host, port



# ---------------------------------------------------------------------------
# 运行目录 / 所有者登记 / 进程探活（计划任务 6）
#
# 为什么需要这一层：
#   旧实现靠"端口被占 + 命令行像自己人"推导归属，然后 taskkill 掉再接管。
#   那在长请求场景下等于把正在跑的工作连人带连接一起砍掉，而且"监听这个
#   端口"从来不能证明进程归属（端口可以被转发、SO_REUSEADDR、容器映射）。
#   现在改成：所有者自己登记身份与控制地址，控制走仅本机的 IPC，
#   启动/停止都先问所有者状态，只有确认退出才处理下一步。
# ---------------------------------------------------------------------------

def _app_target() -> str:
    """本次要跑的单 worker 应用（默认 admin.server:app）。

    WB_APP_TARGET 是回归测试/临时实例的覆盖点（合成 ASGI 应用）；
    生产、宝塔、桌面都不设它。
    """
    value = (os.getenv(APP_TARGET_ENV) or "").strip()
    return value or DEFAULT_APP_TARGET


def _shutdown_grace_seconds() -> int:
    """关停时允许 uvicorn 等连接关完的秒数（WB_SHUTDOWN_GRACE，默认 10，0=不等）。

    不给上限时 uvicorn 会一直等 `server_state.connections` 清空：一个占着
    keep-alive 不撒手的客户端、或一条没写完的 SSE，会让进程停在"pid 还在、
    端口不听、Ctrl+C 没反应"的中间态。
    """
    raw = (os.getenv("WB_SHUTDOWN_GRACE") or "").strip()
    if not raw:
        return 10
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return 10


def _worker_command(*, host: str, port: int, app_target: str,
                    control_dir: Path | None = None) -> list[str]:
    """构造单 worker 启动命令：任务 3 的 managed runner，不再是 uvicorn 命令行。

    只有运行器知道"封口 → 排空 → 停服 → 退出码"，父进程才能区分
    "受理的计划重启（75）"和"真崩了（其它码）"。关停等连接的秒数也一并显式
    交给它，别让默认值变成无限等待。
    """
    cmd = [PY, "-m", WORKER_MODULE,
           "--host", host, "--port", str(port), "--app", app_target,
           "--log-level", "info",
           "--timeout-graceful-shutdown", str(_shutdown_grace_seconds())]
    if control_dir is not None:
        cmd += ["--control-dir", str(control_dir)]
    return cmd


def _build_admin_cmd(args, *, control_dir: Path | None = None) -> tuple[list[str], int, str]:
    """保留原函数名与返回形状（命令、端口、主机）。

    名字沿用历史（admin 指管理端应用），实际启动的已经是 managed runner。
    """
    host, port = _resolve_host_port(args)
    return _worker_command(host=host, port=port, app_target=_app_target(),
                           control_dir=control_dir), port, host


def _run_base() -> Path:
    """运行目录根：受保护、按"部署 + 端口"分区，供 --stop 找到活的所有者。

    WB_RUN_DIR 是显式覆盖点（多实例 / 回归测试）；默认落在当前用户的
    LOCALAPPDATA（Windows）或 XDG_RUNTIME_DIR（Unix），不写仓库目录。
    """
    override = (os.getenv(RUN_DIR_ENV) or "").strip()
    if override:
        return Path(override)
    if os.name == "nt":
        root = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return root / "MiraiHub" / "run"
    return Path(os.getenv("XDG_RUNTIME_DIR") or "/tmp") / ("miraihub-%d" % os.getuid())


def _deployment_dir(port: int, root: Path = ROOT) -> Path:
    """同一仓库 + 同一端口 → 同一个目录；换端口/换部署互不干扰。"""
    digest = hashlib.sha1(_norm_text(root).encode("utf-8")).hexdigest()[:10]
    return _run_base() / ("deploy-%s-%d" % (digest, int(port)))


def _detach_variants() -> list[int]:
    """脱离当前终端/作业对象的启动标志，按可用性从强到弱。

    为什么需要 BREAKAWAY：Windows Terminal / ConPTY 会把标签页里的进程放进一个
    Job 对象，关标签页或 job 结束时会把整棵树一起收掉。服务是后台常驻的，不能
    被「用户关掉那个 cmd」牵连 —— 反过来，服务换代时的任何清理也不该动到用户的
    终端。CREATE_BREAKAWAY_FROM_JOB 需要作业允许 breakaway，不允许时会直接
    ERROR_ACCESS_DENIED，所以这里给出候选，由调用方逐个试。
    """
    if os.name != "nt":
        return []
    detached = getattr(subprocess, "DETACHED_PROCESS", 0)
    new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
    options = []
    if breakaway:
        options.append(detached | new_group | breakaway)
    options.append(detached | new_group)
    return options


def _spawn_detached(command: list, **kwargs):
    """后台拉起进程：优先脱离 job，失败就退到普通 detached。

    返回 (popen, flags)；全失败时抛最后一个异常，由调用方转成可读日志。
    """
    if os.name != "nt":
        return subprocess.Popen(command, start_new_session=True, **kwargs), 0
    last_error = None
    for flags in _detach_variants():
        try:
            return subprocess.Popen(command, creationflags=flags, **kwargs), flags
        except OSError as exc:
            last_error = exc
            continue
    raise last_error or OSError("could not spawn detached process")


_MUTEX_HANDLE = None


def _acquire_owner_mutex(port: int) -> bool:
    """同部署同端口只允许一个所有者进程（Windows 命名互斥，进程退出即释放）。

    为什么要有它：`--restart` 被反复敲、守护脚本与手动启动撞在一起，都会让
    「同一端口两个所有者」变成可能 —— owner.json 是最后写入者胜出，于是旧的那个
    既不在登记里、又还活着，任务管理器里就排出一列 python。
    互斥在进程级挡住重复启动，不依赖任何文件状态。拿不到锁（非 Windows /
    ctypes 不可用）就退回旧行为，绝不阻止启动。
    """
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        import ctypes

        name = "Global\\MiraiHub-owner-%s" % _deployment_dir(port).name
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateMutexW(None, True, name)
        if not handle:
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _MUTEX_HANDLE = handle
        return True
    except Exception:  # noqa: BLE001 - 拿不到锁不阻止启动
        return True


def _prune_generation_dirs(port: int, keep: int = 10) -> list:
    """回收旧代控制目录：只留最近 keep 代，压住「越开越多」的目录堆积。

    每个 gen-* 目录只放本代的控制密钥与管道名，旧代退出后就没用了；但删不掉是
    正常的（旧进程可能还握着管道文件），所以这里吞掉异常、只报告删掉了哪些。
    """
    removed: list = []
    try:
        base = _deployment_dir(port)
        if not base.is_dir():
            return removed
        gens = [p for p in base.iterdir() if p.is_dir() and p.name.startswith("gen-")]
        if len(gens) <= keep:
            return removed
        gens.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in gens[keep:]:
            try:
                shutil.rmtree(stale, ignore_errors=False)
                removed.append(stale.name)
            except Exception:  # noqa: BLE001 - 还握着就下次再清
                continue
    except Exception:  # noqa: BLE001 - 清理从不影响主流程
        pass
    return removed


def _secure_dir(path: Path) -> Path:
    """建私有目录并尽量收敛权限（Windows ACL / Unix 0700）。

    失败只是少一层加固，不影响功能：绝不因为 ACL 工具不存在就让服务起不来。
    """
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        user = os.getenv("USERNAME") or ""
        if user:
            try:
                subprocess.run(["icacls", str(path), "/inheritance:r",
                                "/grant:r", user + ":(OI)(CI)F"],
                               capture_output=True, timeout=10, check=False,
                               creationflags=getattr(subprocess,
                                                     "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.SubprocessError):
                pass
    else:
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def _atomic_write_json(path: Path, payload: dict) -> None:
    """同目录临时文件 + 原子替换：读者只会看到完整的旧版或完整的新版。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("%s.tmp-%s" % (path.name, secrets.token_hex(6)))
    handle = open(tmp, "w", encoding="utf-8")
    try:
        handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    finally:
        handle.close()
    os.replace(tmp, path)


def _read_json_file(path: Path) -> dict:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _pid_alive(pid: int) -> bool:
    """进程是否还活着（不依赖 psutil；Windows 用内核 API，失败再退 tasklist）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            # 5 = ACCESS_DENIED：进程存在但我们没权限查 → 判活（宁可保守）
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        pass
    out = _run_quiet(["tasklist", "/FI", "PID eq %d" % pid, "/NH"], timeout=10.0)
    return str(pid) in out


def _find_pids_by_marker(marker: str) -> list[int]:
    """按命令行里的标记找进程（恢复"记录里没来得及写 pid"的孤儿）。"""
    marker_norm = _norm_text(marker)
    if not marker_norm:
        return []
    pids: list[int] = []
    me = os.getpid()
    if os.name == "nt":
        out = _run_quiet(["powershell", "-NoProfile", "-NonInteractive",
                          "-Command", _PS_LIST_PROCS], timeout=25.0)
        for line in out.splitlines():
            if "\t" not in line:
                continue
            pid_s, cmd = line.split("\t", 1)
            if marker_norm not in _norm_text(cmd):
                continue
            try:
                pid = int(pid_s.strip())
            except ValueError:
                continue
            if pid != me and pid not in pids:
                pids.append(pid)
        return pids
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            pid = int(name)
            if pid == me or pid in pids:
                continue
            if marker_norm in _norm_text(_cmdline_of(pid)):
                pids.append(pid)
    except Exception:
        pass
    return pids


class OwnerRegistry:
    """所有者登记：谁在跑这个部署、控制地址在哪、现在是第几代。

    文件躺在受保护的运行目录里（0700 / 受限 ACL）：authkey 只出现在这里和
    子进程环境，绝不进日志、HTTP 参数或响应体。写入一律"临时文件 + 原子
    替换"；清理只按"pid + 启动身份"删自己那一份，绝不误删下一代的。
    """

    def __init__(self, port: int, root: Path = ROOT) -> None:
        self.port = int(port)
        self.root = Path(root)
        self.dir = _deployment_dir(self.port, self.root)
        self.path = self.dir / REGISTRY_NAME

    def read(self) -> dict:
        return _read_json_file(self.path)

    def write(self, payload: dict) -> None:
        _secure_dir(self.dir)
        _atomic_write_json(self.path, payload)

    def clear(self, *, owner_pid: int, identity: str) -> bool:
        record = self.read()
        if not record:
            return False
        try:
            recorded_pid = int(record.get("owner_pid") or 0)
        except (TypeError, ValueError):
            recorded_pid = 0
        if recorded_pid != int(owner_pid):
            return False
        if (record.get("owner_identity") or "") != (identity or ""):
            return False
        try:
            self.path.unlink()
        except FileNotFoundError:
            return False
        except OSError:
            return False
        return True


class GenerationRecord:
    """当前这一代的记录：孩子 pid、受保护的 IPC 目录与密钥。

    所有者意外消失（崩溃、被强杀、断电）时孩子可能还活着。下一位启动者据此
    认出这个"支持控制协议的孤儿"，请求它正常排空、确认端口释放后再接管。
    """

    def __init__(self, port: int, root: Path = ROOT) -> None:
        self.port = int(port)
        self.root = Path(root)
        self.dir = _deployment_dir(self.port, self.root)
        self.path = self.dir / GENERATION_NAME

    def read(self) -> dict:
        return _read_json_file(self.path)

    def write(self, payload: dict) -> None:
        _secure_dir(self.dir)
        _atomic_write_json(self.path, payload)

    def clear(self, *, instance_id: str, child_pid) -> bool:
        record = self.read()
        if not record:
            return False
        # 有实例身份时必须匹配；同 PID 或未补 PID 都不能覆盖不同代。
        if isinstance(instance_id, str) and instance_id:
            if record.get("instance_id") != instance_id:
                return False
        elif instance_id is None or instance_id == "":
            recorded_pid = record.get("child_pid")
            if (type(child_pid) is not int or child_pid <= 0
                    or type(recorded_pid) is not int or recorded_pid != child_pid):
                return False
        else:
            return False
        try:
            self.path.unlink()
        except FileNotFoundError:
            return False
        except OSError:
            return False
        return True


def _record_is_ours(record: dict) -> bool:
    """登记是不是本仓库这个部署的（换部署/换机器时不许互相接管）。"""
    root = (record.get("root") or "").strip()
    if not root:
        return True  # 老格式没有 root：后续靠端口与命令行核对
    return _norm_text(root) == _norm_text(ROOT)


def _process_start_time(pid: int):
    """进程创建时间（epoch 秒）；取不到返回 None（绝不据此否定任何东西）。

    为什么要它：pid 会被复用。只靠"pid 还在"判断归属，会在老所有者死掉、pid
    被别的进程拿走时把陌生人当成自己人。创建时间是内核给的、无法伪造的判据。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                creation, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
                ok = kernel32.GetProcessTimes(
                    handle, ctypes.byref(creation), ctypes.byref(exited),
                    ctypes.byref(kernel), ctypes.byref(user))
                if not ok:
                    return None
                value = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
            finally:
                kernel32.CloseHandle(handle)
            return value / 1e7 - 11644473600.0  # 1601-01-01 -> 1970-01-01
        except Exception:
            return None
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8", errors="replace") as fh:
            fields = fh.read().rsplit(")", 1)[-1].split()
        ticks = float(fields[19])  # starttime：字段 22（列表从字段 3 起）
        btime = 0.0
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("btime "):
                    btime = float(line.split()[1])
                    break
        return btime + ticks / (os.sysconf("SC_CLK_TCK") or 100)
    except Exception:
        return None


def _owner_probe(record: dict) -> tuple[bool, str]:
    """登记里的所有者现在是否**可证明确实**活着：返回 (是否活, 判据)。

    旧实现只要求"pid 打得开"，而且命令行取不到时默认判活（"宁可保留"）。
    Windows 上这两条会合起来骗人：OpenProcess 对无权访问的 pid 返回
    ERROR_ACCESS_DENIED(5)，`_pid_alive` 按保守策略当成活着；命令行又可能
    因为 WMI/权限取到空串 —— 于是一个早已退出、pid 被系统复用掉的登记，
    会被报成"既有实例正在运行（pid …）"，而 `--restart` 只能回一句
    "状态暂不可用"，端口上其实什么都没在听。

    现在的判据只认**正面证据**，任一成立才算活：
      1. pid 活着，且命令行是本项目入口（守护脚本的 `main.py` 也算）；
      2. pid 活着，命令行取不到，但内核给的创建时间与登记里的 started_at 吻合
         （pid 复用时这两个数必然对不上）。
    两条都拿不到（命令行空 + 创建时间读不出）→ 判为过期登记。
    """
    try:
        pid = int(record.get("owner_pid") or 0)
    except (TypeError, ValueError):
        return False, "登记里的 pid 不可读"
    if not pid or not _pid_alive(pid):
        return False, "pid %s 已退出" % (pid or "?")
    started = _process_start_time(pid)
    try:
        reference = float(record.get("started_at"))
    except (TypeError, ValueError):
        reference = None
    if started is not None and reference is not None:
        # 登记比进程自身创建更早、或晚了整整一天，只能是 pid 被复用了。
        if started > reference + 5.0 or started < reference - 86400.0:
            return False, "pid %d 已被别的进程复用" % pid
    cmd = _cmdline_of(pid)
    if cmd:
        lowered = cmd.replace(chr(92), "/").lower()
        if "main.py" in lowered or WORKER_MODULE in lowered:
            return True, "命令行匹配"
        if _looks_like_our_service(cmd):
            return True, "命令行匹配（服务形态）"
        return False, "pid %d 上的进程不是本项目" % pid
    if started is not None and reference is not None:
        return True, "创建时间匹配（命令行取不到）"
    return False, "pid %d 的命令行与创建时间都取不到" % pid


def _owner_process_matches(record: dict) -> bool:
    """登记里的 pid 现在还是不是同一代所有者（防 pid 被复用后误判）。"""
    return _owner_probe(record)[0]


def _iter_registries() -> list[dict]:
    base = _run_base()
    if not base.is_dir():
        return []
    found: list[dict] = []
    try:
        children = sorted(base.iterdir())
    except OSError:
        return []
    for child in children:
        if not child.is_dir():
            continue
        record = _read_json_file(child / REGISTRY_NAME)
        if not record:
            continue
        record["_path"] = str(child / REGISTRY_NAME)
        found.append(record)
    return found


def _find_live_owner(port: int | None = None) -> dict | None:
    """找本部署里活着（pid 在、命令行是本项目）的所有者。"""
    for record in _iter_registries():
        if not _record_is_ours(record):
            continue
        if port is not None:
            try:
                recorded_port = int(record.get("port") or 0)
            except (TypeError, ValueError):
                recorded_port = 0
            if recorded_port != int(port):
                continue
        if _owner_process_matches(record):
            return record
    return None


def _clear_stale_registries(port: int | None = None) -> list[str]:
    """按身份清掉死掉的登记（pid 已退出，或 pid 已被别的程序复用）。

    清理时把判据一起打出来：控制台看到"清理了过期登记（pid 5716 已退出）"
    就知道守卫为什么忽然放行，而不是只看到一句"清理了…"。
    """
    removed: list[str] = []
    for record in _iter_registries():
        if not _record_is_ours(record):
            continue
        if port is not None:
            try:
                recorded_port = int(record.get("port") or 0)
            except (TypeError, ValueError):
                recorded_port = 0
            if recorded_port != int(port):
                continue
        matched, reason = _owner_probe(record)
        if matched:
            continue
        registry = OwnerRegistry(int(record.get("port") or 0), ROOT)
        try:
            recorded_pid = int(record.get("owner_pid") or 0)
        except (TypeError, ValueError):
            recorded_pid = 0
        if registry.clear(owner_pid=recorded_pid,
                          identity=record.get("owner_identity") or ""):
            _log("[main] 过期登记已清理：%s（%s）" % (registry.path, reason))
            removed.append(str(registry.path))
    return removed


def _owner_client(record: dict, *, timeout: float = 2.0):
    """按登记里的控制目录与密钥构造客户端；缺字段返回 None（不猜）。"""
    _load_control()
    directory = (record.get("control_dir") or "").strip()
    key = (record.get("authkey") or "").strip()
    if not directory or not key:
        return None
    try:
        return control.WorkerOwner(Path(directory), key, timeout=timeout)
    except ValueError:
        return None


def _query_owner(record: dict) -> tuple[str, dict]:
    """问所有者一次状态：返回 (ok|unreachable, 快照)。

    失联只代表这次问不到，绝不解释成"可以安全强杀"。
    """
    client = _owner_client(record)
    if client is None:
        return "unreachable", {"phase": "unreachable", "reason": "no_control_channel"}
    try:
        snapshot = client.status()
    except Exception as exc:  # noqa: BLE001 - 任何异常都只是"问不到"
        return "unreachable", {"phase": "unreachable", "reason": type(exc).__name__}
    if (snapshot or {}).get("phase") == "unreachable":
        return "unreachable", snapshot
    return "ok", snapshot


_PHASE_WORDS = {
    "ready": "正在运行",
    "starting": "正在启动",
    "draining": "正在排空",
    "stopping": "正在停止",
    "stopped": "正在退出",
    "failed": "启动失败",
    "unreachable": "状态暂不可用",
    "none": "没有运行",
}


def _phase_word(phase) -> str:
    return _PHASE_WORDS.get(str(phase or ""), "状态未知")


def _shown_host(host: str) -> str:
    return "127.0.0.1" if str(host) in ("0.0.0.0", "::", "") else str(host)


def _print_endpoints(host: str, port: int, indent: str = "        ") -> None:
    shown = _shown_host(host)
    _log("%s管理后台   : http://%s:%d/admin" % (indent, shown, int(port)))
    _log("%s托管网关   : http://%s:%d/v1/chat/completions" % (indent, shown, int(port)))


def _print_manual_recovery(pid, port: int, *, reason: str) -> None:
    """归属不清 / 旧版无协议：保留原实例，并把手动处置方式说清楚。"""
    shown = ("pid %d" % pid) if pid else "（未取到 pid）"
    _log("[main] %s" % reason)
    _log("[main]   原实例 %s 已保留，本次不做任何结束动作。" % shown)
    _log("[main]   手动处置（确认可以中断在途工作后再执行其中一条）：")
    if os.name == "nt":
        _log("[main]     - 面板/服务管理器里停止本服务，或执行 stop-service.bat")
        _log("[main]     - taskkill /PID %s /T /F" % (pid or "<pid>"))
    else:
        _log("[main]     - systemctl stop miraihub（或宝塔面板「停止」）")
        _log("[main]     - kill -TERM %s，等它自己退出后再启动" % (pid or "<pid>"))
    _log("[main]   或改用其它端口：python main.py --port %d" % (int(port) + 1))
    _log("[main]   确认要强制接管（会中断在途工作）：python main.py --force")

#: 宝塔面板的 pid 文件路径。写在这里，面板「停止」按钮才杀得对进程。
#: Windows 上没有该目录树（`/www/...` 会被解析成 `<盘符>:\www\...`，
#: 于是在项目之外凭空造目录），改用项目内的隐藏文件。
_PIDFILE = (Path("/www/server/python_project/vhost/pids/miraihub.pid")
            if os.name != "nt" else ROOT / ".miraihub.pid")


def _write_pidfile() -> None:
    """把本进程真实 pid 写入 pid 文件（宝塔「停止」按钮据此结束服务）。"""
    try:
        _PIDFILE.parent.mkdir(parents=True, exist_ok=True)
        _PIDFILE.write_text(str(os.getpid()), encoding="utf-8")
        _log(f"[main] pid {os.getpid()} 已写入 {_PIDFILE}")
    except Exception:
        pass


def _remove_pidfile() -> None:
    """退出时清理 pid 文件；仅当文件里确实是本进程时才删，避免误删新实例的。"""
    try:
        if _PIDFILE.is_file() and _PIDFILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            _PIDFILE.unlink()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 运行标记（崩溃取证）
#
# 现场问题：「服务自己退了，日志里什么都没有」。被任务管理器 / 安装器 / 系统关机
# 结束掉的进程不会留下任何 Python 痕迹（连 traceback 都没有），下次启动只能看到
# 「端口没在监听」。这里给每次运行留一个标记文件：正常退出时删掉；下次启动发现
# 「标记还在、进程已经没了」就能明确说「上一次不是正常结束」。
# ---------------------------------------------------------------------------
_RUN_MARKER_PREFIX = "run-"


def _run_marker_path(role: str, pid: int) -> Path:
    return LOGS / ("%s%s-%d.run" % (_RUN_MARKER_PREFIX, role, int(pid)))


def _write_run_marker(role: str, *, quitting: bool = False) -> None:
    """写/更新本进程的运行标记。失败不影响启动。"""
    try:
        payload = {
            "pid": os.getpid(),
            "role": role,
            "started": _RUN_MARKER_STARTED,
            "quitting": bool(quitting),
            "argv": sys.argv[1:6],
        }
        _run_marker_path(role, os.getpid()).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _clear_run_marker(role: str) -> None:
    try:
        _run_marker_path(role, os.getpid()).unlink()
    except Exception:
        pass


def _report_unended_runs() -> None:
    """启动时报告「上次没正常结束」的运行（标记在、进程已不在）。"""
    try:
        markers = sorted(LOGS.glob("%s*.run" % _RUN_MARKER_PREFIX))
    except Exception:
        return
    for path in markers:
        try:
            # utf-8-sig：手写/外部工具写下的标记可能带 BOM，json.loads 会直接抛。
            payload = json.loads(path.read_text(encoding="utf-8-sig") or "{}")
        except Exception:
            payload = {}
        pid = payload.get("pid")
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            pid = 0
        if not pid:
            # 内容读不出来时从文件名兜底（run-<role>-<pid>.run）：
            # 标记文件本身就是「上次没走完收尾」的证据，不该因为内容坏了就静默跳过。
            tail = path.stem.rsplit("-", 1)[-1]
            pid = int(tail) if tail.isdigit() else 0
        # 判不出「进程还在不在」时**当它还在**：宁可留着标记下次再看，
        # 也不要误报「上次崩了」（pid 可能被复用）。
        if not pid or _pid_alive(pid):
            continue
        started = payload.get("started") or "?"
        if payload.get("quitting"):
            _log("[main] 上一次运行（pid %d，%s 开始）**在退出过程中被中断**："
                 "说明它收到了停止信号但没走完收尾（可能被强杀 / 断电）。" % (pid, started))
        else:
            _log("[main] 上一次运行（pid %d，%s 开始）**没有正常结束**："
                 "进程是被外部结束的（任务管理器 / 安装器 / 系统关机）或崩在原生代码里，"
                 "Python 侧不会留下 traceback。" % (pid, started))
        _log("[main]   排查入口：logs\\admin.log（尾部）、logs\\service.err.log、"
             "Windows「事件查看器 → 应用程序」里的 Application Error / Application Hang。")
        try:
            path.unlink()
        except Exception:
            pass


#: 本进程启动时刻（写进运行标记，报告时用）。
_RUN_MARKER_STARTED = time.strftime("%Y-%m-%d %H:%M:%S")


def _port_in_use(host: str, port: int) -> bool:
    """探测端口是否已被监听（用于启动前自检，避免撞端口后疯狂重启）。"""
    import socket
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex((probe_host, port)) == 0


def _windows_reserved_port(port: int) -> bool:
    """Windows：端口是否落在系统保留段（Hyper-V / WSL / Docker / winnat）。

    现场症状：`bind` 直接失败（`WSAEACCES 10013`），但 `netstat -ano` **什么都查不到**
    —— 于是卡在「谁占了端口」上白排查。真实原因是这些组件把一段端口划走了，
    任何进程都绑不上。判定只做提示用：**绝不自动换端口**（端口是部署契约）。
    """
    if os.name != "nt":
        return False
    out = _run_quiet(["netsh", "interface", "ipv4", "show",
                      "excludedportrange", "protocol=tcp"], timeout=10.0)
    if not out:
        return False
    import re as _re
    for line in out.splitlines():
        match = _re.search(r"(\d+)\s+(\d+)", line.strip())
        if not match:
            continue
        try:
            start, end = int(match.group(1)), int(match.group(2))
        except ValueError:
            continue
        if start <= int(port) <= end:
            return True
    return False


# ---------------------------------------------------------------------------
# 进程 / 端口识别（跨平台）
#
# 为什么需要这一层：原先的实现**只认 Linux** ——
#   * `_pid_listening_on()` 调用 `ss -lntpH`；
#   * `_is_our_instance()` 读 `/proc/<pid>/cwd`。
# 在 Windows 上前者抛异常（没有 ss）、后者恒为 False，于是
# 「被本项目的旧实例占用 → 接管」这条分支**永远不可能命中**：
# 第二次 `python main.py` 只会拿到一句「端口已被占用」然后退出 ——
# 明明是自己上次没关干净，却没有任何办法重启。
# ---------------------------------------------------------------------------

def _norm_text(s) -> str:
    """路径/命令行归一化，便于跨平台比较（统一斜杠、忽略大小写）。"""
    return str(s or "").replace("\\", "/").lower()


def _run_quiet(cmd: list[str], timeout: float = 15.0) -> str:
    """执行命令并返回 stdout；任何失败都返回空串。

    识别进程失败不该让「启动」这件事崩掉，所以这里吞掉所有异常。

    Windows 上必须带 CREATE_NO_WINDOW：supervisor 是脱离控制台的进程，它的一切
    控制台子进程（netstat / wmic / taskkill / powershell）若不给这个标志，系统会
    各给它们分配一个新控制台 —— 现场表现就是「窗口一直在闪」。这一处是唯一出口，
    所有诊断命令都走它，改这里就等于把闪框全部关掉。
    """
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = 0  # SW_HIDE
            kwargs["startupinfo"] = startup
        except Exception:  # noqa: BLE001 - 非 Windows 或旧解释器没有 STARTUPINFO
            pass
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           **kwargs)
        return r.stdout or ""
    except Exception:
        return ""


#: PowerShell：列出「pid<TAB>命令行」。整表一次取出，而不是逐个 pid 起进程 ——
#: 每次 PowerShell 启动要几百毫秒，逐个查会慢到无法接受。
_PS_LIST_PROCS = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    "Get-CimInstance Win32_Process | "
    'ForEach-Object { "$($_.ProcessId)`t$($_.CommandLine)" }'
)


def _listener_pids(port: int) -> list[int]:
    """返回监听指定端口的 pid 列表（Windows: netstat → CIM；macOS: lsof；Linux: ss）。"""
    if os.name == "nt":
        # netstat 最快且系统自带；解析不出来再退回 CIM（更准但慢）
        return _listener_pids_netstat(port) or _listener_pids_cim(port)
    if sys.platform == "darwin":
        # macOS 没有 ss（Linux 专用），用系统自带的 lsof
        return _listener_pids_lsof(port)
    return _listener_pids_ss(port)


def _listener_pids_lsof(port: int) -> list[int]:
    """macOS：`lsof -t` 列出监听该端口的 pid。"""
    out = _run_quiet(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], timeout=10.0)
    pids: list[int] = []
    for line in out.splitlines():
        s = line.strip()
        if s.isdigit():
            pid = int(s)
            if pid not in pids:
                pids.append(pid)
    return pids


def _listener_pids_ss(port: int) -> list[int]:
    import re as _re
    out = _run_quiet(["ss", "-lntpH", f"sport = :{port}"], timeout=5.0)
    pids: list[int] = []
    for m in _re.finditer(r"pid=(\d+)", out):
        pid = int(m.group(1))
        if pid not in pids:
            pids.append(pid)
    return pids


def _listener_pids_netstat(port: int) -> list[int]:
    """解析 `netstat -ano` 的 LISTENING 行（Windows）。

    形如：  TCP    0.0.0.0:8790    0.0.0.0:0    LISTENING    12345
    """
    out = _run_quiet(["netstat", "-ano", "-p", "TCP"], timeout=10.0)
    want = f":{port}"
    pids: list[int] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 5:
            continue
        proto, local, _remote, state, pid_s = parts
        if proto.upper() != "TCP" or not state.upper().startswith("LISTEN"):
            continue
        # 用 endswith 而非等值：本地地址可能是 0.0.0.0:8790 或 [::]:8790
        if not local.endswith(want):
            continue
        try:
            pid = int(pid_s)
        except ValueError:
            continue
        if pid not in pids:
            pids.append(pid)
    return pids


def _listener_pids_cim(port: int) -> list[int]:
    out = _run_quiet(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
         f"Get-NetTCPConnection -LocalPort {port} -State Listen "
         "-ErrorAction SilentlyContinue | "
         "Select-Object -ExpandProperty OwningProcess"],
        timeout=20.0)
    pids: list[int] = []
    for line in out.splitlines():
        s = line.strip()
        if s.isdigit():
            pid = int(s)
            if pid not in pids:
                pids.append(pid)
    return pids


def _cmdline_of(pid: int) -> str:
    """取某进程的命令行（取不到返回空串，不抛异常）。"""
    if os.name != "nt":
        if sys.platform == "darwin":
            # macOS 没有 /proc，用系统自带的 ps
            return _run_quiet(
                ["ps", "-ww", "-p", str(pid), "-o", "command="], timeout=10.0).strip()
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return f.read().replace(b"\0", b" ").decode("utf-8", "ignore").strip()
        except Exception:
            return ""
    out = _run_quiet(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
         f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"])
    if out.strip():
        return out.strip()
    # 老系统上 wmic 仍在，作为兜底
    out = _run_quiet(["wmic", "process", "where", f"processid={pid}",
                      "get", "commandline", "/value"], timeout=10.0)
    for line in out.splitlines():
        if line.lower().startswith("commandline="):
            return line.split("=", 1)[1].strip()
    return ""


def _is_our_instance(pid: int) -> bool:
    """该 pid 是否就是**本项目**的进程（宁松勿严：认出自己人才敢动手）。

    两个判据，任一命中即可：
      * Linux：`/proc/<pid>/cwd` 指向本项目根目录；
      * 通用 ：命令行里出现本项目根目录的绝对路径。

    第二条是关键 —— uvicorn 子进程的命令行形如
    `<项目>/.venv/Scripts/python.exe -m uvicorn admin.server:app ...`，
    本身就带着项目路径，所以**在 Windows 上也能认出来**。
    """
    if os.name != "nt":
        try:
            if os.path.realpath(f"/proc/{pid}/cwd") == os.path.realpath(str(ROOT)):
                return True
        except Exception:
            pass
    cmd = _cmdline_of(pid)
    return bool(cmd) and _norm_text(ROOT) in _norm_text(cmd)


def _terminate_tree(pid: int) -> None:
    """结束一个进程及其子进程（跨平台，尽力而为，失败不抛）。"""
    if os.name == "nt":
        # /T 连子进程一起收；必须带 /F —— 控制台进程对不带 /F 的 taskkill
        # 通常不响应（会回一句 could not be terminated）。
        _run_quiet(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=20.0)
        return
    # POSIX：优先整组结束（子进程以 start_new_session 启动、自成进程组）
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(pid), sig)
        except Exception:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                return
            except Exception:
                return
        time.sleep(1.0 if sig == signal.SIGTERM else 0.3)


def _wait_port_released(host: str, port: int, timeout: float) -> bool:
    """等端口释放；返回是否真的释放了。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _port_in_use(host, port):
            return True
        time.sleep(0.3)
    return not _port_in_use(host, port)


#: 重启场景下，等待旧实例释放端口的最长时间（秒）。
#: 宝塔面板的「重启」是 stop → sleep(1) → start：只要旧进程优雅退出略慢于 1 秒，
#: 新进程启动时端口就仍被占用。给一段等待窗口，重启才不会误判失败。
_RESTART_WAIT = 25.0


#: 本服务独有的命令行特征：uvicorn 的 ASGI 目标。
#: 比「路径里含项目名」更硬 —— 即使解释器在项目目录之外（系统 Python、
#: managed venv）也能认出这是我们自己的 uvicorn，而不是别人的服务。
_OUR_UVICORN_TARGET = "admin.server:app"

#: 本项目的入口脚本。仅当命令行里**同时**出现项目根目录与其中之一时，
#: 才认定是「我们的进程」。单看路径不够：在项目目录下开着的编辑器、终端、
#: 其它工具链，命令行里同样会带这个路径。
_OUR_ENTRY_SCRIPTS = ("main.py", "converter.py", "admin/server.py")


def _looks_like_our_service(cmd: str) -> bool:
    """命令行是否属于**本项目**的服务进程（严格判据，宁可漏杀不可误杀）。

    命中任一：
      1. 含 uvicorn 目标 `admin.server:app` —— 最强特征，与路径无关；
      2. 命令行以 **python 解释器** 开头，且含项目根目录与本项目入口脚本名。

    为什么不能只看「路径出现在命令行里」：实测踩过两次 ——
      * 在项目目录下启动的编辑器 / 终端 / node 工具链，命令行里也含该路径；
      * **外面那层 shell**：`powershell -Command "...Start-Process python main.py..."`，
        命令行同时含项目路径与 `main.py`，结果把「启动服务的那个 shell」杀掉了。
    这个判据会用来决定**结束进程**，误杀的代价不可逆，所以必须严。
    """
    c = (cmd or "").replace("\\", "/")
    if not c:
        return False
    if _OUR_UVICORN_TARGET in c:
        return True
    if _norm_text(ROOT) not in _norm_text(c):
        return False
    low = c.lower()
    if not any(s in low for s in _OUR_ENTRY_SCRIPTS):
        return False
    # 必须真由 python 解释器执行。cmd/powershell/bash 这层「包装器」不算 ——
    # 杀掉它等于杀掉用户自己的终端。
    return _is_python_exe(_first_token(c))


def _is_python_exe(token: str) -> bool:
    """该可执行文件名是否像 python 解释器（python / python3.13 / pythonw …）。"""
    name = token.replace("\\", "/").rsplit("/", 1)[-1].strip('"').lower()
    name = name[:-4] if name.endswith(".exe") else name
    return name.startswith("python") or name.startswith("pypy")


def _first_token(cmd: str) -> str:
    """取命令行首个 token，正确处理带空格的引号路径。"""
    s = (cmd or "").lstrip()
    if s.startswith('"'):
        end = s.find('"', 1)
        return s[1:end] if end > 0 else s
    return s.split(" ", 1)[0]


def _ancestor_pids() -> set[int]:
    """本进程的所有祖先 pid。**绝不能**结束它们 —— 那是用户的终端/启动器。"""
    out: set[int] = set()
    try:
        if os.name == "nt":
            raw = _run_quiet(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                 "Get-CimInstance Win32_Process | "
                 'ForEach-Object { "$($_.ProcessId) $($_.ParentProcessId)" }'],
                timeout=25.0)
            parent: dict[int, int] = {}
            for line in raw.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    parent[int(parts[0])] = int(parts[1])
            cur = os.getpid()
            for _ in range(64):
                nxt = parent.get(cur)
                if not nxt or nxt in out or nxt == cur:
                    break
                out.add(nxt)
                cur = nxt
        else:
            cur = os.getpid()
            for _ in range(64):
                if sys.platform == "darwin":
                    # macOS 没有 /proc，用 ps 取父 pid
                    raw = _run_quiet(
                        ["ps", "-o", "ppid=", "-p", str(cur)], timeout=5.0).strip()
                    ppid = int(raw) if raw.isdigit() else 0
                else:
                    with open(f"/proc/{cur}/status", encoding="utf-8") as f:
                        ppid = 0
                        for line in f:
                            if line.startswith("PPid:"):
                                ppid = int(line.split()[1])
                                break
                if not ppid or ppid in out or ppid == cur:
                    break
                out.add(ppid)
                cur = ppid
    except Exception:
        pass
    return out


def _describe_pid(pid: int) -> str:
    cmd = _cmdline_of(pid)
    if not cmd:
        return f"    pid {pid}: (取不到命令行)"
    if len(cmd) > 200:
        cmd = cmd[:197] + "..."
    return f"    pid {pid}: {cmd}"



def _next_delay(rc: int, ran: float, crashes: int) -> tuple[float, int]:
    """下一次重启前的退避秒数与本代的连续崩溃计数。

    计划重启码（75，运行器受理的重启/更新）不退避、也不计崩溃：那是用户要的
    动作，不是故障。意外退出沿用原退避策略（1 → 2 → 4 …，上限 60 秒），
    稳定运行满 60 秒后计数清零 —— 真 bug 的死循环不会刷爆 CPU/日志。
    """
    crashes = int(crashes or 0)
    if int(rc) == PLANNED_RESTART_CODE:
        return 0.0, crashes
    if ran < 60:
        crashes += 1
    else:
        crashes = 0
    if crashes <= 1:
        return 1.0, crashes
    return min(60.0, 2.0 ** (crashes - 1)), crashes


def _orphan_wait(args) -> float:
    """等待孤儿排空的上限：默认给足，但绝不靠强杀收场。"""
    try:
        value = float(getattr(args, "wait_timeout", 0) or 0)
    except (TypeError, ValueError):
        value = 0.0
    return value if value > 0 else ORPHAN_DRAIN_WAIT


def _orphan_child_pid(record: dict) -> int:
    """这代记录对应的孩子 pid；记录里没写就按控制目录在命令行里找回。"""
    try:
        pid = int(record.get("child_pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if pid and _pid_alive(pid):
        return pid
    marker = str(record.get("control_dir") or "")
    for candidate in _find_pids_by_marker(marker):
        if _pid_alive(candidate):
            return candidate
    return 0


def _drain_orphan(port: int, *, origin: str, wait: float) -> str:
    """处理"所有者已死、孩子还活着"的孤儿。

    返回 none / stale / drained / draining / unreachable。绝不强杀：只请求它
    正常排空，确认进程真的退出后才允许接管端口。控制通道失联时如实返回
    unreachable —— "问不到"永远不等于"可以安全杀掉"。
    """
    generation = GenerationRecord(port)
    record = generation.read()
    if not record:
        return "none"
    instance = record.get("instance_id") or ""
    pid = _orphan_child_pid(record)
    if not pid:
        generation.clear(instance_id=instance, child_pid=record.get("child_pid"))
        return "stale"
    client = _owner_client(record)
    if client is None:
        _log("[main] 发现上一代 worker（pid %d），但控制凭证缺失：保留它，不做处置。" % pid)
        return "unreachable"
    try:
        snapshot = client.status()
    except Exception as exc:  # noqa: BLE001 - 只是这次问不到
        _log("[main] 上一代 worker（pid %d）控制通道暂时不可用（%s）。"
             % (pid, type(exc).__name__))
        return "unreachable"
    phase = (snapshot or {}).get("phase")
    if phase == "unreachable":
        _log("[main] 上一代 worker（pid %d）状态暂不可用，端口仍被它持有。" % pid)
        return "unreachable"
    _log("[main] 发现支持控制协议的孤儿：pid %d，阶段 %s，代号 %s"
         % (pid, phase, instance or "-"))
    _log("[main]   请求它正常排空（来源 %s），排完确认退出后才接管端口…" % origin)
    operation = "orphan-stop-" + secrets.token_hex(6)
    try:
        client.begin("stop", operation, None, timeout=10.0)
    except control.ControlUnavailable as exc:
        _log("[main]   控制通道在排空请求上失联（%s）：保留孤儿，不接管。" % exc.reason)
        return "unreachable"
    except control.ControlRefused as exc:
        _log("[main]   孤儿拒绝了排空请求（%s）：按它自己的状态继续观察。" % exc.reason)
    deadline = time.monotonic() + max(1.0, float(wait))
    last_note = 0.0
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            break
        now = time.monotonic()
        if last_note == 0.0 or now - last_note >= 2.0:
            last_note = now
            live = {}
            try:
                live = client.status()
            except Exception:  # noqa: BLE001 - 排空中问不到很正常
                live = {}
            _log("[main]   孤儿仍在排空 · 剩余 %s 个请求、%s 个后台任务 · "
                 "阶段 %s · operation_id=%s"
                 % (live.get("active_requests"), live.get("active_jobs"),
                    live.get("phase") or phase, operation))
        time.sleep(0.5)
    if _pid_alive(pid):
        _log("[main]   孤儿在 %.0f 秒内没有退出：本次不接管，也不强杀。"
             % max(1.0, float(wait)))
        return "draining"
    generation.clear(instance_id=instance, child_pid=pid)
    _log("[main]   孤儿已正常退出（pid %d），端口释放后即可接管。" % pid)
    return "drained"


class Supervisor:
    """进程所有者：为每一代准备控制端点，按退出码决定要不要开下一代。

    职责边界（对齐计划的"谁决定什么"）：
      * 业务什么时候能停，由 worker 按自己的生命周期决定（封口 → 排空 → 停服）；
      * 所有者只据退出码与 IPC 回执判断这次退出是计划重启还是意外；
      * 信号处理器只记录意图，真正的关闭与清理只在主循环 / finalize 里做一次。

    控制端点从启动到退出地址稳定：孩子还没创建、正在准备重生、正在退出的空档
    里，本地 --stop / --status 一样能找到并问到状态。
    """

    def __init__(self, *, host: str, port: int, app_target: str, args=None) -> None:
        _load_control()
        self.host = str(host)
        self.port = int(port)
        self.app_target = str(app_target)
        self.args = args
        self.root = ROOT
        self.identity = secrets.token_hex(8)
        self.deploy_dir = _deployment_dir(self.port)
        self.sup_dir = self.deploy_dir / SUPERVISOR_DIR_NAME
        self.registry = OwnerRegistry(self.port)
        self.generations = GenerationRecord(self.port)
        self._started_at = time.time()
        self._lock = threading.RLock()
        self._intent = "run"
        self._action = None
        self._operation_id = None
        self._operation_since = None
        self._stop_context = None
        self._spawn_context = None
        self._restart_from_instance = None
        self._force_requested = False
        self._force_done = False
        self._generation = 0
        self._instance_id = None
        self._child_pid = None
        self._child_status = {}
        self._phase_hint = "starting"
        self._crashes = 0
        self._popen = None
        self._owner = None
        self._gen_started = 0.0
        self._last_poll = 0.0
        self._stop_sent_for = None
        self._logfiles = []
        self._control = None
        self._supervisor_key_hex = None
        self._finished = False
        self._finalized = False
        self._exit_code = EXIT_OK

    # -- 只读信息 -----------------------------------------------------------
    @property
    def child_pid(self):
        return self._child_pid

    def control_address(self) -> str:
        try:
            return control.control_address(self.sup_dir)
        except Exception:  # noqa: BLE001 - 诊断字段，取不到就留空
            return ""

    def snapshot(self) -> dict:
        with self._lock:
            child = dict(self._child_status or {})
            phase = child.get("phase") or self._phase_hint
            if self._finished:
                phase = "stopped"
            elif self._popen is None and self._action == "stop":
                phase = "stopping"
            elapsed = 0
            if self._operation_since is not None:
                elapsed = int(max(0.0, time.monotonic() - self._operation_since) * 1000)
            return {
                # 契约字段（与 /api/app/lifecycle 同名同义，脚本可直接读）
                "phase": phase,
                "action": self._action,
                "instance_id": child.get("instance_id") or self._instance_id or self.identity,
                "operation_id": self._operation_id,
                "active_requests": child.get("active_requests"),
                "active_jobs": child.get("active_jobs"),
                "elapsed_ms": elapsed,
                "can_restart": not self._finished,
                "can_force": bool(self._action and self._operation_id
                                  and not self._force_done),
                # 监督器扩展字段：只给本机 CLI/脚本看，不进 HTTP 契约。
                "owner_pid": os.getpid(),
                "owner_identity": self.identity,
                "child_pid": self._child_pid,
                "generation": self._generation,
                "host": self.host,
                "port": self.port,
                "intent": self._intent,
                "control_address": self.control_address(),
                "deployment": str(self.deploy_dir),
                "supervisor": "main.py",
            }

    # -- 控制协议 -----------------------------------------------------------
    def dispatch(self, message: dict) -> dict:
        """控制线程入口：只改内存状态，绝不在控制线程里做阻塞的进程操作。"""
        reason = control.validate_message(message)
        if reason:
            return {"ok": False, "accepted": False, "reason": "invalid_message",
                    "message": reason, "snapshot": self.snapshot()}
        kind = message["kind"]
        if kind == "STATUS":
            return self._receipt(accepted=True, duplicate=True)
        if kind == "BEGIN":
            return self._request_action(message["action"], message["operation_id"],
                                        message.get("source") or "ipc")
        if kind == "FORCE":
            return self._request_force(message)
        # RESUME 只对 upgrade_hold 有意义，所有者这一层没有可撤销的预排空。
        return self._refuse("unsupported_action")

    def _receipt(self, *, accepted: bool, duplicate: bool, reason=None,
                 action=None) -> dict:
        snapshot = self.snapshot()
        return {
            "ok": bool(accepted),
            "accepted": bool(accepted),
            "duplicate": bool(duplicate),
            "reason": reason or None,
            "action": action or snapshot.get("action"),
            "operation_id": snapshot.get("operation_id"),
            "instance_id": snapshot.get("instance_id"),
            "source": "supervisor",
            "snapshot": snapshot,
        }

    def _refuse(self, reason: str) -> dict:
        return self._receipt(accepted=False, duplicate=False, reason=reason)

    def request_stop(self, source: str = "local") -> dict:
        """请求停止整个所有者（先排空 worker，再退出主循环）。"""
        return self._request_action("stop", "stop-" + secrets.token_hex(6),
                                    source=source)

    def request_restart(self, source: str = "local") -> dict:
        """请求只重启 worker：所有者继续活着，开完下一代继续服务。"""
        return self._request_action("restart", "restart-" + secrets.token_hex(6),
                                    source=source)

    def _request_action(self, action: str, operation_id: str,
                        source: str = "") -> dict:
        if action not in ("stop", "restart"):
            return self._refuse("unsupported_action")
        with self._lock:
            if self._finished:
                return self._refuse("already_stopped")
            if self._action is not None:
                if self._operation_id == operation_id and self._action == action:
                    return self._receipt(accepted=True, duplicate=True, action=action)
                return self._refuse("conflict")
            self._action = action
            self._operation_id = operation_id
            self._operation_since = time.monotonic()
            self._force_requested = False
            self._force_done = False
            if action == "stop":
                self._intent = "stop"
                pending = self._spawn_context
                self._stop_context = {
                    "owner_identity": self.identity, "operation_id": operation_id,
                    "generation": pending["generation"] if pending else self._generation,
                    "instance_id": pending["instance_id"] if pending else self._instance_id,
                    "popen": pending["popen"] if pending else self._popen,
                    "spawn_context": pending,
                }
            else:
                self._restart_from_instance = (
                    (self._child_status or {}).get("instance_id") or self._instance_id)
            _log("[main] 已受理%s请求 operation_id=%s（来源 %s）"
                 % ("停止" if action == "stop" else "重启", operation_id,
                    source or "local"))
            return self._receipt(accepted=True, duplicate=False, action=action)

    def _stop_pending(self) -> bool:
        """仅在状态锁内使用；stop 属于本 owner，不因等待时长撤销。"""
        context = self._stop_context
        return bool(context is not None
                    and context["owner_identity"] == self.identity
                    and context["operation_id"] == self._operation_id
                    and self._action == "stop")

    def _request_force(self, message: dict) -> dict:
        with self._lock:
            if self._finished:
                return self._refuse("already_stopped")
            if not self._action or self._operation_id != message.get("operation_id"):
                return self._refuse("not_current_operation")
            if self._force_done or self._force_requested:
                return self._receipt(accepted=True, duplicate=True)
            current = self._instance_id or self.identity
            given = message.get("instance_id")
            if given and given not in (current, self.identity):
                return self._refuse("stale_generation")
            remaining = self._child_status or {}
            self._force_requested = True
            _log("[main] 收到强制结束请求 operation_id=%s（当前剩余 %s 个请求、"
                 "%s 个后台任务）" % (self._operation_id,
                                    remaining.get("active_requests"),
                                    remaining.get("active_jobs")))
            return self._receipt(accepted=True, duplicate=False)

    # -- 登记 ---------------------------------------------------------------
    def write_registry(self, *, phase_hint=None) -> None:
        """登记自己（原子替换）：身份、工作目录、端口、受保护 IPC 地址、本代信息。"""
        if phase_hint:
            self._phase_hint = phase_hint
        record = {
            "version": 1,
            "kind": "miraihub-owner",
            "owner_pid": os.getpid(),
            "owner_identity": self.identity,
            "root": str(self.root),
            "workdir": os.getcwd(),
            "host": self.host,
            "port": self.port,
            "control_dir": str(self.sup_dir),
            "control_address": self.control_address(),
            "control_family": control.control_family(),
            "authkey": self._supervisor_key_hex,
            "generation": self._generation,
            "child_pid": self._child_pid,
            "instance_id": self._instance_id,
            "app_target": self.app_target,
            "intent": self._intent,
            "phase_hint": self._phase_hint,
            "python": PY,
            "started_at": self._started_at,
            "updated_at": time.time(),
        }
        try:
            self.registry.write(record)
        except Exception as exc:  # noqa: BLE001 - 已创建的孩子仍须由本 owner 持有
            if self._popen is None:
                raise
            _log("[main] 所有者登记暂未更新（%s）：继续持有当前 worker"
                 % type(exc).__name__)

    # -- 信号 ---------------------------------------------------------------
    def install_signals(self) -> None:
        """只装"记录意图"的处理器：信号上下文里不做任何清理或结束动作。"""
        def handler(signum, _frame):
            self.request_stop(source="signal-%d" % int(signum))

        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError, RuntimeError):
                continue

    # -- 主循环 -------------------------------------------------------------
    def run(self) -> int:
        try:
            self._start_control()
        except PermissionError as exc:
            # 现场：另一个所有者还活着（登记可能刚好在换代/被清），它占着控制通道的
            # 命名管道 —— Windows 上是 `PermissionError: [WinError 5] 拒绝访问`，
            # 原来直接抛栈到 service.err.log，看起来像网关自己崩了。这里给一句
            # 能指导下一步的话，并按「端口被占」退出，绝不去抢那个管道。
            _log("[main] ❌ 控制通道被占用（%s）：本端口上已经有一个所有者进程在运行。"
                 % exc)
            _log("    → 查看状态：python main.py --status --port %d" % self.port)
            _log("    → 让它换代到最新代码：python main.py --restart --port %d"
                 % self.port)
            _log("    → 确认可以中断后再强制接管：python main.py --force --port %d"
                 % self.port)
            return EXIT_PORT_FOREIGN
        self.install_signals()
        self.write_registry(phase_hint="starting")
        _write_pidfile()
        _log("[main] 所有者已启动：pid %d，身份 %s，控制端点随时可用"
             % (os.getpid(), self.identity))
        try:
            while not self._finished:
                try:
                    self._tick()
                except KeyboardInterrupt:
                    self.request_stop(source="keyboard")
                if not self._finished:
                    time.sleep(0.2)
        finally:
            code = self.finalize()
        return code

    def _start_control(self) -> None:
        prepared = control.prepare_control_secrets(self.sup_dir, supervised=True)
        self._supervisor_key_hex = prepared[control.AUTHKEY_ENV]
        self._control = control.WorkerControlServer(
            self.sup_dir, bytes.fromhex(self._supervisor_key_hex), self.dispatch)
        self._control.start()

    def _tick(self) -> None:
        with self._lock:
            popen = self._popen
            generation = self._generation
            instance = self._instance_id
            identity = self.identity
            if popen is None and self._spawn_context is not None:
                return
            if popen is None and self._stop_pending():
                target = self._stop_context["popen"]
                if target is None or target.poll() is not None:
                    self._finished = True
                    self._exit_code = EXIT_OK
                return
        if popen is None:
            if not self._spawn_generation():
                with self._lock:
                    self._finished = True
                    self._exit_code = EXIT_OK if self._stop_pending() else EXIT_FAILURE
            return
        self._refresh_child_status()
        code = popen.poll()
        if code is not None:
            self._handle_child_exit(code, popen=popen, generation=generation,
                                    instance=instance, owner_identity=identity)
            return
        self._send_worker_intent()
        self._apply_force()
        self._maybe_finish_restart()

    def _launch_child(self, command: list, env: dict):
        logfile = LOGS / "admin.log"
        interactive = False
        try:
            interactive = bool(sys.stdout) and sys.stdout.isatty()
        except Exception:
            interactive = False
        # worker 必须开在自己的控制台之外（Windows），否则两件事会同时发生：
        #   1. 系统给它分配一个新控制台 —— Win11 上就是一闪而过的终端标签；
        #   2. 用户关掉那个标签会触发 CTRL_CLOSE_EVENT，worker 以 0xC000013A 退出，
        #      监督器判定崩溃又立刻拉起，现场就是「窗口一直闪、怎么关都关不掉」。
        # 再带上 CREATE_BREAKAWAY_FROM_JOB：worker 若留在终端 Job 里，用户关掉这个
        # cmd 会连服务一起收走（表现是「重启完窗口就没了」）。作业不允许 breakaway
        # 时系统会拒绝，所以给出候选标志逐个试，绝不因为一个标志失败就起不来。
        flag_options: list[int] = [0]
        if os.name == "nt":
            base = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
            flag_options = ([base | breakaway] if breakaway else []) + [base]

        handle = None
        if not interactive:
            handle = open(logfile, "a", encoding="utf-8", errors="replace")
            self._logfiles.append(handle)

        popen = None
        last_error = None
        for flags in flag_options:
            spawn: dict = {"cwd": str(ROOT), "env": env,
                           "start_new_session": True, "text": True, "bufsize": 1}
            # 子进程现在固定按 UTF-8 写（见 _child_env 的 PYTHONIOENCODING）。
            # 不显式指定编码，管道会被按本地 CP936 解码，中文在 admin.log 与
            # 当前窗口里都是乱码。
            spawn["encoding"] = "utf-8"
            spawn["errors"] = "replace"
            if flags:
                spawn["creationflags"] = flags
            try:
                if interactive:
                    popen = subprocess.Popen(command, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, **spawn)
                else:
                    popen = subprocess.Popen(command, stdout=handle,
                                             stderr=subprocess.STDOUT, **spawn)
                break
            except OSError as exc:
                last_error = exc
                continue
        if popen is None:
            _log("[main] ❌ 启动 worker 失败：%s" % (last_error or "unknown"))
            return None
        if os.name == "nt" and flags & getattr(subprocess,
                                               "CREATE_BREAKAWAY_FROM_JOB", 0):
            _log("[main] worker 已脱离当前终端作业：关掉这个 cmd 不会带走服务")
        if interactive:
            try:
                threading.Thread(target=_pump, args=(popen.stdout, logfile, "admin"),
                                 daemon=True).start()
            except Exception as exc:  # noqa: BLE001 - 输出转发失败不撤销真实创建事实
                _log("[main] worker 已创建但输出转发未启动（%s）：继续持有真实进程"
                     % type(exc).__name__)
        return popen

    def _spawn_generation(self) -> bool:
        """开新一代：先登记这代的 IPC 地址与密钥，再 Popen，最后补 pid。"""
        with self._lock:
            if self._stop_pending() or self._finished:
                return True
            if self._popen is not None or self._spawn_context is not None:
                return True
            self._generation += 1
            instance = "gen-" + secrets.token_hex(8)
            context = {"owner_identity": self.identity, "generation": self._generation,
                       "instance_id": instance, "popen": None}
            self._spawn_context = context
        gen_dir = self.deploy_dir / ("gen-%s" % instance.rsplit("-", 1)[-1])
        try:
            prepared = control.prepare_control_secrets(gen_dir, instance_id=instance,
                                                       supervised=True)
        except Exception:  # noqa: BLE001 - 私有目录/密钥准备失败就不要起孩子
            _log("[main] ❌ 准备控制通道失败，本代不启动")
            with self._lock:
                self._spawn_context = None
                return self._stop_pending()
        record = {
            "version": 1,
            "kind": "miraihub-generation",
            "instance_id": instance,
            "child_pid": None,
            "generation": context["generation"],
            "control_dir": str(gen_dir),
            "authkey": prepared[control.AUTHKEY_ENV],
            "host": self.host,
            "port": self.port,
            "app_target": self.app_target,
            "owner_pid": os.getpid(),
            "owner_identity": self.identity,
            "spawned_at": time.time(),
        }
        # 先写记录：Popen 与"补 pid"之间被强杀时，下一位启动者仍能凭控制目录
        # 在命令行里找回这个孩子。
        self.generations.write(record)
        command = _worker_command(host=self.host, port=self.port,
                                  app_target=self.app_target, control_dir=gen_dir)
        # 换代即重载：孩子环境取 .env 的**最新值**（覆盖 supervisor 启动时的
        # 旧快照），控制密钥最后压上。只换 worker 的 env，不动本进程。
        env = _child_env(prepared)
        _log("[main] 启动第 %d 代 worker：%s" % (self._generation, " ".join(command)))
        with self._lock:
            # 与 stop 的受理串行化最后一次创建检查；准备期间受理的 stop 不创建孩子。
            if self._stop_pending():
                self.generations.clear(instance_id=instance, child_pid=None)
                self._spawn_context = None
                return True
            popen = self._launch_child(command, env)
            context["popen"] = popen
            if popen is None:
                self.generations.clear(instance_id=instance, child_pid=None)
                self._spawn_context = None
                return self._stop_pending()
        record["child_pid"] = popen.pid
        try:
            self.generations.write(record)
        except Exception as exc:  # noqa: BLE001 - 补 pid 失败不丢弃已经创建的孩子
            _log("[main] 本代 pid 登记暂未更新（%s）：继续持有真实进程"
                 % type(exc).__name__)
        try:
            owner = control.WorkerOwner(gen_dir, prepared[control.AUTHKEY_ENV],
                                        timeout=1.5, popen=popen)
        except ValueError:
            owner = None
        with self._lock:
            self._popen = popen
            self._child_pid = popen.pid
            self._instance_id = instance
            self._gen_started = time.monotonic()
            self._stop_sent_for = None
            # 创建后、发布前受理的 stop 也必须继续绑定这个真实孩子。
            if self._stop_pending() and self._stop_context["spawn_context"] is context:
                self._stop_context["popen"] = popen
            if self._action is None:
                self._force_requested = False
                self._force_done = False
            self._last_poll = 0.0
            self._child_status = {
                "phase": "starting", "action": None, "instance_id": instance,
                "operation_id": None, "active_requests": None, "active_jobs": None,
                "elapsed_ms": 0, "can_restart": True, "can_force": False,
            }
            self._owner = owner
            self._spawn_context = None
            self.write_registry(phase_hint="starting")
        _write_pidfile()
        _log("[main] 第 %d 代 worker 已启动：pid %d，代号 %s"
             % (self._generation, popen.pid, instance))
        self._send_worker_intent()
        # 换代即回收：只留最近若干代的控制目录，别让它一代一个地堆下去。
        pruned = _prune_generation_dirs(self.port)
        if pruned:
            _log("[main] 回收了 %d 个旧代控制目录（保留最近 10 代）" % len(pruned))
        return True

    def _refresh_child_status(self) -> None:
        with self._lock:
            owner, popen = self._owner, self._popen
            target = (self._generation, self._instance_id, self.identity)
            if owner is None:
                return
            now = time.monotonic()
            if now - self._last_poll < CHILD_POLL_INTERVAL:
                return
            self._last_poll = now
        snapshot = owner.status(timeout=1.5)
        with self._lock:
            if (self._owner is not owner or self._popen is not popen
                    or (self._generation, self._instance_id, self.identity) != target):
                return
            self._child_status = snapshot
            phase = snapshot.get("phase")
            if phase and phase not in ("unreachable", "stopped") \
                    and phase != self._phase_hint:
                self.write_registry(phase_hint=phase)

    def _send_worker_intent(self) -> None:
        with self._lock:
            action, operation = self._action, self._operation_id
            owner, popen = self._owner, self._popen
            target = (self._generation, self._instance_id, self.identity)
            if action not in ("stop", "restart") or owner is None:
                return
            if self._stop_sent_for == operation:
                return
            phase = (self._child_status or {}).get("phase")
            if phase in ("draining", "stopping"):
                self._stop_sent_for = operation
                return
        operation = operation or ("%s-%s" % (action, secrets.token_hex(6)))
        refused = False
        try:
            receipt = owner.begin(action, operation, None, timeout=10.0)
        except control.ControlUnavailable as exc:
            _log("[main] 控制通道暂时不可用（%s）：继续等这一代给出结果" % exc.reason)
            return
        except control.ControlRefused as exc:
            _log("[main] worker 拒绝了 %s 意图（%s）：以它自己的状态为准"
                 % (action, exc.reason))
            refused = True
        with self._lock:
            if (self._owner is not owner or self._popen is not popen
                    or (self._generation, self._instance_id, self.identity) != target
                    or (self._action, self._operation_id) != (action, operation)):
                return
            self._stop_sent_for = operation
        if refused:
            return
        _log("[main] 已向 worker 递送 %s 意图（worker 回执 operation_id=%s）"
             % (action, receipt.get("operation_id")))

    def _apply_force(self) -> None:
        if not self._force_requested or self._popen is None:
            return
        if self._popen.poll() is not None:
            return
        remaining = self._child_status or {}
        _log("[main] 执行强制结束：pid %s，剩余 %s 个请求、%s 个后台任务"
             "（operation_id=%s）" % (self._child_pid,
                                    remaining.get("active_requests"),
                                    remaining.get("active_jobs"),
                                    self._operation_id))
        self._force_requested = False
        self._force_done = True
        if self._child_pid:
            _terminate_tree(int(self._child_pid))

    def _maybe_finish_restart(self) -> None:
        with self._lock:
            if self._action != "restart":
                return
            snapshot = self._child_status or {}
            if snapshot.get("phase") != "ready":
                return
            instance = snapshot.get("instance_id")
            if self._restart_from_instance and instance == self._restart_from_instance:
                return
            self._operation_id = None
            self._operation_since = None
            self._restart_from_instance = None
            self._action = None
        self.write_registry(phase_hint="ready")
        _log("[main] 新一代已就绪：instance_id=%s（第 %d 代）"
             % (instance, self._generation))

    def _handle_child_exit(self, code: int, *, popen, generation: int,
                           instance: str, owner_identity: str) -> None:
        planned = int(code) == PLANNED_RESTART_CODE
        with self._lock:
            if (self._popen is not popen or popen is None
                    or (self._generation, self._instance_id, self.identity)
                    != (generation, instance, owner_identity) or popen.poll() is None):
                return
            stop = self._stop_pending()
            if stop:
                context = self._stop_context
                if (context["popen"] is not popen
                        or (context["generation"], context["instance_id"])
                        != (generation, instance)):
                    return
            ran = time.monotonic() - self._gen_started
            child_pid = self._child_pid
            try:
                self.generations.clear(instance_id=instance, child_pid=child_pid)
            except Exception:  # noqa: BLE001 - 清理失败不影响换代
                pass
            self._popen = None
            self._owner = None
            self._child_pid = None
            self._stop_sent_for = None
            self._child_status = {"phase": "stopped", "action": None,
                                  "instance_id": instance, "operation_id": None,
                                  "active_requests": 0, "active_jobs": 0,
                                  "elapsed_ms": 0, "can_restart": True,
                                  "can_force": False}
            if stop:
                # 退出事实不代表无损排空；保留真实退出码，只有不再重拉的决策。
                _log("[main] 第 %d 代 worker 已退出 code=%d（所有者停止请求持续有效），"
                     "不再拉起" % (generation, code))
                self._finished = True
                self._exit_code = EXIT_OK
                return
            if planned:
                self._crashes = 0
                # 同一状态锁内清已完成的 restart；之后受理的 stop 由 spawn 再核。
                restarted = self._action == "restart"
                if restarted:
                    self._operation_id = None
                    self._operation_since = None
                    self._restart_from_instance = None
                    self._action = None
            else:
                delay, self._crashes = _next_delay(int(code), ran, self._crashes)
        if planned:
            _log("[main] 第 %d 代 worker 已退出 code=%d（计划重启），跳过崩溃退避，"
                 "立即启动下一代%s" % (generation, code, "（重启请求已完成）" if restarted else ""))
            self._spawn_generation()
            return
        _log("[main] ⚠️ 第 %d 代 worker 已退出 (code=%d, 存活 %.0fs)，判定为崩溃，"
             "%s 后自动重启（第 %d 次）…"
             % (generation, code, ran, ("%.0fs" % delay) if delay else "立即",
                self._crashes or 1))
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            with self._lock:
                if self._stop_pending():
                    break
            time.sleep(0.1)
        with self._lock:
            if self._stop_pending():
                self._finished = True
                self._exit_code = EXIT_OK
                return
        self._spawn_generation()

    def finalize(self) -> int:
        """唯一的清理点：停控制端点、按身份清登记/代记录/PID 文件（幂等）。"""
        with self._lock:
            if self._finalized:
                return self._exit_code
            self._finalized = True
            self._finished = True
        control_server = self._control
        self._control = None
        if control_server is not None:
            try:
                control_server.stop()
            except Exception:  # noqa: BLE001 - 关端点失败不影响退出
                pass
        popen = self._popen
        child_pid = self._child_pid
        self._popen = None
        if popen is not None and popen.poll() is None:
            # 走到这里说明主循环已决定退出（例如收到强退确认）但孩子还在：
            # 这是我们自己持有的进程树，只结束这一个。
            if child_pid:
                _terminate_tree(int(child_pid))
            try:
                popen.wait(timeout=10)
            except Exception:  # noqa: BLE001
                pass
        try:
            cleanup_pid = child_pid if child_pid is not None else (popen.pid if popen else None)
            if self._instance_id or (type(cleanup_pid) is int and cleanup_pid > 0):
                self.generations.clear(instance_id=self._instance_id, child_pid=cleanup_pid)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.registry.clear(owner_pid=os.getpid(), identity=self.identity)
        except Exception:  # noqa: BLE001
            pass
        _remove_pidfile()
        for handle in self._logfiles:
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass
        self._logfiles = []
        _log("[main] 所有者已退出：pid %d，身份 %s，退出码 %d"
             % (os.getpid(), self.identity, self._exit_code))
        return self._exit_code



# ---------------------------------------------------------------------------
# 本地命令行：--status / --stop / --restart
#
# 原则：先问所有者状态，再决定做什么；"监听这个端口"永远不能单独用来推导
# 进程归属，任何强退都必须绑定当前操作并显式确认。
# ---------------------------------------------------------------------------

def _resolve_port_arg(args):
    value = getattr(args, "port", None)
    return int(value) if value is not None else None


def _default_port() -> int:
    try:
        return int(os.getenv("ADMIN_PORT", "8790"))
    except (TypeError, ValueError):
        return 8790


def _select_owner(port):
    """返回 (选中的所有者登记, 本部署所有活着的主体)。

    多实例同时运行且没指定端口时不猜：让调用方用 --port 说明要对谁操作。
    """
    live = [record for record in _iter_registries()
            if _record_is_ours(record) and _owner_process_matches(record)]
    if port is not None:
        for record in live:
            try:
                recorded = int(record.get("port") or 0)
            except (TypeError, ValueError):
                recorded = 0
            if recorded == int(port):
                return record, live
        return None, live
    if len(live) == 1:
        return live[0], live
    return None, live


def _status_payload(record, port) -> dict:
    if not record:
        return {
            "phase": "none", "action": None, "instance_id": None,
            "operation_id": None, "active_requests": None, "active_jobs": None,
            "elapsed_ms": 0, "can_restart": False, "can_force": False,
            "owner_pid": None, "child_pid": None, "generation": 0,
            "host": None, "port": int(port), "control": "none",
            "intent": None, "control_address": None, "registry": None,
        }
    state, snapshot = _query_owner(record)
    payload = dict(snapshot or {})
    payload.update({
        "owner_pid": record.get("owner_pid"),
        "child_pid": payload.get("child_pid", record.get("child_pid")),
        "generation": payload.get("generation", record.get("generation")),
        "host": record.get("host"),
        "port": int(record.get("port") or port),
        "control": state,
        "control_address": record.get("control_address"),
        "workdir": record.get("workdir"),
        "registry": record.get("_path"),
        "deployment": str(_deployment_dir(int(record.get("port") or port))),
    })
    if state != "ok":
        payload["phase"] = "unreachable"
        payload.setdefault("can_force", False)
        payload.setdefault("can_restart", False)
    return payload


def _cmd_status(args) -> int:
    port_arg = _resolve_port_arg(args)
    record, live = _select_owner(port_arg)
    if record is None and len(live) > 1 and port_arg is None:
        _log("[main] 本部署有多个所有者，请用 --port 指定要查哪一个：")
        for item in live:
            _log("        --port %s（pid %s）" % (item.get("port"), item.get("owner_pid")))
        return EXIT_REFUSED
    if record is None:
        # 查状态时顺手把过期登记清掉：否则它会在下一次启动/重启时冒充"活实例"。
        _clear_stale_registries(port_arg)
        _clean_stale_pidfile()
    if record is not None:
        port = int(record.get("port") or port_arg or _default_port())
    else:
        port = int(port_arg or _default_port())
    if getattr(args, "json", False):
        # 只输出一行 JSON：把第三方初始化时可能的 print（admin 包初始化会打
        # 环境告警）改道到 stderr，否则脚本解析会被这行噪音带偏。
        with contextlib.redirect_stdout(sys.stderr):
            payload = _status_payload(record, port)
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    else:
        payload = _status_payload(record, port)
        _log("[main] 端口 %d：%s（阶段 %s）"
             % (port, _phase_word(payload.get("phase")), payload.get("phase")))
        if record is not None:
            _log("        owner pid %s · 第 %s 代 · 孩子 pid %s"
                 % (payload.get("owner_pid"), payload.get("generation"),
                    payload.get("child_pid")))
            if payload.get("operation_id"):
                _log("        进行中的操作 operation_id=%s · 剩余 %s 个请求、%s 个后台任务"
                     % (payload.get("operation_id"), payload.get("active_requests"),
                        payload.get("active_jobs")))
            _print_endpoints(record.get("host") or "127.0.0.1", port)
    if record is None:
        return EXIT_NO_OWNER
    if payload.get("control") != "ok":
        return EXIT_UNREACHABLE
    if payload.get("phase") == "ready":
        return EXIT_OK
    return EXIT_BUSY


def _stop_owner(record, args) -> int:
    """停止**整个所有者**：先记录停机意图，再请 worker 排空，等它真退出。"""
    port = int(record.get("port") or _default_port())
    host = record.get("host") or "127.0.0.1"
    owner_pid = int(record.get("owner_pid") or 0)
    client = _owner_client(record, timeout=2.0)
    if client is None:
        _log("[main] 既有实例的控制凭证缺失：保留它，不做处置。")
        return EXIT_UNREACHABLE
    force = bool(getattr(args, "force", False))
    confirm = bool(getattr(args, "confirm", False))
    try:
        current = client.status()
    except Exception as exc:  # noqa: BLE001 - 只是这次问不到
        _log("[main] 控制通道暂时不可用（%s）：保留原实例，不做破坏性处置。"
             % type(exc).__name__)
        return EXIT_UNREACHABLE
    if (current or {}).get("phase") == "unreachable":
        _log("[main] 所有者状态暂不可用（pid %d）：保留它，不做破坏性处置。" % owner_pid)
        return EXIT_UNREACHABLE
    operation = (current or {}).get("operation_id")
    if force:
        remaining = (current or {})
        if not confirm:
            _log("[main] 强制结束必须显式确认。当前操作 operation_id=%s，"
                 "剩余 %s 个请求、%s 个后台任务"
                 % (operation, remaining.get("active_requests"),
                    remaining.get("active_jobs")))
            _log("[main]   确认要中断这些工作再执行："
                 "python main.py --stop --port %d --force --confirm" % port)
            return EXIT_REFUSED
        if not operation:
            _log("[main] 当前没有进行中的操作，不需要强制结束。"
                 "普通停止：python main.py --stop --port %d" % port)
            return EXIT_REFUSED
        try:
            client.force(operation, remaining.get("instance_id") or "", True)
        except control.ControlUnavailable as exc:
            _log("[main] 控制通道暂时不可用（%s）：保留原实例。" % exc.reason)
            return EXIT_UNREACHABLE
        except control.ControlRefused as exc:
            _log("[main] 强制结束被拒绝（%s）：以所有者当前状态为准。" % exc.reason)
            return EXIT_REFUSED
        _log("[main] 已请求强制结束 operation_id=%s（绑定当前代 %s）"
             % (operation, remaining.get("instance_id") or "-"))
    else:
        try:
            receipt = client.begin("stop", "stop-" + secrets.token_hex(6))
        except control.ControlUnavailable as exc:
            _log("[main] 控制通道暂时不可用（%s）：保留原实例，不做破坏性处置。"
                 % exc.reason)
            return EXIT_UNREACHABLE
        except control.ControlRefused as exc:
            snapshot = exc.snapshot or {}
            _log("[main] 所有者拒绝了停止请求（%s）：当前操作 operation_id=%s、阶段 %s"
                 % (exc.reason, snapshot.get("operation_id"), snapshot.get("phase")))
            _log("[main]    → 等它完成，或确认后强退："
                 "python main.py --stop --port %d --force --confirm" % port)
            return EXIT_REFUSED
        operation = receipt.get("operation_id") or operation
        _log("[main] 已受理停止请求 operation_id=%s（所有者 pid %d，第 %s 代）"
             % (operation, owner_pid, (current or {}).get("generation") or "-"))

    started = time.monotonic()
    limit = 0.0
    try:
        limit = float(getattr(args, "wait_timeout", 0) or 0)
    except (TypeError, ValueError):
        limit = 0.0
    last_note = 0.0
    while True:
        if not _pid_alive(owner_pid):
            break
        now = time.monotonic()
        if last_note == 0.0 or now - last_note >= 1.0:
            last_note = now
            live = {}
            try:
                live = client.status()
            except Exception:  # noqa: BLE001 - 退出边缘问不到很正常
                live = {}
            _log("[main]   %s · 剩余 %s 个请求、%s 个后台任务 · 已等待 %.0f 秒 · "
                 "operation_id=%s"
                 % (_phase_word(live.get("phase")), live.get("active_requests"),
                    live.get("active_jobs"), now - started, operation))
        if limit and (now - started) > limit:
            _log("[main] 仍在排空：没有强退，也没有结束任何进程。"
                 "稍后再查： python main.py --status --port %d" % port)
            return EXIT_BUSY
        time.sleep(0.5)
    if not _wait_port_released(host, port, 10.0):
        _log("[main] 所有者进程已退出，但端口 %d 仍被占用：请检查是否有其它程序在监听。"
             % port)
        return EXIT_UNMANAGED
    _log("[main] 已停止（所有者 pid %d 退出，端口 %d 已释放）" % (owner_pid, port))
    return EXIT_OK


def _clean_stale_pidfile() -> None:
    """pid 文件指向的进程已经不是本项目实例时删掉它。

    宝塔等面板是照这个文件去 `kill` 的：owner 被强杀后文件里留着旧 pid，
    pid 被系统复用之后，"停止"按钮就杀到别人头上了。
    """
    try:
        raw = _PIDFILE.read_text(encoding="utf-8").strip()
    except OSError:
        return
    try:
        pid = int(raw)
    except (TypeError, ValueError):
        pid = 0
    if pid > 0 and pid != os.getpid() and _pid_alive(pid):
        lowered = (_cmdline_of(pid) or "").replace(chr(92), "/").lower()
        if "main.py" in lowered or WORKER_MODULE in lowered:
            return
    try:
        _PIDFILE.unlink()
    except OSError:
        return
    _log("[main] 清了过期的 pid 文件：%s（原 pid %s）" % (_PIDFILE, raw or "?"))


def _cmd_clean_stale(args) -> int:
    """只清过期登记：不启动、不停止、不结束任何进程。"""
    port_arg = _resolve_port_arg(args)
    removed = _clear_stale_registries(port_arg)
    _clean_stale_pidfile()
    scope = ("端口 %d" % int(port_arg)) if port_arg is not None else "全部端口"
    if not removed:
        _log("[main] 没有需要清理的过期登记（%s）" % scope)
        return EXIT_OK
    _log("[main] 已清理 %d 份过期登记（%s）" % (len(removed), scope))
    return EXIT_OK


def _env_sync_module():
    """加载 admin/env_sync.py（不碰 admin 包的初始化，见 _load_env_sync_module）。"""
    return _load_env_sync_module()


def _cmd_env_diff() -> int:
    """只列出 `.env` 里缺少的分节，不写任何文件。"""
    env_file = ROOT / ".env"
    example = ROOT / ".env.example"
    if not example.is_file():
        _log("[main] 找不到 .env.example：%s" % example)
        return EXIT_FAILURE
    if not env_file.is_file():
        _log("[main] 还没有 .env：复制模板即可 —— copy .env.example .env")
        return EXIT_OK
    try:
        result = _env_sync_module().sync_env(env_file, example, dry_run=True)
    except Exception as exc:  # noqa: BLE001
        _log("[main] 比对失败：%s" % exc)
        return EXIT_FAILURE
    if not result.changed:
        _log("[main] .env 与模板一致，没有需要补齐的分节")
        return EXIT_OK
    _log("[main] .env 缺少 %d 个分节 / %d 个配置项："
         % (len(result.added_sections), len(result.added_keys)))
    for title in result.added_sections:
        _log("        · %s" % title)
    if result.sensitive:
        _log("[main] 其中敏感项需要人工核对（不会自动写入）：%s"
             % "、".join(sorted(set(result.sensitive))))
    _log("[main] 写入（注释形式，不改变行为）：python main.py --env-sync")
    return EXIT_OK


def _cmd_env_sync() -> int:
    """把缺失分节追加进 `.env`（注释形式，原文件先备份成 .env.bak）。"""
    env_file = ROOT / ".env"
    example = ROOT / ".env.example"
    if not example.is_file():
        _log("[main] 找不到 .env.example：%s" % example)
        return EXIT_FAILURE
    if not env_file.is_file():
        _log("[main] 还没有 .env：复制模板即可 —— copy .env.example .env")
        return EXIT_OK
    try:
        result = _env_sync_module().sync_env(env_file, example)
    except Exception as exc:  # noqa: BLE001
        _log("[main] 补齐失败：%s" % exc)
        return EXIT_FAILURE
    if not result.changed:
        _log("[main] .env 已是最新，无需补齐")
        return EXIT_OK
    _log("[main] 已追加 %d 个分节 / %d 个配置项到 %s"
         % (len(result.added_sections), len(result.added_keys), env_file))
    for title in result.added_sections:
        _log("        · %s" % title)
    if result.backup is not None:
        _log("[main] 原文件已备份：%s" % result.backup)
    if result.sensitive:
        _log("[main] 敏感项需人工核对（未写入）：%s"
             % "、".join(sorted(set(result.sensitive))))
    _log("[main] 追加的都是注释行，取消行首 # 才生效；默认值由代码兜住")
    return EXIT_OK


def _cmd_stop(args) -> int:
    port_arg = _resolve_port_arg(args)
    _load_control()
    record, live = _select_owner(port_arg)
    if record is not None:
        return _stop_owner(record, args)
    if len(live) > 1 and port_arg is None:
        _log("[main] 本部署有多个所有者，请用 --port 指定要停哪一个：")
        for item in live:
            _log("        --port %s（pid %s）" % (item.get("port"), item.get("owner_pid")))
        return EXIT_REFUSED
    port = int(port_arg or _default_port())
    outcome = _drain_orphan(port, origin="stop", wait=_orphan_wait(args))
    if outcome == "drained":
        _wait_port_released("127.0.0.1", port, 10.0)
        _log("[main] 已停止（上一代 worker 已正常排空退出，端口 %d 已释放）" % port)
        return EXIT_OK
    if outcome == "draining":
        _log("[main] 上一代 worker 仍在排空：没有强退，稍后再查："
             "python main.py --status --port %d" % port)
        return EXIT_BUSY
    if outcome == "unreachable":
        _log("[main] 上一代 worker 还活着但状态暂不可用：保留它，不做处置。")
        return EXIT_UNREACHABLE
    _log("[main] 没有找到运行中的所有者（端口 %d）" % port)
    return EXIT_NO_OWNER


def _wait_until_ready(record, args, *, avoid_instance=None, label="换代") -> int:
    """等所有者回到 ready：先读登记里的 phase_hint，必要时连一次控制通道复核。

    只在这里做等待，别在调用方各写一遍 —— 两份实现各自改一点，最后就变成
    「有的路径秒回、有的路径卡十分钟」。
    """
    port = int(record.get("port") or _default_port())
    client = _owner_client(record, timeout=2.0)
    deadline = time.monotonic() + _orphan_wait(args)
    last_note = 0.0
    started = time.monotonic()
    while True:
        current = {}
        if client is not None:
            try:
                current = client.status()
            except Exception:  # noqa: BLE001 - 换代空档里问不到很正常
                current = {}
        phase = current.get("phase")
        instance = current.get("instance_id")
        if phase == "ready" and instance and instance != avoid_instance:
            _log("[main] 新一代已就绪：instance_id=%s（第 %s 代）"
                 % (instance, current.get("generation")))
            _print_endpoints(record.get("host") or "127.0.0.1", port)
            return EXIT_OK
        if not _pid_alive(int(record.get("owner_pid") or 0)):
            _log("[main] 原所有者已退出：改为后台拉起，直到服务就绪。")
            return _start_detached(record.get("host") or "127.0.0.1", port, args)
        now = time.monotonic()
        if last_note == 0.0 or now - last_note >= 3.0:
            last_note = now
            # unreachable 是换代空档里的正常现象（旧代已退、新代还没接上管道），
            # 不要把它当成一行「状态暂不可用 · 剩余 None」的噪音刷屏。
            if phase and phase != "unreachable":
                _log("[main]   %s · 剩余 %s 个请求、%s 个后台任务 · 已等 %.0f/%.0f 秒"
                     % (_phase_word(phase), current.get("active_requests"),
                        current.get("active_jobs"), now - started,
                        _orphan_wait(args)))
            else:
                _log("[main]   %s进行中…（旧代正在排空）· 已等 %.0f/%.0f 秒"
                     % (label, now - started, _orphan_wait(args)))
        if now > deadline:
            _log("[main] 仍在进行（没有强退）：稍后查看 python main.py --status")
            return EXIT_BUSY
        time.sleep(0.5)


def _restart_owner(record, args) -> int:
    """只重启 worker：所有者继续活着，旧代排空退出后开下一代。"""
    port = int(record.get("port") or _default_port())
    client = _owner_client(record, timeout=2.0)
    if client is None:
        _log("[main] 既有实例的控制凭证缺失：保留它，不做处置。")
        return EXIT_UNREACHABLE
    try:
        before = client.status()
    except Exception as exc:  # noqa: BLE001
        _log("[main] 既有实例状态暂不可用（%s）：保留它，不做处置。"
             % type(exc).__name__)
        return EXIT_UNREACHABLE
    if (before or {}).get("phase") == "unreachable":
        _log("[main] 既有实例状态暂不可用：保留它，不做处置。")
        return EXIT_UNREACHABLE
    old_instance = (before or {}).get("instance_id")
    operation = "restart-" + secrets.token_hex(6)
    try:
        receipt = client.begin("restart", operation)
    except control.ControlUnavailable as exc:
        _log("[main] 控制通道暂时不可用（%s）：保留原实例。" % exc.reason)
        return EXIT_UNREACHABLE
    except control.ControlRefused as exc:
        snapshot = exc.snapshot or {}
        if exc.reason == "conflict":
            # 手快敲了两次：上一次换代还在跑。等它走完就算成功，不要再塞一个请求
            # （监督器会一直拒，用户看到的就是「命令失败」，其实服务好好的）。
            _log("[main] 已有一次重启/停止在进行（operation_id=%s，阶段 %s）：等它完成"
                 % (snapshot.get("operation_id"), snapshot.get("phase")))
            remaining = snapshot.get("instance_id")
            return _wait_until_ready(record, args, avoid_instance=remaining, label="一次进行中的操作")
        _log("[main] 所有者拒绝了重启请求（%s）：当前操作 operation_id=%s、阶段 %s"
             % (exc.reason, snapshot.get("operation_id"), snapshot.get("phase")))
        _log("[main]    → 等它完成，或停止整个所有者："
             "python main.py --stop --port %d" % port)
        return EXIT_REFUSED
    operation = receipt.get("operation_id") or operation
    _log("[main] 已受理重启请求 operation_id=%s（原 instance_id=%s）"
         % (operation, old_instance or "-"))
    return _wait_until_ready(record, args, avoid_instance=old_instance)


def _report_existing(record, args) -> int:
    """第二次普通启动：显示"既有实例正在…"与连接信息后返回，绝不动它。"""
    port = int(record.get("port") or _default_port())
    state, snapshot = _query_owner(record)
    phase = (snapshot or {}).get("phase") if state == "ok" else "unreachable"
    _log("[main] 既有实例%s（pid %s，第 %s 代，阶段 %s）"
         % (_phase_word(phase), record.get("owner_pid"),
            (snapshot or {}).get("generation") or "-", phase))
    _print_endpoints(record.get("host") or "127.0.0.1", port)
    if state != "ok":
        _log("[main]   控制通道暂时不可用：状态暂不可用。未做任何处置，原实例继续运行。")
        _log("[main]   稍后再查： python main.py --status --port %d" % port)
        return EXIT_UNREACHABLE
    operation = (snapshot or {}).get("operation_id")
    if operation:
        _log("[main]   进行中的操作 operation_id=%s（剩余 %s 个请求、%s 个后台任务）"
             % (operation, (snapshot or {}).get("active_requests"),
                (snapshot or {}).get("active_jobs")))
    _log("[main]   重启到最新: python main.py（不带参数即可）")
    _log("[main]   停止服务  : python main.py --stop --port %d" % port)
    _log("[main] --serve 只负责启动：既有实例不动，未启动新的实例。")
    if phase == "ready":
        return EXIT_OK
    return EXIT_BUSY


def _handle_busy_port(host: str, port: int, force: bool = False) -> int:
    """端口被占时的处置：只做诊断，不据"监听此端口"推导归属。

    本项目的活实例与支持协议的孤儿已经在更早的分支处理过；走到这里还占着端口
    的，要么是别的程序，要么是没有控制协议的旧版进程 —— 两种都**不默认杀**。
    返回 EXIT_OK 表示可以继续启动，其它值表示本次到此为止。
    """
    if not _port_in_use(host, port):
        return EXIT_OK
    pids = _listener_pids(port)
    if not pids:
        _log("❌ 端口 %d 已被占用，但无法识别占用进程的 pid（可能权限不足，"
             "试试以管理员/root 运行）。" % port)
        _log("    → 或改用其他端口： python main.py --port %d" % (port + 1))
        return EXIT_PORT_FOREIGN
    commands = {pid: _cmdline_of(pid) for pid in pids}
    ancestors = _ancestor_pids() | {os.getpid()}
    danger = [pid for pid in pids if pid in ancestors]
    if danger:
        _log("❌ 端口 %d 的占用进程 %s 是本进程的祖先（终端/启动器），"
             "拒绝结束以免杀掉你自己。" % (port, danger))
        _log("    → 请手动处理，或改用其他端口。")
        return EXIT_PORT_FOREIGN
    ours = [pid for pid in pids if _looks_like_our_service(commands.get(pid, ""))]
    if force:
        _log("[main] ⚠️  --force：结束端口 %d 上的占用进程 %s（会中断在途工作）"
             % (port, pids))
        for pid in pids:
            _log("    → 结束 pid %d" % pid)
            _terminate_tree(pid)
        if not _wait_port_released(host, port, _RESTART_WAIT):
            _log("❌ 端口 %d 在 %.0fs 内仍未释放，本次不启动。"
                 % (port, _RESTART_WAIT))
            return EXIT_PORT_FOREIGN
        _log("[main] 端口已释放，继续启动。")
        return EXIT_OK
    if ours:
        _print_manual_recovery(
            ours[0], port,
            reason="端口 %d 仍被本项目的旧实例占用（没有控制协议，"
                   "无法请求它正常排空）。" % port)
        return EXIT_UNMANAGED
    _log("❌ 端口 %d 已被占用，无法启动（占用者不是本项目进程）。" % port)
    for pid in pids:
        _log(_describe_pid(pid))
    _log("    → 确认它确实该停，再强制接管： python main.py --force")
    _log("    → 或改用其他端口： python main.py --port %d" % (port + 1))
    _log("    提示：同一端口只应由一个管理器负责（systemd 或宝塔面板，二选一）。")
    return EXIT_PORT_FOREIGN


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _tail_new_lines(path: Path, offset: int) -> tuple[list, int]:
    """读 path 从 offset 之后**完整的**新增行，返回 (行列表, 新 offset)。

    只吃到最后一个是换行的位置：多字节字符被截在中间时宁可下一轮再读，
    也不要把半截中文打进控制台。文件被轮转/截断时自动从头开始。

    解码按 UTF-8 优先、失败再退 GBK/CP936：升级前写下的旧日志是本地编码，
    升级后新日志是 UTF-8（`_child_env` 强制），两种都得能读。
    """
    size = _file_size(path)
    if size < offset:  # 被截断（重启时清过日志）
        offset = 0
    if size <= offset:
        return [], offset
    try:
        with open(path, "rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
    except OSError:
        return [], offset
    cut = chunk.rfind(b"\n")
    if cut < 0:
        return [], offset
    body = chunk[:cut + 1]
    text = _decode_log_bytes(body)
    return [line for line in text.splitlines() if line.strip()], offset + len(body)


def _decode_log_bytes(body: bytes) -> str:
    """把日志字节解成文本：UTF-8 优先，失败退 GBK/CP936，最后才 replace。"""
    for enc in ("utf-8", "gbk", "cp936"):
        try:
            return body.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return body.decode("utf-8", "replace")


def _is_interactive() -> bool:
    """当前进程是不是「人在终端里敲的」（stdout 是 tty）。"""
    try:
        return bool(sys.stdout) and sys.stdout.isatty()
    except Exception:  # noqa: BLE001 - 判断不了就当非交互（走后台语义）
        return False


def _follow_log(path: Path, *, backfill_bytes: int = 8192) -> int:
    """在当前窗口实时跟随日志，直到 Ctrl+C（不影响后台服务）。

    解决的是「关键日志看不到」：`python main.py` 默认把服务交给后台所有者后
    就返回，worker 的启动日志、平台装配结果、定时任务初始化全在
    `logs\\admin.log` 里，没人看。这里把尾巴接上，出错也只丢行、不退出。
    """
    if not path.is_file():
        _log("[main] 日志文件还不存在：%s" % path)
        return EXIT_OK
    size = _file_size(path)
    offset = max(0, size - backfill_bytes)
    lines, offset = _tail_new_lines(path, offset)
    if offset and lines:
        lines = lines[1:]  # 从文件中间起读时，首行可能是半截
    for line in lines:
        _log("   \u2502 " + line.rstrip())
    _log("[main] 正在跟随 %s（Ctrl+C 只停止跟随，服务继续运行）" % path)
    try:
        while True:
            lines, offset = _tail_new_lines(path, offset)
            for line in lines:
                _log("   \u2502 " + line.rstrip())
            time.sleep(0.5)
    except KeyboardInterrupt:
        _log("[main] 已停止跟随（服务仍在运行）")
        return EXIT_OK


def _start_detached(host: str, port: int, args) -> int:
    """没有所有者时：后台拉起服务，等到 ready 再把命令行还给你。

    为什么不在前台启动：`--restart` / `--reload` 是手动「重载服务」的命令，
    敲完就该拿回提示符。旧行为在没有活实例时退化成常驻前台 supervisor，
    现场表现就是「这条命令卡住不动、只有 Ctrl+C 才回来」，而服务其实早就起来了。
    拉起方式与 scripts/daemon.ps1 一致：脱离当前会话 + 输出落 logs\\service.*.log。
    """
    out_log = LOGS / "service.out.log"
    err_log = LOGS / "service.err.log"
    # 必须带 --serve：否则孩子会按默认语义再走一次「没有所有者 → 后台拉起」，
    # 一层层套下去就是进程爆炸。--serve 是唯一「就地常驻」的入口。
    command = [PY, str(ROOT / "main.py"), "--serve", "--port", str(port)]
    if host:
        command += ["--host", str(host)]
    kwargs: dict = {"cwd": str(ROOT), "env": _child_env(), "close_fds": True}
    try:
        with open(out_log, "a", encoding="utf-8", errors="replace") as stdout_handle, \
                open(err_log, "a", encoding="utf-8", errors="replace") as stderr_handle:
            # _spawn_detached：先试 CREATE_BREAKAWAY_FROM_JOB，把服务从当前终端
            # 的 Job 对象里摘出去 —— 否则用户关掉这个 cmd，服务会被一起收走。
            popen, _flags = _spawn_detached(
                command, stdout=stdout_handle, stderr=stderr_handle, **kwargs)
    except Exception as exc:  # noqa: BLE001 - 拉不起来要给可读原因
        _log("[main] ❌ 后台拉起失败：%s" % exc)
        return EXIT_FAILURE

    _log("[main] 没有运行中的所有者：改为后台拉起（pid %d，不占用当前窗口）"
         % popen.pid)
    _print_endpoints(host or "127.0.0.1", port)
    # 从这里开始把子进程的启动日志实时转显：不给它，用户只能看到「启动中…已等 N 秒」
    # 这种什么都没有的行，完全不知道卡在哪一步。
    _log("[main] 启动日志（同时写入 logs\\service.out.log）：")
    offset = _file_size(out_log)
    budget = _orphan_wait(args)
    started = time.monotonic()
    deadline = started + budget
    last_note = 0.0
    child_gone = False
    while True:
        lines, offset = _tail_new_lines(out_log, offset)
        for line in lines[-30:]:
            _log("   \u2502 " + line.rstrip())
        record = _find_live_owner(port)
        if record is not None:
            # 先看登记里的 phase_hint（毫秒级），只有它说 ready 才去连控制通道复核。
            # 反过来（每次都连管道 / 每次都冷启动 python 查状态）会让这条命令在
            # 冷启动期间一直停在「启动中」，用户看到的就是卡住。
            phase = str(record.get("phase_hint") or "starting")
            if phase == "ready":
                state, snapshot = _query_owner(record)
                if state == "ok" and (snapshot or {}).get("phase") == "ready":
                    _log("[main] 服务已就绪（pid %s，第 %s 代）。"
                         % (record.get("owner_pid"),
                            (snapshot or {}).get("generation")
                            or record.get("generation") or "-"))
                    _print_endpoints(record.get("host") or host or "127.0.0.1", port)
                    return EXIT_OK
            elif phase == "failed":
                _log("[main] 新一代启动失败：查看 logs\\admin.log 与 logs\\service.err.log")
                return EXIT_FAILURE
        if popen.poll() is not None:
            # 孩子退出不一定是失败。两种情况都算正常：
            #   1. 另一个所有者（互斥挡住的那些）已经就绪；
            #   2. 另一个所有者正在启动 —— 它会把服务带起来，我们接着等它。
            # 只有「孩子没了、也没有任何所有者」才是真的失败。
            live = _find_live_owner(port)
            if live is not None:
                if str(live.get("phase_hint") or "") == "ready":
                    _log("[main] 服务已就绪（pid %s，第 %s 代）。"
                         % (live.get("owner_pid"), live.get("generation") or "-"))
                    _print_endpoints(live.get("host") or host or "127.0.0.1", port)
                    return EXIT_OK
                if not child_gone:
                    child_gone = True
                    _log("[main] 另一个所有者正在启动（pid %s）：接着等它就绪"
                         % live.get("owner_pid"))
            else:
                _log("[main] 后台进程已退出（code=%s）：查看 logs\\service.err.log"
                     % popen.returncode)
                return EXIT_FAILURE
        now = time.monotonic()
        if now > deadline:
            _log("[main] 等待就绪超时（%.0f 秒）：它仍在后台启动，稍后确认："
                 "python main.py --status --port %d" % (budget, port))
            return EXIT_BUSY
        if last_note == 0.0 or now - last_note >= 10.0:
            last_note = now
            _log("[main]   …已等 %.0f 秒（日志见上方；Ctrl+C 只退出本次等待，"
                 "后台启动不受影响）" % (now - started))
        time.sleep(1.0)


def _wants_foreground(args) -> bool:
    """默认语义下要不要「占住这个窗口」把服务跑起来。

    判定顺序（先明确意图，再看环境）：

    * `--detach`：明确要后台（守护脚本 / 计划任务 / 不想占窗口）。
    * `--serve`：本来就是前台常驻（守护脚本用它拉起所有者）。
    * `--restart` / `--reload`：`scripts\\restart.ps1` 等脚本靠「等就绪就返回」
      拿退出码，保持后台语义 —— 改成前台会让这些脚本永远不返回。
    * 其余（人在终端里敲 `python main.py`）：**前台常驻 + 实时日志**。
      后台拉起会让窗口在服务就绪后立刻还回提示符，平台装配、定时任务初始化、
      账号池加载这些关键启动日志只留在 `logs\\admin.log` 里 —— 这就是「关键日志
      无法显示在这个启动的 cmd 内」的根因。
    """
    if getattr(args, "detach", False):
        return False
    if getattr(args, "serve", False):
        return True
    if getattr(args, "restart", False) or getattr(args, "reload", False):
        return False
    return _is_interactive()


def _cmd_start(args) -> int:
    """普通启动 / --restart：先问所有者状态，再决定是报状态、重启还是启动。"""
    # 真正启动时才写 .env（--status / --stop 不碰用户文件），且只写带 @new 的分节。
    synced = _sync_env_sections()
    if synced:
        _log("[main] .env 已自动追加 %d 个新配置分节（均为注释形式，"
             "取消行首 # 即可生效）：" % len(synced))
        for title in synced:
            _log("        · %s" % title)
        _log("[main]   原文件已备份为 .env.bak；不取消注释也能正常跑（代码默认值兜底）")
    elif _ENV_PENDING:
        _log("[main] 提示：模板里有 %d 个新配置分节尚未写入 .env，"
             "查看：python main.py --env-diff" % len(_ENV_PENDING))
    host, port = _resolve_host_port(args)
    if os.name == "nt" and not _port_in_use(host, port) and _windows_reserved_port(port):
        _log("[main] ⚠️  端口 %d 落在 Windows 保留段（Hyper-V / WSL / Docker / winnat）："
             "现在没人监听，但绑定会直接失败（10013），netstat 也查不到占用者。" % port)
        _log("    → 换一个端口：python main.py --port %d" % (int(port) + 1))
        _log("    → 查看保留段：netsh interface ipv4 show excludedportrange protocol=tcp")
    serve = bool(getattr(args, "serve", False))
    foreground = _wants_foreground(args)
    live = _find_live_owner(port)
    if live is not None:
        if serve:
            # 启动器语义（守护脚本 / systemd）：已经在跑就只报告，绝不打断。
            return _report_existing(live, args)
        # 默认语义：把正在跑的那份换成最新 .env 与磁盘上的代码，幂等。
        rc = _restart_owner(live, args)
        if foreground and rc == EXIT_OK:
            # 换代完成：把这个窗口接到 worker 日志上。否则「关键日志」（平台装配、
            # 定时任务初始化、账号池加载）只落在 logs\admin.log 里，窗口直接还回
            # 提示符，用户只能自己去翻文件。
            return _follow_log(LOGS / "admin.log")
        return rc
    removed = _clear_stale_registries(port)
    if removed:
        _log("[main] 清理了已退出的所有者登记：%s" % ", ".join(removed))
        _clean_stale_pidfile()
    if not serve and not foreground:
        # 默认语义且当前没实例：后台拉起，等到就绪再把提示符还给你。
        # 前台常驻留给 --serve（守护脚本 / systemd）与交互式终端（见 _wants_foreground）。
        return _start_detached(host, port, args)
    if foreground and not serve:
        _log("[main] 交互式启动：服务在本窗口前台常驻，worker 日志实时显示。")
        _log("[main]   后台启动并立即返回：python main.py --detach")
        _log("[main]   只看日志不启动：python main.py --logs")
    outcome = _drain_orphan(port, origin="start", wait=_orphan_wait(args))
    if outcome == "unreachable":
        _print_manual_recovery(
            None, port,
            reason="上一代 worker 还活着，但控制通道暂时不可用（状态暂不可用）。")
        return EXIT_UNREACHABLE
    if outcome == "draining":
        _log("[main] 上一代 worker 仍在排空：本次不接管，也不强杀。")
        _log("[main]   稍后再试，或查看状态： python main.py --status --port %d" % port)
        return EXIT_BUSY
    if outcome == "drained":
        if not _wait_port_released(host, port, _RESTART_WAIT):
            _print_manual_recovery(
                None, port,
                reason="上一代已退出，但端口 %d 在 %.0fs 内仍被占用。"
                       % (port, _RESTART_WAIT))
            return EXIT_UNMANAGED
        _log("[main] 已接管端口 %d。" % port)
    busy = _handle_busy_port(host, port, force=bool(getattr(args, "force", False)))
    if busy != EXIT_OK:
        return busy

    # 部署安全检查（沿用原行为：只告警，不阻止启动）
    secret = os.getenv("ADMIN_JWT_SECRET", "")
    if not secret or secret.startswith("workbuddy-admin-jwt-secret-please-change"):
        _log("⚠️  未设置强 ADMIN_JWT_SECRET，将使用默认弱密钥 —— "
             "部署请务必通过环境变量覆盖！")
    if not os.getenv("ADMIN_PASSWORD", "") or not os.getenv("ADMIN_USERNAME", ""):
        _log("⚠️  未配置 ADMIN_USERNAME / ADMIN_PASSWORD，后台登录将返回 503。")
        _log("    请在 .env 中设置这两项后重启（已不再提供 admin/admin123 默认口令）。")

    # 最后一道防重复：进程级互斥。同一部署同一端口只允许一个所有者活着，
    # 否则 owner.json 会被后来者覆盖，旧的那个既不在登记里又还在跑。
    if not _acquire_owner_mutex(port):
        # 锁只有「活着的另一个主人」才有意义。登记里查不到活的所有者时，
        # 说明这是残留句柄（进程被杀 / 句柄没关干净），此时宁可放弃互斥也要
        # 把服务拉起来 —— 因为「起不来」比「理论上可能重复」严重得多。
        if _find_live_owner(port) is not None:
            _log("[main] 本部署端口 %d 已有所有者进程：本次不重复启动。" % port)
            _log("[main]   查看状态 : python main.py --status --port %d" % port)
            _log("[main]   重启到最新: python main.py")
            return EXIT_OK
        _log("[main] 发现残留的所有者互斥锁（没有活的所有者）：忽略它继续启动")

    supervisor = Supervisor(host=host, port=port, app_target=_app_target(), args=args)
    _log("[main] 单端口服务启动中：")
    _print_endpoints(host, port)
    _log("[main] 按 Ctrl+C 停止（会先排空在途请求，不强退）。")
    return supervisor.run()


def _print_duplicate_running(record) -> int:
    """重复启动的快速出口：不导入 admin、不做依赖自检，几百毫秒内返回。"""
    port = int(record.get("port") or _default_port())
    _log("[main] 既有实例正在运行（pid %s，端口 %d）：本次不启动新实例。"
         % (record.get("owner_pid"), port))
    _log("[main]   重启到最新 : python main.py（默认行为就是重启）")
    _log("[main]   停止服务   : python main.py --stop --port %d" % port)
    _log("[main]   查看状态   : python main.py --status --port %d" % port)
    return EXIT_OK


def _early_duplicate_exit(argv) -> int | None:
    """在依赖自检与重导入之前，先看这个端口上是不是已经有活的主人。

    为什么必须提到最前面：`_interpreter_with_deps()` 会当场 import sqlalchemy /
    uvicorn / fastapi / redis / pymysql，本机冷启动一次约 36 秒、峰值 90MB。
    守护脚本每 10 秒探活一次；重复实例如果先花 36 秒导入再打印「已在运行」，
    进程就会在内存里堆成一排（任务管理器里看着像「无限重启、不回收」）。
    这里只读 owner.json 登记 + 查 pid，不做任何重导入。
    """
    argv = list(argv or [])
    # 这些模式要对既有实例做事，必须走完整路径，不能被当成「重复启动」
    passthrough = {"--status", "--stop", "--restart", "--reload", "--force",
                   "--clean-stale", "--env-sync", "--env-diff", "-h", "--help"}
    if any(arg in passthrough for arg in argv):
        return None
    raw_port = None
    for index, arg in enumerate(argv):
        if arg == "--port" and index + 1 < len(argv):
            raw_port = argv[index + 1]
        elif arg.startswith("--port="):
            raw_port = arg.split("=", 1)[1]
    try:
        port = int(raw_port) if raw_port is not None else _default_port()
    except (TypeError, ValueError):
        return None
    try:
        record = _find_live_owner(port)
    except Exception:  # noqa: BLE001 - 检查失败就退回完整启动路径，行为不变
        return None
    if record is None:
        return None
    return _print_duplicate_running(record)


def main(argv=None) -> int:
    early_argv = list(sys.argv[1:] if argv is None else argv)
    # 崩溃取证：先报告「上一次没正常结束」的运行，再登记本次运行。
    # 只在真正会拉起/守护服务的路径上做（--status / --stop 这类查询不该写标记）。
    _report_unended_runs()
    _write_run_marker("supervisor")
    try:
        return _main_inner(early_argv, argv)
    finally:
        _clear_run_marker("supervisor")


def _main_inner(early_argv: list, argv) -> int:
    # 重复启动的快速出口只在 --serve（守护脚本 / systemd）下有意义：那时「再启动
    # 一次」是误操作，必须几百毫秒内说完就退。默认模式（什么参数都不给）的语义
    # 是「让服务跑到最新」，本来就要读登记、走控制通道，不能在这里被拦掉。
    if "--serve" in early_argv:
        duplicate = _early_duplicate_exit(early_argv)
        if duplicate is not None:
            return duplicate
    # 依赖自检：当前解释器缺包则自动切换到带依赖的虚拟环境
    # （修复系统 Python 缺 pymysql 导致启动即崩退出）
    py = _interpreter_with_deps()
    if py is None:
        _log("❌ 当前 Python 缺少依赖：" + ", ".join(_REQUIRED_DEPS))
        _log("   请先安装：pip install -r requirements.txt，"
             "或激活已装好依赖的虚拟环境后再运行。")
        return EXIT_MISSING_DEPS
    if py != sys.executable:
        _log("[main] 当前解释器缺依赖，自动改用虚拟环境：%s" % py)
        forward = list(early_argv)
        os.execv(py, [py, os.path.abspath(__file__)] + forward)

    ap = argparse.ArgumentParser(
        description="MiraiHub 一键启动（单端口：管理后台 + 内嵌网关）")
    # 默认值设为 None：用来区分"命令行显式指定"与"没写、应回落到 .env"。
    # 若默认写成 0.0.0.0/8790，就分不清用户是否真的要这个值，也就无法让
    # 命令行压过 .env（见 _resolve_host_port）。
    ap.add_argument("--host", default=None,
                    help="监听地址（默认取 ADMIN_HOST，再默认 0.0.0.0）")
    ap.add_argument("--port", type=int, default=None,
                    help="服务端口（默认取 ADMIN_PORT，再默认 8790）")
    ap.add_argument("--serve", action="store_true",
                    help="前台常驻启动（守护脚本 / systemd 用）。不给它就是"
                         "「让服务以最新 .env 与代码跑起来，然后交还命令行」")
    ap.add_argument("--detach", action="store_true",
                    help="强制后台拉起：等到服务就绪就交还命令行（不占窗口）。"
                         "在终端里直接跑 python main.py 时默认是前台常驻 + 实时日志，"
                         "要回到「拉起即返回」的老行为就加它")
    ap.add_argument("--logs", action="store_true",
                    help="不启动也不重启任何东西，只在本窗口跟随 logs\\admin.log"
                         "（Ctrl+C 退出跟随，服务继续运行）")
    ap.add_argument("--restart", action="store_true",
                    help="重启的显式写法。默认行为已经是重启，保留它只为兼容旧脚本")
    ap.add_argument("--reload", action="store_true",
                    help="--restart 的别名，同样只为兼容旧脚本")
    ap.add_argument("--force", action="store_true",
                    help="强制：启动时结束占用端口的进程；与 --stop 一起用时需要 --confirm")
    ap.add_argument("--confirm", action="store_true",
                    help="与 --stop --force 一起用：确认中断当前一代的在途工作")
    ap.add_argument("--stop", action="store_true",
                    help="停止本部署运行中的所有者（先排空，不强杀）")
    ap.add_argument("--status", action="store_true",
                    help="查询本部署所有者状态（脚本探活用；配 --json 输出一行 JSON）")
    ap.add_argument("--clean-stale", action="store_true",
                    help="只清理已退出/pid 被复用的过期所有者登记，不启动也不停止任何进程")
    ap.add_argument("--env-sync", action="store_true",
                    help="把 .env.example 里新增的分节补进 .env（注释形式，不改行为）")
    ap.add_argument("--env-diff", action="store_true",
                    help="只看 .env 与 .env.example 的差异，不写任何文件")
    ap.add_argument("--json", action="store_true",
                    help="与 --status 一起用：只输出一行 JSON")
    ap.add_argument("--wait-timeout", type=float, default=0.0,
                    help="等待排空/重启的最长秒数；0（默认）表示不限，绝不自动强退")
    args = ap.parse_args(argv)
    # --reload 与 --restart 完全同一路径：只是让人按「重载」的语义去用。
    if getattr(args, "reload", False):
        args.restart = True

    if args.stop:
        return _cmd_stop(args)
    if args.env_diff:
        return _cmd_env_diff()
    if args.env_sync:
        return _cmd_env_sync()
    if args.clean_stale:
        return _cmd_clean_stale(args)
    if args.status:
        return _cmd_status(args)
    if args.logs:
        return _follow_log(LOGS / "admin.log")
    return _cmd_start(args)

if __name__ == "__main__":  # pragma: no cover - 脚本入口
    sys.exit(main())
