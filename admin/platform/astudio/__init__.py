"""AStudio（讯飞 Astron Studio）平台网关。

## 目录职责

    admin/platform/astudio/
      __init__.py            平台声明 + install()
      gateway.py             /v1/* 转发实现（OpenAI Responses 上游）
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
      core/endpoints.py      端点表 / 模型目录表 / 北京时间窗口
      core/client.py         上游 HTTP（模型网关 + 账号面 Cookie 会话）
      core/paths.py          本机登录态扫描（astron-session.json / config.toml）
      services/accounts.py   账号池 / 导入 / 额度同步
      services/browser_auth.py  浏览器授权：本地网关 + 本机浏览器（CDP 取会话）
      services/local_gateway.py 本地授权网关（127.0.0.1 动态端口/令牌 + 进度页）
      services/webauth.py    授权回退：盯本机登录态文件 / 粘贴 Cookie
      services/checkin.py    每日登录积分签到（流水实证）
      routes/accounts.py    /api/astudio/*
      services/billing.py   回合计费（积分结算 / 用量查询）
      routers/billing.py    /v1/billing/*（客户端直连）+ /api/astudio/usage

## 计费（积分）

上游 `/model-gateway/v1/responses` **只回 token，不回积分**（2026-11-30 实测）。
客户端消息下面那行「2 积分」来自回合结束后另打的计费接口：

    POST /v1/billing/turns/complete   {billing_turn_id, state, user_query, uid}
    POST /v1/billing/usage/query      {payload: ClientTurnUsageReport}

`complete` 的体里没有 token（真实服务端用自己记的用量结算），所以本平台把这两条
接过来，用本网关自己的 `usage_logs` 结算，口径写进 `docs/astudio-billing.md`：
积分 = token × `ASTUDIO_POINTS_PER_1K`（默认 0.07）/ 1000，限免模型不扣分。

## 上游摘要（2026-11-13 逆向桌面端 + 网页后台实测）

    模型调用 POST {gw}/model-gateway/v1/responses
              **OpenAI Responses 协议**（与桌面端内核 wire_api 一致），
              Bearer modelBearerToken（JWT，约 3 年，换发后旧 token 仍可用）
    模型目录 GET {gw}/api/v1/model-manager/models
              不计费，按账号实时拉；目录滞后于桌面端时用内置补位表
    账号面   https://agent.xfyun.cn/xingchen-studio/…
              Cookie 会话（ssoSessionId + account_id 必需）+ 必需身份头
              clientType / studioVersion；信封 {flag, code, desc, data}
    签到     只读当日 CREDIT 流水：出现 GRANT「每日登录赠送」即已发放
              （零写）；否则 complete 待领取弹窗里的 DAILY_REWARD_DIALOG
              那一条，再以流水认定（短延迟复读一次，仍没有记 failed）

## 凭证从哪来

三条路，按可用性自动挑（路由层 `auth_begin` 负责降级）：

1. **本地授权网关**（默认）：本机 `127.0.0.1` 起一个一次性网关（动态端口 +
   令牌）和一台独立 profile 的浏览器，用户在**自己看得见的那扇窗口**里登录，
   服务端通过 CDP 把 `agent.xfyun.cn` 的会话 Cookie 直接读回来换票 ——
   全程不用复制 Cookie。服务器/容器没有图形浏览器时这条路自动不可用。
2. **本机登录态扫描**：AStudio 桌面端把登录态写成明文 JSON
   `<DataRoot>/userdata/astron-session.json`（modelBearerToken + 网页会话
   token/ssoSessionId/accountId/uid），其次 `<DataRoot>/runtime/acode-home/
   config.toml`（只有模型凭据，无网页会话 → 积分/签到不可用）。DataRoot
   按 ASTUDIO_HOME/SYNARA_HOME → Windows 注册表 → `~/.acode/acode/` 顺序找。
3. **粘贴**：网页 Cookie（换票用）或 modelBearerToken（只有模型面）。
"""
from __future__ import annotations

import logging

from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.astudio")

PLATFORM = "astudio"
REALMS = ("cn",)
REALM_IDS = {"cn": "astudio"}


def _task_runners() -> dict:
    from admin.platform.astudio import platform_gateway as _pg

    return {"astudio_checkin": _pg._run_checkin,
            "astudio_refresh_quota": _pg._run_refresh_quota}


def install() -> None:
    """登记 PlatformSpec（幂等）。"""
    from admin.platform import registry as _registry

    for realm in REALMS:
        platform_id = REALM_IDS[realm]
        if _registry.get(platform_id) is not None:
            continue
        _registry.register(PlatformSpec(
            id=platform_id,
            label="AStudio",
            realms=(),
            enabled=True,
            # 客户端登录态是明文 astron-session.json（本机扫描），
            # 也可直接粘贴 modelBearerToken；无设备授权接口。
            supports_local_scan=True,
            auth_mode="local-scan",
            gateway="admin.platform.astudio.gateway",
            platform_gateway="admin.platform.astudio.platform_gateway:AStudioGateway",
            storage_platform=PLATFORM,
            realm=realm,
            icon="astudio",
            notes="AStudio（讯飞 Astron Studio）：本地授权网关（127.0.0.1，"
                  "动态端口/令牌）优先，本机登录态扫描与粘贴兜底；"
                  "OpenAI Responses 协议上游，Bearer JWT（约 3 年）；"
                  "每日登录积分签到（流水实证）",
            rating={
                "tier": "npc",
                "reason": "模型以编码为主，含限免档；积分制且有每日签到，"
                          "聊胜于无。",
            },
            extra={
                "task_runners": list(_task_runners().keys()),
                # begin-auth = 授权登录：本地起网关 + 浏览器，登录完自动导入
                # （本机没有 Chromium 时后端自动回落到「扫描本机登录态」）
                "actions": ["begin-auth", "scan", "import", "export",
                            "refresh-quota", "checkin"],
                "auth_local_gateway": True,
            },
        ))
        logger.debug("AStudio 平台已登记：%s", platform_id)


install()


def mount_routers() -> list:
    """管理接口（框架按注册表统一挂载，见 `admin/platform/mount.py`）。

    多挂一个 `billing`：客户端 `turnBillingApi` 直连
    `/v1/billing/turns/complete`，不挂就没有「消息下面那 N 积分」。
    """
    from admin.platform.astudio.routers import accounts, billing

    return [accounts.router, billing.router]
