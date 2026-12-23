"""千问办公管理接口：`/api/qwenwork/*`。

    GET  /api/qwenwork/meta                平台元信息（授权方式 / 端点 / 额度口径）
    GET  /api/qwenwork/list                账号列表（`/accounts` 是同一份）
    GET  /api/qwenwork/scan-local          本机扫描（如实返回「不支持」）
    POST /api/qwenwork/import              导入单条凭证（粘贴 token JSON / device flow 结果）
    POST /api/qwenwork/import-batch        批量导入（JSONL / JSON 数组，与 export 对称）
    GET  /api/qwenwork/export              导出（默认脱敏；mode=backup 才带凭证）
    POST /api/qwenwork/accounts/{id}/refresh   刷新额度（`/refresh?account_id=` 同义）
    POST /api/qwenwork/accounts/{id}/test      分段连通性检查（`/test?account_id=` 同义）
    GET  /api/qwenwork/models              用真实账号拉一次模型目录
    GET  /api/qwenwork/usage               用量（上游积分快照 + 本网关账本）
    GET  /api/qwenwork/overview            概览（摘要 + 卡片）
    GET  /api/qwenwork/credits             每个号的积分三池

## 为什么没有 `import-local` / `checkin`

* 本机导入：上游没有本机明文凭证（登录态在客户端进程内存里），
  收票只能走设备授权（见 `routers/auth.py`），所以没有这个按钮。
* 签到：千问办公没有签到协议 —— 与其给一个必然失败的入口，
  不如让前端干脆不渲染。
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account
from admin.platform.qwenwork.core import client, cosy, endpoints, protocol
from admin.platform.qwenwork.platform_gateway import (QwenworkAccountOps,
                                                      QwenworkGateway)
from admin.platform.qwenwork.services import accounts as qwen_accounts
from admin.platform.qwenwork.services import chat as qwen_chat
from admin.security import require_admin

logger = logging.getLogger("admin.platform.qwenwork.routers")
router = APIRouter(prefix="/api/qwenwork", tags=["qwenwork"])


def _ops() -> QwenworkAccountOps:
    return QwenworkAccountOps()


def _account_or_404(db: Session, acc_id: int) -> Account:
    account = qwen_accounts.get_account(db, acc_id)
    if account is None:
        raise HTTPException(404, "账号不存在或不属于千问办公")
    return account


# ---------------------------------------------------------------------------
# 元信息 / 账号列表
# ---------------------------------------------------------------------------
@router.get("/meta")
def meta(_: bool = Depends(require_admin)):
    """平台元信息。

    `auth_mode` 取 `device-auth`：控制台据此只渲染「授权登录」，
    不渲染「扫描本机 / 导入本机」（那两条在这个平台上是死路）。
    """
    return {
        "platform": endpoints.PLATFORM,
        "label": "千问办公（QwenWork）",
        "realm": "",
        "auth_mode": "device-auth",
        "auth_explain": ("千问办公的登录态在客户端进程内存里，磁盘上没有可读凭证。"
                         "点「授权登录」生成设备码链接，在任意浏览器确认即可，"
                         "凭证由服务端轮询取回。"),
        "endpoints": {
            "gateway": endpoints.GATEWAY,
            "site": endpoints.SITE_ORIGIN,
            "chat": endpoints.CHAT_PATH,
            "models": endpoints.MODEL_LIST_PATH,
            "wallet": endpoints.WALLETS_PATH,
        },
        "unit": "credits",
        "quota_note": "剩余额度只算 monthly + longterm：daily 池上游已停发（恒 0）",
        "protocols": ["openai", "anthropic", "responses"],
        "signing": {
            "cosy_version": cosy.COSY_VERSION,
            "client_type": cosy.CLIENT_TYPE,
            "scene": cosy.SCENE,
        },
        "supports": {"checkin": False, "local_scan": False, "inject": False},
    }


@router.get("/list")
@router.get("/accounts")
def list_accounts(request: Request = None, _: bool = Depends(require_admin),
                  db: Session = Depends(get_db)):
    """账号列表（带服务端分页；控制台的筛选参数原样透传）。"""
    from admin.platform.shared import list_page_params

    params = list_page_params(request)
    return _ops().list(
        db, page=params["page"] if params["paginated"] else None,
        page_size=params["page_size"], search=params["search"],
        status=params["status"], sort=params["sort"],
        min_credits=params["min_credits"], max_credits=params["max_credits"])


@router.get("/scan-local")
def scan_local(_: bool = Depends(require_admin)):
    """本机扫描：如实返回「不支持」（不伪造账号清单）。"""
    return _ops().scan()


# ---------------------------------------------------------------------------
# 导入 / 导出
# ---------------------------------------------------------------------------
class ImportIn(BaseModel):
    #: 粘贴的 JSON（单条凭证，或 device flow 的 credentials 对象）
    text: str = ""
    #: 结构化凭证（前端直接给对象时用）
    credential: dict | None = None
    #: 逐字段粘贴（最省事的一条路）
    token: str = ""
    refresh_token: str = ""
    uid: str = ""
    name: str = ""
    machine_id: str = ""
    source: str = ""


@router.post("/import")
def import_account(body: ImportIn, _: bool = Depends(require_admin),
                   db: Session = Depends(get_db)):
    """导入一条凭证。

    三条入口都收敛到 `accounts.import_record`：粘贴 JSON / 结构化对象 /
    逐字段。`refresh_token` 缺失会直接 400 —— 没有 RT 的号 24 小时后就报废，
    收进来等于放一个必然过期的号进池子。
    """
    record: dict = {}
    if body.text.strip():
        try:
            parsed = json.loads(body.text)
        except ValueError as exc:
            raise HTTPException(400, detail="粘贴的内容不是合法 JSON") from exc
        if isinstance(parsed, dict):
            record = dict(parsed.get("credentials") or parsed)
        else:
            raise HTTPException(400, detail="凭证必须是 JSON 对象")
    elif body.credential:
        record = dict(body.credential)
    else:
        record = {"token": body.token, "refresh_token": body.refresh_token,
                  "uid": body.uid, "name": body.name,
                  "machine_id": body.machine_id, "source": body.source}
    try:
        result = qwen_accounts.import_record(db, record)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    except client.UpstreamError as exc:
        raise HTTPException(exc.status or 502, detail=exc.message) from exc
    return {"ok": True, "account_id": result.get("account_id"),
            "uid": result.get("uid"), "name": result.get("name")}


class ImportBatchIn(BaseModel):
    text: str = ""


@router.post("/import-batch")
def import_batch(body: ImportBatchIn, _: bool = Depends(require_admin),
                 db: Session = Depends(get_db)):
    """批量导入（JSONL / JSON 数组，与 `/export?mode=backup` 严格对称）。"""
    return qwen_accounts.import_batch(db, body.text)


@router.get("/export")
def export(request: Request, mode: str = "", reveal: int = 0,
           _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """导出号池。

    `mode=plain`（默认）→ 脱敏清单（uid / 昵称 / 打码邮箱 / 余额 / 到期）。
    `mode=backup`       → 完整凭证（含 token / refresh_token / machine_id），
                          可直接喂回 `/import-batch` 换机器还原。
    """
    from admin import export_guard

    full = export_guard.guard_secret_export(
        request, "qwenwork export",
        bool(reveal) or str(mode or "").strip().lower() == "backup")
    records = []
    for account in qwen_accounts.accounts_for(db):
        record = qwen_accounts.export_record(account, reveal=full)
        if record:
            records.append(record)
    return {"count": len(records), "mode": "backup" if full else "plain",
            "reveal": full, "format": "jsonl", "accounts": records,
            "text": "\n".join(json.dumps(item, ensure_ascii=False)
                              for item in records),
            "note": ("完整凭证含登录态与设备标识（machine_id），请私密保存"
                     if full else
                     "已脱敏：不含 token / refresh_token，不能直接还原同一账号")}


# ---------------------------------------------------------------------------
# 刷新 / 健康检查
# ---------------------------------------------------------------------------
@router.post("/accounts/{acc_id}/refresh")
@router.post("/refresh")
def refresh(acc_id: int = 0, account_id: int = 0,
            _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """刷新额度（`force=1` 的语义是「不管缓存重拉一次」）。"""
    target = int(acc_id or account_id or 0)
    if not target:
        raise HTTPException(400, detail="缺少 account_id")
    _account_or_404(db, target)
    return _ops().refresh(db, target, force=True)


@router.post("/accounts/{acc_id}/test")
@router.post("/test")
def test(acc_id: int = 0, account_id: int = 0,
         _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """分段连通性检查（token / account-context / 模型目录 / 探活 / 积分）。"""
    target = int(acc_id or account_id or 0)
    if not target:
        raise HTTPException(400, detail="缺少 account_id")
    _account_or_404(db, target)
    return _ops().health(db, target)


class RedeemIn(BaseModel):
    code: str = ""
    account_id: int = 0


@router.post("/accounts/{acc_id}/redeem")
@router.post("/redeem")
def redeem(acc_id: int = 0, account_id: int = 0, body: RedeemIn | None = None,
           _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """兑换积分码（千问办公唯一能「手动赚积分」的入口）。

    为什么没有签到：上游 `daily-credit-notice/claim` 在 prod 网关是 404，
    daily 子域要网关会话 Cookie —— 见 `QwenworkAccountOps.checkin` 的注释。
    """
    code = str((body.code if body else "") or "").strip()
    target = int(acc_id or account_id or (body.account_id if body else 0) or 0)
    if not target:
        # 没指定就用默认号（单号部署是常态）
        account = qwen_accounts.select(db)
        target = int(getattr(account, "id", 0) or 0)
    if not target:
        raise HTTPException(400, detail="没有可用账号")
    if not code:
        raise HTTPException(400, detail="兑换码不能为空")
    _account_or_404(db, target)
    try:
        return _ops().redeem(db, target, code)
    except client.UpstreamError as exc:
        raise HTTPException(
            status_code=400 if exc.kind in ("bad_request", "upstream_business") else 502,
            detail=exc.message) from exc


# ---------------------------------------------------------------------------
# 目录 / 用量 / 概览 / 积分
# ---------------------------------------------------------------------------
@router.get("/models")
def models(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """用真实账号拉一次模型目录（可选 `?fallback=1` 只看静态档位）。"""
    account = qwen_accounts.select(db)
    if account is None:
        return {"items": [], "aliases": qwen_chat.summarize_aliases(),
                "note": "没有可用账号，先从设备授权导入一个"}
    try:
        data = qwen_accounts.ensure_token(db, account)
        catalog = client.fetch_model_catalog(
            qwen_accounts.token_of(data), uid=qwen_accounts.uid_of(data),
            machine_id=qwen_accounts.machine_id_of(data),
            account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        raise HTTPException(exc.status or 502, detail=exc.message) from exc
    # 顺手把上游 `rate` 同步成积分倍率：不做这一步，用量日志的「积分」列永远是
    # `—`（本地配置里存的是 -1，等于「没有倍率概念」，见 services/pricing.py）。
    try:
        from admin.platform.qwenwork.services import pricing

        rates = pricing.sync_rates(db, catalog.get("models") or [])
    except Exception:  # noqa: BLE001 - 同步失败不影响目录返回
        logger.debug("同步积分倍率失败", exc_info=True)
        rates = {}
    return {"items": qwen_chat.model_list(catalog),
            "count": len(catalog.get("models") or []),
            "aliases": qwen_chat.summarize_aliases(),
            "hidden": list(protocol.FALLBACK_MODELS),
            "blocked": sorted(protocol.BLOCKED_MODEL_KEYS),
            "rates": rates}


@router.get("/usage")
def usage(days: int = 30, _: bool = Depends(require_admin),
          db: Session = Depends(get_db)):
    return _ops().usage(db, days=days)


@router.get("/overview")
def overview(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    gateway = QwenworkGateway()
    data = gateway.account_ops().list(db)
    return {"platform": endpoints.PLATFORM,
            "summary": data.get("summary"), "items": data.get("items"),
            "cards": gateway.overview_cards(db)}


@router.get("/credits")
def credits(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    return _ops().credits(db)
