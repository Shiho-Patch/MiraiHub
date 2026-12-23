# -*- coding: utf-8 -*-
"""DuMate「充能计划」：签到 / 任务 / 抽奖 / 领奖 / 邀请码。

## 全部在 `dumate.baidu.com` 上

`www.dumate.cn` 对这些 `/api/dumate/activity/*` 与 `/points/loginBonusInfo`
一律回 **403 forbidden**（2026-12-23 实测），换成 `dumate.baidu.com` 就 200。
所以整个 web 族的主机已经在 `core/endpoints.py` 里切成 `dumate.baidu.com`。

## 哪些能自动、哪些只能看

| 能力 | 自动化 | 说明 |
|---|---|---|
| 签到 | ✅ | `POST points/loginBonus`，无 body；幂等靠 `hasIssued` 先读后写 |
| 抽奖 | ✅ | `POST growth-plan/draw`，看 `remaining_draws` 决定要不要抽 |
| 领奖 | ✅ | `POST growth-plan/prize/claim` |
| 任务列表 | 只读 | 任务本身要「真的用一次产品」（生成文件/上传表格…），点不动 |
| 任务领取 | 视上游 | `POST growth-plan/task/complete` 只对「已达成」的任务生效 |
| 邀请码 | 手动 | `POST invitation_code/redeem` 需要用户自己的码 |
"""
from __future__ import annotations

import logging

from admin.platform.dumate.core import client, endpoints
from admin.platform.dumate.services import accounts as dm_accounts

logger = logging.getLogger("admin.platform.dumate.growth")

TASKS_PATH = "/api/dumate/activity/growth-plan/tasks"
DRAW_STATUS_PATH = "/api/dumate/activity/growth-plan/draw/status"
DRAW_PATH = "/api/dumate/activity/growth-plan/draw"
CLAIM_PRIZE_PATH = "/api/dumate/activity/growth-plan/prize/claim"
COMPLETE_TASK_PATH = "/api/dumate/activity/growth-plan/task/complete"
INVITE_REDEEM_PATH = "/api/dumate/invitation_code/redeem"


def _headers(data: dict) -> dict:
    """充能计划族的请求头。

    比签到多带三样**风控要看的东西**（2026-12-23 抽奖被
    `antibot_risk_blocked` 挡下后补的）：

      * `X-Dumate-Request-Id` / `Traceparent`：每次**新**生成。
        复用会被当成重复请求（recon 里 draw 的幂等键同理）。
      * `X-Dumate-Account-Id` / `X-Appbuilder-Dumate-Account-Id`：
        与 cookie 里的 `bce-login-accountid` 同值，缺失时上游认为
        「请求和登录态不是同一个人」。
      * `X-Dumate-Prd-Source: personal`：活动只对个人版开放。
    """
    headers = endpoints.desktop_headers(
        cookie=dm_accounts.cookie_header(data),
        csrf=dm_accounts.csrf_of(data),
        device_id=dm_accounts.device_of(data))
    account_id = dm_accounts.account_id_of(data)
    headers.update({
        "X-Dumate-Prd-Source": "personal",
        "X-Dumate-Request-Id": endpoints._uuid(),
        "Traceparent": endpoints.traceparent(),
    })
    if account_id:
        headers["X-Dumate-Account-Id"] = account_id
        headers["X-Appbuilder-Dumate-Account-Id"] = account_id
    return headers


def _call(data: dict, path: str, action: str, *, method: str = "GET",
          body: dict | None = None) -> dict:
    payload = client._rest(endpoints.web_base() + path, action,
                           headers=_headers(data), method=method, body=body,
                           allow_empty=True)
    result = client._pick(payload)
    return result if isinstance(result, dict) else {}


# ---------------------------------------------------------------------------
# 签到
# ---------------------------------------------------------------------------
def checkin_info(data: dict) -> dict:
    result = _call(data, endpoints.LOGIN_BONUS_INFO_PATH, "签到信息")
    return {
        "issued": bool(result.get("hasIssued")),
        "points": result.get("totalPoints"),
        "times": result.get("totalTimes"),
        "days": result.get("signInDays") or [],
    }


