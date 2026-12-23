"""DuMate 管理接口：`/api/dumate/*`。

## 路由清单

| 方法 | 路径 | 作用 |
|---|---|---|
| GET  | `/meta` | 平台元信息（主机、鉴权方式、模型数、任务） |
| POST | `/import` | 粘贴 cookie 导入（整行或 JSON） |
| POST | `/import-batch` | JSONL / JSON 数组批量导入 |
| GET  | `/export` | 导出（`mode=plain` 脱敏 / `mode=backup` 完整） |
| GET  | `/list`（= `/accounts`） | 账号列表 |
| POST | `/accounts/{id}/refresh` | 刷新额度 |
| POST | `/accounts/{id}/test` | 分段健康检查 |
| GET  | `/models` | 模型目录（上游真清单 + 内置补齐；`?raw=1` 附原始响应） |
| GET  | `/models/availability` | 探针结论（哪些名字**真能调用**） |
| POST | `/models/probe` | 逐个发最小请求探活（要 `confirm=1`，会消耗额度） |
| GET  | `/usage` | 用量（上游流水 + 本网关账本） |
| GET  | `/credits` | 积分总览 |
| POST | `/checkin` | 全池签到 |
| GET  | `/growth/tasks` | 充能任务列表（只读） |
| GET  | `/growth/draw/status` | 剩余抽奖次数 + 奖池 |
| POST | `/growth/draw` | 抽一次（`?confirm=1`，消耗次数） |
| POST | `/growth/prize/claim` | 领取已中奖品 |
| POST | `/growth/task/complete` | 领取「已达成」任务奖励 |
| POST | `/invite/redeem` | 兑换邀请码 |
| GET  | `/overview` | 概览（摘要 + 卡片） |

## 为什么 import 只给「粘贴 cookie」

DuMate 没有登录票据接口，也没有可读的本机明文 cookie 目录（recon §2.2：
cookie 只能靠浏览器登录或手动粘贴）。所以这里**不提供**扫描/授权入口 ——
给一个点下去必然失败的按钮，比不给更糟。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.platform.dumate.core import catalog, client, endpoints
from admin.platform.dumate.services import accounts as dm_accounts
from admin.platform.dumate.services import checkin as dm_checkin
from admin.security import require_admin

logger = logging.getLogger("admin.platform.dumate.routers")

router = APIRouter(prefix="/api/dumate", tags=["dumate"])


# ---------------------------------------------------------------------------
# 元信息
# ---------------------------------------------------------------------------
@router.get("/meta")
def meta(_: bool = Depends(require_admin)):
    """平台元信息。"""
    from admin.platform.dumate.platform_gateway import TASKS

    return {
        "platform": dm_accounts.PLATFORM,
        "label": "百度搭子",
        "realms": [],
        "realm": "",
        "upstream": {
            "web": endpoints.web_base(),
            "gateway": endpoints.gateway_base(),
            "chat": endpoints.CHAT_PATH,
            "models": endpoints.MODELS_PATH,
            "token": endpoints.TOKEN_GET_PATH,
        },
        # 面板展示用：这是**本平台自己的**授权流程说明，与
        # `PlatformSpec.auth_mode`（控制台动作推断）是两套词表
        "auth_mode": "phone-code",
        "auth_explain": ("手机号 + 短信验证码登录（走百度 passport）。登录成功后"
                         "由 BCE 单点下发 bce-* cookie，网关再换 app token。"
                         "也保留「粘贴 cookie」作为兜底。"),
        "protocols": ["openai", "anthropic", "responses"],
        "catalog": catalog.catalog_meta(),
        "tasks": sorted(TASKS),
        "quota_unit": "points",
        "supports_local_scan": False,
    }


# ---------------------------------------------------------------------------
# 登录（手机号 + 短信验证码）
# ---------------------------------------------------------------------------
class SendCodeIn(BaseModel):
    phone: str = ""
    #: 图形验证码（百度对这种出口常要求）：图片里的 4 位字符
    verifycode: str = ""
    #: 上一拍返回的 `captcha.codestring`，原样回传
    codestring: str = ""


@router.post("/auth/send")
def auth_send(body: SendCodeIn, _: bool = Depends(require_admin)):
    """发登录验证码（百度 passport `senddpass`）。

    首次调用常回 `need_captcha=true`（带图片地址）；把图里的字符放
    `verifycode`、把 `codestring` 一起回传，再 POST 一次就会真发短信。
    """
    from admin.platform.dumate.core import login as dm_login

    try:
        return dm_login.send_code(body.phone, verifycode=body.verifycode,
                                  codestring=body.codestring)
    except dm_login.LoginError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc


class LoginIn(BaseModel):
    phone: str = ""
    code: str = ""
    name: str = ""


@router.post("/auth/login")
def auth_login(body: LoginIn, _: bool = Depends(require_admin),
               db: Session = Depends(get_db)):
    """提交验证码：登录 → 落 cookie → 建账号（DBUSS + bce-*）。"""
    from admin.platform.dumate.core import login as dm_login

    try:
        result = dm_login.login(body.phone, body.code)
    except dm_login.LoginError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc

    cookies = result.get("cookies") or {}
    text = "; ".join("%s=%s" % (key, value) for key, value in cookies.items())
    try:
        info = dm_accounts.import_cookie(
            db, text, name=(body.name or ("手机尾号" + str(body.phone)[-4:])))
    except ValueError as exc:
        # 登录成功了但 cookie 不够建号（少见：BCE 单点没给 long-term-sessionid）。
        # 把**登录拿到的 cookie 原样带回去**，用户可以直接用「粘贴 cookie」补完，
        # 而不是眼睁睁看着一次成功的登录白跑。
        return JSONResponse(status_code=400, content={
            "ok": False,
            "error": str(exc),
            "account_id": result.get("account_id", ""),
            "has_bce": bool(result.get("has_bce")),
            "cookie_keys": sorted(cookies),
            "cookies_text": text,
            "hint": "登录已成功但没有建号；把 cookies_text 走 /api/dumate/import 粘贴即可",
        })
    return {
        "ok": True,
        "account": info,
        "account_id": result.get("account_id", ""),
        "has_bce": bool(result.get("has_bce")),
        "cookie_keys": sorted(cookies),
        "message": ("登录成功并已入库" if result.get("has_bce")
                    else "登录成功，但没有拿到 bce-* cookie（对话可能失败，"
                         "可再点一次登录或改用粘贴 cookie）"),
    }


# ---------------------------------------------------------------------------
# 授权登录（浏览器捕获）：百度对服务器发码要 wasm 签名，只有浏览器这条路稳
# ---------------------------------------------------------------------------
@router.post("/auth/browser/start")
def auth_browser_start(_: bool = Depends(require_admin)):
    """起一个隔离 profile 的浏览器窗口，让用户在里面用手机号登录。"""
    from admin.platform.dumate.core import browser_login as bl

    try:
        return bl.start()
    except bl.BrowserLoginError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/auth/browser/poll")
def auth_browser_poll(session_id: str = "", _: bool = Depends(require_admin),
                      db: Session = Depends(get_db)):
    """轮询一次：拿到 BDUSS + bce-* 就当场入库。"""
    from admin.platform.dumate.core import browser_login as bl

    result = bl.poll(session_id)
    if result.get("status") != "done":
        return result

    cookies = result.get("cookies") or {}
    text = "; ".join("%s=%s" % (key, value) for key, value in cookies.items())
    try:
        info = dm_accounts.import_cookie(db, text, name="浏览器登录")
    except ValueError as exc:
        return {"status": "failed", "session_id": session_id,
                "error": str(exc), "cookies_text": text,
                "cookie_keys": sorted(cookies)}
    return {"status": "done", "session_id": session_id, "account": info,
            "account_id": result.get("account_id", ""),
            "has_bce": bool(result.get("has_bce")),
            "cookie_keys": sorted(cookies)}


class SessionIn(BaseModel):
    session_id: str = ""


@router.post("/auth/browser/cancel")
def auth_browser_cancel(body: SessionIn | None = None, session_id: str = "",
                        _: bool = Depends(require_admin)):
    """收掉登录窗口（关抽屉 / 点取消时前端会调）。"""
    from admin.platform.dumate.core import browser_login as bl

    key = str(session_id or (body.session_id if body else "") or "")
    return {"ok": True, "closed": bl.cancel(key), "active": bl.active_count()}


# ---------------------------------------------------------------------------
# 导入 / 导出
# ---------------------------------------------------------------------------
class ImportIn(BaseModel):
    cookie: str = ""
    name: str = ""


@router.post("/import")
def import_account(body: ImportIn, _: bool = Depends(require_admin),
                   db: Session = Depends(get_db)):
    """粘贴 cookie 导入（整行 `k=v; k=v` 或 JSON 对象/数组）。"""
    raw = (body.cookie or "").strip()
    if not raw:
        raise HTTPException(400, detail="需要 cookie（整行或 JSON）")
    try:
        result = dm_accounts.import_cookie(db, raw, name=body.name)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)[:300]) from exc
    except client.UpstreamError as exc:
        raise HTTPException(exc.status or 502, detail=exc.message[:300]) from exc
    return {"ok": True, "account_id": result["account"].id,
            "uid": result["uid"], "name": result["name"],
            "platform": dm_accounts.PLATFORM}


class ImportBatchIn(BaseModel):
    text: str = ""


@router.post("/import-batch")
def import_batch(body: ImportBatchIn, _: bool = Depends(require_admin),
                 db: Session = Depends(get_db)):
    """批量导入（与 `/export` 的 `text` 字段严格对称）。"""
    return dm_accounts.import_batch(db, body.text)


@router.get("/export")
def export(request: Request, mode: str = "", reveal: int = 0,
           _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """导出号池。

    `mode=plain`（默认）→ 脱敏清单（不含 cookie，不能直接还原）。
    `mode=backup` → 完整凭证（cookies + device_id + machine_seed），可换机器还原。
    `reveal=1` 是老参数，等同 `mode=backup`。
    """
    from admin import export_guard

    full = export_guard.guard_secret_export(
        request, "dumate export",
        bool(reveal) or str(mode or "").strip().lower() == "backup")
    return dm_accounts.export_accounts(db, None, reveal=bool(full))


# ---------------------------------------------------------------------------
# 列表 / 刷新 / 测试
# ---------------------------------------------------------------------------
def _ops():
    from admin.platform.dumate.platform_gateway import DumateAccountOps

    return DumateAccountOps("")


@router.get("/list")
@router.get("/accounts")
def list_accounts(request: Request, _: bool = Depends(require_admin),
                  db: Session = Depends(get_db)):
    """账号列表（服务端分页 / 搜索 / 筛选，见 `shared.list_page_params`）。"""
    from admin.platform.shared import list_page_params

    params = list_page_params(request)
    return _ops().list(
        db,
        page=params["page"] if params["paginated"] else None,
        page_size=params["page_size"], search=params["search"],
        status=params["status"], sort=params["sort"],
        min_credits=params["min_credits"], max_credits=params["max_credits"])


@router.post("/accounts/{acc_id}/refresh")
def refresh(acc_id: int, _: bool = Depends(require_admin),
            db: Session = Depends(get_db)):
    try:
        return _ops().refresh(db, acc_id, force=True)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/accounts/{acc_id}/test")
def test(acc_id: int, _: bool = Depends(require_admin),
         db: Session = Depends(get_db)):
    try:
        return _ops().health(db, acc_id)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------
@router.get("/models")
def models(refresh: int = 0, raw: int = 0, _: bool = Depends(require_admin),
           db: Session = Depends(get_db)):
    """模型目录：上游真清单 + 内置补齐；`?raw=1` 附上游原始响应。

    `raw=1` 是为了回答「上游到底给没给模型列表 / 给了几条」：
    归一化会滤掉非对话入口，只看 `items` 数不出真值。
    """
    if refresh:
        catalog.reload_catalog()
    live: list[dict] = []
    upstream_raw: dict | None = None
    account = dm_accounts.select(db)
    if account is not None:
        from admin.platform.dumate.gateway import _raw_catalogs, _upstream_catalog

        if raw:
            upstream_raw = _raw_catalogs(db, account)
        live = _upstream_catalog(db, account, force=bool(refresh))
    items = catalog.merge_payload(live)
    result = {
        "platform": dm_accounts.PLATFORM,
        "count": len(items),
        "counts": catalog.payload_counts(items),
        "source": "upstream+builtin" if live else "builtin",
        "catalog": catalog.catalog_meta(),
        "items": items,
        "tiers": {
            "l0": {"model": "dm-auto-model/text.L0",
                   "backend": catalog.auto_tier_backend(
                       "dm-auto-model/text.L0")},
            "l1": {"model": "dm-auto-model/text.L1",
                   "backend": catalog.auto_tier_backend(
                       "dm-auto-model/text.L1")},
            "l2": {"model": "dm-auto-model/text.L2",
                   "backend": catalog.auto_tier_backend(
                       "dm-auto-model/text.L2")},
        },
    }
    if raw:
        result["account"] = {
            "id": int(getattr(account, "id", 0) or 0) if account else None,
            "name": getattr(account, "name", "") if account else "",
        }
        result["upstream_raw"] = upstream_raw
        counts = {}
        for key in ("models", "models_all"):
            body = (upstream_raw or {}).get(key)
            data = body.get("data") if isinstance(body, dict) else None
            counts[key] = len(data) if isinstance(data, list) else None
        result["upstream_counts"] = counts
        if account is None:
            result["upstream_note"] = "号池里没有可用账号，无法向上游索取清单"
    return result


@router.get("/models/{model_id}/resolve")
def resolve_model(model_id: str, _: bool = Depends(require_admin)):
    """模型名映射诊断（5 步规则逐步结果）。"""
    return {
        "requested": model_id,
        "normalized": catalog.normalize_name(model_id),
        "resolved": catalog.resolve_model(model_id),
        "cap": catalog.cap_of(catalog.resolve_model(model_id)),
        "auto_tier": catalog.auto_tier_of(model_id),
        "auto_backend": catalog.auto_tier_backend(model_id),
        "meta": catalog.meta_of(catalog.resolve_model(model_id)),
    }


@router.get("/models/availability")
def model_availability(_: bool = Depends(require_admin)):
    """探针结论：这些名字**真能调用** / 不存在 / 无权限。

    没探过就返回空 —— 「未知」不能当成「可用」，也不能当成「不可用」。
    """
    from admin.platform.dumate.core import probe

    rows = probe.results()
    counts: dict[str, int] = {}
    for row in rows.values():
        key = str(row.get("status") or "")
        counts[key] = counts.get(key, 0) + 1
    return {"count": len(rows), "counts": counts, "items": rows,
            "ttl_s": probe.TTL_S,
            "note": "探针结果只存在进程内（7 天 TTL），换账号或重启后需要重探"}


class ProbeIn(BaseModel):
    """探针入参。`confirm` 必须是 true —— 每次探测都真的花额度。"""

    models: list[str] = []
    confirm: bool = False
    workers: int = 2
    max_tokens: int = 8


@router.post("/models/probe")
def model_probe(body: ProbeIn, _: bool = Depends(require_admin),
                db: Session = Depends(get_db)):
    """逐个发最小请求探活（**会消耗额度**，所以要 `confirm`）。"""
    from admin.platform.dumate.core import probe

    if not body.confirm:
        raise HTTPException(status_code=400,
                            detail="探针会真实调用上游并消耗额度，请带 confirm=true")
    account = dm_accounts.select(db)
    if account is None:
        raise HTTPException(status_code=503, detail="号池里没有可用 DuMate 账号")
    models = [m for m in (body.models or []) if str(m or "").strip()]
    if not models:
        # 默认只探「合并目录里上游给的那几条」：内置 33 个全探太贵，
        # 而且内置只是候选面，没必要为它花额度。
        from admin.platform.dumate.gateway import _upstream_catalog

        rows = _upstream_catalog(db, account)
        models = [str(row.get("id") or "") for row in rows][:12]
        if not models:
            models = ["model-text"]
    return probe.probe(account, models, db=db,
                       workers=max(1, min(int(body.workers or 2), 4)),
                       max_tokens=max(1, min(int(body.max_tokens or 8), 64)))


# ---------------------------------------------------------------------------
# 用量 / 额度 / 签到 / 概览
# ---------------------------------------------------------------------------
@router.get("/usage")
def usage(days: int = 30, _: bool = Depends(require_admin),
          db: Session = Depends(get_db)):
    return _ops().usage(db, days=days)


@router.get("/credits")
def credits(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    return _ops().credits(db)


@router.post("/billing/reconcile")
def billing_reconcile(hours: float = 6, acc_id: int = 0,
                      _: bool = Depends(require_admin),
                      db: Session = Depends(get_db)):
    """积分对账：把上游「消耗记录」的真实扣费补回本地 `usage_logs`。

    上游只给「这次扣了多少分」，不给模型名；本地日志有模型与 token、没有积分。
    按「同账号 + 时间差 ≤120s + 本地积分还是空」配对，两边补齐。
    """
    from admin.platform.dumate.services import billing

    if acc_id:
        account = _account_or_404(db, acc_id)
        return billing.reconcile(db, account, hours=hours)
    from admin.models import Account

    rows = []
    accounts = (db.query(Account)
                .filter(Account.platform == dm_accounts.PLATFORM,
                        Account.status == "active").all())
    for account in accounts:
        try:
            rows.append(billing.reconcile(db, account, hours=hours))
        except Exception as exc:  # noqa: BLE001 - 单号失败不影响其它号
            rows.append({"account_id": getattr(account, "id", 0),
                         "error": "%s: %s" % (type(exc).__name__, str(exc)[:120])})
    return {
        "accounts": len(rows),
        "matched": sum(int(r.get("matched") or 0) for r in rows),
        "points_filled": round(sum(float(r.get("points_filled") or 0)
                                   for r in rows), 2),
        "detail": rows,
    }


@router.post("/checkin")
def checkin(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """全池签到（幂等：先读 → 后写 → 严格回读）。"""
    return dm_checkin.run_daily_checkin(db, None, "")


@router.post("/accounts/{acc_id}/checkin")
def checkin_one(acc_id: int, _: bool = Depends(require_admin),
                db: Session = Depends(get_db)):
    """单号签到（结果表格逐行状态用）。"""
    from admin.models import Account

    account = db.query(Account).filter(
        Account.id == int(acc_id),
        Account.platform == dm_accounts.PLATFORM).first()
    if account is None:
        raise HTTPException(404, detail="账号不存在")
    return dm_checkin.checkin_account(db, account)


# ---------------------------------------------------------------------------
# 充能计划（任务 / 抽奖 / 邀请码）
#
# 全部在 `dumate.baidu.com` 上（`www.dumate.cn` 对 activity 族一律 403）。
# ---------------------------------------------------------------------------
def _account_or_404(db: Session, acc_id: int = 0):
    from admin.models import Account

    if acc_id:
        account = db.query(Account).filter(
            Account.id == int(acc_id),
            Account.platform == dm_accounts.PLATFORM).first()
        if account is None:
            raise HTTPException(404, detail="账号不存在")
        return account
    account = dm_accounts.select(db)
    if account is None:
        raise HTTPException(503, detail="号池里没有可用 DuMate 账号")
    return account


@router.get("/growth/tasks")
def growth_tasks(acc_id: int = 0, _: bool = Depends(require_admin),
                 db: Session = Depends(get_db)):
    """充能任务列表（只读）：分组 / 奖励 / 是否已完成。"""
    from admin.platform.dumate.services import growth

    account = _account_or_404(db, acc_id)
    data = dm_accounts.ensure_token(db, account)
    result = growth.tasks(data)
    result["account"] = {"id": account.id, "name": account.name}
    return result


@router.get("/growth/draw/status")
def growth_draw_status(acc_id: int = 0, _: bool = Depends(require_admin),
                       db: Session = Depends(get_db)):
    """剩余抽奖次数 + 奖池 + 已中奖品。"""
    from admin.platform.dumate.services import growth

    account = _account_or_404(db, acc_id)
    data = dm_accounts.ensure_token(db, account)
    return growth.draw_status(data)


@router.post("/growth/draw")
def growth_draw(confirm: int = 0, acc_id: int = 0,
                _: bool = Depends(require_admin),
                db: Session = Depends(get_db)):
    """抽一次。**消耗一次机会且不可逆**，所以要 `?confirm=1`。

    2026-12-23 实测：本号被上游风控挡下
    （`antibot_risk_blocked`「账号异常，奖励暂不发放」），次数不扣。
    """
    from admin.platform.dumate.services import growth

    if not confirm:
        raise HTTPException(400, detail="抽奖会消耗次数且不可逆，请带 confirm=1")
    account = _account_or_404(db, acc_id)
    data = dm_accounts.ensure_token(db, account)
    status = growth.draw_status(data)
    if int(status.get("remaining") or 0) <= 0:
        return {"ok": False, "message": "没有剩余抽奖次数", "remaining": 0}
    result = growth.draw(data)
    after = growth.draw_status(data)
    return {"ok": True, "result": result,
            "remaining": after.get("remaining")}


@router.post("/growth/prize/claim")
def growth_claim_prize(prize_id: int, _: bool = Depends(require_admin),
                       db: Session = Depends(get_db)):
    """领取已中奖品（实物奖上游会给收货流程）。"""
    from admin.platform.dumate.services import growth

    account = _account_or_404(db)
    data = dm_accounts.ensure_token(db, account)
    return growth.claim_prize(data, prize_id)


@router.post("/growth/task/complete")
def growth_complete_task(task_id: int, _: bool = Depends(require_admin),
                         db: Session = Depends(get_db)):
    """领取「已达成」任务的奖励（未达成的上游回业务错误，原样透出）。"""
    from admin.platform.dumate.services import growth

    account = _account_or_404(db)
    data = dm_accounts.ensure_token(db, account)
    return growth.complete_task(data, task_id)


class InviteIn(BaseModel):
    code: str = ""


@router.post("/invite/redeem")
def invite_redeem(body: InviteIn, _: bool = Depends(require_admin),
                  db: Session = Depends(get_db)):
    """兑换邀请码（2000 积分那种）。"""
    from admin.platform.dumate.services import growth

    if not str(body.code or "").strip():
        raise HTTPException(400, detail="需要邀请码")
    account = _account_or_404(db)
    data = dm_accounts.ensure_token(db, account)
    return growth.redeem_invite(data, body.code)

@router.get("/overview")
def overview(request: Request = None, _: bool = Depends(require_admin),
             db: Session = Depends(get_db)):
    """概览：摘要 + 账号列表 + 卡片。"""
    from admin.platform.dumate.platform_gateway import DumateGateway
    from admin.platform.shared import list_page_params

    params = list_page_params(request)
    gateway = DumateGateway("")
    data = gateway.account_ops().list(
        db, page=params["page"] if params["paginated"] else None,
        page_size=params["page_size"], search=params["search"],
        status=params["status"], sort=params["sort"])
    return {"platform": dm_accounts.PLATFORM, "realm": "",
            "summary": data.get("summary"), "items": data.get("items"),
            "cards": gateway.overview_cards(db),
            "catalog": catalog.catalog_meta()}
