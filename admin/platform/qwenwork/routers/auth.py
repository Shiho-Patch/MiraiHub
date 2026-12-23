"""千问办公授权路由：`/api/qwenwork/auth/*`。

## 三条链路，一条比一条稳

| 链路 | 端点 | 现状（2026-12-23 实测） |
|---|---|---|
| 设备授权（官方页） | `start` + `poll` | 上游对任何 query 回 `400 INVALID_DEVICE_FLOW`，`start` 会带 `degraded` 标记告诉前端别当真 |
| 手机号（服务端直连） | `phone/send` + `phone/verify` | 协议已按官网还原，但上游建事务要浏览器风控令牌 → 回 400 并把原话带出来 |
| 手机号（浏览器接力） | `browser/start` + `browser/poll` | **当前唯一能走到凭证入库的路**：本机弹窗登录，网关自动抓凭证入库 |

## 为什么不加第四个「claim」端点

控制台的授权抽屉只认 `pending / done / failed / expired` 四态。所以拿到凭证就
当场入库，`poll` 只回状态 —— 多一步会让这个平台接不进那张表。

## 轮询为什么不阻塞事件循环

设备轮询与手机号发码都是同步 HTTP（urllib），单次最长 30 秒，统一
`asyncio.to_thread`；浏览器接力那边的 `status()` 只读内存快照，本身不阻塞。
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.platform.qwenwork.core import client
from admin.platform.qwenwork.services import accounts as qwen_accounts
from admin.platform.qwenwork.services import browser_login
from admin.platform.qwenwork.services import client_auth
from admin.platform.qwenwork.services import device
from admin.platform.qwenwork.services import oauth_flow
from admin.platform.qwenwork.services import phone_login
from admin.security import require_admin

logger = logging.getLogger("admin.platform.qwenwork.auth_router")
router = APIRouter(prefix="/api/qwenwork/auth", tags=["qwenwork"])


# ---------------------------------------------------------------------------
# ① 设备授权（官方页）
# ---------------------------------------------------------------------------
@router.post("/start")
def auth_start(_: bool = Depends(require_admin)):
    """发起设备授权，返回可点击的授权链接。

    **不要在这里预检链接**：`/device/selectAccounts` 是一次性的，服务端替用户
    点一次就等于把链接作废（上游回 `409 DEVICE_FLOW_REPLAYED`）。所以直接发。
    """
    payload = device.begin()
    return {
        "ok": True,
        "auth_id": payload["auth_id"],
        "auth_url": payload["auth_url"],
        "expires_in": payload["expires_in"],
        "poll_interval": payload["poll_interval"],
        "opened": True,
        "hint": ("把这条链接打开（手机也行），选账号点授权；本页每秒轮询，"
                 "授权完自动入库。链接一次性，打不开就重新生成一条。"),
    }


@router.get("/poll")
async def auth_poll(auth_id: str = "", _: bool = Depends(require_admin),
                    db: Session = Depends(get_db)):
    """轮询一次；拿到凭证就当场入库。"""
    key = str(auth_id or "")
    session = device.get(key)
    if session is None:
        return {"status": "expired", "auth_id": key,
                "message": "授权会话已失效，重新点一次「授权登录」"}
    if session.expired():
        device.finish(key)
        return {"status": "expired", "auth_id": key,
                "message": "授权链接已过期，请重新发起"}
    try:
        credentials = await asyncio.to_thread(device.poll, key)
    except client.UpstreamError as exc:
        # 上游偶发失败不判终态：下一拍还能成功，让前端继续等
        logger.info("千问办公授权轮询失败：%s", exc.message)
        return {"status": "pending", "auth_id": key, "phase": "polling",
                "hint": "还没确认，继续等（上游偶发失败会自动重试）"}
    except Exception as exc:  # noqa: BLE001 - 解析/网络都按抖动处理
        logger.info("千问办公授权轮询异常：%s", exc)
        return {"status": "pending", "auth_id": key, "phase": "polling"}

    if credentials is None:
        return {"status": "pending", "auth_id": key, "phase": "waiting",
                "hint": "在浏览器里确认授权后这里会自动完成"}

    try:
        result = await asyncio.to_thread(
            qwen_accounts.import_record, db, credentials)
    except ValueError as exc:
        device.finish(key)
        return {"status": "failed", "auth_id": key,
                "message": str(exc) or "凭证未通过校验"}
    except Exception as exc:  # noqa: BLE001
        logger.exception("千问办公授权入库失败")
        device.finish(key)
        return {"status": "failed", "auth_id": key,
                "message": "入库失败：%s" % str(exc)[:160]}

    device.finish(key)
    logger.info("千问办公设备授权成功 account=%s", result.get("account_id"))
    return {"status": "done", "auth_id": key,
            "account_id": result.get("account_id"),
            "uid": result.get("uid"),
            "name": result.get("name")}


class AuthIdIn(BaseModel):
    auth_id: str = ""


@router.post("/cancel")
def auth_cancel(body: AuthIdIn | None = None, auth_id: str = "",
                _: bool = Depends(require_admin)):
    """收掉一次授权会话（关抽屉 / 切方式时前端会调）。"""
    key = str(auth_id or (body.auth_id if body else "") or "")
    return {"ok": True, "closed": device.cancel(key)}


@router.get("/status")
def auth_status(_: bool = Depends(require_admin)):
    """进行中的授权会话数（诊断用：排查「点了没反应」时先看这里）。"""
    return {"active": device.active_count(), "ttl": device.SESSION_TTL,
            "browser_active": browser_login.active_count(),
            "phone_active": phone_login.active_count(),
            "browser": browser_login.available(),
            "phone": phone_login.available(),
            "client": client_auth_probe(),
            "oauth_flow": {"active": oauth_flow.active_count(),
                           "ttl": oauth_flow.SESSION_TTL}}


def client_auth_probe() -> dict:
    """本机有没有可用的客户端登录态（只探目录与文件，不解密）。"""
    try:
        folder = client_auth._find_dir("")  # noqa: SLF001 - 同包诊断
    except client_auth.ClientAuthError as exc:
        return {"ok": False, "reason": str(exc)}
    files = [name for name in client_auth.AUTH_FILES
             if __import__("os").path.exists(__import__("os").path.join(folder, name))]
    return {"ok": bool(files), "dir": folder, "files": files}


# ---------------------------------------------------------------------------
# ⓪ 客户端授权（纯协议）：读官方客户端登录态，可续期
# ---------------------------------------------------------------------------
@router.post("/client/import")
async def client_import(base_dir: str = "", _: bool = Depends(require_admin),
                        db: Session = Depends(get_db)):
    """从本机 QwenWorkCN 客户端一键导入（DPAPI 解密，不启动任何浏览器）。

    这是当前**唯一不依赖浏览器**的加号方式：客户端登录态里带
    `ory_rt_…` 的 refresh token，过期后网关能纯协议续期。
    """
    try:
        credentials = await asyncio.to_thread(client_auth.client_credentials, base_dir)
    except client_auth.ClientAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except client.UpstreamError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    try:
        result = await asyncio.to_thread(
            qwen_accounts.import_record, db, credentials)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("千问办公客户端授权导入失败")
        raise HTTPException(status_code=500,
                            detail="入库失败：%s" % str(exc)[:160]) from exc
    return {"ok": True, "account_id": result.get("account_id"),
            "uid": result.get("uid"), "name": result.get("name"),
            "renewable": bool(credentials.get("refresh_token")),
            "source": credentials.get("source"),
            "client_file": credentials.get("client_file")}


@router.get("/client/probe")
def client_probe(_: bool = Depends(require_admin)):
    """只看能不能读到客户端登录态（不解密、不入库）。"""
    return client_auth_probe()


# ---------------------------------------------------------------------------
# ①' 授权链接 + 回调（**不唤起浏览器**）：给链接 → 用户自己登录 → 贴回调
# ---------------------------------------------------------------------------
class OAuthStartIn(BaseModel):
    redirect_uri: str = ""
    scope: str = ""


class OAuthCallbackIn(BaseModel):
    auth_id: str = ""
    callback: str = ""
    code: str = ""


@router.post("/oauth/start")
def oauth_start(body: OAuthStartIn | None = None, redirect_uri: str = "",
                scope: str = "", _: bool = Depends(require_admin)):
    """生成授权链接（**只生成，不打开任何浏览器**）。

    `redirect_uri` 不写死：Hydra 只认客户端注册的那一个，用户手里那条官方链接
    用的是什么就传什么（默认 `qwenwork-cn://`）。
    """
    payload = oauth_flow.start(
        redirect_uri=redirect_uri or (body.redirect_uri if body else ""),
        scope=scope or (body.scope if body else ""))
    return {"ok": True, **payload,
            # 关键：告诉前端「别 window.open」，窗口不由我们起
            "opened": True,
            "login_url": payload["auth_url"],
            "hint": ("把这条链接用手机或任意浏览器打开登录；登录后浏览器会跳到 "
                     "redirect_uri?code=…，把那个地址（或只把 code）贴回来即可。")}


@router.post("/oauth/callback")
async def oauth_callback(body: OAuthCallbackIn, _: bool = Depends(require_admin),
                         db: Session = Depends(get_db)):
    """用回调里的 code 换票并入库（有 refresh_token 就能纯协议续期）。"""
    callback = str(body.callback or body.code or "").strip()
    try:
        credentials = await asyncio.to_thread(
            oauth_flow.complete, body.auth_id, callback)
    except oauth_flow.OAuthFlowError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        result = await asyncio.to_thread(
            qwen_accounts.import_record, db, credentials,
            allow_no_refresh=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("千问办公授权码入库失败")
        raise HTTPException(status_code=500,
                            detail="入库失败：%s" % str(exc)[:160]) from exc
    return {"ok": True, "account_id": result.get("account_id"),
            "uid": result.get("uid"), "name": result.get("name"),
            "renewable": bool((credentials or {}).get("refresh_token"))}


@router.post("/oauth/cancel")
def oauth_cancel(body: AuthIdIn | None = None, auth_id: str = "",
                 _: bool = Depends(require_admin)):
    key = str(auth_id or (body.auth_id if body else "") or "")
    return {"ok": True, "closed": oauth_flow.cancel(key)}


@router.get("/oauth/status")
def oauth_status(auth_id: str = "", _: bool = Depends(require_admin)):
    """看这条授权流程还在不在（前端轮询用；换票靠 `/oauth/callback`）。"""
    session = oauth_flow.get(auth_id)
    if session is None:
        return {"status": "expired", "auth_id": str(auth_id or ""),
                "message": "授权链接已过期，重新生成一条"}
    if session.expired():
        oauth_flow.cancel(auth_id)
        return {"status": "expired", "auth_id": session.auth_id}
    return {"status": "pending", "auth_id": session.auth_id,
            "phase": "waiting_callback",
            "auth_url": session.auth_url,
            "message": "等你在浏览器里登录后把回调地址贴回来"}


# ---------------------------------------------------------------------------
# ② 手机号（服务端直连）：协议齐备，上游当前挡在第 1 步
# ---------------------------------------------------------------------------
class PhoneSendIn(BaseModel):
    phone: str = ""
    country_code: str = "86"
    captcha_token: str = ""


class PhoneVerifyIn(BaseModel):
    auth_id: str = ""
    code: str = ""
    phone: str = ""


@router.post("/phone/send")
async def phone_send(body: PhoneSendIn, _: bool = Depends(require_admin)):
    """给手机号发验证码（会真的发短信 —— 只在用户点「发送」时调）。"""
    try:
        payload = await asyncio.to_thread(
            phone_login.begin, body.phone,
            country_code=body.country_code, captcha_token=body.captcha_token)
    except phone_login.PhoneLoginError as exc:
        # 必须给真实 HTTP 错误码：前端只看 `response.ok` 决定是否显示「已发送」，
        # 200 + ok:false 会被当成成功（2026-12-23 用户实测：提示已发送 + 有倒计时，
        # 实际短信根本没发）。
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return {"ok": True, **payload}


@router.post("/phone/verify")
async def phone_verify(body: PhoneVerifyIn, _: bool = Depends(require_admin),
                       db: Session = Depends(get_db)):
    """提交验证码 → 换凭证 → 入库（无 RT，标不可续期）。"""
    try:
        credentials = await asyncio.to_thread(phone_login.submit_code,
                                              body.auth_id, body.code)
    except phone_login.PhoneLoginError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    try:
        result = await asyncio.to_thread(
            qwen_accounts.import_record, db, credentials, allow_no_refresh=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "凭证未通过校验") from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("千问办公手机号登录入库失败")
        raise HTTPException(
            status_code=500, detail="入库失败：%s" % str(exc)[:160]) from exc
    return {"ok": True, "account_id": result.get("account_id"),
            "uid": result.get("uid"), "name": result.get("name"),
            "renewable": bool((credentials or {}).get("refresh_token"))}


# ---------------------------------------------------------------------------
# ③ 手机号（浏览器接力）：本机弹窗登录，网关抓凭证（当前唯一走得到底的路）
# ---------------------------------------------------------------------------
@router.post("/browser/start")
def browser_start(_: bool = Depends(require_admin)):
    """起一扇登录窗口（官方手机号登录页），用户在窗口里完成登录。"""
    try:
        payload = browser_login.begin()
    except browser_login.BrowserLoginError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # `auth_url` 与 `login_url` 同时给：抽屉按 `auth_url` 渲染「打开登录页」，
    # 新前端按 `login_url` 取（两个名字都在，免得改前端）。
    # `opened=True`：窗口是服务端起的（LocalBrowser），前端别再 window.open 一次。
    return {"ok": True, **payload, "opened": True,
            "auth_url": payload.get("login_url", ""),
            "hint": "在弹出的窗口里用手机号 + 短信验证码登录，登录成功会自动入库"}


@router.get("/browser/poll")
async def browser_poll(auth_id: str = "", _: bool = Depends(require_admin),
                       db: Session = Depends(get_db)):
    """轮询接力状态；到了 done 就当场入库并关窗。"""
    key = str(auth_id or "")
    snapshot = browser_login.status(key)
    if snapshot.get("status") != "done":
        return snapshot

    credentials = dict(snapshot.get("credentials") or {})
    if not credentials:
        return {"status": "done", "auth_id": key}
    try:
        result = await asyncio.to_thread(
            qwen_accounts.import_record, db, credentials, allow_no_refresh=True)
    except ValueError as exc:
        browser_login.cancel(key)
        return {"status": "failed", "auth_id": key,
                "message": str(exc) or "凭证未通过校验"}
    except Exception as exc:  # noqa: BLE001
        logger.exception("千问办公浏览器接力入库失败")
        browser_login.cancel(key)
        return {"status": "failed", "auth_id": key,
                "message": "入库失败：%s" % str(exc)[:160]}

    browser_login.consume(key)  # 入库完成即清凭证 + 收窗（幂等）
    logger.info("千问办公浏览器接力入库成功 account=%s", result.get("account_id"))
    return {"status": "done", "auth_id": key,
            "account_id": result.get("account_id"),
            "uid": result.get("uid"), "name": result.get("name"),
            "renewable": bool((credentials or {}).get("refresh_token"))}


@router.post("/browser/cancel")
def browser_cancel(body: AuthIdIn | None = None, auth_id: str = "",
                   _: bool = Depends(require_admin)):
    key = str(auth_id or (body.auth_id if body else "") or "")
    return {"ok": True, "closed": browser_login.cancel(key)}