def checkin(data: dict) -> dict:
    """签到（先读后写，幂等）。返回 `{ok, already, points, before, after}`。"""
    info = checkin_info(data)
    if info.get("issued"):
        return {"ok": True, "already": True, "message": "今日已签到",
                "points": info.get("points"), "days": info.get("days")}
    client._rest(endpoints.login_bonus_url(), "签到",
                 headers=_headers(data), method="POST", allow_empty=True)
    after = checkin_info(data)
    gained = None
    try:
        if info.get("points") is not None and after.get("points") is not None:
            gained = float(after["points"]) - float(info["points"])
    except (TypeError, ValueError):
        gained = None
    return {
        "ok": bool(after.get("issued")),
        "already": False,
        "gained": gained,
        "points": after.get("points"),
        "days": after.get("days"),
        "message": "签到成功" if after.get("issued") else "签到请求已发，但回读未确认",
    }


# ---------------------------------------------------------------------------
# 任务
# ---------------------------------------------------------------------------
def tasks(data: dict) -> dict:
    """任务列表（只读）：分组 + 每条任务的状态/奖励/入口 query。"""
    result = _call(data, TASKS_PATH, "充能任务")
    groups = []
    for group in result.get("groups") or []:
        if not isinstance(group, dict):
            continue
        items = []
        for task in group.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            items.append({
                "task_id": task.get("task_id"),
                "type": task.get("task_type"),
                "title": task.get("title"),
                "sub_title": task.get("sub_title"),
                "reward_points": task.get("reward_points"),
                "reward_count": task.get("reward_count"),
                "repeat": task.get("repeat_count"),
                "done": task.get("completed_count"),
                "query": task.get("query"),
                "jump_link": task.get("jump_link"),
            })
        groups.append({
            "code": group.get("group_code"),
            "name": group.get("group_name"),
            "bonus_points": group.get("bonus_reward_points"),
            "bonus_count": group.get("bonus_reward_count"),
            "tasks": items,
        })
    return {"groups": groups,
            "count": sum(len(g["tasks"]) for g in groups)}


def complete_task(data: dict, task_id: int) -> dict:
    """领取「已达成」的任务（未达成的上游会回业务错误，原样透出）。"""
    return _call(data, COMPLETE_TASK_PATH, "领取任务奖励", method="POST",
                 body={"task_id": int(task_id)})


# ---------------------------------------------------------------------------
# 抽奖
# ---------------------------------------------------------------------------
def draw_status(data: dict) -> dict:
    result = _call(data, DRAW_STATUS_PATH, "抽奖状态")
    prizes = [{
        "prize_id": p.get("prize_id"),
        "name": p.get("prize_name"),
        "type": p.get("prize_type"),
        "value": p.get("prize_value"),
        "icon": p.get("icon"),
    } for p in (result.get("prizes") or []) if isinstance(p, dict)]
    return {
        "remaining": result.get("remaining_draws"),
        "prizes": prizes,
        "my_prizes": result.get("my_prizes") or [],
    }


def draw(data: dict) -> dict:
    """抽一次（**消耗一次机会**，不可逆）。调用方先看 `remaining`。"""
    return _call(data, DRAW_PATH, "抽奖", method="POST", body={})


def claim_prize(data: dict, prize_id: int) -> dict:
    return _call(data, CLAIM_PRIZE_PATH, "领取奖品", method="POST",
                 body={"prize_id": int(prize_id)})


# ---------------------------------------------------------------------------
# 邀请码
# ---------------------------------------------------------------------------
def redeem_invite(data: dict, code: str) -> dict:
    return _call(data, INVITE_REDEEM_PATH, "兑换邀请码", method="POST",
                 body={"invitation_code": str(code or "").strip()})


# ---------------------------------------------------------------------------
# 每日一体（签到 + 抽奖）
# ---------------------------------------------------------------------------
def daily(db, account, *, auto_draw: bool = False) -> dict:
    """一个账号的每日动作：签到 → （可选）抽奖。幂等，只做**不吃亏**的事。"""
    data = dm_accounts.ensure_token(db, account)
    out: dict = {"account_id": int(getattr(account, "id", 0) or 0)}
    try:
        out["checkin"] = checkin(data)
    except client.UpstreamError as exc:
        out["checkin"] = {"ok": False, "message": exc.message[:160]}
    try:
        status = draw_status(data)
        out["draws_before"] = status.get("remaining")
        if auto_draw and int(status.get("remaining") or 0) > 0:
            out["draw"] = draw(data)
            out["draws_after"] = draw_status(data).get("remaining")
    except client.UpstreamError as exc:
        out["draw"] = {"ok": False, "message": exc.message[:160]}
    return out
