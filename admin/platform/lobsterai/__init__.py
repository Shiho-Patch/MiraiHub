"""LobsterAI 平台网关（有道龙虾助手 · DSH 二开）。

## 目录职责

    admin/platform/lobsterai/
      __init__.py            平台声明 + install()
      gateway.py             /v1/* 转发实现（chat 原生，messages/responses 走协议桥）
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
      core/endpoints.py      端点表（主机 + 路径 + 鉴权头 + 设备 query）
      core/paths.py          本机路径（%APPDATA%\\LobsterAI + 安装目录）
      core/client.py         HTTP 客户端（SSE 聚合 / 透传 / 模型 / 余额 / 续期）
      services/accounts.py   凭证与账号池（JWT 续期 + 积分口径）
      services/scan.py       扫 lobsterai.sqlite 的 kv 表
      services/inject.py     把凭证写回客户端库（先备份 + 运行中拒绝）
      routers/accounts.py    /api/lobsterai/*

## 接入结论（2026-12-14 实测）

准入四项全过：有模型直连（`/api/proxy/v1/chat/completions`）、有独立模型目录
（`/api/models/available`）、纯 HTTP 无需容器、`tools` 原样过去能执行。

## 三个和 QuWork 不同的地方（改代码前先读）

1. **凭证在 SQLite 里**（`lobsterai.sqlite` → `kv.auth_tokens`），不是 YAML 文件；
   明文 JWT，不用解密。
2. **accessToken 会过期**（约 30 天），必须实现续期（`/api/auth/refresh`），
   否则「昨天能用今天全 401」。
3. **上游恒流式**（`stream:false` 也回 SSE），非流式入口要在网关侧聚合。
"""
from __future__ import annotations

import logging

from admin.platform.gateway import AccountOps, ClientProbe, Gateway
from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.lobsterai")

PLATFORM = "lobsterai"
#: 落库区域（这个平台只有单一生产区）
REALMS = ("", )
#: 区域 -> 对外平台 id
REALM_IDS = {"": "lobsterai"}


def _task_runners() -> dict:
    """本平台支持的定时任务（保活 + 刷新余额）。"""
    from admin.platform.lobsterai.platform_gateway import TASKS

    return dict(TASKS)


def install() -> None:
    """登记 PlatformSpec（幂等）。"""
    from admin.platform import registry as _registry

    for realm in REALMS:
        platform_id = REALM_IDS[realm]
        if _registry.get(platform_id) is not None:
            continue
        _registry.register(PlatformSpec(
            id=platform_id,
            label="LobsterAI",
            realms=(),
            enabled=True,
            supports_local_scan=True,
            gateway="admin.platform.lobsterai.gateway",
            platform_gateway=("admin.platform.lobsterai.platform_gateway:"
                              "LobsteraiGateway"),
            storage_platform=PLATFORM,
            realm=realm,
            icon="lobsterai",
            notes="有道龙虾助手（DSH 二开，OpenAI 直连 + 积分计费）",
            extra={"task_runners": list(_task_runners().keys())},
        ))
        logger.debug("LobsterAI 平台已登记：%s", platform_id)


install()


def mount_routers() -> list:
    """管理接口（框架按注册表统一挂载，见 `admin/platform/mount.py`）。

    除账号接口外还挂两个授权路由器：`oauth.router`（`/api/lobsterai/auth/*`）
    与 `oauth.root_router`（裸 `/auth/callback`，门户前端的 redirect_uri
    校验写死了这个路径，挂到前缀下永远收不到 code）。
    """
    from admin.platform.lobsterai.routers import accounts, oauth

    return [accounts.router, oauth.router, oauth.root_router]
