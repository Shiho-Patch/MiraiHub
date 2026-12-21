"""本平台的积分同步、请求明细与猫猫旅行。"""
import time
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.access.security import require_admin
from admin.db import SessionLocal, get_db
from admin.jobs import jobrunner
from admin.models import Account
from admin.routers.accounts import _refresh_balance, _sync_credit_snapshot
from ..core import backend
from ..scoping import workbuddy_cond

router = APIRouter(prefix="/api/accounts", tags=["accounts"])


@router.post("/credits/sync")
def sync_credits(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """立即重新采集**全部活跃账号**的积分到期快照。

    与整点定时任务 `refresh_credits` 走同一份实现（`_sync_credit_snapshot`），
    避免「手动刷新」和「自动刷新」出现两套口径这种经典问题。

    串行 + 每号间隔，与保活/批量任务的节流规则一致：批量并发请求上游
    本身就是很明显的机器特征。账号多时耗时会到几十秒，故前端应按后台任务
    的节奏处理（这里返回逐号结果，供前端展示进度）。
    """
    from admin.config import settings

    accounts = (db.query(Account).filter(workbuddy_cond(), Account.status == "active")
                .order_by(Account.id.asc()).all())
    ok = 0
    failed = 0
    detail: list[dict] = []
    for idx, a in enumerate(accounts):
        if idx and settings.KEEPALIVE_ACCOUNT_GAP > 0:
            time.sleep(settings.KEEPALIVE_ACCOUNT_GAP)
        try:
            with backend.AccountSession(
                    a.auth_json,
                    enterprise_id=(getattr(a, "enterprise_id", "") or "")) as sess:
                packages = sess.fetch_credit_details()
                a.auth_json = sess.updated_json()
            summary = _sync_credit_snapshot(a, packages)
            collection = getattr(packages, "metadata", None)
            if collection and not collection["complete"]:
                failed += 1
                detail.append({"id": a.id, "account": a.name, "ok": False,
                               "error": "账单来源不完整，保留旧快照", "collection": collection})
                db.commit()
                continue
            ok += 1
            detail.append({
                "id": a.id, "account": a.name, "ok": True,
                "expiring_soon": int(summary["expiring_soon_remaining"]),
                "soonest_days_left": summary["soonest_days_left"],
                "packages": summary["active_package_count"],
            })
        except Exception as e:
            failed += 1
            detail.append({"id": a.id, "account": a.name, "ok": False,
                           "error": str(e)[:160]})
        db.commit()

    expiring = sum(int(a.credits_expiring_soon or 0) for a in accounts)
    return {
        "ok": True, "total": len(accounts), "refreshed": ok, "failed": failed,
        "credits_expiring_soon": expiring,
        "detail": detail,
    }


@router.get("/{acc_id}/request-usage")
def request_usage(
    acc_id: int,
    start_time: str = "",
    end_time: str = "",
    page_num: int = 1,
    page_size: int = 10,
    _: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """获取账号模型请求用量（对接 WorkBuddy 已有接口，不自建日志）。"""
    acc = db.query(Account).filter(workbuddy_cond(), Account.id == acc_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    # 默认今天
    if not start_time:
        start_time = datetime.now().strftime("%Y-%m-%d 00:00:00")
    if not end_time:
        end_time = datetime.now().strftime("%Y-%m-%d 23:59:59")
    try:
        with backend.AccountSession(acc.auth_json) as sess:
            data = sess.fetch_request_usage(start_time, end_time, page_num, page_size)
            acc.auth_json = sess.updated_json()
            db.commit()
        return data
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"获取请求用量失败: {e}")


@router.post("/{acc_id}/cat-travel")
def cat_travel(acc_id: int, _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """对单个账号执行一趟猫猫旅行：同意协议 → 首次领养(+300) → 派出 → 领奖。

    返回结构化分步结果，前端据此逐步提示「领养成功 +300」「领奖成功 +N」，
    无需再去积分明细核对。
    """
    acc = db.query(Account).filter(workbuddy_cond(), Account.id == acc_id).first()
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    try:
        with backend.AccountSession(acc.auth_json) as sess:
            result = sess.run_cat_travel()
            acc.auth_json = sess.updated_json()  # 回写可能刷新的 token
            db.commit()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"猫猫旅行执行失败: {e}")
    # 领取到积分后顺带刷新余额，让前端列表立即反映最新值
    if result.get("credits"):
        _refresh_balance(acc, with_expiry=True)
        db.commit()
    return {
        "id": acc.id,
        "account": acc.name,
        "balance_remain": acc.balance_remain,
        **result,
    }


class CatTravelBatchIn(BaseModel):
    ids: list[int] = []  # 指定账号；为空则对全部启用账号执行


#: 猫猫旅行后台任务 key
CAT_JOB_KEY = "cat_travel"


@router.post("/cat-travel/batch-async")
def cat_travel_batch_async(
    body: CatTravelBatchIn,
    _: bool = Depends(require_admin),
):
    """异步批量猫猫旅行：立即返回 job_id，前端轮询进度。

    每个账号要串行做「同意协议 → 补门槛对话 → 领养 → 派猫 → 领奖」，
    同步等容易让 nginx 先超时（默认 60s），所以放到后台线程跑。
    重复点击复用同一个 job，不会叠起并发批量。
    """
    running = jobrunner.RUNNER.get(CAT_JOB_KEY)
    if running and running.status == "running":
        return {"reused": True, **running.snapshot()}

    db = SessionLocal()
    try:
        q = db.query(Account).filter(workbuddy_cond(), Account.status == "active")
        if body.ids:
            q = q.filter(Account.id.in_(body.ids))
        ids = [a.id for a in q.order_by(Account.id).all()]
    finally:
        db.close()

    def worker(job: jobrunner.Job) -> dict:
        db = SessionLocal()
        buckets = {"adopted": 0, "adopt_credits": 0,
                   "travel_claimed": 0, "travel_credits": 0,
                   "travel_none": 0, "traveling": 0,
                   "gate_blocked": 0, "error": 0}
        try:
            job.set_phase("执行中")
            for aid in ids:
                acc = db.query(Account).filter(workbuddy_cond(), Account.id == aid).first()
                if not acc:
                    continue
                try:
                    with backend.AccountSession(acc.auth_json) as sess:
                        res = sess.run_cat_travel()
                        acc.auth_json = sess.updated_json()
                        db.commit()
                except Exception as e:
                    item = {"id": aid, "account": acc.name, "ok": False,
                            "credits": 0, "summary": f"执行异常: {e}",
                            "steps": [], "outcome": "error"}
                    buckets["error"] += 1
                    job.add_item(item)
                    continue

                if res.get("credits"):
                    _refresh_balance(acc, with_expiry=True)
                    db.commit()
                outcome = res.get("outcome") or ("error" if not res.get("ok") else "travel_none")
                if outcome == "adopted":
                    buckets["adopted"] += 1
                    buckets["adopt_credits"] += res.get("credits") or 0
                elif outcome == "travel_claimed":
                    buckets["travel_claimed"] += 1
                    buckets["travel_credits"] += res.get("credits") or 0
                elif outcome in buckets:
                    buckets[outcome] += 1
                else:
                    buckets["travel_none"] += 1

                job.add_item({"id": aid, "account": acc.name,
                              "balance_remain": acc.balance_remain, **res})
                time.sleep(0.5)   # 账号之间留一点间隔，避免打太快
        finally:
            db.close()
        return {
            "total": len(ids),
            "credits": buckets["adopt_credits"] + buckets["travel_credits"],
            "succeeded": sum(1 for r in job.items if r.get("ok")),
            "buckets": buckets,
        }

    job = jobrunner.RUNNER.start(CAT_JOB_KEY, len(ids), worker, title="批量猫猫旅行")
    return job.snapshot()


@router.post("/cat-travel/batch")
def cat_travel_batch(
    body: CatTravelBatchIn,
    _: bool = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """批量执行猫猫旅行；逐个账号串行执行并返回每个账号的结果。

    按结果分类统计，避免把「首次领养 +300」和「旅行到站返现 +7」混在一起 ——
    两者量级差几十倍，合并成一个总数会让人误以为执行无效。
    """
    q = db.query(Account).filter(workbuddy_cond(), Account.status == "active")
    if body.ids:
        q = q.filter(Account.id.in_(body.ids))
    rows = q.order_by(Account.id).all()

    results = []
    total_credits = 0
    #: 分类计数：首次领养 / 旅行返现 / 无新增 / 门槛未达标 / 失败
    buckets = {"adopted": 0, "adopt_credits": 0,
               "travel_claimed": 0, "travel_credits": 0,
               "travel_none": 0, "traveling": 0,
               "gate_blocked": 0, "error": 0}
    for acc in rows:
        try:
            with backend.AccountSession(acc.auth_json) as sess:
                res = sess.run_cat_travel()
                acc.auth_json = sess.updated_json()
                db.commit()
        except Exception as e:
            results.append({"id": acc.id, "account": acc.name, "ok": False,
                            "credits": 0, "summary": f"执行异常: {e}", "steps": [],
                            "outcome": "error"})
            buckets["error"] += 1
            continue
        if res.get("credits"):
            total_credits += res["credits"]
            _refresh_balance(acc, with_expiry=True)
            db.commit()

        outcome = res.get("outcome") or ("error" if not res.get("ok") else "travel_none")
        if outcome == "adopted":
            buckets["adopted"] += 1
            buckets["adopt_credits"] += res.get("credits") or 0
        elif outcome == "travel_claimed":
            buckets["travel_claimed"] += 1
            buckets["travel_credits"] += res.get("credits") or 0
        elif outcome in buckets:
            buckets[outcome] += 1
        else:
            buckets["travel_none"] += 1

        results.append({
            "id": acc.id,
            "account": acc.name,
            "balance_remain": acc.balance_remain,
            **res,
        })
    return {
        "total": len(results),
        "credits": total_credits,
        "succeeded": sum(1 for r in results if r.get("ok")),
        "buckets": buckets,
        "results": results,
    }
