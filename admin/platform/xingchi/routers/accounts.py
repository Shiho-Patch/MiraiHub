"""/api/xingchi/* —— 星驰平台的控制台接口。

    GET  /api/xingchi/status            平台 + 浏览器 + 并发配置状态
    GET  /api/xingchi/concurrency       读并发配置
    PUT  /api/xingchi/concurrency       改并发配置（改完立刻生效，不用重启）
    POST /api/xingchi/login-capture   打开独立无痕浏览器，登录后抓取账号/key
    POST /api/xingchi/open-site       无痕打开登录页，可预填已存账号（不提交）
    POST /api/xingchi/batch-register    批量注册（走通用 jobrunner，前端有进度条）
    POST /api/xingchi/checkin-all       一键签到（全部账号，只签到）
    POST /api/xingchi/redeem-all        一键兑奖（转盘 + 宝箱）
    POST /api/xingchi/redeem/{id}       单号兑奖（同步，短任务）
    GET  /api/xingchi/reward-status     账号奖励现状（签到/次数/余额/上次错误）
    GET  /api/xingchi/reward-events     奖励动作流水（签到/抽奖/开盒）
    POST /api/xingchi/refresh-all       全部刷新（token + 余额）
    POST /api/xingchi/provision-all     全部补建 key
    POST /api/xingchi/reset-rounds      清零本轮轮次计数

## 为什么用 `jobrunner.RUNNER` 而不是自己开线程

控制台已经有 `/api/accounts/job/{id}` + `JobProgress` 进度条 + 详情抽屉这一整套。
复用它的好处是**前端一行新 UI 都不用写**：提交后拿到 `job_id`，调
`job.start(job_id)` 就有进度条、有逐条明细、有结束回调。

自己开线程就得再写一套进度展示，等于重复造轮子。

## 新建账号的固定动作

一个号建出来之后必须按顺序做完三件事，否则它在池子里是「有号但没用」：

    1. refresh  → 换 access_token（refresh_token 一次性轮换，顺便读回余额）
    2. checkin  → 领当天额度（300），以它返回的 new_balance 为准
    3. create_key → 建上游 `sk-` key，这才是打模型的凭据

顺序不能换：checkin 内部也会 refresh，建 key 必须用最后那次的 access_token。
"""
from __future__ import annotations

import json
import logging
import random
import threading
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

try:  # Android still pins Pydantic 1.x; the dashboard server uses 2.x.
    from pydantic import model_validator
    _PYDANTIC_V2 = True
except ImportError:  # pragma: no cover - exercised by the Android runtime check
    from pydantic import root_validator
    _PYDANTIC_V2 = False

from admin.jobs import jobrunner
from admin.db import SessionLocal
from admin.models import Account
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.services import accounts as xaccounts
from admin.platform.xingchi.services import browser as xbrowser
from admin.platform.xingchi.services import login_capture as xlogin
from admin.platform.xingchi.services import open_site as xopen
from admin.platform.xingchi.services import register_jobs
from admin.platform.xingchi.services import rewards as xrewards
from admin.platform.xingchi.routers.inflight import router as inflight_router
from admin.platform.xingchi.routers.health import router as health_router
from admin.security import require_admin

logger = logging.getLogger("admin.platform.xingchi.routers")

router = APIRouter(prefix="/api/xingchi", tags=["xingchi"])
router.include_router(inflight_router)
# 上游健康检查：/api/xingchi/health、/health/probe、/health/history
router.include_router(health_router)

#: 同一时刻只允许一个批量建号任务（共享一个浏览器实例）
_REGISTER_LOCK = threading.Lock()


class BatchRegisterBody(BaseModel):
    count: int = Field(default=1, ge=1, le=50)
    email_digits: int = Field(default=0, ge=0, le=12,
                              description="邮箱号段位数；0 = 按域名拟真随机（QQ 首位非 0）")
    email_suffix: str = Field(default="", description="邮箱域名；空 = 在 @qq.com / @163.com / @gmail.com 里随机")
    password: str | None = None
    provision: bool = Field(default=True, description="建号后自动签到 + 建 key")
    provision_workers: int = Field(
        default=2, ge=1, le=10,
        description="签到 + 建 key 的并发数。默认 2：实测开到 4 时 /auth/refresh "
                    "会被连接重置（HTTP 0），12 个号里有 4 个变成「有号没 key」")
    concurrency: int = Field(
        default=1, ge=1, le=4,
        description="同时建几个号。1 = 串行（最稳）；2~4 会开同样多的隔离上下文并行过盾，"
                    "单号耗时不变但总时长接近翻倍缩短；同 IP 并发太高会被 CF 提高挑战等级")


class AutofillBody(BaseModel):
    """「边封边蹬」可改字段（只传要改的）。"""

    enabled: bool | None = Field(default=None, description="开关：关掉就不再自动建号")
    target: int | None = Field(default=None, ge=1, le=200, description="维持多少个真实可用号")
    max_per_round: int | None = Field(default=None, ge=1, le=50, description="单次最多补几个")
    min_interval_s: int | None = Field(default=None, ge=0, le=86400,
                                       description="两次补号最小间隔（秒）")
    cleanup_inactive: bool | None = Field(
        default=None, description="补号时顺手清理被上游停用的号")
    cleanup_mode: str | None = Field(
        default=None, description="disable=标停用（可逆）/ delete=直接删")


class ConcurrencyBody(BaseModel):
    account_inflight: int | None = Field(default=None, ge=1, le=50)
    base_inflight: int | None = Field(default=None, ge=1, le=50)
    apply_to_all: bool = Field(
        default=False,
        description="仅同时明确提交 account_inflight 和 true 时清除全部单号覆盖",
    )

    @staticmethod
    def _validate_payload(values):
        if not isinstance(values, dict):
            return values
        changes = set(values) & {"base_inflight", "account_inflight"}
        if not changes:
            raise ValueError("至少提供 base_inflight 或 account_inflight")
        if any(values[name] is None for name in changes):
            raise ValueError("明确提供的并发配置不能为 null")
        return values

    if _PYDANTIC_V2:
        @model_validator(mode="before")
        @classmethod
        def validate_change(cls, values):
            return cls._validate_payload(values)
    else:
        @root_validator(pre=True)
        def validate_change(cls, values):
            return cls._validate_payload(values)


