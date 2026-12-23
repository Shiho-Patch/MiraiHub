"""千问办公（QwenWork）平台网关。

## 目录职责

    admin/platform/qwenwork/
      __init__.py            平台声明 + install()（幂等）
      gateway.py             /v1/* 转发（OpenAI / Anthropic / Responses）
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
      core/endpoints.py      两台主机 + 路径 + 头构造器（pathSig 与路径成对写）
      core/cosy.py           千问版 COSY 签名（1.1.71 / clienttype 6 / scene qwork）
      core/protocol.py       请求信封 / 模型别名 / 信封剥离 / 下游帧
      core/client.py         urllib + 逐行 SSE（可 abort）+ 错误分类
      services/accounts.py   凭证（24h 提前刷新、RT 轮换落盘）/ 积分三池
      services/chat.py       模型解析 + 组包 + 流式/非流式
      services/device.py     设备授权（PKCE + nonce，服务端轮询取票）
      routers/accounts.py    /api/qwenwork/*
      routers/auth.py        /api/qwenwork/auth/{start,poll,cancel}

## 两条主机的分工（不可互换）

    gateway.qwenwork.cn   数据面：对话 / 模型目录 / account-context / device flow
    qwenwork.cn           钱包面：/user/wallets（积分三池）

## 只有一个区

千问办公只有一套主机、一套凭证，`REALMS=("",)` —— 不像 Qoder 那样分国内/国际。
存储上 `platform='qwenwork'`、`domain=''`，对外只有 `qwenwork` 一个 id。

## 凭证只能来自设备授权

上游没有本机客户端明文凭证（登录态在客户端进程内存里），所以
`supports_local_scan=False`、`auth_mode="device-auth"`、**不声明** `scan` / `import`
这类按钮 —— 声明了也是死按钮。
"""
from __future__ import annotations

import logging

from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.qwenwork")

PLATFORM = "qwenwork"
#: 单区平台（没有国内/国际之分）：realm 恒为空串
REALMS = ("",)
#: 固定区域（`PlatformSpec.realm`）—— 空串表示「该平台没有区域概念」
realm = ""
REALM_IDS = {"": "qwenwork"}


def _task_runners() -> dict:
    """本平台的定时任务名（与 `platform_gateway.TASKS` 同源）。

    只有两个：保活（24h 提前刷新，必须跑）与积分快照刷新。
    没有签到任务 —— 千问办公没有签到协议。
    """
    try:
        from admin.platform.qwenwork.platform_gateway import TASKS

        return dict(TASKS)
    except Exception:  # noqa: BLE001 - 装配期读不到也别让平台登记失败
        logger.warning("千问办公任务表读取失败，按名字兜底登记", exc_info=True)
        return {"qwenwork_keepalive": "", "qwenwork_refresh_quota": ""}


def install() -> None:
    """登记 PlatformSpec（**幂等**：重复调用安静返回）。"""
    from admin.platform import registry as _registry

    for realm_key in REALMS:
        platform_id = REALM_IDS[realm_key]
        if _registry.get(platform_id) is not None:
            continue
        _registry.register(PlatformSpec(
            id=platform_id,
            label="千问办公 QwenWork",
            realms=(),
            enabled=True,
            # 上游没有本机明文凭证 → 不给「扫描本机 / 导入本机」入口
            supports_local_scan=False,
            # 控制台据此只留「授权登录」（设备码，服务端轮询取票）
            auth_mode="device-auth",
            # 转发实现：dispatch 看到非默认平台会调用它
            gateway="admin.platform.qwenwork.gateway",
            # 管理契约
            platform_gateway=(
                "admin.platform.qwenwork.platform_gateway:QwenworkGateway"),
            storage_platform=PLATFORM,
            realm=realm_key,
            icon="qwenwork",
            notes=("千问办公（gateway.qwenwork.cn）：COSY 自签名鉴权，"
                   "1M 上下文，模型格式 OpenAI，支持 Chat Completions / "
                   "Responses / Anthropic Messages 互转；积分在站点域 /user/wallets。"),
            # 平台自评：上下文极大、三协议原生；但上游会排队（403+10605），
            # 且「模型对本账号不可用」是间歇性的，重试才好。
            rating={
                "tier": "elite",
                "reason": "1M 上下文 + 三协议互转；偶发排队（10605）与间歇性模型权限。",
            },
            extra={
                # 控制台按这里渲染按钮（只声明**真有实现**的）
                "actions": ["begin-auth", "refresh-quota", "keepalive",
                            "usage", "export", "import-file"],
                "task_runners": list(_task_runners().keys()),
                "protocols": ["openai", "anthropic", "responses"],
                "quota_unit": "credits",
                # 明确广播「这个平台没有签到」，别让前端渲染一个必然失败的按钮
                "checkin": {"supported": False,
                            "reason": "千问办公没有签到协议"},
                "supports_local_scan": False,
            },
        ))
        logger.debug("千问办公平台已登记：%s", platform_id)


install()


def mount_routers() -> list:
    """管理接口（框架按注册表统一挂载，见 `admin/platform/mount.py`）。"""
    from admin.platform.qwenwork.routers import accounts, auth

    return [accounts.router, auth.router]
