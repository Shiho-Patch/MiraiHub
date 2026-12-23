# -*- coding: utf-8 -*-
"""DuMate 积分对账：把上游「消耗记录」里的真实扣费补回本地 `usage_logs`。

## 为什么要「对账」而不是「估算」

上游 `/points/records/usage` 只给 `pointsChange`（这次请求扣了多少积分），
**不给模型名**；而我们的 `/v1/chat/completions` 那条记录里模型、token 都有，
唯独积分是空的（dumate 没有官方倍率，`credit_multiplier` 是 -1）。

两边各有半边，按「同账号 + 时间相近」配对就能补全：
本地日志补上真实积分，上游记录也找到了归属。

## 配对规则（宁可少配，不可错配）

* 同一个账号；
* 本地这条 `credits` 还是空（0/None），避免重复计；
* 时间差 ≤ `MATCH_WINDOW_S`（默认 120 秒，上游扣费有时滞后几秒）；
* 一条上游记录只配一条本地日志（最近的那条）。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from admin.platform.dumate.core import client, endpoints
from admin.platform.dumate.services import accounts as dm_accounts

logger = logging.getLogger("admin.platform.dumate.billing")

USAGE_RECORDS_PATH = "/api/dumate/points/records/usage"
#: 本地日志与上游记录的允许时间差（秒）。上游扣费通常几秒内落地。
MATCH_WINDOW_S = 120


def _headers(data: dict) -> dict:
    return endpoints.desktop_headers(
        cookie=dm_accounts.cookie_header(data),
        csrf=dm_accounts.csrf_of(data),
        device_id=dm_accounts.device_of(data))


def fetch_usage_records(data: dict, *, hours: float = 6.0) -> list[dict]:
    """拉上游消耗记录（`pointsChange` 为负的那批）。"""
    now = int(time.time())
    start = int(now - max(1.0, hours) * 3600)
    url = "%s%s?startAt=%d&endAt=%d" % (
        endpoints.web_base(), USAGE_RECORDS_PATH, start, now)
    payload = client._rest(url, "积分消耗记录", headers=_headers(data),
                           allow_empty=True)
    result = client._pick(payload)
    rows = (result or {}).get("list") if isinstance(result, dict) else None
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            points = float(row.get("pointsChange") or 0)
        except (TypeError, ValueError):
            continue
        try:
            created = int(row.get("createdAt") or 0)
        except (TypeError, ValueError):
            created = 0
        if not created or points >= 0:
            continue
        out.append({"created_at": created, "points": abs(points),
                    "conversation": str(row.get("conversationId") or ""),
                    "operation": str(row.get("operationName") or "")})
    out.sort(key=lambda item: item["created_at"])
    return out


def reconcile(db, account, *, hours: float = 6.0) -> dict:
    """把上游扣费补进本地 usage_logs，返回配对统计。"""
    from admin.models import UsageLog

    data = dm_accounts.ensure_token(db, account)
    records = fetch_usage_records(data, hours=hours)
    matched = 0
    filled = 0.0
    unmatched = []
    for record in records:
        ts = record["created_at"]
        window = timedelta(seconds=MATCH_WINDOW_S)
        anchor = datetime.utcfromtimestamp(ts)
        row = (db.query(UsageLog)
               .filter(UsageLog.account_id == int(account.id))
               .filter(UsageLog.created_at >= anchor - window)
               .filter(UsageLog.created_at <= anchor + window)
               .filter((UsageLog.credits == 0) | (UsageLog.credits.is_(None)))
               .order_by(UsageLog.created_at.desc())
               .first())
        if row is None:
            unmatched.append(record)
            continue
        row.credits = float(record["points"])
        db.flush()
        matched += 1
        filled += float(record["points"])
    if matched:
        db.commit()
    logger.info("DuMate 积分对账 acc=%s：上游 %d 条，配对 %d 条，合计 %.2f 分",
                account.id, len(records), matched, filled)
    return {
        "account_id": int(getattr(account, "id", 0) or 0),
        "upstream_records": len(records),
        "matched": matched,
        "unmatched": len(unmatched),
        "points_filled": round(filled, 2),
        "unmatched_samples": unmatched[:5],
    }
