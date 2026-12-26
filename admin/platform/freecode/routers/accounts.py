"""FreeCode 管理接口：`/api/freecode/*`。

    GET  /api/freecode/meta                    平台元信息
    GET  /api/freecode/scan-local              本机探测（是否有客户端/登录态）
    POST /api/freecode/import-local            导入本机登录态
    POST /api/freecode/import                  导入一条（refresh_token + dpop_jwk）
    POST /api/freecode/device-login/start      申请设备码
    POST /api/freecode/device-login/poll       轮询设备码（pending 返回 202）
    GET  /api/freecode/device-login/status     轮询设备码（GET 版，控制台用）
    POST /api/freecode/device-login/cancel     取消待授权设备码
    GET  /api/freecode/invite                  邀请码 / 邀请链接（读）
    PUT  /api/freecode/invite                  邀请码 / 邀请链接（写）
    PUT  /api/freecode/accounts/{id}/invite    账号级邀请码覆盖（空串=清除）
    GET  /api/freecode/accounts                账号列表
    POST /api/freecode/accounts/{id}/refresh   续签 + 拉槽位
    POST /api/freecode/accounts/{id}/test      分段健康检查
    POST /api/freecode/accounts/{id}/status    启用 / 停用
    DELETE /api/freecode/accounts/{id}         删除
    GET  /api/freecode/export                  导出（含 refresh_token，管理员）
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account
from admin.platform.freecode import platform_gateway as pg
from admin.platform.freecode.core import client, endpoints, paths
from admin.platform.freecode.services import accounts as fa
from admin.platform.freecode.services import invite as invite_service
from admin.platform.shared import PlatformRejected
from admin.security import require_admin

logger = logging.getLogger("admin.platform.freecode.routers")
router = APIRouter(prefix="/api/freecode", tags=["freecode"])


def _account_or_404(db: Session, acc_id: int) -> Account:
    account = pg.account_of(db, acc_id)
    if account is None:
        raise HTTPException(404, "账号不存在或不属于 FreeCode")
    return account


class ImportBody(BaseModel):
    refresh_token: str = ""
    dpop_jwk: dict | None = None
    name: str = ""
    auth_json: str = ""


class DeviceStartBody(BaseModel):
    pass


class DevicePollBody(BaseModel):
    device_code: str


class StatusBody(BaseModel):
    status: str


class DeviceCancelBody(BaseModel):
    device_code: str = ""


class InviteBody(BaseModel):
    invite_code: str = ""
    invite_url: str = ""


@router.get("/meta")
def meta(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    return {
        "platform": endpoints.PLATFORM,
        "label": "FreeCode",
        "auth_origin": endpoints.auth_origin(),
        "api_origin": endpoints.api_origin(),
        "protocol": "anthropic",
        "models": [dict(item) for item in pg.live_models(db)],
        "auth": "refresh_token + DPoP 私钥（ES256）；access_token 由网关注销续签",
        "auth_mode": "local-scan / device-code",
        "quota_unit": "percent",
        "quota_unit_label": "%",
        "paths": {
            "session": str(paths.session_file()),
            "installation": str(paths.installation_file()),
        },
        "invite": invite_service.current(db),
    }


@router.get("/scan-local")
def scan_local(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    return pg.FreecodeAccountOps().scan(db)


@router.post("/import-local")
def import_local(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    try:
        result = fa.import_local(db)
    except Exception as exc:  # noqa: BLE001 - 统一转 HTTP
        raise HTTPException(getattr(exc, "status", 400) or 400,
                            str(getattr(exc, "message", exc))) from None
    # 导入后立刻拉一次额度：否则列表页要等用户手点「刷新」才有百分比可显示。
    # 失败不影响导入结果（凭证已经落库，稍后刷新仍可补上）。
    try:
        account_id = int(result.get("account_id") or 0)
        if account_id:
            pg.refresh_account(db, account_id)
    except Exception:  # noqa: BLE001
        logger.warning("FreeCode 导入后同步额度失败（不影响导入）", exc_info=True)
    return result


@router.post("/import")
def import_one(body: ImportBody, db: Session = Depends(get_db),
               _: bool = Depends(require_admin)):
    try:
        account, created = pg.FreecodeAccountOps().import_record(db, body.model_dump())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, "account_id": account.id, "created": created}


@router.post("/device-login/start")
def device_login_start(db: Session = Depends(get_db),
                       _: bool = Depends(require_admin)):
    try:
        invite = invite_service.current(db)
    except Exception:  # noqa: BLE001 - 邀请码只是附加参数，读不到就不带
        invite = {}
    try:
        return fa.start_device_login(invite)
    except client.UpstreamError as exc:
        raise HTTPException(exc.status or 502, exc.message) from None


@router.post("/device-login/poll")
def device_login_poll(body: DevicePollBody, db: Session = Depends(get_db),
                      _: bool = Depends(require_admin)):
    try:
        return fa.poll_device_login(db, body.device_code)
    except client.UpstreamError as exc:
        raise HTTPException(exc.status or 502, exc.message) from None


@router.get("/device-login/status")
def device_login_status(device_code: str = "", db: Session = Depends(get_db),
                        _: bool = Depends(require_admin)):
    """轮询设备码（GET 版）。

    控制台的「授权登录」只有一个 poll 入口，而且**只发 GET**
    （`admin/ui/src/api/account-add.ts` 的 `pollBrowserAuth`）。原来只有
    POST /device-login/poll，于是加号里永远等不到结果。这里把上游状态
    压成前端认的三个值：pending / done / failed。
    """
    code = str(device_code or "").strip()
    if not code:
        return {"status": "failed", "message": "缺少 device_code"}
    try:
        result = fa.poll_device_login(db, code)
    except PlatformRejected as exc:
        return {"status": "failed", "message": str(getattr(exc, "message", "")),
                "code": str(getattr(exc, "code", ""))}
    except client.UpstreamError as exc:
        return {"status": "failed", "message": exc.message, "code": exc.code}
    if not result.get("ok"):
        return {"status": "pending",
                "reason": str(result.get("reason") or "authorization_pending")}
    account = None
    try:
        account = pg.account_of(db, int(result.get("account_id") or 0))
    except Exception:  # noqa: BLE001 - 名字只是展示
        account = None
    return {"status": "done", "account_id": result.get("account_id"),
            "created": bool(result.get("created")),
            "account": {"name": str(getattr(account, "name", "") or "")}}


@router.post("/device-login/cancel")
def device_login_cancel(body: DeviceCancelBody,
                        _: bool = Depends(require_admin)):
    return {"ok": True, "cancelled": fa.cancel_device_login(body.device_code)}


@router.get("/invite")
def get_invite(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    return {"ok": True, **invite_service.current(db)}


@router.put("/invite")
def put_invite(body: InviteBody, db: Session = Depends(get_db),
               _: bool = Depends(require_admin)):
    try:
        saved = invite_service.save(body.invite_code, body.invite_url, db)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, **saved}


@router.put("/accounts/{acc_id}/invite")
def put_account_invite(acc_id: int, body: InviteBody,
                       db: Session = Depends(get_db),
                       _: bool = Depends(require_admin)):
    """账号级邀请码：只影响本账号展示，传空串即清除；平台码不回落。"""
    account = _account_or_404(db, acc_id)
    try:
        saved = invite_service.save_account(
            db, account, body.invite_code, body.invite_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, "account_id": account.id,
            "invite_code": saved["invite_code"],
            "invite_url": saved["invite_url"],
            "source": "account" if saved["enabled"] else "",
            "override": saved}


@router.get("/accounts")
def list_accounts(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    return pg.FreecodeAccountOps().list(db)


@router.post("/accounts/{acc_id}/refresh")
def refresh_account(acc_id: int, db: Session = Depends(get_db),
                    _: bool = Depends(require_admin)):
    _account_or_404(db, acc_id)
    return pg.refresh_account(db, acc_id)


@router.post("/accounts/{acc_id}/test")
def test_account(acc_id: int, db: Session = Depends(get_db),
                 _: bool = Depends(require_admin)):
    _account_or_404(db, acc_id)
    try:
        return pg.FreecodeAccountOps().health(db, acc_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None


@router.post("/accounts/{acc_id}/status")
def set_status(acc_id: int, body: StatusBody, db: Session = Depends(get_db),
               _: bool = Depends(require_admin)):
    account = _account_or_404(db, acc_id)
    status = str(body.status or "").strip().lower()
    if status not in ("active", "disabled"):
        raise HTTPException(400, "status 只能是 active / disabled")
    account.status = status
    db.commit()
    return {"ok": True, "account_id": account.id, "status": status}


@router.delete("/accounts/{acc_id}")
def delete_account(acc_id: int, db: Session = Depends(get_db),
                   _: bool = Depends(require_admin)):
    account = _account_or_404(db, acc_id)
    db.delete(account)
    db.commit()
    return {"ok": True, "deleted": acc_id}


@router.get("/export")
def export_accounts(ids: str = "", db: Session = Depends(get_db),
                    _: bool = Depends(require_admin)):
    parsed = [int(x) for x in ids.split(",") if x.strip().isdigit()] if ids else None
    return pg.FreecodeAccountOps().export(db, parsed)