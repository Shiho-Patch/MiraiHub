"""Qoder 设备授权路由（正确写法：独立 router + 在 accounts 里 import）。

## 为什么改掉上一版

上一版用 `def register(router)` 在函数里定义路由 —— 那样 FastAPI 的
依赖注入拿不到，而且不利于测试。改成标准模块级 router。
"""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.platform.qoder.core import oauth
from admin.platform.qoder.core.client import UpstreamError
from admin.security import require_admin

logger = logging.getLogger("admin.platform.qoder.oauth_router")
router = APIRouter(prefix="/api/qoder", tags=["qoder"])

#: 进行中的授权会话（nonce -> DeviceLogin）。单进程内存即可：
#: 授权是一次性交互，重启丢失可接受。
_SESSIONS: dict = {}

#: 会话过期时间（秒）
SESSION_TTL = 600


def _prune() -> None:
    now = int(time.time())
    for key in [k for k, v in _SESSIONS.items()
                if now - v.created_at > SESSION_TTL]:
        _SESSIONS.pop(key, None)


@router.post("/device/start")
def device_start(realm: str = "cn", _: bool = Depends(require_admin)):
    """生成设备授权链接。

    返回 `auth_url` —— 前端把它展示成可点击链接/二维码，
    用户在浏览器里选账号授权后，前端开始轮询 `/device/poll`。
    """
    value = (realm or "cn").strip().lower()
    if value not in ("cn", "intl"):
        raise HTTPException(400, detail="realm 必须是 cn 或 intl")
    try:
        session = oauth.DeviceLogin(value)
    except Exception as exc:  # noqa: BLE001
        logger.exception("生成设备授权链接失败 realm=%s", value)
        # 不要把原始异常（errno / 路径 / 堆栈）当成用户提示：
        # 线上曾把 "[Errno 6] No such device or address" 直接糊到弹窗里，
        # 运维完全看不出该做什么。真正的诊断留在服务端日志。
        hint = ("生成授权链接失败（%s）。请检查服务端日志；"
                "如为容器/服务部署可显式设置 QODER_MACHINE_ID。" % type(exc).__name__)
        raise HTTPException(502, detail=hint) from exc
    _prune()
    _SESSIONS[session.nonce] = session
    payload = session.as_dict()
    payload["summary"] = "打开链接 → 选择账号 → 授权，然后本页会自动完成"
    return payload


@router.get("/device/poll")
def device_poll(nonce: str, _: bool = Depends(require_admin)):
    """轮询一次（前端每 3 秒一次）。"""
    session = _SESSIONS.get(nonce)
    if session is None:
        raise HTTPException(404,
                            detail="授权会话不存在或已过期，请重新开始")
    try:
        credentials = session.poll_once()
    except UpstreamError as exc:
        raise HTTPException(502, detail=exc.message) from exc
    if credentials is None:
        return {"pending": True,
                "summary": "等待授权…请在浏览器里选择账号并确认"}
    credentials["nonce"] = nonce
    return {"pending": False, "credentials": credentials,
            "summary": "授权成功，正在保存账号…"}


class ClaimIn(BaseModel):
    credentials: dict


@router.post("/device/claim")
def device_claim(body: ClaimIn, _: bool = Depends(require_admin),
                 db: Session = Depends(get_db)):
    """把拿到的凭证落成账号。"""
    from admin.platform.qoder.services import accounts as qoder_accounts

    payload = dict(body.credentials or {})
    nonce = str(payload.pop("nonce", "") or "")
    try:
        result = qoder_accounts.import_record(db, payload)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    if nonce:
        _SESSIONS.pop(nonce, None)
    return {"ok": True, **result}


