"""腾讯 Marvis 平台网关。

## 目录职责

    admin/platform/marvis/
      __init__.py            平台声明 + install()
      gateway.py             /v1/* 转发实现
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
      core/endpoints.py      端点表
      core/client.py         HTTP 客户端
      services/accounts.py   凭证与账号池
      services/scan.py       本机扫描
      routers/accounts.py    /api/marvis/*

## 接入来源

拆包侦察结论见 `docs/marvis-recon.md`（如有）。
**实现前先跑 skill 里的脚本**：

    python admin/platform/skill/scripts/recon.py "<安装目录>"
    python admin/platform/skill/scripts/probe.py --recon recon-report.json
    python admin/platform/skill/scripts/creds.py --source "<unpacked 目录>"
"""
from __future__ import annotations

import logging

from admin.platform.gateway import AccountOps, ClientProbe, Gateway
from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.marvis")

PLATFORM = "marvis"
#: 落库区域（没有多区就留一个空串）
REALMS = ("cn", )
#: 区域 -> 对外平台 id
REALM_IDS = {"cn": "marvis"}


def _task_runners() -> dict:
    """本平台支持的定时任务：额度同步 + 续签保活。

    `marvis_keepalive` 是**必需**的：微信登录的 access_token 只活约 2 小时，
    没有这个任务，扫码授权完过两小时账号必然掉线（见 issue #41）。
    """
    from admin.platform.marvis import platform_gateway as _pg

    return {"marvis_refresh_quota": _pg._run_refresh_quota,
            "marvis_keepalive": _pg._run_keepalive}


def _validate_qimei_pool() -> None:
    """启动即校验 qimei 池硬约束：`owners > 2` 直接拒绝启动。

    为什么放在 install() 里而不是请求路径上：这套池台账的坏状态（一台"设备"
    挂 3 个号）**修不回来也不能带着跑** —— 它会一路把同一个设备串用到被上游
    整体标记。宁可容器起不来，让人先去修 JSON。

    排障时可设 `QIMEI_VALIDATE_ON_START=0` 跳过（只跳过校验，不改任何数据）。
    池文件不存在时等价于空池，校验直接通过。
    """
    import os as _os

    if (_os.environ.get("QIMEI_VALIDATE_ON_START") or "1").strip() == "0":
        logger.warning("QIMEI_VALIDATE_ON_START=0：跳过 qimei 池启动校验")
        return
    from admin.platform.marvis.core import qimei_assign

    qimei_assign.validate_or_raise()
    qimei_assign.install_orm_hooks()


def install() -> None:
    """登记 PlatformSpec（幂等）。"""
    _validate_qimei_pool()
    from admin.platform import registry as _registry

    for realm in REALMS:
        platform_id = REALM_IDS[realm]
        if _registry.get(platform_id) is not None:
            continue
        _registry.register(PlatformSpec(
            id=platform_id,
            label="腾讯 Marvis",
            realms=(),
            enabled=True,
            # Marvis 没有 PC 客户端可供扫描（它是应用宝里的 AI 助手），
            # 凭证只能靠「扫码登录」或「粘贴导入」。
            supports_local_scan=False,
            # 授权登录走 QQ / 微信扫码，不是设备码也不是密码。
            auth_mode="qr-auth",
            # 转发入口（dispatch 调用）
            gateway="admin.platform.marvis.gateway",
            # 管理契约（账号池 / 任务 / 探测 / 卡片）
            platform_gateway="admin.platform.marvis.platform_gateway:MarvisGateway",
            storage_platform=PLATFORM,
            realm=realm,
            icon="marvis",
            # 平台自评（控制台「平均级」徽标）。契约要求每个内建平台都声明，
            # 否则 `/api/platforms` 只回空 dict、卡片上缺徽标（测试会挡）。
            rating={
                "tier": "npc",
                "reason": "令牌钱包制、量给得很足（每号每日 1000 万计费 token），"
                          "微信登录态只有约 2 小时（QQ 30 天量级），"
                          "已由 marvis_keepalive 定时用 refresh_token 自动续签；不扫本机。",
            },
            notes="腾讯 Marvis（应用宝 AI 助手）：OpenAI 协议上游，"
                  "Ual-Access 头鉴权；令牌钱包制（每号每日 1000 万计费 token，"
                  "缓存免费、输入输出五折）；支持扫码登录 + 凭证导入，"
                  "登录态由 marvis_keepalive 定时续签",
            extra={
                "task_runners": list(_task_runners().keys()),
                "actions": ["import", "export", "begin-auth", "refresh-quota"],
                # 额度口径：**token 而不是积分**。控制台据此把「积分」列改成
                # 「Token」并启用 K/M 缩写（每号每日 1000 万，数字动辄七八位，
                # 千分位铺开会把等宽列撑爆）。
                "quota_unit": "token",
                "quota_unit_label": "Token",
            },
        ))
        logger.debug("腾讯 Marvis 平台已登记：%s", platform_id)


install()


def mount_routers() -> list:
    """管理接口（框架按注册表统一挂载，见 `admin/platform/mount.py`）。"""
    from admin.platform.marvis.routers import accounts

    return [accounts.router]
