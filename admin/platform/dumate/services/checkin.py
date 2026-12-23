"""DuMate 每日签到（**幂等：先读 → 后写 → 严格回读**）。

## 为什么必须三步走，而不是直接 POST

recon §6.2 实测的两条事实：

1. `loginBonus` 本身幂等，但**重复调用会让「今天到底签成没签成」无法判断**
   —— 所以先读 `loginBonusInfo.hasIssued`，已发就不再 POST。
2. **`POST` 回 HTTP 200 不代表积分到账**。信封 `code:0` 只是「请求受理」。
   必须再读一次 `loginBonusInfo`，`hasIssued === true` **且**积分有正差额，
   三条同时成立才算 `claimed`。

## 必须有整套 desktop 头

只带 web 头调 `loginBonus` 会回 **HTTP 200 + `code 410105`**
「您当前版本无法参加此活动」。逐个单变量加任一都仍 410105 —— 必须成套
（`X-Dumate-Client-Type: desktop` + `dumate-version` + qianfan-desktop UA +
`X-Requested-With` + `csrftoken` + `X-Dumate-Device-Id`），见
`core/endpoints.desktop_headers`。

## 「已签到」分支的差额不归本次调用

服务端会在**当天 00:00 自动发过一次**（`granted_at` 是 00:00:00）。
所以「今天已签」时不把余额差记成本次收益，否则每日汇总会凭空多出一次。
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from admin.platform.dumate.core import client
from admin.platform.dumate.services import accounts as dm_accounts

logger = logging.getLogger("admin.platform.dumate.checkin")
PLATFORM = "dumate"

#: 状态键 → 中文文案（前端表格直接渲染）
STATUS_TEXT = {
    "claimed": "已领取",
    "already": "今日已领",
    "failed": "失败",
    "no_credential": "凭证不可用",
}


def _number(value) -> float | None:
    """上游积分可能是数字或数字串；取不到返回 None（**不返回 0**）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def checkin_account(db: Session, account) -> dict:
    """单账号签到（三步幂等）。**不抛异常** —— 批量任务靠返回值汇总。"""
    data = dm_accounts.credentials_of(account)
    cookie = dm_accounts.cookie_header(data)
    if not cookie:
        return {"account_id": account.id, "account": account.name, "ok": False,
                "status": "no_credential", "status_text": STATUS_TEXT[
                    "no_credential"],
                "reason": "凭证里没有 cookie"}
    csrf = dm_accounts.csrf_of(data)
    device_id = dm_accounts.device_of(data)
    account_pk = int(getattr(account, "id", 0) or 0)

    # ---- 第 1 步：读状态，已发就直接返回（不重复 POST）----
    try:
        before = client.fetch_login_bonus_info(cookie, csrf=csrf,
                                               device_id=device_id)
    except client.UpstreamError as exc:
        return _failed(account, exc, stage="loginBonusInfo")
    if before.get("has_issued"):
        return {
            "account_id": account.id, "account": account.name, "ok": True,
            "status": "already", "status_text": STATUS_TEXT["already"],
            "granted": 0, "granted_now": False,
            "total_points": before.get("total_points"),
            "total_times": before.get("total_times"),
            "month_points": before.get("month_points"),
            "reason": "服务端已在 00:00 自动发放，本次不动账",
        }

    before_points = _number(before.get("total_points"))
    before_quota = _safe_remain(db, account)

    # ---- 第 2 步：POST 领（desktop 头）----
    try:
        client.claim_login_bonus(cookie, csrf=csrf, device_id=device_id)
    except client.UpstreamError as exc:
        # 410121 = 次数已发放（幂等语义）→ 按「已领」处理，不算失败
        if str(exc.code) == "410121" or "已发放" in exc.message:
            return {
                "account_id": account.id, "account": account.name, "ok": True,
                "status": "already", "status_text": STATUS_TEXT["already"],
                "granted": 0, "granted_now": False,
                "reason": "上游表示今日次数已发放（幂等）",
            }
        return _failed(account, exc, stage="loginBonus")

    # ---- 第 3 步：严格回读（hasIssued && 正差额）----
    try:
        after = client.fetch_login_bonus_info(cookie, csrf=csrf,
                                              device_id=device_id)
    except client.UpstreamError as exc:
        return _failed(account, exc, stage="回读")
    after_points = _number(after.get("total_points"))
    after_quota = _safe_remain(db, account)

    points_delta = None
    if before_points is not None and after_points is not None:
        points_delta = after_points - before_points
    quota_delta = None
    if before_quota is not None and after_quota is not None:
        quota_delta = after_quota - before_quota

    positive = any(value is not None and value > 0
                   for value in (points_delta, quota_delta))
    if after.get("has_issued") and positive:
        granted = max([v for v in (points_delta, quota_delta)
                       if v is not None] or [0.0])
        dm_accounts.forget_token(account_pk)  # 积分变了，额度快照要重拉
        logger.info("DuMate 账号 %s 签到成功 +%s", account.id, granted)
        return {
            "account_id": account.id, "account": account.name, "ok": True,
            "status": "claimed", "status_text": STATUS_TEXT["claimed"],
            "granted": granted, "granted_now": True,
            "points_delta": points_delta, "quota_delta": quota_delta,
            "total_points": after.get("total_points"),
            "total_times": after.get("total_times"),
            "month_points": after.get("month_points"),
            "reason": "",
        }

    # POST 成功但回读不成立：如实报失败，**不要**报成功
    return {
        "account_id": account.id, "account": account.name, "ok": False,
        "status": "failed", "status_text": STATUS_TEXT["failed"],
        "granted": 0, "granted_now": False,
        "has_issued": bool(after.get("has_issued")),
        "points_delta": points_delta, "quota_delta": quota_delta,
        "reason": ("签到接口返回成功，但严格回读未通过（hasIssued=%s，"
                   "积分差额=%s）—— 按未到账处理"
                   % (after.get("has_issued"), points_delta)),
    }