class AccountConcurrencyBody(BaseModel):
    account_inflight: int | None = Field(
        default=None, ge=1, le=50,
        description="单号覆盖值；null = 跟随统一设置",
    )


class LoginCaptureBody(BaseModel):
    """浏览器登录抓取：account_id 存在时是重新登录；mode=register 是单次随机注册。"""
    account_id: int | None = None
    email: str | None = None
    mode: str = Field(default="login", pattern="^(login|register)$")
    password: str | None = None


class RedeemBody(BaseModel):
    """一键兑奖的开关。默认两样都开，只消耗站点**已经发放**的次数。"""

    draw: bool = Field(default=True, description="抽完可用转盘次数")
    box: bool = Field(default=True, description="开完可用盲盒")
    max_draws: int | None = Field(default=None, ge=1, le=xrewards.MAX_DRAWS_PER_RUN,
                                 description="本轮最多抽几次（默认/上限 20）")
    max_boxes: int | None = Field(default=None, ge=1, le=xrewards.MAX_BOXES_PER_RUN,
                                  description="本轮最多开几个（默认/上限 20）")


# ---------------------------------------------------------------------------
# 状态 / 配置
# ---------------------------------------------------------------------------
@router.get("/status")
def status(_=Depends(require_admin)):
    db = SessionLocal()
    try:
        accounts = xaccounts.list_accounts(db)
        return {
            "platform": xaccounts.PLATFORM,
            "round_limit": xaccounts.round_limit(),
            "account_inflight": xaccounts.configured_inflight(),
            "accounts": len(accounts),
            "usable": len(xaccounts.usable(db)),
            "sticky_sessions": xaccounts.sticky_count(),
            "browser": xbrowser.BrowserHost().status(),
            "login_capability": xopen.capability(),
        }
    finally:
        db.close()


@router.get("/concurrency")
def concurrency_get(_=Depends(require_admin)):
    settings = xaccounts.configured_concurrency()
    db = SessionLocal()
    try:
        accounts = xaccounts.list_accounts(db)
        overrides = [
            {"id": a.id, "email": a.uid, "max_in_flight": a.max_in_flight,
             "effective": xaccounts.effective_inflight(a)}
            for a in accounts if a.max_in_flight is not None
        ]
        return {**settings, "accounts": len(accounts), "overrides": overrides}
    finally:
        db.close()


@router.put("/concurrency")
def concurrency_put(body: ConcurrencyBody, _=Depends(require_admin)):
    """独立保存软/硬字段；只有明确的硬值与全量应用指令才清除覆盖。"""
    settings = xaccounts.set_configured_concurrency(
        base_inflight=body.base_inflight, account_inflight=body.account_inflight)
    cleared = 0
    fields_set = getattr(body, "model_fields_set", None)
    if fields_set is None:  # Pydantic 1.x (Android)
        fields_set = body.__fields_set__
    apply_to_all = ("account_inflight" in fields_set
                    and "apply_to_all" in fields_set and body.apply_to_all)
    if apply_to_all:
        db = SessionLocal()
        try:
            cleared = xaccounts.clear_all_overrides(db)
        finally:
            db.close()
    return {"ok": True, **settings, "cleared_overrides": cleared,
            "applied_to_all": apply_to_all}


# ---------------------------------------------------------------------------
# 边封边蹬（自动补号）—— 只针对星驰
# ---------------------------------------------------------------------------
@router.get("/autofill")
def autofill_get(probe: bool = False, _=Depends(require_admin)):
    """「边封边蹬」配置 + 当前可用数。

    `probe=1` 走**真实探活**（每个 active 号的 key 打一次上游 /v1/models），
    慢但准；默认只读 DB 的 usable —— 账号被上游 `USER_INACTIVE` 时后者会虚高。
    """
    db = SessionLocal()
    try:
        cfg = xaccounts.get_autofill_config(db)
        db_usable = len(xaccounts.usable(db))
        out = {
            "ok": True,
            "config": cfg,
            "usable_db": db_usable,
            "accounts": len(xaccounts.list_accounts(db)),
            "gap": max(0, cfg["target"] - db_usable),
            "task": "xingchi_autofill",
            "note": "可用数默认取 DB 口径；probe=1 是真实探活口径。",
        }
        if probe:
            out["probe"] = xaccounts.probe_usability(db)
            out["usable"] = out["probe"]["usable"]
            out["gap"] = max(0, cfg["target"] - out["usable"])
        else:
            out["usable"] = db_usable
        return out
    finally:
        db.close()


@router.put("/autofill")
def autofill_put(body: AutofillBody, _=Depends(require_admin)):
    """改「边封边蹬」配置（开关 / 目标数 / 单次上限 / 最小间隔 / 清理策略）。改完立刻生效。"""
    db = SessionLocal()
    try:
        cfg = xaccounts.set_autofill_config(db, body.model_dump(exclude_none=True))
        return {"ok": True, "config": cfg}
    finally:
        db.close()


@router.post("/autofill/run")
def autofill_run(_=Depends(require_admin)):
    """立刻跑一轮边封边蹬（同步）：探活 → 清死号 → 不够就建号 → 再探活。"""
    return {"ok": True, **_run_autofill()}


