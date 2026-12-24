"""兼容层：实现已搬到 `admin/workbuddy/core/backend.py`。

**这是模块别名，不是复制**：`sys.modules[__name__]` 直接指向真实现，
因此 `from admin.backend import X` 与 `from admin.workbuddy.core.backend import X`
拿到的是同一个对象（`is` 比较为真），不会出现两份模块状态。

为什么不用 `from ... import *`：那会在本模块导入期间执行新模块，
而新模块可能再 import 回本路径，此时本模块尚未初始化完，会 ImportError。

迁移完成后删除本文件。
"""
import sys as _sys

try:
    from admin.platform.workbuddy.core import backend as _impl
except ImportError as exc:  # noqa: PERF203 - 平台被裁剪时要给出可读原因
    # 以前是裸 import：workbuddy 目录被裁掉时这里抛 `ModuleNotFoundError: ...core.backend`，
    # 而调用方（`admin/routers/growth_center.py` 等模块级引用）会让**整个服务起不来**，
    # 日志里只有一行缺模块，看不出是「平台被裁」还是「依赖没装」。
    raise ImportError(
        "admin.platform.workbuddy.core.backend 不可用：workbuddy 平台目录缺失或依赖未装。"
        "本文件（admin/backend.py）只是它的兼容别名，请检查 admin/platform/workbuddy/ "
        "是否被裁剪。原始错误：%s" % exc
    ) from exc

_sys.modules[__name__] = _impl
