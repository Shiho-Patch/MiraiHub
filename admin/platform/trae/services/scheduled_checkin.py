import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta

from admin.db import SchedulerSessionLocal
from admin.models import Schedule, SystemSetting
from admin.config import settings
from admin import maintenance
from sqlalchemy import func, or_
from admin.schedule_timing import ScheduleTiming, timing_of, next_run_at
from collections import Counter

_logger = logging.getLogger(__name__)

from admin.jobs.scheduler import _schedule_realm

def run_trae_checkin(db, schedule: "Schedule | None" = None) -> dict:
    """Trae 每日签到（**仅国内版真实可用**）。

    为什么与 `run_daily_checkin` 分开：
      · 上游接口不同 —— 签到走 `/trae/api/v2/ug/checkin_credits/*`，
        只在 `api.trae.cn` 上注册（打到 api.trae.com.cn 是 404）；
      · 返回结构不同 —— 上游给 `checked_in` / `credits` / `extra_credits`，
        没有「成长任务」那套概念；
      · 国际版**没有签到** —— 上游返回业务错误，本函数如实记为失败，
        绝不伪造「已签到」。

    幂等：上游 `checked_in=true` 时直接算「今日已领」，不重复 claim。
    """
    from admin.platform.trae.core import client as trae_client
    from admin.platform.trae.services import pool as trae_pool

    realm = "cn"
    if schedule is not None:
        # 任务若绑定了 Trae 国际版，直接说明「该平台不支持签到」，
        # 而不是打一次必然失败的上游请求。
        #
        realm = _schedule_realm(schedule) or "cn"
    if realm == "intl":
        return {"task": "trae_checkin", "ok": True, "total": 0,
                "claimed": 0, "skipped_already": 0, "failed": 0, "credit": 0,
                "detail": [],
                "summary": "Trae 国际版没有签到接口，已跳过"}

    # 并发执行：每个号一次上游 claim，串行时号池一多就慢得离谱
    # （与 WorkBuddy 签到同一套批处理：按批取号 + 线程池 + 独立 Session）。
    from admin.platform import shared as platform_shared

    rows = trae_pool.accounts_for(db, realm)
    active = [a.id for a in rows if (a.status or "") == "active"]
    if not active:
        return {"task": "trae_checkin", "ok": True, "total": 0,
                "claimed": 0, "skipped_already": 0, "failed": 0, "credit": 0,
                "detail": [], "summary": "没有可签到的账号"}

    def worker(session, account):
        item = {"account_id": account.id, "account": account.name or "",
                "ok": False, "status": "", "credit": 0, "reason": ""}
        try:
            creds = trae_pool.credentials(session, account)
            result = trae_client.claim_checkin(creds, realm)
            gained = int(result.get("earned_credit") or 0)
            item.update({
                "ok": bool(result.get("ok")),
                "credit": gained,
                "status": "already" if result.get("already") else "claimed",
                "reason": result.get("message") or "",
            })
        except trae_client.UpstreamError as exc:
            item.update({"status": "failed", "reason": "%s: %s" % (
                exc.code or exc.status, (exc.message or "")[:120])})
        except Exception as exc:  # noqa: BLE001 - 单号失败不影响其它号
            item.update({"status": "failed", "reason": str(exc)[:120]})
        return item

    results = platform_shared.run_account_batch(
        active, worker, label="trae-checkin")

    detail, claimed, already, failed, credit = [], 0, 0, 0, 0
    for item in results:
        credit += int(item.get("credit") or 0)
        status = item.get("status")
        if status == "already":
            already += 1
        elif item.get("ok"):
            claimed += 1
        else:
            failed += 1
        if len(detail) < 60:
            detail.append(item)

    bits = []
    if claimed:
        bits.append("签到成功 %d 个" % claimed + ("（+%d 积分）" % credit if credit else ""))
    if already:
        bits.append("%d 个今日已签" % already)
    if failed:
        bits.append("%d 个失败" % failed)
    return {
        "task": "trae_checkin",
        "ok": failed == 0,
        "total": len(active),
        "claimed": claimed,
        "skipped_already": already,
        "failed": failed,
        "credit": credit,
        "detail": detail,
        "summary": " · ".join(bits) or "没有可签到的账号",
    }