# ---------------------------------------------------------------------------
# 一条龙：/auth/start|poll|cancel
#
# 为什么要在 `/device/*` 之外再加三个端点 —— 控制台的授权抽屉（`AddAccountDrawer`
# + `PLATFORM_AUTH_FLOWS`）只有 `begin` 和 `poll` 两个钩子，**没有第三步**。
# `/device/poll` 拿到凭证后要前端再 POST 一次 `/device/claim`，这个位置在
# `AuthFlowSpec` 里根本不存在，于是 Qoder 一直没被接进那张表 ——
# 「添加账号 → 授权登录」对它是空的（2026-12-22 用户反馈「免浏览器免客户端
# 授权怎么没打通，还用的扫描啊」）。
#
# 这里把 start / poll / 入库串成一条：poll 看到凭证就直接落库，前端只认
# `pending / done / failed / expired` 四种状态，和其它平台完全一致。
# `/device/*` 保持原样（语义上是「分步版」，仍可用）。
# ---------------------------------------------------------------------------
@router.post("/auth/start")
def auth_start(realm: str = "cn", _: bool = Depends(require_admin)):
    """发起设备授权，回执字段对齐控制台契约（`auth_id` 就是会话 nonce）。"""
    payload = device_start(realm=realm, _=True)
    nonce = str(payload.get("nonce") or "")
    return {"ok": True, "auth_id": nonce,
            "auth_url": str(payload.get("auth_url") or ""),
            "expires_in": SESSION_TTL, "poll_interval": 2,
            "hint": "在手机或任意浏览器打开链接，选账号点授权即可"}


@router.get("/auth/poll")
def auth_poll(auth_id: str = "", _: bool = Depends(require_admin),
              db: Session = Depends(get_db)):
    """轮询一次；拿到凭证就当场入库。"""
    key = str(auth_id or "")
    session = _SESSIONS.get(key)
    if session is None:
        return {"status": "expired", "auth_id": key,
                "message": "授权会话已失效，重新点一次「授权登录」"}

    elapsed = int(time.time()) - session.created_at
    if elapsed > SESSION_TTL:
        _SESSIONS.pop(key, None)
        return {"status": "expired", "auth_id": key,
                "message": "授权链接已过期（10 分钟），请重新发起"}

    try:
        credentials = session.poll_once()
    except UpstreamError as exc:
        # 上游偶发 5xx 不判终态：下一拍还能成功，让前端继续等。
        logger.info("Qoder 授权轮询失败：%s", exc.message)
        return {"status": "pending", "auth_id": key, "phase": "polling",
                "remaining_s": max(0, SESSION_TTL - elapsed),
                "hint": "还没确认，继续等（上游偶发失败会自动重试）"}
    except Exception as exc:  # noqa: BLE001 - 解析/网络都按抖动处理
        logger.info("Qoder 授权轮询异常：%s", exc)
        return {"status": "pending", "auth_id": key, "phase": "polling",
                "remaining_s": max(0, SESSION_TTL - elapsed)}

    if credentials is None:
        return {"status": "pending", "auth_id": key, "phase": "waiting",
                "remaining_s": max(0, SESSION_TTL - elapsed),
                "hint": "在手机上确认授权后这里会自动完成"}

    from admin.platform.qoder.services import accounts as qoder_accounts

    try:
        result = qoder_accounts.import_record(db, credentials)
    except ValueError as exc:
        _SESSIONS.pop(key, None)
        return {"status": "failed", "auth_id": key,
                "message": str(exc) or "凭证未通过校验"}
    except Exception as exc:  # noqa: BLE001
        logger.exception("Qoder 授权入库失败")
        _SESSIONS.pop(key, None)
        return {"status": "failed", "auth_id": key,
                "message": "入库失败：%s" % str(exc)[:160]}

    _SESSIONS.pop(key, None)
    account = result.get("account") if isinstance(result, dict) else None
    logger.info("Qoder 设备授权登录成功 account=%s", getattr(account, "id", ""))
    return {"status": "done", "auth_id": key,
            "account_id": getattr(account, "id", None),
            "uid": getattr(account, "uid", ""),
            "name": getattr(account, "name", "")}


class AuthIdIn(BaseModel):
    auth_id: str = ""


@router.post("/auth/cancel")
def auth_cancel(body: AuthIdIn | None = None, auth_id: str = "",
                _: bool = Depends(require_admin)):
    """收掉一次授权会话（关抽屉 / 切方式时前端会调）。"""
    key = str(auth_id or (body.auth_id if body else "") or "")
    return {"ok": True, "closed": bool(_SESSIONS.pop(key, None))}
