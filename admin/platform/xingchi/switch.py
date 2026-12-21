"""星驰平台**总闸**：一处关掉整个平台（环境变量 + 落地标记文件）。

## 为什么需要这个模块

2026-12-19 上游 `xingchiapi.com` 进入「连得上、握手不回来」的状态：
`_ssl.c:990 handshake operation timed out` 与 `read operation timed out`
交替出现，一次失败就要耗 20~45 秒。而后台三条任务（奖励 30 分钟 /
余额维护 15 分钟 / 健康探针 5 分钟）各自把 61 个号排一遍、每个号还重试，
日志 20 秒刷一条，上游一次都通不了，号池在控制台上集体变红。

运营口径很简单：**这个站先不要了**。所以给它一个总闸，而不是让人去
逐个任务关开关、逐个号标失效。

## 判定（任一命中 = 关闭）

1. 环境变量 `XINGCHI_ENABLED=0`（`false` / `off` / `no` 同义）—— 启动期生效
2. 标记文件 `data/xingchi.disabled` 存在 —— **运行期生效**，删掉即恢复
3. 都没设 → 平台照常启用

## 为什么还要标记文件

改 `.env` 必须重启才进得去（进程启动时读环境变量）。标记文件是为了
**不重启就能止血**：`tools\\xingchi-off.bat` 建它、`tools\\xingchi-on.bat`
删它，判定走 2 秒 TTL 的缓存，最迟 2 秒后所有入口都按「已关闭」走。

## 关闭之后发生什么

* `platform_gateway._req`：直接返回 `skipped=platform_disabled`，
  **一个上游请求都不发**（签到 / 余额 / 健康 / 建号全部立刻返回）；
* `gateway.dispatch`：`/v1/*` 立刻回 503 `PLATFORM_DISABLED` + `Retry-After`，
  客户端不会再挂 45 秒等握手超时；
* 启动钩子（奖励补跑 / 余额维护 / 健康看门狗）：不排队、不起线程；
* 定时任务入口：直接返回 `skipped`；`schedules` 行**留着不删**，恢复后照旧；
* 控制台：`PlatformSpec.enabled=False`，平台从切换条里消失，账号数据不动。
"""
from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger("admin.platform.xingchi.switch")

#: 总闸环境变量：`XINGCHI_ENABLED=0` 关闭平台。
ENV = "XINGCHI_ENABLED"
#: 标记文件路径覆盖（测试与多实例部署用）。
#:
#: 刻意**不用** `XINGCHI_` 前缀：测试沙箱会把所有 `XINGCHI_*` 环境变量删掉再
#: 逐个补回去（`tests/helpers/native_sandbox.py`），走同一前缀的话这里的覆盖
#: 会被一起清掉，测试里的开关状态就跟着部署上的标记文件走。
FLAG_ENV = "MIRAIHUB_XINGCHI_FLAG"
FLAG_NAME = "xingchi.disabled"

#: 标记文件的判定缓存（秒）。热路径每个请求都要问一次，不能每次 stat 磁盘。
TTL_SECONDS = 2.0

_OFF_WORDS = ("0", "false", "off", "no", "disabled", "none")

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "flag": False, "path": ""}
#: 上一次对外报告的状态（只在翻转时打日志，避免热路径刷屏）。
_reported: dict = {"disabled": False}


def _repo_root() -> str:
    """仓库根：`admin/platform/xingchi/switch.py` 往上四级。"""
    here = os.path.abspath(__file__)
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(here))))


def flag_path() -> str:
    override = (os.environ.get(FLAG_ENV) or "").strip()
    if override:
        return override
    return os.path.join(_repo_root(), "data", FLAG_NAME)


def env_off() -> bool:
    """`XINGCHI_ENABLED` 是否显式关闭（缺省 = 启用）。"""
    return (os.environ.get(ENV) or "1").strip().lower() in _OFF_WORDS


def flag_present() -> bool:
    """标记文件是否存在（带 `TTL_SECONDS` 缓存）。"""
    now = time.time()
    with _lock:
        if now - _cache["at"] < TTL_SECONDS:
            return bool(_cache["flag"])
    path = flag_path()
    try:
        present = os.path.exists(path)
    except OSError:  # 路径不可读一律当作「没关」，不能因为探测失败把平台干掉
        present = False
    with _lock:
        _cache.update(at=now, flag=present, path=path)
    return present


def reset_cache() -> None:
    """清掉缓存（测试用；线上不需要手动调）。"""
    with _lock:
        _cache.update(at=0.0, flag=False, path="")


def reason() -> str:
    """关闭原因；没关返回空串。"""
    if env_off():
        return "env:%s=0" % ENV
    if flag_present():
        return "flag:%s" % flag_path()
    return ""


def disabled() -> bool:
    """平台是否已关闭。热路径每请求调用，必须够快。"""
    now_disabled = bool(reason())
    if now_disabled != _reported["disabled"]:
        _reported["disabled"] = now_disabled
        if now_disabled:
            logger.warning("星驰平台已关闭（%s）：上游请求、定时任务与转发全部短路",
                           reason())
        else:
            logger.info("星驰平台已恢复启用")
    return now_disabled


def enabled() -> bool:
    return not disabled()
