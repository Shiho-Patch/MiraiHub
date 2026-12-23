"""移动云 MobileClaw 平台网关。

## 目录职责

    admin/platform/mobileclaw/
      __init__.py            平台声明 + install()
      gateway.py             /v1/* 转发实现（OpenAI 兼容上游，不做字段翻译）
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
      core/endpoints.py      端点表、请求头、活动码、模型快照
      core/crypto.py         本机 config.json 的 AES-256-GCM 解密 / 加密回写
      core/paths.py          安装目录 / 数据目录 / config.json 定位
      core/client.py         三套错误信封 + 对话（含 SSE）+ 活动 + 额度
      services/accounts.py   凭证与账号池（续期 / 写回客户端 / 导入导出）
      services/scan.py       本机扫描（不含 token）
      services/welfare.py    三档活动领取 + 每日签到
      routers/accounts.py    /api/mobileclaw/*

## 接入来源（拆包结论，不是猜的）

`D:\\MobileClaw`（v1.9.9，Electron 外壳 + OpenCode 内核）：

    基域    https://zhenze-huhehaote.cmecloud.cn
    对话    POST /desktop/v1/chat/completions        ← OpenAI 兼容，真 SSE
    目录    GET  /desktop/gate/model/modelList
    额度    GET  /desktop/manager/credits/v2/exp-credit
    续期    POST /desktop/manager/auth/refresh
    活动    POST /desktop/manager/token-welfare/{status,claim,balance}

**登录态**在 `%APPDATA%/com.cmss.mobileclaw-desktop/config.json`，token 是
AES-256-GCM 密文（密钥 = sha256(systemFingerprint + 固定盐)）。

## 三个活动（客户端写死）

    1001 注册礼        25,000,000 token  一次性
    1002 每月登录礼    10,000,000 token  每月
    1003 每日打卡礼     1,000,000 token  每天  ← 「每日签到」就是它

所以本平台提供两个定时任务：

    mobileclaw_checkin      每天领 1003（签到）
    mobileclaw_claim_activities   三档全领（注册礼 / 每月礼 / 每日礼，幂等）
"""
from __future__ import annotations

import logging

from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.mobileclaw")

PLATFORM = "mobileclaw"
#: 落库区域（单一区域：移动云呼和浩特节点，没有多区概念）
REALMS = ("cn",)
#: 区域 -> 对外平台 id
REALM_IDS = {"cn": "mobileclaw"}

#: 控制台动作：声明了就必须有对应路由（否则点出来是 404）。
#:
#: 注意这里**不声明 `begin-auth`**：本平台没有设备授权 / PKCE 流程，
#: 凭证只能从本机客户端登录态扫描（`local-scan`）、或粘贴导入。
#: 声明一个必然 404 的按钮，比不给按钮更糟。
ACTIONS = ["scan", "import", "export", "checkin", "activity",
           "refresh-quota", "usage"]


def _task_runners() -> dict:
    """本平台支持的定时任务（调度器按这里「补种」任务行）。

    ⚠️ 两处都要通：这里声明 + `platform_gateway.task_runners()` 返回。
    只在 `__init__` 声明而 Gateway 返回 `{}`，任务永远跑不到
    （`ACTIONS-AND-TASKS.md` 坑 4）。
    """
    from admin.platform.mobileclaw.platform_gateway import MobileclawAccountOps

    ops = MobileclawAccountOps("")
    return {
        "mobileclaw_checkin": ops.checkin,
        "mobileclaw_claim_activities": ops.activity,
        "mobileclaw_keepalive": ops.keepalive,
    }


def install() -> None:
    """登记 PlatformSpec（幂等）。"""
    from admin.platform import registry as _registry

    for realm in REALMS:
        platform_id = REALM_IDS[realm]
        if _registry.get(platform_id) is not None:
            continue
        _registry.register(PlatformSpec(
            id=platform_id,
            label="移动云 MobileClaw",
            realms=(),
            enabled=True,
            supports_local_scan=True,
            # 转发入口（dispatch 调用，要求模块级 `dispatch(request, path)`）
            gateway="admin.platform.mobileclaw.gateway",
            # 管理契约（账号池 / 任务 / 探测 / 卡片）
            platform_gateway="admin.platform.mobileclaw.platform_gateway:MobileclawGateway",
            storage_platform=PLATFORM,
            realm=realm,
            icon="mobileclaw",
            notes=("移动云 MobileClaw（中国移动·移动云）；OpenAI 兼容网关 + "
                   "三档活动奖励（注册礼 / 每月登录礼 / 每日打卡礼）"),
            rating={
                "tier": "elite",
                "reason": "OPENAI 兼容真流式、10 个模型免费用，但额度靠活动发放"
                          "（注册 2500 万 / 每月 1000 万 / 每天 100 万 token），"
                          "用完要等下次签到。",
            },
            extra={
                "actions": list(ACTIONS),
                "task_runners": list(_task_runners().keys()),
                # 额度是 token 不是积分：前端据此缩写数字（10^7 量级）
                "quota_unit": "token",
                "quota_unit_label": "token",
                "activities": list(PLATFORM_ACTIVITIES),
                "daily_activity": PLATFORM_ACTIVITIES[-1]["code"],
            },
        ))
        logger.debug("移动云 MobileClaw 平台已登记：%s", platform_id)


#: 三档活动（写进 `extra`，前端/接口读它渲染「领取」列表）
PLATFORM_ACTIVITIES = (
    {"code": "1001", "label": "注册礼", "tokens": 25_000_000, "cycle": "once"},
    {"code": "1002", "label": "每月登录礼", "tokens": 10_000_000, "cycle": "monthly"},
    {"code": "1003", "label": "每日打卡礼", "tokens": 1_000_000, "cycle": "daily"},
)


install()


def mount_routers() -> list:
    """管理接口（框架按注册表统一挂载，见 `admin/platform/mount.py`）。"""
    from admin.platform.mobileclaw.routers import accounts

    return [accounts.router]
