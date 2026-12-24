"""兼容层：实现已搬到 `admin/workbuddy/core/credential_codec.py`。

**这是模块别名，不是复制**：`sys.modules[__name__]` 直接指向真实现，
因此 `from admin.credential_codec import X` 与 `from admin.workbuddy.core.credential_codec import X`
拿到的是同一个对象（`is` 比较为真），不会出现两份模块状态。

为什么不用 `from ... import *`：那会在本模块导入期间执行新模块，
而新模块可能再 import 回本路径，此时本模块尚未初始化完，会 ImportError。

迁移完成后删除本文件。
"""
import sys as _sys

try:
    from admin.platform.workbuddy.core import credential_codec as _impl
except ImportError as exc:  # noqa: PERF203
    raise ImportError(
        "admin.platform.workbuddy.core.credential_codec 不可用：workbuddy 平台目录缺失或依赖未装。"
        "本文件（admin/credential_codec.py）只是它的兼容别名。原始错误：%s" % exc
    ) from exc

_sys.modules[__name__] = _impl