@router.put("/accounts/{account_id}/concurrency")
def account_concurrency_put(account_id: int, body: AccountConcurrencyBody,
                            _=Depends(require_admin)):
    """单号覆盖（传 null 恢复跟随统一设置）。"""
    db = SessionLocal()
    try:
        acc = db.get(Account, account_id)
        if not acc or acc.platform != xaccounts.PLATFORM:
            raise HTTPException(404, "账号不存在")
        xaccounts.set_account_inflight(db, acc, body.account_inflight)
        return {
            "ok": True,
            "id": acc.id,
            "email": acc.uid,
            "max_in_flight": acc.max_in_flight,
            "effective": xaccounts.effective_inflight(acc),
        }
    finally:
        db.close()


@router.get("/jobs/running")
def jobs_running(_=Depends(require_admin)):
    """当前还在跑的星驰任务 —— 页面刷新后靠它把进度条接回来。"""
    out = []
    try:
        for job in list(jobrunner.RUNNER._jobs.values()):  # noqa: SLF001 - 只读枚举，无需改核心
            if getattr(job, "status", "") != "running":
                continue
            if not str(getattr(job, "key", "")).startswith("xingchi-"):
                continue
            out.append({
                "job_id": job.id,
                "key": job.key,
                "title": job.title,
                "done": job.done,
                "total": job.total,
                "phase": job.phase,
            })
    except Exception:  # noqa: BLE001
        pass
    out.sort(key=lambda j: j.get("done", 0))
    return {"jobs": out}


