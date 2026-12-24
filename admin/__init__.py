"""MiraiHub 管理后台（多账号反代 + API Key 网关）。

## 为什么这里要预热模块别名

WorkBuddy 的实现已搬进 `admin/workbuddy/core/`，`admin/backend.py` 等旧路径
保留为**模块别名**（`sys.modules[__name__] = 真模块`）。

别名有一个时序陷阱：如果第一次 `import admin.backend` 发生在
`client_profile` 正在初始化的过程中（`client_profile` 内部有
`from admin.backend import stable_device_id`），就会出现
「部分初始化的模块」→ ImportError。

在包初始化时**先**把真模块装进 `sys.modules`，后续任何时序都拿到完整对象。
这一步只是固定导入顺序，不改变任何行为。
"""
from __future__ import annotations

import logging as _logging

#: 包初始化阶段的别名装配日志（早于任何业务 logger，所以自带一个）。
_logger = _logging.getLogger("admin")


def _install_legacy_redirects() -> None:
    """装上「旧路径 → 新分包」的**懒重定向**（`admin/_compat.py`）。

    ## 为什么必须装在**最前面**

    根目录那一百来个模块已经按职责迁进 `admin/{accounts,jobs,routing,networking,
    observability,access,clients,media,runtime,billing_services}/` 与
    `admin/platform/<平台>/`。而包初始化**过程中**就会有模块写
    `from admin import scheduler` / `from admin.pool import …`（例如 workbuddy 的
    core 模块）—— 那时 `admin/__init__.py` 还没执行完，重定向若装在最后就会
    「cannot import name 'scheduler' from partially initialized module 'admin'」。

    `_compat` 用 `sys.meta_path` 做**按需**重定向：不 eager import 任何模块，
    只有真的有人 import 旧路径时才转到新位置（`python -m admin.<旧模块>` 也支持）。
    所以迁移是纯文件移动，行为零变化。
    """
    try:
        from . import _compat  # noqa: F401 - 装 meta_path 重定向，模块本身不直接用
    except Exception as exc:  # noqa: BLE001 - 装不上不能挡住整个包
        _logger.warning("旧路径重定向装不上（%s）：`from admin.<模块>` 的旧写法会 "
                        "ImportError，新路径不受影响", exc)


#: 越早越好：下面 `_install_module_aliases()` 会立刻 import 一批 workbuddy core
#: 模块，它们内部就有旧路径引用。
_install_legacy_redirects()


def _install_module_aliases() -> None:
    """把 WorkBuddy 的旧模块路径指向新实现（幂等）。

    只处理「已搬家」的模块；新模块不存在时静默跳过，
    这样裁剪掉 workbuddy 目录的部署仍然可用。

    **必须跳过 `converter` 还在初始化的情况**：
    `admin/platform/workbuddy/core/backend.py` 在导入期就
    `from converter import BACKEND, CredentialError, CredentialManager`。
    如果这次 `import admin` 是被 `converter` 自己触发的（converter 顶部
    `from admin.upstream_errors import ...` 就会触发），那么此刻 converter
    模块对象已存在、但只执行了一半，`CredentialManager` 还没定义 ——
    `importlib.import_module` 抛 ImportError 后被下面的 `except` 吞掉，
    于是别名**静默装不上**。

    「吞异常」在这里是陷阱：装配失败长得和「平台目录被裁掉」一模一样，
    排查时完全看不出区别。所以 converter 正在初始化时，只跳过 backend
    这一项（它是唯一反向依赖 converter 的），其余别名照装。
    """
    import importlib
    import sys


    #: converter 是否仍在初始化中（模块对象在、但关键属性还没建出来）。
    _pending = sys.modules.get("converter")
    converter_loading = _pending is not None and not hasattr(
        _pending, "CredentialManager")

    pairs = (
        # 旧路径 -> 新路径
        ("admin.backend", "admin.platform.workbuddy.core.backend"),
        ("admin.wb_login", "admin.platform.workbuddy.core.wb_login"),
        ("admin.credential_codec", "admin.platform.workbuddy.core.credential_codec"),
        ("admin.turing_token", "admin.platform.workbuddy.core.turing_token"),
        ("admin.wb_paths", "admin.platform.workbuddy.core.wb_paths"),
        ("admin.upstream_identity", "admin.platform.workbuddy.core.upstream_identity"),
    )
    for old, new in pairs:
        if converter_loading and new.endswith(".backend"):
            continue
        try:
            module = importlib.import_module(new)
        except Exception as exc:  # noqa: BLE001 - 新模块缺失时保持旧路径原样
            # **必须区分「平台被裁」与「装配失败」**：以前这里静默 `continue`，
            # 两种情况长得一模一样 —— 之后任何 `import admin.backend` 会去执行
            # shim 文件并抛 ModuleNotFoundError，日志里只有一行缺模块，排查要半天。
            # 现在按异常类型分别记 warn：
            #   · ModuleNotFoundError 且缺的是平台包本身 → 平台被裁剪（预期内）；
            #   · 其它（缺第三方依赖 / 语法错 / 导入期抛错）→ 装配失败，要修。
            missing = getattr(exc, "name", "") or ""
            cropped = (isinstance(exc, ModuleNotFoundError)
                       and (missing == new or new.startswith(str(missing) + ".")))
            _logger.warning(
                "模块别名 %s → %s 装不上（%s）：%s",
                old, new,
                "平台目录被裁剪" if cropped else "装配失败，需要修",
                exc,
            )
            continue
        sys.modules[old] = module
        # **同时挂成包属性**。只写 `sys.modules` 时，`import admin.backend`
        # 能拿到模块，但 `admin.backend` 这个属性访问是另一回事：
        # `patch('admin.backend.AccountSession')` 走的是
        # `getattr(admin, 'backend')` → AttributeError: module 'admin' has no
        # attribute 'backend'，于是所有以字符串路径 patch 的测试集体报错。
        #
        # 正常 `import x.y` 结束后解释器会自动做 `setattr(x, 'y', ...)`，
        # 但这里我们是**手动**改写 `sys.modules`，绕过了那一步，必须自己补。
        parent_name, _, leaf = old.rpartition(".")
        parent = sys.modules.get(parent_name) if parent_name else None
        if parent is not None:
            setattr(parent, leaf, module)


_install_module_aliases()


def _install_resource_guard() -> None:
    """进程级资源守卫（幂等、无依赖、失败绝不影响导入）。

    必须在这里而不是 `admin/server.py`：uvicorn 用 `admin.server:app` 启动，
    导入 `admin.server` 之前一定先执行本文件 —— 这是进程里**最早**能设线程栈
    的位置（`threading.stack_size()` 只对之后创建的线程生效）。

    默认什么都不改（栈大小由 `MIRAIHUB_THREAD_STACK_KB` 控制，不设就不动）：
    它的价值是把「资源守卫已就位」写进日志，让排障时能确认这一版确实生效了
    —— 2026-12-15 那次 `MemoryError` 之所以绕了很远，一部分原因是日志里
    看不出「哪一版在跑、有没有装上守卫」。
    """
    try:
        from . import resource_guard

        resource_guard.install()
    except Exception:  # noqa: BLE001 - 守卫装不上不能挡住整个包
        pass


_install_resource_guard()