def _safe_remain(db: Session, account) -> float | None:
    """只读 DB 里的余额快照（**不在这里打上游**，回读阶段已经够慢了）。"""
    snap = dm_accounts.snapshot_of(account)
    value = _number(snap.get("remain"))
    if value is not None:
        return value
    if account.balance_remain is None:
        return None
    return float(account.balance_remain)


def _failed(account, exc, *, stage: str) -> dict:
    return {
        "account_id": account.id, "account": account.name, "ok": False,
        "status": "failed", "status_text": STATUS_TEXT["failed"],
        "granted": 0, "granted_now": False,
        "kind": str(getattr(exc, "kind", "") or ""),
        "code": str(getattr(exc, "code", "") or ""),
        "reason": ("%s 阶段失败：%s" % (stage,
                                       str(getattr(exc, "message", exc))[:160])),
        "need_login": getattr(exc, "kind", "") == "auth",
    }


def run_daily_checkin(db: Session, schedule=None, realm: str = "") -> dict:
    """全池签到（定时任务 + 手动入口共用）。

    「没有可签到的账号」**不算失败** —— 新装的网关还没导入号时，
    把它报成 ERROR 只会让调度面板天天飘红。
    """
    del schedule, realm  # 单区，签名与其它平台对齐
    rows = dm_accounts.accounts_for(db)
    items: list[dict] = []
    claimed = already = 0
    failed: list[dict] = []
    total_granted = 0.0

    for account in rows:
        if (getattr(account, "status", "") or "") != "active":
            continue
        result = checkin_account(db, account)
        items.append(result)
        if result.get("status") == "claimed":
            claimed += 1
            total_granted += float(result.get("granted") or 0)
        elif result.get("status") == "already":
            already += 1
        elif not result.get("ok"):
            failed.append({"account_id": result.get("account_id"),
                           "account": result.get("account"),
                           "error": str(result.get("reason") or "")[:160]})
        # 签完刷一次额度：新积分要立刻反映到面板
        try:
            dm_accounts.sync_quota(db, account)
        except Exception:  # noqa: BLE001 - 刷额度失败不影响签到结论
            logger.debug("DuMate 签到后刷额度失败 acc=%s", account.id,
                         exc_info=True)

    total = len(items) + len(failed)
    if total == 0:
        summary = "没有可签到的账号（先在控制台导入 cookie）"
    elif claimed:
        summary = "签到完成：%d 个账号，新领取 %d 个，共 +%g 积分" % (
            total, claimed, total_granted)
    elif already:
        summary = "签到完成：%d 个账号，今日已领" % total
    else:
        summary = "签到完成：%d 个账号，均无可领积分" % total
    if failed:
        summary += "，失败 %d" % len(failed)
    logger.info("DuMate %s", summary)
    return {
        "ok": not failed,
        "supported": True,
        "platform": PLATFORM,
        "unit": "points",
        "total": total,
        "granted": claimed,
        "granted_amount": total_granted,
        "already": already,
        "failed": failed,
        "items": items,
        "summary": summary,
        "checked_at": datetime.utcnow().isoformat(),
    }
