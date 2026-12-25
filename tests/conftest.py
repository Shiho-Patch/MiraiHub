"""Isolate database, Redis and device identity from the deployment.

``admin.config`` loads the repository ``.env`` on import, so a deployment that
enabled ``QIMEI_SNAPSHOT_PATH`` / ``QIMEI_MANAGED_IDENTITY`` / a generator route
would otherwise change the behaviour under test. Tests that need these values
set them explicitly (``patch.dict`` / ``setUp``); everything else starts clean.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

# Set these before collection imports admin.config (which loads deployment .env).
# setdefault is unsafe: an earlier module may already have loaded the real URL.
_TEST_STATE = Path(tempfile.mkdtemp(prefix="miraihub-pytest-"))
_TEST_DATABASE = "sqlite:///" + (_TEST_STATE / "test.sqlite3").as_posix()
os.environ["ADMIN_DATABASE_URL"] = _TEST_DATABASE
os.environ["ADMIN_REDIS_URL"] = "redis://127.0.0.1:1/15"

# 星驰平台**总闸**是运维开关（`admin/platform/xingchi/switch.py`）：部署上因为
# 上游挂了可能设了 `XINGCHI_ENABLED=0`，或者在 `data/xingchi.disabled` 里落了
# 标记。测试一律按「平台启用」跑 —— 否则星驰的所有入口都会短路，用例会集体
# 变成「被跳过的空结果」而不是失败。
#
# 必须在 `admin.config` 之前设：`config.py` 用 `load_dotenv`（默认不覆盖已有值）。
# 标记文件路径用 `MIRAIHUB_` 前缀：测试沙箱会删掉所有 `XINGCHI_*` 再逐个补回。
os.environ["XINGCHI_ENABLED"] = "1"
os.environ["MIRAIHUB_XINGCHI_FLAG"] = str(_TEST_STATE / "absent-xingchi.disabled")

# Refuse collection if a plugin imported deployment settings before this file.
_loaded_config = sys.modules.get("admin.config")
if _loaded_config is not None:
    if _loaded_config.settings.DATABASE_URL != _TEST_DATABASE:
        raise pytest.UsageError(
            "admin.config loaded before test isolation; restart pytest in a fresh process")

#: 这些设备开关也不继承部署配置；数据库和 Redis 已在上方隔离。
_SWITCHES = (
    "QIMEI_STATE_DIR",
    "QIMEI_TABLE_PATH",
    "QIMEI_POOL_PATH",
    "QIMEI_SNAPSHOT_PATH",
    "QIMEI_MANAGED_IDENTITY",
    "QIMEI_MAX_OWNERS_PER_DEVICE",
    "QIMEI_GEN_URL",
    "QIMEI_GEN_CMD",
    "QIMEI_GEN_SHELL",
    "QIMEI_GEN_TIMEOUT",
    "QIMEI_GEN_SUDO",
    "QIMEI_PYTHON_GENERATOR_ENABLED",
    "QIMEI_PYTHON_GENERATOR_CONFIG",
    "MARVIS_QIMEI36",
    "MARVIS_USKEY_BACKEND",
    "MARVIS_USKEY_SERVICE",
    "MARVIS_USKEY_FORCE_SIDECAR",
    # 每请求一枚设备串（2026-12-25）：部署上默认开，单测必须回到旧路径，
    # 否则每个用例都会去现签设备串（打真实上游 / 等超时）。
    "MARVIS_QIMEI_PER_REQUEST",
    "MARVIS_DEVICE_POOL_SIZE",
    "MARVIS_DEVICE_POOL_REFILLERS",
    "MARVIS_DEVICE_POOL_WAIT",
    "MARVIS_DEVICE_MINT_TIMEOUT",
)


def _clear() -> dict:
    saved = {}
    for name in _SWITCHES:
        if name in os.environ:
            saved[name] = os.environ.pop(name)
    return saved


_clear()


#: 这四个文件是「直接 `python tests/xxx.py` 跑」的自检脚本：模块顶层就执行#: 探测并在结尾 `sys.exit()`。被 pytest 收集到时会以
#: `INTERNALERROR ... SystemExit: 0` 结束整轮，导致一个用例都跑不成。
#: 它们是可用脚本，但不是 pytest 用例，所以只跳过收集，不删文件。
collect_ignore = [
    "test_marvis_keepalive.py",
    "test_marvis_no_redirect.py",
    "test_marvis_stream_framing.py",
    "test_marvis_stream_latency.py",
    # `tests/manual/` 下是手工探针脚本，**模块顶层就**去 glob 另一个项目的凭证
    # 目录并打真实上游（路径不存在时直接 IndexError → 整轮 collection 报 2 errors）。
    # 它们不是 pytest 用例，跳过收集，文件保留。
    "manual/_ab_test.py",
    "manual/wb_logout_test.py",
]


@pytest.fixture(autouse=True)
def _deployment_env_isolation():
    """每个用例前后都回到「没开任何设备身份开关」的状态。"""
    saved = _clear()
    try:
        yield
    finally:
        _clear()
        os.environ.update(saved)


def _reset_xingchi_gates() -> None:
    """清掉星驰的**进程级**闸门状态。

    `site_gate` 的限流退避、控制面熔断、上游错误计数都是模块级全局量：
    前面某个用例模拟了上游失败，后面用例调 `_forward` 就会先撞上 429，
    表现成「单跑绿、一起跑红」。测试之间必须隔离这类全局状态。
    """
    try:
        from admin.platform.xingchi.services import site_gate

        site_gate.reset()
    except Exception:  # noqa: BLE001 - 平台被裁剪时不影响其它用例
        pass


@pytest.fixture(autouse=True)
def _xingchi_gate_isolation():
    _reset_xingchi_gates()
    yield
    _reset_xingchi_gates()


@pytest.fixture(autouse=True)
def _aggregate_scoring_isolation():
    """关掉聚合路由的「边调用边打分」，并清掉它的进程级状态。

    `admin/platform/dispatch.py` 用模块级字典记「每个 (平台, 模型) 的首字耗时 EMA」
    与「最近失败惩罚」，让候选顺序跨请求记忆（这正是聚合模式变快的原因）。
    但它是**进程级**的：前一个用例记下的失败/耗时会让后一个用例的候选顺序变化，
    表现成「单跑绿、一起跑红」。断言「第一个候选是谁 / 有没有换平台」的契约用例
    必须看到确定性的策略顺序，所以测试里一律关掉；要验证打分本身有专门的用例
    （`tests/test_aggregate_scoring.py`）显式打开。
    """
    saved = os.environ.get("ADMIN_AGGREGATE_SCORING")
    os.environ["ADMIN_AGGREGATE_SCORING"] = "0"
    try:
        from admin.platform import dispatch

        dispatch._TTFT_EMA.clear()
        dispatch._TTFT_N.clear()
        dispatch._FAIL_UNTIL.clear()
    except Exception:  # noqa: BLE001 - 平台被裁剪时不影响其它用例
        pass
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("ADMIN_AGGREGATE_SCORING", None)
        else:
            os.environ["ADMIN_AGGREGATE_SCORING"] = saved


@pytest.fixture(autouse=True, scope="session")
def _xingchi_runtime_switches_off():
    """默认关掉星驰的两个「运行时闸门」，让既有用例保持原来的时序。

    · `XINGCHI_FIRST_BYTE_SECONDS=0` 关首字节闸：否则合成响应对象的首块会被
      提前读走，`_relay` 的既有读写断言全部错位。
    · `XINGCHI_RATE_BACKOFF=0` 关限流退避：用例里一次跑十几个「上游失败」，
      累计到 3 条就会触发全局退避，后面的 `_forward` 变成 `await sleep`，
      合成 barrier 直接超时 —— 表现成 `read after terminal` 这类假失败。

    两个闸门本身各有用例（`test_xingchi_first_byte_gate.py` /
    `test_xingchi_site_gate.py`），那里会显式把开关打开。

    · **平台总闸**（`admin/platform/xingchi/switch.py`）也要在这里关掉：
      它是**运维开关**，部署上可能因为上游挂了而设了 `XINGCHI_ENABLED=0`
      或在 `data/xingchi.disabled` 里落了标记。那种状态下平台的所有入口都会
      短路，用例会集体变成「被跳过的空结果」而不是失败 —— 所以测试期间一律
      视为「平台启用」：标记文件指到临时目录里一个不存在的位置。
    """
    os.environ["XINGCHI_FIRST_BYTE_SECONDS"] = "0"
    os.environ["XINGCHI_RATE_BACKOFF"] = "0"
    saved_enabled = os.environ.get("XINGCHI_ENABLED")
    saved_flag = os.environ.get("MIRAIHUB_XINGCHI_FLAG")
    os.environ["XINGCHI_ENABLED"] = "1"
    os.environ["MIRAIHUB_XINGCHI_FLAG"] = str(_TEST_STATE / "absent-xingchi.disabled")
    _reset_xingchi_switch()
    try:
        yield
    finally:
        os.environ.pop("XINGCHI_FIRST_BYTE_SECONDS", None)
        os.environ.pop("XINGCHI_RATE_BACKOFF", None)
        if saved_enabled is not None:
            os.environ["XINGCHI_ENABLED"] = saved_enabled
        else:
            os.environ.pop("XINGCHI_ENABLED", None)
        if saved_flag is not None:
            os.environ["MIRAIHUB_XINGCHI_FLAG"] = saved_flag
        else:
            os.environ.pop("MIRAIHUB_XINGCHI_FLAG", None)
        _reset_xingchi_switch()


def _reset_xingchi_switch() -> None:
    """清掉平台总闸的 2 秒判定缓存（它按路径缓存 `os.path.exists`）。

    ⚠️ **不能在没导入时去 import**：`test_startup_catchup` 这类用例会在
    `sys.modules` 里搭一套假 `admin` 包，会话级 fixture 如果先把真的
    `admin` / `admin.platform.xingchi.switch` 导进来，那套假包就装不上了
    （表现为 `ImportError: cannot import name 'request_payload' from 'admin'`）。
    所以只在模块已经在 `sys.modules` 里时清缓存。
    """
    module = sys.modules.get("admin.platform.xingchi.switch")
    if module is None:
        return
    try:
        module.reset_cache()
    except Exception:  # noqa: BLE001 - 平台被裁剪时不影响其它用例
        pass
