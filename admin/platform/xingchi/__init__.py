"""星驰公益站（xingchiapi.com）平台网关。

## 目录职责

    admin/platform/xingchi/
      __init__.py            平台声明 + install()
      gateway.py             /v1/* 转发实现（含 chat ↔ responses 兜底）
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 概览）
      core/client.py         上游 HTTP 客户端（Codex 指纹）
      services/accounts.py   账号池 + 轮次计数 + 冷却

## 这个平台为什么存在

星驰是「公益站」形态的上游：一个账号签到能领 300 额度、建一个 `sk-` key
就能打 `/v1/responses`。站点对单账号的轮次/并发另有限制，所以要把**多个
账号的 key 组成池**，按轮次用量轮换 —— 这正是本平台存在的理由。

建号（过 Cloudflare Turnstile）、签到、建 key 的批量自动化在仓库外
（需要真实浏览器），导入进池走 `POST /api/accounts/import` 或
`platform_gateway` 的 `import_record`。
"""
from __future__ import annotations

import logging

from admin.platform.registry import PlatformSpec
from admin.platform.xingchi import switch as xswitch

logger = logging.getLogger("admin.platform.xingchi")

PLATFORM = "xingchi"


def _task_runners() -> dict:
    from admin.platform.xingchi import platform_gateway as _pg

    from admin.platform.xingchi.routers import accounts as _routes
    from admin.platform.xingchi.services import healthcheck as _health

    return {
        "xingchi_autofill": _routes._run_autofill,
        "xingchi_reset_rounds": _pg._run_reset_rounds,
        "xingchi_checkin": _pg._run_checkin_all,
        # 兼容旧任务名：手动触发仍只做签到；自动排期已迁到 xingchi_rewards。
        "xingchi_rewards": _pg._run_rewards_all,
        "xingchi_refresh_balance": _pg._run_refresh_balance,
        # 上游健康检查：分层探针 + 熔断，见 services/healthcheck.py
        "xingchi_health": _health.task_health_probe,
    }


def install() -> None:
    """登记 PlatformSpec（幂等）。"""
    from admin.platform import registry as _registry

    if _registry.get(PLATFORM) is not None:
        return
    _registry.register(PlatformSpec(
        id=PLATFORM,
        label="星驰公益站",
        realms=(),
        # 总闸（`XINGCHI_ENABLED=0` 或 `data/xingchi.disabled`）：关闭后平台从
        # 控制台切换条消失，但账号数据、schedules 行一律保留。
        enabled=xswitch.enabled(),
        # 站点没有可扫描的桌面客户端登录态：凭证来自「浏览器注册 + 站点 API」。
        supports_local_scan=False,
        # 用 device-auth 而不是 import-only：前端按 `auth_mode === 'import-only'`
        # 判定 importOnly，会把「批量注册」入口整个隐藏掉。
        auth_mode="device-auth",
        # 转发入口（dispatch 调用）：模块需提供 PATHS 与 async dispatch(request, path)
        gateway="admin.platform.xingchi.gateway",
        # 管理契约（账号池 / 任务 / 概览卡片）
        platform_gateway="admin.platform.xingchi.platform_gateway:XingchiGateway",
        storage_platform=PLATFORM,
        realm="",
        icon="xingchi",
        rating={
            "tier": "npc",
            "reason": "公益站：单账号签到 300 额度、分组建 key，"
                      "账号级并发 10、key 级窗口限流可配；"
                      "上游只放 /v1/responses 且要 Codex 客户端指纹，"
                      "已由本平台做协议兜底与轮次换号。",
        },
        notes="星驰公益站（xingchiapi.com）：Bearer key 鉴权，"
              "只支持 /v1/responses（chat 端点已停用，本平台自动降级转换）；"
              "账号按轮次用量轮换，到线自动换下一个号",
        extra={
            "task_runners": list(_task_runners().keys()),
            # 交互式浏览器登录 / 单次随机注册 / 批量注册（程序化建号）
            "actions": ["browser-login", "random-register", "batch-register",
                        "checkin", "refresh-quota", "import", "export"],
            # 登录类入口（browser-login / random-register）是否可用，运行时按
            # 服务端能力覆盖；见 platform/router.py 的 login_capability 注入。
            "quota_unit": "round",
            "quota_unit_label": "轮次",
            "batch_register": True,
        },
    ))
    logger.debug("星驰公益站平台已登记：%s", PLATFORM)


install()


def mount_routers() -> list:
    """管理接口（框架按注册表统一挂载，见 `admin/platform/mount.py`）。

    `health` / `inflight` 由 `routers/accounts.py` 内部 `include_router` 带进来，
    这里只声明入口，避免同一批路由挂两遍。
    """
    from admin.platform.xingchi.routers import accounts

    return [accounts.router]