@router.post("/browser/start")
def browser_start(_=Depends(require_admin)):
    """预热浏览器（第一次批量建号前点一下，省掉首号 30 秒冷启动）。"""
    try:
        return {"ok": True, **xbrowser.BrowserHost().ensure()}
    except RuntimeError as exc:
        # 缺 Chromium / Xvfb / 图形库是部署环境问题，不是 500 内部错误；
        # 把可执行的原因回给前端，而不是只留 traceback。
        raise HTTPException(503, f"浏览器启动失败：{exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"浏览器启动失败：{exc}") from exc


class OpenSiteBody(BaseModel):
    """无痕打开登录页；选定账号时仅预填已存邮箱和密码。"""

    account_id: int | None = None


@router.post("/open-site")
def open_site(body: OpenSiteBody | None = None, _=Depends(require_admin)):
    """独立无痕窗口，只预填、不提交、不抓登录态或修改账号。"""
    email = password = None
    if body is not None and body.account_id is not None:
        db = SessionLocal()
        try:
            acc = db.get(Account, int(body.account_id))
            if acc is None or acc.platform != xaccounts.PLATFORM:
                raise HTTPException(404, "账号不存在")
            info = xaccounts._load(acc)
            info = info if isinstance(info, dict) else {}
            email = info.get("email") or acc.uid
            password = info.get("password")
            if not isinstance(email, str) or not isinstance(password, str) or not email.strip() or not password:
                return {"ok": False, "url": xopen.LOGIN_URL, "private": True, "prefilled": False,
                        "code": "saved_credentials_missing",
                        "error": "该账号没有完整的已存邮箱和密码，无法预填"}
            email = email.strip()
        finally:
            db.close()
    try:
        return xopen.open_window(email=email, password=password)
    except xopen.OpenSiteError as exc:
        return {"ok": False, "url": xopen.LOGIN_URL, "private": True, "prefilled": False,
                "code": exc.code, "error": str(exc)}
    except Exception:  # Exception messages may contain CDP expressions or secrets.
        return {"ok": False, "url": xopen.LOGIN_URL, "private": True, "prefilled": False,
                "code": "private_browser_failed", "error": "无痕浏览器打开或预填失败，未确认完成"}


# ---------------------------------------------------------------------------
# 批量注册
# ---------------------------------------------------------------------------
def _provision_account(db, acc: Account, item: dict) -> None:
    """新号的三件套：refresh → checkin → create_key（走 provision_fast，少一次往返）。"""
    with xaccounts.account_lock(acc.id):
        acc = xaccounts._fresh(db, acc)
        packed = pg.provision_fast(acc)
        patch = dict(packed["patch"])
        result = dict(packed["result"])
        has_balance = "balance" in patch
        balance = pg._confirmed_balance(patch)
        if balance is None:
            result.pop("balance", None)
        if has_balance and balance is None and not result.get("degraded"):
            result["degraded"] = "余额未确认"

        info = json.loads(acc.auth_json or "{}")
        info.update({k: v for k, v in patch.items() if v is not None})
        info["token_updated_at"] = int(time.time() * 1000)
        acc.auth_json = json.dumps(info, ensure_ascii=False)
        if balance is not None:
            acc.balance_remain = int(round(balance))
            acc.balance_total = acc.balance_remain
        pg._persist_account(db, acc)

        item.update(result)
        if balance is not None:
            item["balance"] = acc.balance_remain

        # 让账号池的「签到状态」跟得上：provision 的签到是纯 HTTP 直连，
        # 不经过 rewards.run_account，不补这行的话额度已经到账（300）界面
        # 却一直显示「未签到」，要等下一轮签到调度才会自愈。
        checkin_state = str(result.get("checkin") or "")
        if checkin_state in ("ok", "already"):
            try:
                xrewards.record_checkin(db, acc.id,
                                        amount=result.get("amount") or 0,
                                        balance=acc.balance_remain,
                                        status="ok" if checkin_state == "ok" else "already")
            except Exception:  # noqa: BLE001 - 展示用状态，失败不能挡建号
                logger.debug("写签到状态失败（不影响建号）", exc_info=True)

        if result.get("error"):
            raise RuntimeError(result["error"]) from None


#: 单个号最多试几次（第 1 次失败就换上下文重试一次，再多就是浪费）
_REGISTER_ATTEMPTS = 2
#: 换上下文前的喘息：CF / 白屏通常几秒就恢复
_REGISTER_RETRY_WAIT_S = 1.5


def _provision_one(acc_id: int, email: str, item: dict) -> dict:
    """并发版「一个号的三件套」。

    `_provision_account` 全程要 2~3 次上游往返（refresh → checkin → create_key），
    串行时每个号白等十几秒。账号之间互不依赖，所以丢线程池并发跑。

    **必须新开 session**：SQLAlchemy 的 Session 不是线程安全的，跨线程共用会
    出现「这个连接正在被另一个线程使用」或串到别人的未提交事务。
    """
    db = SessionLocal()
    try:
        acc = db.get(Account, acc_id)
        if acc is None:
            return {"state": "ok_no_key", "error": "账号在签到前被删除"}
        _provision_account(db, acc, item)
        return {"state": "ok"}
    except Exception as exc:  # noqa: BLE001
        logger.info("星驰建号 key 未建成：%s %s", email, str(exc)[:160])
        return {"state": "ok_no_key", "error": str(exc)[:200]}
    finally:
        db.close()


def _register_summary(*, ok: int, failed: int, no_key: int, total: int) -> str:
    """任务收语文案。前端 `jobDoneText` 优先显示它，比「N/M」信息量大得多。"""
    parts = [f"批量注册完成：成功 {ok} 个，失败 {failed} 个"]
    if no_key:
        parts.append(f"{no_key} 个号已进池但 key 没建出来，去账号池点「补建 API Key」")
    parts.append(f"共 {total} 个")
    return "；".join(parts)[:500]


def _register_worker(job: jobrunner.Job, body: BatchRegisterBody,
                     *, db_job_id: str = "") -> dict:
    """jobrunner 的 worker：建 count 个号，逐个上报进度。

    三条踩出来的硬约束（2026-12-04 线上事故 + 2026-12-08 复现）：

      1. **每个号必须新开一个 `CDPPage`**。`CDPPage.__init__` 内部是
         `Target.createBrowserContext` + `Target.createTarget`，拿到的是
         干净上下文（cookie / localStorage 全空）。整批复用同一个标签页时，
         第 1 个号注册成功后 localStorage 里已经有 auth_token，站点是 SPA，
         第 2 次 `navigate('/register')` 会被前端路由踢回控制台 ——
         `[data-testid=registration-turnstile]` 永远等不到。实测：10 个号
         只成 1 个，其余 9 个全报「注册页没有渲染出 Turnstile」。
      2. **单号失败换干净上下文重试一次**。CF / 白屏是偶发的，换个上下文
         往往一次就过；但绝不无限重试。
      3. **建 key 失败不算注册失败**。号已经进池、签到也做了，只是没有
         `sk-` key —— 记成 `ok_no_key`，让人去池子里点「补建 API Key」，
         而不是把这一批重跑一遍、重复建号。

    `db_job_id` 非空时把进度写进 `register_jobs`：jobrunner 的进度是进程
    内存，刷新只能接回还在跑的任务，重启后按 job_id 也查不到明细。
    """
    if not _REGISTER_LOCK.acquire(blocking=False):
        raise RuntimeError("已有批量建号任务在跑，等它结束再试")
    ok = failed = no_key = 0
    items: list[dict] = []
    summary = ""
    status = "finished"
    error_text = ""
    provision_pool = None
    provision_tasks: list[tuple] = []
    try:
        from admin.platform.xingchi.core.cdp import CDPPage

        host = xbrowser.BrowserHost()
        job.set_phase("启动浏览器")
        host.ensure()

        if body.provision and body.provision_workers > 1:
            from concurrent.futures import ThreadPoolExecutor

            provision_pool = ThreadPoolExecutor(
                max_workers=max(1, min(10, body.provision_workers)),
                thread_name_prefix="xingchi-provision")

        # 已有邮箱集合：生成撞上已有号时 `upsert` 会**更新那一行**而不是新建，
        # 表现就是「建了 N 个、池子不涨」—— 生成阶段就要避开。
        avoid: set[str] = set()
        if not body.email_digits:
            try:
                avoid = xlogin._existing_emails()
            except Exception:  # noqa: BLE001 - 去重失败不能挡建号
                avoid = set()

        # ---- 并发建号（concurrency > 1）----
        #
        # 建号是「等 Turnstile + 等提交」的 IO 等待，不是 CPU 活。串行时单号
        # 60s 里有 50s 在干等，开 N 个隔离上下文并行能把总时长压到接近 1/N。
        # 代价：同一 IP 同时在飞的注册越多，CF 给到的挑战等级越高 —— 所以上限
        # 只到 4，默认 1（串行走下面那条老路径）。单号流程与串行完全一致。
        if body.concurrency > 1:
            from concurrent.futures import ThreadPoolExecutor, as_completed

            avoid_guard = threading.Lock()

            def _one(index: int) -> dict:
                one_item: dict = {"index": index + 1}
                one_reg = None
                one_error = ""
                for attempt in range(_REGISTER_ATTEMPTS):
                    page = None
                    try:
                        page = CDPPage(host.port)
                        with avoid_guard:
                            email = xbrowser._random_email(
                                body.email_digits, body.email_suffix, avoid=avoid)
                            avoid.add(email.lower())
                        one_reg = xbrowser.register_one(
                            page, email=email, password=body.password)
                        break
                    except Exception as exc:  # noqa: BLE001
                        one_error = str(exc)[:200]
                        logger.info("星驰建号第 %d/%d 个第 %d 次失败：%s",
                                    index + 1, body.count, attempt + 1, one_error)
                        if attempt + 1 < _REGISTER_ATTEMPTS:
                            time.sleep(_REGISTER_RETRY_WAIT_S)
                    finally:
                        if page is not None:
                            try:
                                page.close()
                            except Exception:  # noqa: BLE001
                                pass
                if one_reg is None:
                    one_item.update({"state": "error",
                                     "error": one_error or "注册失败"})
                    return one_item
                one_item["email"] = one_reg["email"]
                one_db = SessionLocal()
                try:
                    one_acc, _created = xaccounts.upsert(one_db, {
                        "email": one_reg["email"],
                        "password": one_reg["password"],
                        "refresh_token": one_reg["refresh_token"],
                        "access_token": one_reg["auth_token"],
                        "token_updated_at": int(time.time() * 1000),
                        "user_id": one_reg.get("user_id"),
                        "balance": one_reg.get("balance"),
                    })
                    if body.provision:
                        if provision_pool is not None:
                            fut = provision_pool.submit(
                                _provision_one, one_acc.id, one_reg["email"], one_item)
                            with avoid_guard:
                                provision_tasks.append((fut, one_item))
                        else:
                            try:
                                _provision_account(one_db, one_acc, one_item)
                            except Exception as exc:  # noqa: BLE001
                                one_item.update({"state": "ok_no_key",
                                                 "error": str(exc)[:200]})
                finally:
                    one_db.close()
                if one_item.get("state") != "ok_no_key":
                    one_item["state"] = "ok"
                return one_item

            with ThreadPoolExecutor(max_workers=body.concurrency,
                                    thread_name_prefix="xingchi-reg") as reg_pool:
                # 立刻改写 phase：不然要等第一个号完成才有进展，界面一直停在
                # 「启动浏览器」，看着像卡死（实测被误读成 45s 卡顿）。
                job.set_phase(f"并发建号 {body.count} 个（{body.concurrency} 路）")
                futures = [reg_pool.submit(_one, i) for i in range(body.count)]
                seen = 0
                for future in as_completed(futures):
                    built = future.result()
                    items.append(built)
                    job.add_item(built)
                    if built.get("state") == "error":
                        failed += 1
                    else:
                        ok += 1
                    seen += 1
                    job.set_phase(f"已注册 {seen}/{body.count}")
                    if db_job_id:
                        register_jobs.progress(db_job_id, phase=job.phase,
                                               items=items, ok=ok, failed=failed,
                                               done=seen)
            # 并发完成顺序是乱的，按 index 排回来，前端明细才和「第几个」对得上。
            items.sort(key=lambda row: row.get("index") or 0)

        for index in (range(body.count) if body.concurrency == 1 else ()):
            job.set_phase(f"注册第 {index + 1}/{body.count} 个")
            job.beat("正在过 Turnstile")
            item: dict = {"index": index + 1}
            reg = None
            last_error = ""
            for attempt in range(_REGISTER_ATTEMPTS):
                page = None
                try:
                    # 每次尝试都是全新隔离上下文，见上面第 1 条。
                    page = CDPPage(host.port)
                    # 邮箱位数按请求体走：0 = 域名在 qq/163/gmail 里随机、
                    # local part 按域名拟真（QQ 号首位非 0）
                    email = xbrowser._random_email(body.email_digits, body.email_suffix,
                                                   avoid=avoid)
                    avoid.add(email.lower())
                    reg = xbrowser.register_one(
                        page,
                        email=email,
                        password=body.password)
                    break
                except Exception as exc:  # noqa: BLE001
                    last_error = str(exc)[:200]
                    logger.info("星驰建号第 %d/%d 个第 %d 次失败：%s",
                                index + 1, body.count, attempt + 1, last_error)
                    if attempt + 1 < _REGISTER_ATTEMPTS:
                        time.sleep(_REGISTER_RETRY_WAIT_S)
                finally:
                    # 一个号一个隔离上下文，用完立刻销毁：不关的话浏览器里
                    # 会挂着 N 个 browserContext，后面的号可能撞上
                    # `private_windows_full`（无痕窗口过多）。
                    if page is not None:
                        try:
                            page.close()
                        except Exception:  # noqa: BLE001
                            pass

            if reg is None:
                item.update({"state": "error", "error": last_error or "注册失败"})
                failed += 1
            else:
                item["email"] = reg["email"]
                db = SessionLocal()
                try:
                    acc, _created = xaccounts.upsert(db, {
                        "email": reg["email"],
                        "password": reg["password"],
                        "refresh_token": reg["refresh_token"],
                        "access_token": reg["auth_token"],
                        "token_updated_at": int(time.time() * 1000),
                        "user_id": reg.get("user_id"),
                        "balance": reg.get("balance"),
                    })
                    if body.provision:
                        # 签到 + 建 key 是纯 HTTP，账号之间互不依赖 —— 丢线程池
                        # 并发跑，不要卡在建号循环里（每个号白等十几秒）。
                        job.set_phase(f"{reg['email']} 排队签到 + 建 key")
                        if provision_pool is not None:
                            provision_tasks.append((
                                provision_pool.submit(_provision_one, acc.id,
                                                      reg["email"], item), item))
                        else:
                            try:
                                _provision_account(db, acc, item)
                            except Exception as exc:  # noqa: BLE001
                                item.update({"state": "ok_no_key",
                                             "error": str(exc)[:200]})
                                logger.info("星驰建号 key 未建成：%s %s",
                                            reg["email"], str(exc)[:160])
                                no_key += 1
                finally:
                    db.close()
                if item.get("state") != "ok_no_key":
                    item["state"] = "ok"
                ok += 1

            # 存**引用**而不是副本：并发的签到 / 建 key 在收尾时会回写 state，
            # 副本会和最终结果对不上（前端看到全是 ok，实际是 ok_no_key）。
            items.append(item)
            job.add_item(item)
            if db_job_id:
                # 逐条落库：刷新页面 / 重启后还能按 job_id 查回明细。
                register_jobs.progress(db_job_id, phase=job.phase, items=items,
                                       ok=ok, failed=failed, done=index + 1)

        # ---- 收尾：等并发的签到 / 建 key 全部回来 ----
        if provision_tasks:
            job.set_phase(f"等 {len(provision_tasks)} 个号签到 / 建 key")
            for future, task_item in provision_tasks:
                try:
                    outcome = future.result()
                except Exception as exc:  # noqa: BLE001
                    outcome = {"state": "ok_no_key", "error": str(exc)[:200]}
                task_item.update(outcome)
                if outcome.get("state") == "ok_no_key":
                    no_key += 1
            if db_job_id:
                register_jobs.progress(db_job_id, phase=job.phase, items=items,
                                       ok=ok, failed=failed, done=ok + failed)
    except Exception as exc:  # noqa: BLE001 - 浏览器起不来 / 锁被占
        status = "failed"
        error_text = str(exc)[:200]
        raise
    finally:
        if provision_pool is not None:
            # 异常路径上也得收线程，否则 job 结束了线程还在打上游。
            provision_pool.shutdown(wait=False)
        _REGISTER_LOCK.release()
        summary = _register_summary(ok=ok, failed=failed, no_key=no_key,
                                    total=body.count)
        if status == "finished":
            job.set_phase(f"已完成 {ok + failed}/{body.count}")
        if db_job_id:
            register_jobs.finish(db_job_id, status=status, ok=ok, failed=failed,
                                 done=ok + failed, summary=summary,
                                 error=error_text, items=items)
    return {"ok": ok, "failed": failed, "no_key": no_key, "total": body.count,
            "summary": summary}


class _NullJob:
    """给定时任务用的空 job：`_register_worker` 只用这几个回调报进度。"""

    def set_phase(self, *_a, **_k) -> None:
        pass

    def beat(self, *_a, **_k) -> None:
        pass

    def add_item(self, *_a, **_k) -> None:
        pass


def _run_autofill() -> dict:
    """边封边蹬：**先清死号，再按缺口补号**。只针对星驰。

    一轮做三件事：
      1. 真实探活（每个 active 号的 key 打一次上游 /v1/models）；
      2. 把被上游标成 `USER_INACTIVE` 或压根没有 key 的号清掉
         （`cleanup_mode=disable` 标停用、`delete` 直接删）；
      3. 清完如果可用数仍低于 `target`，按缺口自动建号。

    控制台配置见 `xingchi:autofill`（`GET/PUT /api/xingchi/autofill`）。
    定时跑（`xingchi_autofill`）与手动跑（`POST /api/xingchi/autofill/run`）
    走同一套逻辑。
    """
    import time as _time

    gap = 0
    usable = 0
    cleaned = {"mode": "disable", "disabled": 0, "deleted": 0, "accounts": []}

    db = SessionLocal()
    try:
        cfg = xaccounts.get_autofill_config(db)
        if not cfg["enabled"]:
            return {"skipped": "disabled",
                    "hint": "在控制台把「边封边蹬」打开才会自动清理与建号"}

        probe = xaccounts.probe_usability(db)
        usable = probe["usable"]

        # ---- 1) 先清死号：被上游停用的 + 没有 key 的
        if cfg.get("cleanup_inactive", True):
            dead = list(probe.get("inactive_ids") or []) + list(probe.get("no_key_ids") or [])
            if dead:
                cleaned = xaccounts.cleanup_inactive_accounts(
                    db, dead, mode=cfg.get("cleanup_mode") or "disable")

        # ---- 2) 够数就收工
        if usable >= cfg["target"]:
            return {"cleaned": cleaned, "usable": usable, "target": cfg["target"],
                    "skipped": "enough"}

        # ---- 3) 按缺口补号（带节流）
        gap = min(cfg["max_per_round"], cfg["target"] - usable)
        waited = _time.time() - float(cfg.get("last_register_at") or 0)
        if cfg["min_interval_s"] and waited < cfg["min_interval_s"]:
            return {"cleaned": cleaned, "usable": usable, "target": cfg["target"],
                    "skipped": "throttled",
                    "retry_in_s": int(cfg["min_interval_s"] - waited)}
    finally:
        db.close()

    if gap <= 0:
        return {"cleaned": cleaned, "usable": usable, "skipped": "no_gap"}

    # 先记「本轮尝试过」：建号失败（浏览器起不来 / 锁被占）也要受节流约束，
    # 否则调度器每轮都会重试，浏览器一遍遍起不来会刷屏并拖慢整机。
    db = SessionLocal()
    try:
        xaccounts.touch_autofill_register_at(db)
    finally:
        db.close()

    body = BatchRegisterBody(count=gap, provision=True)
    try:
        created = _register_worker(_NullJob(), body)
    except Exception as exc:  # noqa: BLE001 - 锁被占 / 浏览器起不来都只是本轮失败
        return {"cleaned": cleaned, "usable_before": usable, "requested": gap,
                "error": str(exc)[:200]}

    db = SessionLocal()
    try:
        after = xaccounts.probe_usability(db)
    finally:
        db.close()
    return {
        "cleaned": cleaned,
        "usable_before": usable,
        "requested": gap,
        "created": created,
        "usable_after": after["usable"],
        "target": cfg["target"],
        "details": after["details"],
    }


@router.post("/batch-register")
def batch_register(body: BatchRegisterBody, _=Depends(require_admin)):
    title = "批量注册账号（星驰公益站）"
    key = f"xingchi-register-{uuid.uuid4().hex[:8]}"

    def worker(job: jobrunner.Job) -> dict:
        # job.id 是 jobrunner 的进度键，也是 register_jobs 的主键 ——
        # 前端拿它接进度、跑完还按它查明细。
        return _register_worker(job, body, db_job_id=job.id)

    job = jobrunner.RUNNER.start(key, body.count, worker, title=title)
    # worker 线程可能已经先写了第一条进度：create() 存在即跳过状态字段，
    # 不会把它冲回「准备中」。
    register_jobs.create(job.id, key=key, title=title, total=body.count,
                         payload=body.model_dump())
    return {"ok": True, "job_id": job.id, "total": body.count}


@router.post("/login-capture")
def login_capture(body: LoginCaptureBody | None = None, _=Depends(require_admin)):
    """打开独立无痕浏览器：手动登录，或单次随机注册，成功后抓取账号并建 key。"""
    body = body or LoginCaptureBody()
    key = f"xingchi-login-{uuid.uuid4().hex[:8]}"

    def worker(job: jobrunner.Job) -> dict:
        return xlogin.capture(job, account_id=body.account_id,
                              email_hint=body.email or "",
                              mode=body.mode, password_hint=body.password or "")

    # 无头服务端预检：人工登录/单号随机注册要在可见窗口里操作，缺浏览器或没有
    # 可见桌面时当场拒收，不建一个必失败、要等 5 分钟超时的后台任务。
    cap = xopen.capability()
    # 两条都是单号流程：登录抓取让人在窗口里登录；随机注册只预填，要人点「注册」
    # 并手动过 CF。都离不开可见窗口，不能拿 batch_register 的 Xvfb 能力放行。
    if not cap["login_in_browser"]:
        return {"ok": False, "error": cap["reason"],
                "code": "desktop_required" if cap["desktop"] is False else "browser_unavailable"}

    title = "浏览器随机注册（星驰）" if body.mode == "register" else "浏览器登录抓取（星驰）"
    job = jobrunner.RUNNER.start(key, 1, worker, title=title)
    return {"ok": True, "job_id": job.id, "total": 1,
            "login_url": xlogin.REGISTER_URL if body.mode == "register" else xlogin.LOGIN_URL,
            "mode": body.mode}


# ---------------------------------------------------------------------------
# 批量动作（同样走 jobrunner，前端复用同一套进度条）
# ---------------------------------------------------------------------------
def _bulk_job(title: str, fn) -> dict:
    db = SessionLocal()
    try:
        ids = [a.id for a in xaccounts.list_accounts(db)]
    finally:
        db.close()
    key = f"xingchi-bulk-{uuid.uuid4().hex[:8]}"

    def worker(job: jobrunner.Job) -> dict:
        ok = failed = 0
        wdb = SessionLocal()
        try:
            for aid in ids:
                item = {"id": aid}
                try:
                    acc = wdb.get(Account, aid)
                    item["email"] = acc.uid if acc else ""
                    job.beat(item["email"])
                    fn(wdb, aid, item)
                    ok += 1
                except Exception as exc:  # noqa: BLE001
                    item.update({"state": "error", "error": str(exc)[:200]})
                    failed += 1
                job.add_item(item)
        finally:
            wdb.close()
        return {"ok": ok, "failed": failed, "total": len(ids)}

    job = jobrunner.RUNNER.start(key, len(ids), worker, title=title)
    return {"ok": True, "job_id": job.id, "total": len(ids)}


def _active_ids() -> list[int]:
    """所有 active 的星驰账号 id（批量任务的 total 与逐号循环都用它）。"""
    db = SessionLocal()
    try:
        return [a.id for a in xaccounts.list_accounts(db) if a.status == "active"]
    finally:
        db.close()


def _rewards_job(title: str, *, trigger: str, key: str, checkin_only: bool = False,
                 checkin: bool = True, draw: bool = True, box: bool = True,
                 max_draws: int | None = None,
                 max_boxes: int | None = None) -> dict:
    """把一轮奖励跑批包成控制台 job（进度条复用 `/api/accounts/job/{id}`）。

    `key` 用**稳定**名字（`xingchi-checkin` / `xingchi-redeem`）：
    连点两次按钮时 `jobrunner` 会把第二个请求并到正在跑的那个 job 上，
    而不是再起一批并发去打上游。
    """
    ids = _active_ids()
    # 号间隔：reward 跑批默认 2 号并发连打，控制台这个按钮同样是「一次性打整个
    # 号池」，会和定时任务一样撞站点出口 IP 频控（39 个号 → 尾部 refresh 429）。
    # 间隔沿用上游同一份 `XINGCHI_CHECKIN_GAP`（`pg.checkin_gap()`，设 0 关掉）；
    # 有间隔时降到单并发，间隔才真的是「按号」而不是「按批」。
    gap = pg.checkin_gap() if checkin else 0.0

    def worker(job: jobrunner.Job) -> dict:
        paced = {"n": 0}

        def on_item(item: dict) -> None:
            checkin_info = item.get("checkin") or {}
            status = str(checkin_info.get("status") or "")
            job.add_item({
                "id": item.get("account_id"),
                "email": item.get("email") or "",
                "state": "ok" if item.get("ok") else "error",
                "checkin": status,
                "amount": checkin_info.get("amount"),
                "drawn": item.get("drawn") or 0,
                "boxes": item.get("boxes_opened") or 0,
                "balance": item.get("balance"),
                "error": (item.get("error") or "")[:200],
            })
            paced["n"] += 1
            # 按号限速：单并发下这一跳就是「下一个号启动之前」。上游复盘是
            # 39 个号连打 → 尾部 9 个全是 refresh 429，所以留 gap + 抖动。
            if gap and paced["n"] < len(ids):
                time.sleep(gap + random.random())

        return xrewards.run_all(
            trigger, account_ids=ids, checkin_only=checkin_only,
            checkin=checkin, draw=draw, box=box,
            max_draws=max_draws or xrewards.MAX_DRAWS_PER_RUN,
            max_boxes=max_boxes or xrewards.MAX_BOXES_PER_RUN,
            on_item=on_item,
            concurrency=1 if gap else xrewards.RUN_CONCURRENCY)

    job = jobrunner.RUNNER.start(key, len(ids), worker, title=title)
    return {"ok": True, "job_id": job.id, "total": len(ids), "key": key}


@router.post("/checkin-all")
def checkin_all(_=Depends(require_admin)):
    """一键签到：只读签到状态、未签才签。不发签到以外的请求（不抽奖/不开盒）。

    号间隔统一在 `_rewards_job()` 里施加：它走 `pg.checkin_gap()`，
    即上游那份 `XINGCHI_CHECKIN_GAP`，和定时任务、行菜单单号签到共用同一口。
    """
    return _rewards_job("全部签到（星驰公益站）", trigger="checkin",
                        key="xingchi-checkin", checkin_only=True)


@router.post("/redeem-all")
def redeem_all(body: RedeemBody | None = None, _=Depends(require_admin)):
    """一键兑奖：把**已经发下来**的转盘次数抽完、盲盒开完（job 进度）。

    不充值、不拿余额换次数；`LOTTERY_BUSY` 只退避 5 分钟，不重试风暴。
    """
    body = body or RedeemBody()
    return _rewards_job("一键兑奖（星驰：转盘 + 宝箱）", trigger="redeem",
                        key="xingchi-redeem", checkin=False,
                        draw=body.draw, box=body.box,
                        max_draws=body.max_draws, max_boxes=body.max_boxes)


@router.post("/redeem/{account_id}")
def redeem_one(account_id: int, body: RedeemBody | None = None,
               _=Depends(require_admin)):
    """单号兑奖（同步返回，通常 1~20 秒）。

    比全量 job 短得多，所以直接同步返回逐次结果；要「点一下全跑完」用
    `/redeem-all` 拿 job_id 看进度。
    """
    body = body or RedeemBody()
    result = xrewards.run_account(
        account_id, "redeem", checkin=False, draw=body.draw, box=body.box,
        max_draws=body.max_draws or xrewards.MAX_DRAWS_PER_RUN,
        max_boxes=body.max_boxes or xrewards.MAX_BOXES_PER_RUN)
    if result.get("missing"):
        raise HTTPException(404, "账号不存在")
    return {"ok": bool(result.get("ok")), **result}


@router.get("/reward-status")
def reward_status(account_id: int | None = None, _=Depends(require_admin)):
    """账号奖励现状（签到/可用次数/盲盒/余额/上次错误）。

    `claimed_today` 以**站点 today** 为准（+08），不是本机日期：跨零点时
    本地已经是第二天而站点还在前一天，用本地日期会把「今天已签」显示成「未签」。
    """
    db = SessionLocal()
    try:
        return {"items": xrewards.reward_status(db, account_id=account_id)}
    finally:
        db.close()


@router.get("/reward-events")
def reward_events(account_id: int | None = None, limit: int = 50,
                  _=Depends(require_admin)):
    """奖励动作流水（签到 / 抽奖 / 开盒），按时间倒序，最多 500 条。"""
    db = SessionLocal()
    try:
        return {"items": xrewards.reward_events(db, account_id=account_id,
                                                limit=limit)}
    finally:
        db.close()


@router.post("/refresh-all")
def refresh_all(_=Depends(require_admin)):
    # 站点在限流退避 / 控制面熔断时，整批号会一次上游都打不到，逐号刷只会
    # 刷出 N 条「刷新暂未完成」。入口处直接跳过，和 `xingchi_rewards` 同一口径。
    try:
        from admin.platform.xingchi.services import site_gate

        paused = site_gate.paused()
    except Exception:  # noqa: BLE001 - 闸门本身不能挡住刷新
        paused = None
    if paused is not None:
        return {"ok": True, "skipped": paused.get("reason"),
                "retry_after": paused.get("retry_after"),
                "summary": "站点限流/不可达，本轮刷新跳过"}

    def one(db, aid, item):
        try:
            r = pg.XingchiGateway().account_ops().refresh(db, aid)
        except pg._CredentialPersistenceFailed:
            item['need_login'] = False
            try:
                db.invalidate()
            except Exception:
                pass
            raise
        if not r.get("ok"):
            if r.get("retryable"):
                # 站点限流 / 熔断：号没坏，只是现在打不通。记 skipped，
                # 别把它算成失败，也别提示「请重新登录」。
                item.update({"state": "skipped",
                             "degraded": r.get("error", ""),
                             "retry_after": r.get("retry_after")})
                return
            item["need_login"] = r.get("need_login") is True
            raise RuntimeError("登录凭据缺失或已失效，请重新登录" if item["need_login"]
                               else "刷新暂未完成，请稍后重试")
        item.update({"state": "ok", "balance": r.get("balance"),
                     "degraded": r.get("degraded", "")})

    return _bulk_job("刷新全部账号（星驰公益站）", one)


@router.post("/provision-all")
def provision_all(_=Depends(require_admin)):
    """给缺 key 的账号补建 key（并顺手签到）。"""

    def one(db, aid, item):
        acc = db.get(Account, aid)
        info = json.loads(acc.auth_json or "{}")
        if info.get("key"):
            item.update({"state": "skipped"})
            return
        _provision_account(db, acc, item)
        item["state"] = "ok"

    return _bulk_job("补建 API Key（星驰公益站）", one)


@router.post("/reset-rounds")
def reset_rounds(_=Depends(require_admin)):
    db = SessionLocal()
    try:
        n = xaccounts.reset_all_rounds(db)
        return {"ok": True, "reset": n}
    finally:
        db.close()


@router.post("/diagnose-bans")
def diagnose_bans(_=Depends(require_admin)):
    """一键诊断：逐个号打 /auth/me，把站点回 `USER_INACTIVE` 的标成 disabled。

    refresh 失败只会给一个 401，和「token 被轮换掉」长得一样；只有 /auth/me 能
    区分出「账号被站点禁用」。标记后 `usable()` 会把它们排除在调度之外。
    """
    db = SessionLocal()
    try:
        ops = pg.XingchiGateway().account_ops()
        return {"ok": True, **ops.diagnose_bans(db)}
    finally:
        db.close()


@router.post("/purge-banned")
def purge_banned(_=Depends(require_admin)):
    """一键清理：删掉所有「站点明确回 USER_INACTIVE」的号（只认这个信号）。"""
    db = SessionLocal()
    try:
        ops = pg.XingchiGateway().account_ops()
        return {"ok": True, **ops.purge_banned(db)}
    finally:
        db.close()
