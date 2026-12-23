"""QuWork 平台网关（DSH 二开客户端 · 聚合模型网关 · 每日签到）。

## 目录职责

    admin/platform/quwork/
      __init__.py            平台声明 + install()（幂等）
      gateway.py             /v1/* 转发（OpenAI / Anthropic / Responses 三协议原生）
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
      core/endpoints.py      两条主机：模型网关 + 账号后端
      core/client.py         HTTP + SSE（逐行透传）+ 账号/签到接口
      core/paths.py          安装目录 / 运行数据目录（不写死盘符）
      services/accounts.py   凭证与账号池（两套凭证：sk-… 与 access_token）
      services/scan.py       本机扫描（.credentials.yaml 明文，可直读）
      services/checkin.py    每日签到（daily-reward status/claim，幂等）
      services/inject.py     把 Key 写回客户端（先备份）
      routers/accounts.py    /api/quwork/*

## 拆包侦察结论（2026-11-30）

- 客户端：`D:\\QuWork`（Electron，`resources/app.asar`，DSH 二开，客户端版本 1.7.5）
- 运行数据：`%USERPROFILE%\\.qurwork-desktop-dsh\\.dsh\\`
  - `.credentials.yaml` → `refs.QURIVS_LLM_API_KEY`（`sk-…`，明文）
  - `settings.yaml(.imported)` → `baseURL=https://llm.quwork.cn/v1`、
    `X-QurWork-Env: prod`、`X-QurWork-Version`、模型能力表
- 模型网关：`https://llm.quwork.cn`（new-api 聚合）
  `/v1/chat/completions` · `/v1/messages` · `/v1/responses` · `/v1/models` ·
  `/v1/dashboard/billing/{subscription,usage}`
- 账号后端：`https://llm.rrzu.com`
  `/api/user/client/login` · `/api/user/self` · `/api/user/refresh` ·
  `/api/user/daily-reward/{status,claim}`
- 每个号两套凭证：`sk-…` 调模型；`access_token` 签到/积分（**不通用**）
"""
from __future__ import annotations

import logging

from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.quwork")

PLATFORM = "quwork"
#: 单区平台（没有国内/国际之分），realm 恒为空串
REALMS = ("",)
REALM_IDS = {"": "quwork"}


def _task_runners() -> dict:
    """本平台支持的定时任务（与 `platform_gateway.TASKS` 同源）。"""
    try:
        from admin.platform.quwork.platform_gateway import TASKS

        return dict(TASKS)
    except Exception:  # noqa: BLE001 - 装配期读不到也别让平台登记失败
        logger.warning("QuWork 任务表读取失败，按名字兜底登记", exc_info=True)
        return {"quwork_checkin": None, "quwork_keepalive": None,
                "quwork_refresh_quota": None}


def install() -> None:
    """登记 PlatformSpec（**幂等**：重复调用安静返回）。"""
    from admin.platform import registry as _registry

    for realm in REALMS:
        platform_id = REALM_IDS[realm]
        if _registry.get(platform_id) is not None:
            continue
        _registry.register(PlatformSpec(
            id=platform_id,
            label="QuWork",
            realms=(),
            enabled=True,
            # 客户端把 Key 明文放在 .credentials.yaml → 支持「扫描本机 / 导入」
            supports_local_scan=True,
            auth_mode="local-scan",
            gateway="admin.platform.quwork.gateway",
            platform_gateway=(
                "admin.platform.quwork.platform_gateway:QuworkGateway"),
            storage_platform=PLATFORM,
            realm=realm,
            icon="quwork",
            notes=("QuWork（DSH 二开）：扫描本机即可导入 sk-…；"
                   "模型走 llm.quwork.cn，三协议原生；"
                   "每日签到需在账号上绑定登录令牌"),
            # 平台自评：聚合网关，三协议原生 + 真流式，首字正常；
            # 但额度依赖上游转售池，模型可用性随渠道变化
            rating={"tier": "elite",
                    "reason": "聚合网关：OpenAI/Anthropic/Responses 原生，"
                              "真流式；可用模型随渠道波动"},
            extra={
                # 控制台按这里渲染按钮（只声明**真的有实现**的）
                "actions": ["scan", "import", "import-file", "refresh-quota",
                            "checkin", "keepalive", "inject", "export"],
                "task_runners": list(_task_runners().keys()),
                "protocols": ["openai", "anthropic", "responses"],
                "quota_unit": "usd",
                "checkin": {"kind": "daily-reward", "points": 100},
            },
        ))
        logger.debug("QuWork 平台已登记：%s", platform_id)


install()


def mount_routers() -> list:
    """管理接口（框架按注册表统一挂载，见 `admin/platform/mount.py`）。"""
    from admin.platform.quwork.routers import accounts

    return [accounts.router]
