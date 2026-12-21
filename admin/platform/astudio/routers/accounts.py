"""AStudio 管理接口（/api/astudio/*）。

能力：扫描本机登录态 / 导入 / 导出 / 刷新额度 / 签到 / 用量。
授权面三层（按可用性自动降级）：

    1. 「本地授权网关」——本机起浏览器打开登录页，CDP 自动取回会话（推荐）；
    2. 「扫描本机」—— 本机装过并登录过 AStudio 桌面端就直接读数；
    3. 「粘贴 Cookie / modelBearerToken」—— 上面两条都不可用时的兜底。

## 授权接口

    POST /api/astudio/auth/begin        发起（自动挑上面第 1 条，不可用则回落第 2 条）
    GET  /api/astudio/auth/poll         轮询（按 auth_id 归属分派到对应实现）
    POST /api/astudio/auth/cancel       取消
    POST /api/astudio/auth/cookie       粘贴网页 Cookie → 换发模型凭据
    GET  /api/astudio/auth/local-gateway 本地网关可用性 + 在跑的会话（诊断用）
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.platform.astudio.core import client, paths
from admin.platform.astudio.core.endpoints import PUBLIC
from admin.platform.astudio.services import accounts as astudio_accounts
from admin.platform.astudio.services import checkin as astudio_checkin
from admin.security import require_admin
from admin.db import get_db

logger = logging.getLogger("admin.platform.astudio.routers")

router = APIRouter(prefix="/api/astudio", tags=["astudio"])


class ImportIn(BaseModel):
    text: str = ""
    files: list[str] = []


class ImportLocalIn(BaseModel):
    """通用扫描确认弹窗的导入入参（`platformImportConfirm` 发 `{uids, all}`）。"""
    uids: list[str] = []
    all: bool = False


class AccountPatch(BaseModel):
    status: str | None = None
    name: str | None = None


@router.get("/meta")
def meta(_: bool = Depends(require_admin)):
    return {
        "platform": PUBLIC,
        "label": "AStudio",
        "regions": [{"key": "cn", "label": "中国版", "default": True}],
        "auth": {"mode": "browser",
                 "explain": "本地授权网关：本机起浏览器打开 AStudio 登录页，"
                            "登录完成后自动取回会话，不用复制 Cookie"},
        "quota_kind": "credits",
        "note": "AStudio（讯飞 Astron Studio）：模型凭据为 3 年 JWT；"
                "网页会话 Cookie 用于积分余额与每日签到",
        "auth_mode": "browser",
        "auth_explain": "推荐「浏览器授权登录」：本机 127.0.0.1 起一个一次性"
                        "授权网关（动态端口/令牌）+ 独立浏览器，登录后自动导入；"
                        "本机装过 AStudio 桌面端也可以直接扫描；"
                        "两样都不行时再粘贴网页 Cookie 或 modelBearerToken",
        "auth_home": paths.FALLBACK_DATA_ROOT,
        "capabilities": {"scan": True, "import": True, "checkin": True,
                         "refresh_quota": True, "credits": True,
                         # 回合计费流水：/api/astudio/usage（积分 / token / 模型分布）
                         "usage": True},
    }


@router.get("/accounts")
def list_accounts(realm: str = "", _: bool = Depends(require_admin),
                  db=Depends(get_db)):
    return {"platform": PUBLIC,
            "items": [astudio_accounts.public_view(row)
                      for row in astudio_accounts.accounts_for(db, realm)]}


@router.get("/scan-local")
def scan_local(_: bool = Depends(require_admin)):
    items = paths.discover()
    return {"platform": PUBLIC, "items": items,
            "can_import": bool(items),
            "auth_home": paths.FALLBACK_DATA_ROOT,
            "hint": "AStudio 桌面端登录态是明文 JSON，勾选后直接入库"
                    if items else "未找到登录态：请先在 AStudio 桌面端登录一次"}


@router.post("/import-local")
def import_local(body: ImportLocalIn, _: bool = Depends(require_admin),
                 db=Depends(get_db)):
    result = astudio_accounts.import_local(
        db, uids=None if (body.all or not body.uids) else body.uids)
    result["platform"] = PUBLIC
    return result


@router.post("/import")
def import_accounts(body: ImportIn, _: bool = Depends(require_admin),
                    db=Depends(get_db)):
    if not body.text.strip():
        raise HTTPException(status_code=400, detail="没有提供任何凭证")
    result = astudio_accounts.import_batch(db, body.text)
    result["platform"] = PUBLIC
    return result


@router.post("/accounts/{account_id}/refresh")
def refresh_account(account_id: int, _: bool = Depends(require_admin),
                    db=Depends(get_db)):
    account = (db.query(astudio_accounts.Account)
               .filter(astudio_accounts.Account.id == account_id,
                       astudio_accounts.Account.platform == PUBLIC).first())
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    try:
        astudio_accounts.refresh_from_disk(db, account)
        result = astudio_accounts.sync_quota(db, account)
    except client.UpstreamError as exc:
        raise HTTPException(status_code=502, detail=exc.message)
    return {"ok": bool(result.get("ok")),
            "remain": result.get("remain"),
            "total": result.get("total"),
            "note": result.get("error") or ""}


@router.post("/accounts/{account_id}/test")
def test_account(account_id: int, _: bool = Depends(require_admin),
                 db=Depends(get_db)):
    """分段连通性检查：模型凭据 → 网页会话 → 对话（限免模型）。"""
    from admin.platform.astudio.platform_gateway import AStudioAccountOps

    result = AStudioAccountOps().health(db, account_id)
    return {"ok": bool(result.get("ok")), "steps": result.get("steps") or {}}


@router.patch("/accounts/{account_id}")
def patch_account(account_id: int, body: AccountPatch,
                  _: bool = Depends(require_admin), db=Depends(get_db)):
    account = (db.query(astudio_accounts.Account)
               .filter(astudio_accounts.Account.id == account_id,
                       astudio_accounts.Account.platform == PUBLIC).first())
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    if body.status:
        account.status = body.status
    if body.name:
        account.name = body.name
    db.commit()
    return {"ok": True}


@router.delete("/accounts/{account_id}")
def delete_account(account_id: int, _: bool = Depends(require_admin),
                   db=Depends(get_db)):
    account = (db.query(astudio_accounts.Account)
               .filter(astudio_accounts.Account.id == account_id,
                       astudio_accounts.Account.platform == PUBLIC).first())
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    db.delete(account)
    db.commit()
    return {"ok": True}


@router.post("/accounts/{account_id}/checkin")
def checkin_one(account_id: int, _: bool = Depends(require_admin),
                db=Depends(get_db)):
    account = (db.query(astudio_accounts.Account)
               .filter(astudio_accounts.Account.id == account_id,
                       astudio_accounts.Account.platform == PUBLIC).first())
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    result = astudio_checkin.checkin_one(db, account)
    result["platform"] = PUBLIC
    return result


@router.get("/checkin/status")
def checkin_status(_: bool = Depends(require_admin), db=Depends(get_db)):
    rows = [row for row in astudio_accounts.accounts_for(db)
            if row.status == "active"]
    if not rows:
        return {"platform": PUBLIC, "items": []}
    items = []
    for row in rows[:20]:
        result = astudio_checkin.checkin_one(db, row)
        items.append({"account_id": row.id, "name": row.name,
                      "outcome": result.get("outcome"),
                      "message": result.get("message") or "",
                      "error": result.get("error") or ""})
    return {"platform": PUBLIC, "items": items}


@router.post("/checkin")
def checkin_all(_: bool = Depends(require_admin), db=Depends(get_db)):
    """批量签到（前端「签到」按钮）：与其它平台同形的 {summary, items}。"""
    result = astudio_checkin.run_checkin(db)
    result["platform"] = PUBLIC
    return result


@router.get("/export")
def export_accounts(request: Request, mode: str = "plain", _: bool = Depends(require_admin),
                    db=Depends(get_db)):
    """导出（backup=含凭证，需二次确认 / plain=脱敏清单，默认），前端通用导出弹窗用。"""
    from admin import export_guard
    full = export_guard.guard_secret_export(request, "astudio export",
                                            export_guard.wants_secrets(mode == "backup"))
    mode = "backup" if full else "plain"
    from admin.platform.astudio.platform_gateway import AStudioAccountOps

    ops = AStudioAccountOps()
    if mode == "plain":
        rows = astudio_accounts.accounts_for(db)
        accounts = [{"id": row.id, "name": row.name,
                     "uid": astudio_accounts.account_uid(row),
                     "realm": "cn", "status": row.status,
                     "balance_remain": row.balance_remain,
                     "balance_total": row.balance_total}
                    for row in rows]
    else:
        payload = ops.export(db)
        accounts = payload["items"]
    return {"platform": PUBLIC, "format": "astudio-" + mode,
            "count": len(accounts), "accounts": accounts}


@router.get("/usage")
def usage(limit: int = 50, _: bool = Depends(require_admin),
          db=Depends(get_db)):
    from admin.models import UsageLog

    rows = (db.query(UsageLog).filter(UsageLog.platform == PUBLIC)
            .order_by(UsageLog.id.desc()).limit(max(1, min(limit, 200))).all())
    return {"platform": PUBLIC, "recent": [
        {"id": row.id, "model": row.model, "credits": row.credits,
         "created_at": row.created_at.isoformat() if row.created_at else None}
        for row in rows]}


@router.get("/overview")
def overview(_: bool = Depends(require_admin), db=Depends(get_db)):
    from admin.platform.astudio.platform_gateway import AStudioGateway
    return {"cards": AStudioGateway().overview_cards(db)}


# ---------------------------------------------------------------------------
# 授权登录
#
# 三层按可用性自动挑：
#   1. 本地授权网关（`browser_auth`）—— 127.0.0.1 + 动态端口/令牌 + 本机浏览器，
#      登录完自动取回会话，用户不碰 Cookie；
#   2. 本机桌面端登录态（`webauth`，盯 `astron-session.json` 变化）；
#   3. 粘贴网页 Cookie（`/auth/cookie`）。
#
# 为什么 1 不可用时不报错而是回落 2：服务器/容器部署根本没有图形浏览器，
# 「授权登录」按钮点了就 400 等于把入口封死 —— 而本机扫描那条路在服务器上
# 一样能跑（只要桌面端登录态目录被挂进来）。
# ---------------------------------------------------------------------------
class AuthIdIn(BaseModel):
    auth_id: str = ""


@router.post("/auth/begin")
def auth_begin(_: bool = Depends(require_admin)):
    """默认入口：**手机号 + 验证码**，不启动任何浏览器。

    为什么改默认：浏览器那条要一台「能看见窗口」的机器，云上根本用不了，
    而且点一下「授权登录」就莫名多一个窗口，体验很差。它现在退居
    `/auth/browser/start`（抽屉里的「改用浏览器授权」），给收不到短信的号兜底。
    """
    from admin.platform.astudio.services import sms_auth

    session = sms_auth.begin_session()
    return {
        "ok": True,
        "mode": "sms",
        "status": "pending",
        "url": "",
        "auth_id": session["auth_id"],
        "expires_in": sms_auth.SESSION_TTL_S,
        "poll_interval": 2,
        "hint": ("不用开浏览器：把手机号填在下面 → 点「获取验证码」拖一下滑块 → "
                 "收到短信验证码后提交，账号直接入池"),
    }


@router.post("/auth/browser/start")
def auth_browser_start(_: bool = Depends(require_admin)):
    """改用浏览器授权（本机网关 + 本机浏览器）。云上部署一般用不上。"""
    from admin.platform.astudio.services import browser_auth

    try:
        return browser_auth.begin()
    except browser_auth.BrowserAuthError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@router.get("/auth/poll")
def auth_poll(auth_id: str = "", _: bool = Depends(require_admin),
              db: Session = Depends(get_db)):
    from admin.platform.astudio.services import browser_auth
    from admin.platform.astudio.services import sms_auth
    from admin.platform.astudio.services import webauth

    if not (auth_id or "").strip():
        raise HTTPException(400, detail="缺少 auth_id")
    key = auth_id.strip()
    if sms_auth.owns(key):
        return sms_auth.poll(key)
    if browser_auth.owns(key):
        return browser_auth.poll(key)
    return webauth.poll(db, key)


@router.post("/auth/cancel")
def auth_cancel(body: AuthIdIn, _: bool = Depends(require_admin)):
    from admin.platform.astudio.services import browser_auth
    from admin.platform.astudio.services import sms_auth
    from admin.platform.astudio.services import webauth

    key = (body.auth_id or "").strip()
    if sms_auth.owns(key):
        return sms_auth.cancel_session(key)
    if browser_auth.owns(key):
        return browser_auth.cancel(key)
    return webauth.cancel(key)


@router.get("/auth/local-gateway")
def auth_local_gateway(_: bool = Depends(require_admin)):
    """本地授权网关诊断：能不能起、现在还开着几个。

    「点了授权登录没反应」时先看这条：`available.ok=false` 说明本机没有
    Chromium 系浏览器（服务器部署就是这样），该走扫描或粘贴那条路。
    """
    from admin.platform.astudio.services import browser_auth

    return {"available": browser_auth.available(),
            "active": browser_auth.active(),
            "login_url": browser_auth.LOGIN_URL,
            "ttl_s": browser_auth.TTL_S}


# ---------------------------------------------------------------------------
# 免浏览器的授权：手机号 + 验证码（服务器全程驱动）
# ---------------------------------------------------------------------------
class SmsSendIn(BaseModel):
    mobile: str = ""
    #: `captcha` 领到的挑战 id 与极验三件套（用户在控制台里拖完滑块拿到的）
    sid: str = ""
    geetest_challenge: str = ""
    geetest_validate: str = ""
    geetest_seccode: str = ""


class SmsLoginIn(BaseModel):
    mobile: str = ""
    code: str = ""
    auth_id: str = ""


@router.post("/auth/sms/captcha")
def auth_sms_captcha(_: bool = Depends(require_admin)):
    """领一次极验挑战（控制台里嵌滑块用）。

    返回 `{sid, gt, challenge, new_captcha, success}`；前端用官方 v3 SDK
    （`initGeetest`）把这个挑战渲染成滑块按钮，成功后把三件套交给
    `/auth/sms/send`。**发码仍然在服务端做**，浏览器只负责「人过一次滑块」。
    """
    from admin.platform.astudio.services import sms_auth

    try:
        return sms_auth.start_captcha()
    except sms_auth.SmsAuthError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@router.post("/auth/sms/send")
def auth_sms_send(body: SmsSendIn, _: bool = Depends(require_admin)):
    """替用户向官方发一次验证码。

    带齐 `sid` + 极验三件套就能发出去；没带时上游回「请完成人机验证」，
    这里如实把 `need_captcha` 带回去，前端据此去领挑战、渲染滑块。
    """
    from admin.platform.astudio.services import sms_auth

    try:
        return sms_auth.send_code(
            body.mobile, sid=body.sid,
            challenge=body.geetest_challenge,
            validate=body.geetest_validate,
            seccode=body.geetest_seccode)
    except sms_auth.SmsAuthError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@router.post("/auth/sms/login")
def auth_sms_login(body: SmsLoginIn, _: bool = Depends(require_admin),
                   db: Session = Depends(get_db)):
    """验证码登录 → 取会话 → 换票 → 入库（不开任何浏览器）。"""
    from admin.platform.astudio.services import sms_auth

    try:
        return {"ok": True, **sms_auth.login(db, body.mobile, body.code,
                                             auth_id=body.auth_id)}
    except sms_auth.SmsAuthError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


class CookieIn(BaseModel):
    cookie: str = ""


@router.post("/auth/cookie")
def auth_cookie(body: CookieIn, _: bool = Depends(require_admin),
                db: Session = Depends(get_db)):
    """浏览器登录：粘贴网页 Cookie → 换发模型凭据 → 入库。"""
    from admin.platform.astudio.services import webauth

    try:
        return {"ok": True, **webauth.cookie_login(db, body.cookie)}
    except webauth.CookieError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
