"""给无控制台进程的 Windows 子进程默认加 CREATE_NO_WINDOW。

## 为什么需要

服务进程（worker）本身没有控制台：它是被 supervisor 用 `CREATE_NO_WINDOW`
拉起来的。这种进程一旦再起控制台子进程（`tasklist` / `taskkill` / `node` /
各平台探针），**不显式给隐藏标志，Windows 就会给它分配一个新的控制台窗口**。
启动阶段几十处调用各闪一次，现场就是「启动时窗口一直闪」。

## 为什么打补丁而不是逐处改

调用点散在 `admin/platform/*`、`admin/routers/*` 等几十处，逐个加标志永远会
漏；漏一处就闪一次，而且以后再新增的调用照样闪。这里只改**缺省值**：
显式传了 `creationflags` 的调用完全不受影响（按位或上去只多不少）。

## 什么时候不装

- 非 Windows：没有这个概念。
- 当前进程**有**可用控制台（例如人在 cmd 里直接跑脚本）：子进程继承父控制台，
  本来就不会新开窗口，改它反而会让调试输出消失。
- 显式设了 `WB_CHILD_CONSOLE=1`：需要看子进程窗口时用。

装的时候只包三个入口：`subprocess.Popen` / `subprocess.run` /
`subprocess.call`。`run` 与 `call` 内部走 `Popen`，但外层先包可以让
`check_output` / `check_call` 这类顺带生效。
"""
from __future__ import annotations

import os
import subprocess
import sys

#: 已经装过的标记（模块级，进程内一次）。
_INSTALLED = False


def _has_console() -> bool:
    """当前进程有没有真控制台（有就不用打补丁）。

    口径取 `sys.stdout.isatty()`：服务进程的 stdout 被重定向到 admin.log，
    是普通文件，`isatty()` 为假 —— 正好是「需要隐藏子进程窗口」的场景。
    取不到 stdout 的嵌入式环境按无控制台处理。
    """
    stream = sys.stdout
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except Exception:  # noqa: BLE001 - 判断不了就当没有控制台
        return False


def install(force: bool = False) -> bool:
    """装上补丁。返回是否真的改了行为。

    force=True 时无视控制台判断（脚本里想要绝对安静时用）。
    """
    global _INSTALLED
    if _INSTALLED:
        return False
    if os.name != "nt":
        return False
    if not force:
        if os.getenv("WB_CHILD_CONSOLE"):
            return False
        if _has_console():
            return False
    flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if not flag:
        return False

    original_popen = subprocess.Popen
    original_run = subprocess.run
    original_call = subprocess.call

    class _NoWindowPopen(original_popen):  # type: ignore[misc,valid-type]
        """必须是**类**，不能是函数。

        `asyncio.windows_utils` 在导入期就写 `class Popen(subprocess.Popen)`；
        把 `subprocess.Popen` 换成普通函数会让它抛
        `TypeError: function() argument 'code' must be code, not str`，
        随后任何 `import asyncio` / `import uvicorn` 都炸（表现为「启动即缺依赖」）。
        现在 worker 恰好先 import asyncio 再装补丁所以没暴露，但这个顺序不该靠运气。
        """

        def __init__(self, *args, **kwargs):
            kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | flag
            super().__init__(*args, **kwargs)

    def _with_flag(kwargs: dict) -> dict:
        kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | flag
        return kwargs

    def run(*args, **kwargs):
        return original_run(*args, **_with_flag(kwargs))

    def call(*args, **kwargs):
        return original_call(*args, **_with_flag(kwargs))

    for wrapper in (run, call):
        wrapper.__wrapped__ = True  # 便于排查「这个函数被替换过」

    subprocess.Popen = _NoWindowPopen  # type: ignore[misc]
    subprocess.run = run               # type: ignore[assignment]
    subprocess.call = call             # type: ignore[assignment]
    _INSTALLED = True
    return True
