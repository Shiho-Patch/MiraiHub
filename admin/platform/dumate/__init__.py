"""百度搭子（DuMate）平台包。

## 目录职责

    admin/platform/dumate/
      __init__.py            平台声明 + install()（只登记 spec，不做重活）
      gateway.py             /v1/* 转发实现（鉴权 / 选号 / 租约 / 记账 / 三协议）
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
      core/                  协议层：endpoints / device / catalog / protocol / client
      services/              状态层：accounts / chat / checkin
      routers/               管理接口 /api/dumate/*
      tests 在仓库根 tests/test_dumate_offline.py

## 上游只有一条链路：网页 cookie → 云端网关

| 环节 | 主机 | 鉴权 |
|---|---|---|
| 换票 & 积分 & 签到 & 流水 | `www.dumate.cn`（备用 `dumate.baidu.com`） | **Cookie** |
| 对话 & 模型目录 | `dumate-svc.baidu.com` | **Bearer token**（由 cookie 换得） |

**没有第二段换票**：整条链路只有 `token/get` 一次换取，不存在 `bdstoken`。

## 为什么是单区

DuMate 只有一套网页站 + 一套网关，没有国内/国际之分 —— 所以
`REALMS=("",)`、`realm=""`，存储上 `platform='dumate'` + `domain=''`。
「区域」这个维度在本平台不存在，不要为了对齐其它平台硬造一个。

## 桌面后端（8980）整节不实现

recon §8.3 的结论：纯网页 cookie 链路**不缺协议能力**（三协议、工具、图片、
思考档位全部走通），桌面链路唯一独占价值是「凭证明文不进网关进程」。
而网页链路首字 p50 826ms vs 桌面 1570ms（少了本地 Go 中转那一跳），
所以默认就用网页链路，8980 不做。
"""
from __future__ import annotations

import logging

from admin.platform.gateway import AccountOps, ClientProbe, Gateway
from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.dumate")

PLATFORM = "dumate"
#: 落库区域：本平台**单区**（`accounts.domain` 恒为空串）
REALMS = ("",)
#: 固定区域（PlatformSpec.realm）
REALM = ""
#: 对外平台 id → 自身（单区，没有 `dumate-intl` 这种东西）
REALM_IDS = {"": PLATFORM}

#: 本平台支持的定时任务名（**只放名字**：真函数在
#: `platform_gateway.TASKS` 里按需取，import 期不 import services）
TASK_NAMES = ("dumate_checkin", "dumate_keepalive", "dumate_refresh_quota",
              # 积分对账：上游只给金额不给模型名，靠它把真实扣费补回 usage_logs
              "dumate_reconcile")

#: 控制台按钮。取值必须是 `admin/ui` 认识的**动作名**（`import-file` 是
#: 「文件级批量导入」的 UI 键，对应后端 `POST /api/dumate/import-batch`；
#: 写成 `import-batch` 会让按钮没有显示名）。
#: `import` = 粘贴 cookie（本平台唯一的加号入口）；
#: `export` / `import-file` = 号池搬运（与「从客户端扫出凭证」不是一回事）。
ACTIONS = (
    # `begin-auth` = 面板「授权登录」入口（浏览器捕获）。
    # 前端只认 `begin-auth` 这个动作名（或 `auth_mode` 含 `web`）才给
    # 「授权登录」；少了它，`auth_flows` 里声明的 begin/poll 在抽屉里根本不出现
    # —— 2026-12-23 用户反馈「授权方式也没加进来」就是这个。
    "begin-auth",
    "import", "refresh-quota", "checkin", "usage", "export", "import-file")


def install() -> None:
    """登记 PlatformSpec（**幂等**，只登记元数据，不做任何 IO/网络）。"""
    from admin.platform import registry as _registry

    if _registry.get(PLATFORM) is not None:
        return
    _registry.register(PlatformSpec(
        id=PLATFORM,
        label="百度搭子",
        # 单区：`realms` 为空，靠 `realm` 固定
        realms=(),
        enabled=True,
        # 本机**没有**明文 cookie 目录（桌面端凭证在原生层加密）——
        # 标 False，前端只留「导入凭证」，不要给扫描/授权按钮
        supports_local_scan=False,
        # 转发实现（dispatch 需要 PATHS + dispatch(request, path)）
        gateway="admin.platform.dumate.gateway",
        # 管理契约
        platform_gateway="admin.platform.dumate.platform_gateway:DumateGateway",
        storage_platform=PLATFORM,
        realm=REALM,
        icon="dumate",
        # 有授权入口（浏览器捕获 `/api/dumate/auth/browser/*`）→ 必须不是
        # `import-only`：控制台的抽屉对 `import-only` 平台会把 phone / authorize
        # 两种方式**整段过滤掉**（2026-12-23 用户反馈「授权方式也没加进来」）。
        auth_mode="device-auth",
        notes="百度搭子（DuMate）。网页 cookie → Bearer token，上游就是标准 "
              "OpenAI，支持 Chat Completions / Anthropic Messages / "
              "Responses 三协议互转；额度按积分计量。",
        rating={
            "tier": "elite",
            "reason": "网页 cookie 链路就能跑通三协议，首字 p50 约 800ms；"
                      "额度按积分计量，用尽要等次日 04:00 自动解冻。",
        },
        extra={
            "task_runners": list(TASK_NAMES),
            "actions": list(ACTIONS),
            "protocols": ["openai", "anthropic", "responses"],
            # 额度单位是积分（整数），不是美元也不是 credits
            "quota_unit": "points",
            # 面板用：模型目录是内置的，来源与 asOf 写在
            # core/catalog.default.json 文件头
            "catalog_source": "dumate2api v2.4.0 (MIT), asOf 2026-12-07",
            "catalog_builtin": 33,
            "hosts": {
                "web": "https://www.dumate.cn",
                "web_alt": "https://dumate.baidu.com",
                "gateway": "https://dumate-svc.baidu.com",
            },
            "auth_mode_explain": ("只能粘贴浏览器 cookie 导入；没有本机明文 cookie "
                                  "目录，也没有登录票据接口。"),
        },
    ))
    logger.debug("DuMate 平台已登记：%s", PLATFORM)


install()


def mount_routers() -> list:
    """管理接口（框架按注册表统一挂载，见 `admin/platform/mount.py`）。"""
    from admin.platform.dumate.routers import accounts

    return [accounts.router]
