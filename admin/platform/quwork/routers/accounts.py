"""QuWork 管理接口：`/api/quwork/*`。

    GET  /api/quwork/meta                     平台元信息
    GET  /api/quwork/scan-local               扫描本机（不含完整密钥）
    POST /api/quwork/import-local             从客户端 `.credentials.yaml` 导入
    POST /api/quwork/import                   导入单条（粘贴 sk-… 或导出文件里的一条）
    GET  /api/quwork/accounts                 账号列表
    POST /api/quwork/accounts/{id}/refresh    刷新额度（+ 账号积分）
    POST /api/quwork/accounts/{id}/test       分段连通性检查
    POST /api/quwork/accounts/{id}/checkin    单号签到
    GET  /api/quwork/accounts/{id}/checkin-status  只查状态（不领取）
    POST /api/quwork/accounts/{id}/access-token    绑定账号令牌（签到用）
    POST /api/quwork/accounts/{id}/inject     把 Key 写回客户端
    POST /api/quwork/checkin                  全池签到（平台卡动作）
    POST /api/quwork/login/code               发登录验证码（手机号）
    POST /api/quwork/login                    手机号 + 验证码登录并绑定令牌
    GET  /api/quwork/export                   导出（默认脱敏）
    GET  /api/quwork/models                   用真实账号拉一次模型目录
    GET  /api/quwork/usage                    用量（本网关账本）

## 签到的两步鉴权为什么长这样

`sk-…` 只能调模型；签到走的是 QuWork **账号体系**（`llm.rrzu.com`），要的是
登录后的 `access_token`。所以这里既提供「粘贴令牌」，也提供「手机号 + 验证码
登录」—— 后者是客户端自己的登录链（`/api/user/client/login`），成功后直接把
令牌写进账号，不用用户去翻浏览器 DevTools。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account
from admin.platform.quwork.core import client, endpoints
from admin.platform.quwork.services import accounts as qa
from admin.platform.quwork.services import checkin as qw_checkin
from admin.platform.quwork.services import scan as qw_scan
from admin.security import require_admin

logger = logging.getLogger("admin.platform.quwork.routers")
router = APIRouter(prefix="/api/quwork", tags=["quwork"])


def _account_or_404(db: Session, acc_id: int) -> Account:
    account = db.query(Account).filter(
        Account.id == int(acc_id),
        Account.platform == endpoints.PLATFORM).first()
    if account is None:
        raise HTTPException(404, "账号不存在或不属于 QuWork")
    return account


# ---------------------------------------------------------------------------
# 元信息 / 扫描 / 导入
# ---------------------------------------------------------------------------
@router.get("/meta")
def meta(_: bool = Depends(require_admin)):
    return {
        "platform": endpoints.PLATFORM,
        "label": "QuWork",
        "regions": [{"key": "", "label": "QuWork（国内）",
                     "base_url": endpoints.LLM_BASE + "/v1",
                     "account_base": endpoints.ACCOUNT_BASE}],
        "auth": "API Key（sk-…）调模型；账号登录令牌（access_token）用于签到/积分",
        "auth_mode": "local-session-only",
        "quota_kind": "usd",
        "protocols": ["openai", "anthropic", "responses"],
        "client_version": endpoints.client_version(),
        "note": ("QuWork 是 DSH 二开，客户端配置明文保存在用户主目录的 "
                 ".qurwork-desktop-dsh/.dsh 下，可直接扫描导入；"
                 "每日签到走账号体系（llm.rrzu.com），需要绑定账号令牌。"),
    }


@router.get("/scan-local")
def scan_local(_: bool = Depends(require_admin)):
    return qw_scan.discover()


@router.post("/import-local")
def import_local(_: bool = Depends(require_admin),
                 db: Session = Depends(get_db)):
    return qa.import_local(db)


class ImportIn(BaseModel):
    credential: dict | None = None
    """单条凭证：`{token|api_key, access_token?, name?, phone?}`。

    也接受 `{"text": "sk-…"}` 这种最省事的写法。
    """
    token: str = ""
    text: str = ""
    name: str = ""


@router.post("/import")
def import_account(body: ImportIn, _: bool = Depends(require_admin),
                   db: Session = Depends(get_db)):
    record = dict(body.credential or {})
    raw = (body.token or body.text or "").strip()
    if raw and not record:
        # 用户直接粘了一行或多行 sk-…
        keys = [line.strip() for line in raw.splitlines() if line.strip()]
        keys = [key for key in keys if key.startswith("sk-")] or keys[:1]
        if len(keys) > 1:
            created = []
            for key in keys:
                account, is_new = qa.import_record(db, {"token": key})
                created.append({"id": account.id, "name": account.name,
                                "created": is_new})
            return {"ok": True, "imported": len(created), "items": created}
        record = {"token": keys[0] if keys else raw}
    if body.name:
        record.setdefault("name", body.name)
    if not record.get("token") and not record.get("api_key"):
        raise HTTPException(400, detail="需要 credential 或 token（sk-…）")
    try:
        account, created = qa.import_record(db, record)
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
    from admin.platform.quwork.platform_gateway import QuworkAccountOps

    return QuworkAccountOps("").list(db)


@router.post("/accounts/{acc_id}/refresh")
def refresh(acc_id: int, _: bool = Depends(require_admin),
            db: Session = Depends(get_db)):
    from admin.platform.quwork.platform_gateway import QuworkAccountOps

    try:
        return QuworkAccountOps("").refresh(db, acc_id, force=True)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/accounts/{acc_id}/test")
def test(acc_id: int, _: bool = Depends(require_admin),
         db: Session = Depends(get_db)):
    from admin.platform.quwork.platform_gateway import QuworkAccountOps

    try:
        return QuworkAccountOps("").health(db, acc_id)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/accounts/{acc_id}/inject")
def inject(acc_id: int, _: bool = Depends(require_admin),
           db: Session = Depends(get_db)):
    from admin.platform.quwork.platform_gateway import QuworkAccountOps

    try:
        return QuworkAccountOps("").inject(db, acc_id)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 签到
# ---------------------------------------------------------------------------
@router.post("/accounts/{acc_id}/checkin")
def checkin_account(acc_id: int, _: bool = Depends(require_admin),
                    db: Session = Depends(get_db)):
    account = _account_or_404(db, acc_id)
    return qw_checkin.checkin_account(db, account)


@router.get("/accounts/{acc_id}/checkin-status")
def checkin_status(acc_id: int, _: bool = Depends(require_admin),
                   db: Session = Depends(get_db)):
    account = _account_or_404(db, acc_id)
    return qw_checkin.checkin_status(db, account)


@router.post("/checkin")
def checkin_all(_: bool = Depends(require_admin),
                db: Session = Depends(get_db)):
    """全池签到（平台卡的动作入口 + 手动补一次）。"""
    result = qw_checkin.run_daily_checkin(db)
    if not result.get("total"):
        return {"supported": True, "ok": False,
                "summary": "没有可签到的账号（先导入账号）"}
    return result


# ---------------------------------------------------------------------------
# 账号令牌（签到用）
# ---------------------------------------------------------------------------
class AccessTokenIn(BaseModel):
    access_token: str = ""
    """从客户端/控制台拿到的用户令牌（Bearer）。"""


@router.post("/accounts/{acc_id}/access-token")
def bind_access_token(acc_id: int, body: AccessTokenIn,
                      _: bool = Depends(require_admin),
                      db: Session = Depends(get_db)):
    """粘贴账号令牌 → 先打一次 `/api/user/self` 验证，**验不过不入库**。"""
    account = _account_or_404(db, acc_id)
    token = str(body.access_token or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise HTTPException(400, detail="需要 access_token")
    try:
        me = client.fetch_self(token, account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        raise HTTPException(400, detail="令牌不可用：%s" % exc.message[:160]) from exc
    qa.store_account_token(db, account, {"token": token},
                           phone=str(me.get("phone") or ""),
                           nickname=str(me.get("nickname") or me.get("name") or ""))
    qa._apply_self(account, me)
    db.commit()
    return {"ok": True, "account_id": account.id,
            "phone": str(qa.credentials_of(account).get("phone") or ""),
            "points": qa.account_points(account)}


class LoginCodeIn(BaseModel):
    phone: str
    captcha: str = ""


@router.post("/login/code")
def login_code(body: LoginCodeIn, _: bool = Depends(require_admin)):
    """发登录验证码（会给该手机号发短信 —— 只在用户主动点「发送」时调）。"""
    phone = str(body.phone or "").strip()
    if len(phone) < 6:
        raise HTTPException(400, detail="手机号不合法")
    try:
        client.send_login_code(phone, captcha=str(body.captcha or ""))
    except client.UpstreamError as exc:
        raise HTTPException(400, detail="发送失败：%s" % exc.message[:160]) from exc
    return {"ok": True, "phone": phone, "summary": "验证码已发送"}


class LoginIn(BaseModel):
    phone: str
    code: str
    account_id: int | None = None
    """绑定到哪个已有账号；为空时用手机号新建一个账号（不会有 sk-…）。"""


@router.post("/login")
def login(body: LoginIn, _: bool = Depends(require_admin),
          db: Session = Depends(get_db)):
    """手机号 + 验证码登录，成功后把账号令牌写进账号。

    这是客户端自己的登录链（`/api/user/client/login`），
    登录响应里还带「每日登录赠礼」——有就顺手报告出来。
    """
    phone = str(body.phone or "").strip()
    code = str(body.code or "").strip()
    if not phone or not code:
        raise HTTPException(400, detail="需要 phone 与 code")
    device = qw_scan.device_identity_digest()
    try:
        payload = client.login(phone, code, device_identifier=device)
    except client.UpstreamError as exc:
        raise HTTPException(
            400 if exc.kind not in ("network",) else 502,
            detail="登录失败：%s" % exc.message[:160]) from exc
    token = str(payload.get("token") or "")
    if not token:
        raise HTTPException(502, detail="登录成功但没有返回令牌")

    account = None
    if body.account_id:
        account = _account_or_404(db, int(body.account_id))
    if account is None:
        account = (db.query(Account)
                   .filter(Account.platform == endpoints.PLATFORM,
                           Account.uid == phone).first())
    if account is None:
        # `auth_json` 是 NOT NULL：新号必须先落一个空壳再写令牌，
        # 否则 `db.commit()` 直接 IntegrityError（线上 2026-12-22 实测 500：
        # 手机号登录上游成功、建号那步炸掉，令牌白丢）。
        account = Account(platform=endpoints.PLATFORM, uid=phone,
                          name="QuWork %s" % phone[-4:], status="active",
                          auth_json="{}")
        db.add(account)
        db.commit()
        db.refresh(account)
    qa.store_account_token(db, account, payload, phone=phone)
    try:
        me = client.fetch_self(token, account_id=int(account.id or 0))
        qa._apply_self(account, me)
        db.commit()
    except client.UpstreamError:
        pass
    return {
        "ok": True,
        "account_id": account.id,
        "points": qa.account_points(account),
        "daily_login_gift": payload.get("daily_login_gift_points") or 0,
        "continuous_login_days": payload.get("continuous_login_days") or 0,
        "summary": "登录成功，账号令牌已绑定",
    }


# ---------------------------------------------------------------------------
# 导出 / 模型 / 用量
# ---------------------------------------------------------------------------
@router.get("/export")
def export(request: Request, ids: str = "", mode: str = "plain", reveal: int = 0,
           _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    from admin import export_guard

    full = export_guard.guard_secret_export(
        request, "quwork export",
        export_guard.wants_secrets(mode == "backup", reveal))
    parsed = [int(part) for part in ids.split(",") if part.strip().isdigit()]
    result = qa.export_accounts(db, parsed or None)
    return result if full else export_guard.sanitize(result)


@router.get("/models")
def models(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    account = qa.select(db, "")
    if account is None:
        return {"models": [], "note": "号池没有可用账号"}
    try:
        data = qa.ensure_token(db, account)
        rows = client.fetch_models(qa.token_of(data),
                                   account_id=int(account.id or 0),
                                   capability=qw_scan.capability_for_any())
    except client.UpstreamError as exc:
        raise HTTPException(502, detail=exc.message) from exc
    return {"models": rows, "account": account.name, "count": len(rows)}


@router.get("/usage")
def usage(days: int = 30, _: bool = Depends(require_admin),
          db: Session = Depends(get_db)):
    from admin.platform.quwork.platform_gateway import QuworkAccountOps

    return QuworkAccountOps("").usage(db, days=days)
