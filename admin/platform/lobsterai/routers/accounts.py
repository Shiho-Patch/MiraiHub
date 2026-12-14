"""LobsterAI 管理接口：`/api/lobsterai/*`。

    GET  /api/lobsterai/meta                    平台元信息
    GET  /api/lobsterai/scan-local              扫描本机（不含完整令牌）
    POST /api/lobsterai/import-local            从客户端 SQLite 导入
    POST /api/lobsterai/import                  导入单条（粘贴 eyJ… 或导出文件）
    GET  /api/lobsterai/accounts                账号列表
    POST /api/lobsterai/accounts/{id}/refresh   续期 + 刷新余额
    POST /api/lobsterai/accounts/{id}/test      分段连通性检查
    POST /api/lobsterai/accounts/{id}/renew     只续期（不刷余额）
    POST /api/lobsterai/accounts/{id}/inject    把凭证写回客户端
    GET  /api/lobsterai/export                  导出（默认脱敏）
    GET  /api/lobsterai/models                  用真实账号拉一次模型目录
    GET  /api/lobsterai/usage                   用量（本网关账本）

## 为什么没有「签到」和「登录」

* 签到：上游没有 claims 接口，每日登录奖励在登录时自动发放（见
  `platform_gateway.checkin`）。
* 登录：LobsterAI 走有道统一账号（浏览器回调 + `/api/auth/exchange`），
  需要拉起客户端自己的登录页。网关侧提供「扫本机」与「粘贴令牌」两条路
  —— 都覆盖了「号已经在客户端登过」和「从别的机器导出」两种现实场景。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account
from admin.platform.lobsterai.core import client, endpoints
from admin.platform.lobsterai.services import accounts as la
from admin.platform.lobsterai.services import scan as lb_scan
from admin.security import require_admin

logger = logging.getLogger("admin.platform.lobsterai.routers")
router = APIRouter(prefix="/api/lobsterai", tags=["lobsterai"])


def _account_or_404(db: Session, acc_id: int) -> Account:
    account = db.query(Account).filter(
        Account.id == int(acc_id),
        Account.platform == endpoints.PLATFORM).first()
    if account is None:
        raise HTTPException(404, "账号不存在或不属于 LobsterAI")
    return account


# ---------------------------------------------------------------------------
# 元信息 / 扫描 / 导入
# ---------------------------------------------------------------------------
@router.get("/meta")
def meta(_: bool = Depends(require_admin)):
    return {
        "platform": endpoints.PLATFORM,
        "label": "LobsterAI",
        "regions": [{"key": "", "label": "LobsterAI（有道龙虾）",
                     "base_url": endpoints.SERVER_BASE
                                 + endpoints.PROXY_PREFIX}],
        "auth": "accessToken（JWT，Bearer）调模型与账号面，约 30 天有效",
        "auth_mode": "local-session-only",
        "quota_kind": "credits",
        "credits_per_yuan": endpoints.CREDITS_PER_YUAN,
        "protocols": ["openai"],
        "protocol_note": ("上游只有 OpenAI 直连；Anthropic 与 Responses "
                          "由网关侧协议桥转换"),
        "streaming_note": "上游恒定 SSE，非流式请求由网关聚合",
        "client_version": endpoints.client_version(),
        "note": ("LobsterAI 是有道龙虾助手（DSH 二开）。凭证是明文 JWT，"
                 "存在 %APPDATA%\\LobsterAI\\lobsterai.sqlite 的 kv.auth_tokens，"
                 "可直接扫描导入；没有领取式签到（每日登录奖励登录即发）。"),
    }


@router.get("/scan-local")
def scan_local(_: bool = Depends(require_admin)):
    return lb_scan.discover()


@router.post("/import-local")
def import_local(_: bool = Depends(require_admin),
                 db: Session = Depends(get_db)):
    return la.import_local(db)


class ImportIn(BaseModel):
    credential: dict | None = None
    """单条凭证：`{token|access_token, refresh_token?, name?, uid?}`。"""
    token: str = ""
    text: str = ""
    name: str = ""


@router.post("/import")
def import_account(body: ImportIn, _: bool = Depends(require_admin),
                   db: Session = Depends(get_db)):
    record = dict(body.credential or {})
    raw = (body.token or body.text or "").strip()
    if raw and not record:
        rows = [line.strip() for line in raw.splitlines() if line.strip()]
        if len(rows) > 1:
            created = []
            for row in rows:
                account, is_new = la.import_record(db, {"token": row})
                created.append({"id": account.id, "name": account.name,
                                "created": is_new})
            return {"ok": True, "imported": len(created), "items": created}
        record = {"token": rows[0] if rows else raw}
    if body.name:
        record.setdefault("name", body.name)
    if not record.get("token") and not record.get("access_token"):
        raise HTTPException(400, detail="需要 credential 或 token（eyJ… JWT）")
    try:
        account, created = la.import_record(db, record)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    return {"ok": True, "id": account.id, "name": account.name,
            "uid": account.uid, "created": created}


# ---------------------------------------------------------------------------
# 账号
# ---------------------------------------------------------------------------
@router.get("/accounts")
def list_accounts(_: bool = Depends(require_admin),
                  db: Session = Depends(get_db)):
    from admin.platform.lobsterai.platform_gateway import LobsteraiAccountOps

    return LobsteraiAccountOps("").list(db)


@router.post("/accounts/{acc_id}/refresh")
def refresh(acc_id: int, _: bool = Depends(require_admin),
            db: Session = Depends(get_db)):
    from admin.platform.lobsterai.platform_gateway import LobsteraiAccountOps

    try:
        return LobsteraiAccountOps("").refresh(db, acc_id, force=True)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/accounts/{acc_id}/test")
def test(acc_id: int, _: bool = Depends(require_admin),
         db: Session = Depends(get_db)):
    from admin.platform.lobsterai.platform_gateway import LobsteraiAccountOps

    try:
        return LobsteraiAccountOps("").health(db, acc_id)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/accounts/{acc_id}/renew")
def renew(acc_id: int, _: bool = Depends(require_admin),
          db: Session = Depends(get_db)):
    """只续期 accessToken（不刷余额）—— 排查「是不是过期了」时用。"""
    account = _account_or_404(db, acc_id)
    data = la.credentials_of(account)
    if not la.refresh_token_of(data):
        raise HTTPException(400, detail="该号没有 refresh_token，无法续期")
    fresh = la.refresh_account(db, account)
    if not fresh:
        raise HTTPException(400, detail="续期失败（refresh_token 可能已失效）")
    return {"ok": True, "account_id": account.id,
            "expires_at": la.expires_at_of(fresh),
            "summary": "accessToken 已续期"}


@router.post("/accounts/{acc_id}/inject")
def inject(acc_id: int, _: bool = Depends(require_admin),
           db: Session = Depends(get_db)):
    from admin.platform.lobsterai.platform_gateway import LobsteraiAccountOps

    try:
        return LobsteraiAccountOps("").inject(db, acc_id)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 导出 / 模型 / 用量
# ---------------------------------------------------------------------------
@router.post("/checkin")
def checkin_all(_: bool = Depends(require_admin),
                db: Session = Depends(get_db)):
    """全池签到（平台卡片动作 + 手动补一次）。

    上游没有领取接口 —— 这条调一次账号接口触发「每日登录奖励」，
    再把「今天有没有真的到账」如实回报（不伪造成功）。
    """
    from admin.platform.lobsterai.platform_gateway import LobsteraiAccountOps

    return LobsteraiAccountOps("").checkin(db)


@router.post("/accounts/{acc_id}/checkin")
def checkin_one(acc_id: int, _: bool = Depends(require_admin),
                db: Session = Depends(get_db)):
    """单号签到。"""
    from admin.platform.lobsterai.platform_gateway import LobsteraiAccountOps

    account = _account_or_404(db, acc_id)
    return LobsteraiAccountOps("").checkin_account(db, account)


@router.get("/export")
def export(request: Request, ids: str = "", mode: str = "plain", reveal: int = 0,
           _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    from admin import export_guard

    full = export_guard.guard_secret_export(
        request, "lobsterai export",
        export_guard.wants_secrets(mode == "backup", reveal))
    parsed = [int(part) for part in ids.split(",") if part.strip().isdigit()]
    result = la.export_accounts(db, parsed or None)
    return result if full else export_guard.sanitize(result)


@router.get("/models")
def models(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    account = la.select(db, "")
    if account is None:
        return {"models": [], "note": "号池没有可用账号"}
    try:
        data = la.ensure_token(db, account)
        rows = client.fetch_models(la.identity_of(data),
                                   account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        raise HTTPException(502, detail=exc.message) from exc
    return {"models": rows, "account": account.name, "count": len(rows)}


@router.get("/usage")
def usage(days: int = 30, _: bool = Depends(require_admin),
          db: Session = Depends(get_db)):
    from admin.platform.lobsterai.platform_gateway import LobsteraiAccountOps

    return LobsteraiAccountOps("").usage(db, days=days)


@router.get("/pricing")
def pricing(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """价格目录（模型能力 + 倍率 + 元/百万 token）。"""
    account = la.select(db, "")
    if account is None:
        return {"models": {}, "note": "号池没有可用账号"}
    try:
        data = la.ensure_token(db, account)
        result = client.fetch_pricing(la.identity_of(data),
                                      account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        raise HTTPException(502, detail=exc.message) from exc
    return result
