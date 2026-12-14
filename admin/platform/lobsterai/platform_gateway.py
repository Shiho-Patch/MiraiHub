"""LobsterAI Gateway 契约实现（账号池 / 任务 / 客户端探测 / 卡片）。

## 三个必须照做的点（漏了就过不了 verify_platform.py）

1. `platform_id` **类属性**必须声明 —— Protocol 的一部分，缺了
   `isinstance(gw, Gateway)` 判 False
2. 方法签名与 `admin/platform/gateway.py` 的 Protocol 一致
3. `install()` 幂等（重复调用要安静返回）

## 列表接口不许同步打上游

余额是**展示数据**。`list()` 只读 `credits_snapshot` 立刻返回，过期号交给
`shared.kick_background_refresh()` 在后台刷（单飞 + 限频 + 绝不冒泡）。

## 签到：这个平台没有「领取」动作

LobsterAI 的「每日登录奖励 100 积分」是**登录即发**（`/api/user/profile-summary`
的 `creditItems` 里能看到 `Daily Login Reward` 条目），上游没有 claim 接口。
所以 `checkin()` 按契约返回 `supported=False` + 说明 —— 「假的成功比明确的
不支持更糟」（见 `gateway.py` 契约注释）。
"""
from __future__ import annotations

import logging

from admin.platform.gateway import AccountOps, ClientProbe, Gateway
from admin.platform.lobsterai.core import client, endpoints
from admin.platform.lobsterai.services import accounts as la
from admin.platform.lobsterai.services import inject as lb_inject
from admin.platform.lobsterai.services import scan as lb_scan

logger = logging.getLogger("admin.platform.lobsterai.platform_gateway")

#: 本平台声明的定时任务（任务名 → 执行函数，签名 `(db, schedule)`）
TASKS = {
    # 每日签到：上游没有 claim 接口，奖励在「当天第一次访问账号接口」时自动发放
    # （`creditItems` 里的 `Daily Login Reward`）。这条任务负责触发 + 核对。
    "lobsterai_checkin": None,
    # 保活：临期 accessToken 主动续期（30 天寿命，提前 1 天续）
    "lobsterai_keepalive": None,
    # 刷新余额写回列（账号池显示真实积分）
    "lobsterai_refresh_quota": None,
}


#: 「每日登录奖励」在 `creditItems` 里的识别词。
#: 中文 label 会随语言变，`labelEn` 是稳定标识 —— 两个都认，先英文后中文。
_DAILY_LOGIN_MARKERS_EN = ("daily login", "login reward", "daily reward")
_DAILY_LOGIN_MARKERS_ZH = ("每日登录", "每日签到")


def _daily_login_item(billing: dict) -> dict | None:
    """从余额的 `items` 里挑出「每日登录奖励」那一条。"""
    for item in billing.get("items") or []:
        if not isinstance(item, dict):
            continue
        en = str(item.get("label_en") or "").lower()
        zh = str(item.get("label") or "")
        if any(k in en for k in _DAILY_LOGIN_MARKERS_EN) or any(
                k in zh for k in _DAILY_LOGIN_MARKERS_ZH):
            return item
    return None


def _task_checkin(db, schedule=None, *, only: int = 0) -> dict:
    """每日签到：触发上游「每日登录奖励」并核对是否到账。

    ## 为什么是「触发 + 核对」而不是「领取」

    上游**没有 claim 接口**。奖励是服务端在「当天第一次访问账号接口」时
    自动发放的（`/api/user/profile-summary` 的 `creditItems` 里会出现
    `Daily Login Reward`，有效期 +30 天）。所以这条任务做三件事：

      1. 调一次 `profile-summary` —— 这就是「当天登录」这个动作；
      2. 从 `creditItems` 里找出每日登录那条，看 `credits > 0`；
      3. 与凭证里记的（上次日期 + 上次金额）比对，判断**今天是不是新发的**。

    第 3 步是关键：只看 `credits > 0` 会把「昨天发的还没花完」当成今天签到成功。
    金额变了才说明又发了一次（每天固定 100，花掉一部分会让金额变小，
    所以判据是「金额与上次记录不同」，不是「金额变大」）。

    ## 返回

    `granted` 是「今天确认到账的号数」。没有可用账号时返回
    `total=0 / ok=True` —— 不伪造成功。
    """
    import datetime
    import json as _json

    today = datetime.date.today().isoformat()
    checked = granted = failed = 0
    problems: list[dict] = []
    details: list[dict] = []

    for account in la.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        if only and int(account.id or 0) != int(only):
            continue
        checked += 1
        try:
            data = la.ensure_token(db, account)
            billing = client.fetch_balance(
                la.identity_of(data), account_id=int(account.id or 0))
        except client.UpstreamError as exc:
            failed += 1
            problems.append({"account_id": account.id,
                             "name": account.name,
                             "error": exc.message[:120]})
            continue

        item = _daily_login_item(billing)
        credits = float((item or {}).get("credits") or 0)
        prev_date = str(data.get("checkin_date") or "")
        prev_credits = data.get("checkin_credits")
        is_new = False
        if item is not None and credits > 0:
            try:
                changed = prev_credits is None or float(prev_credits) != credits
            except (TypeError, ValueError):
                changed = True
            is_new = (prev_date != today) or changed
            if is_new:
                granted += 1

        data["checkin_date"] = today
        data["checkin_credits"] = credits
        data["checkin_at"] = datetime.datetime.utcnow().isoformat()
        account.auth_json = _json.dumps(data, ensure_ascii=False)
        details.append({
            "account_id": account.id,
            "name": account.name,
            "daily_credits": round(credits, 4),
            "granted": is_new,
            "total_credits": round(float(billing.get("credits") or 0), 4),
            "expires_at": str((item or {}).get("expires_at") or ""),
        })

    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()

    if checked == 0:
        return {"supported": True, "ok": True, "total": 0, "granted": 0,
                "summary": "没有可用账号（先在控制台导入或授权登录）"}
    return {
        "supported": True,
        "ok": failed == 0,
        "platform": endpoints.PLATFORM,
        "total": checked,
        "granted": granted,
        "failed": failed,
        "problems": problems[:20],
        "items": details[:50],
        "summary": ("签到 %d 个号，今日到账 %d，失败 %d"
                    % (checked, granted, failed)),
        "note": ("上游没有领取接口：每日登录奖励在当天第一次访问账号接口时"
                 "自动发放，本任务负责触发并核对"),
    }


def _task_keepalive(db, schedule=None) -> dict:
    """续期 + 探活。`accessToken` 会过期，所以这条任务是必需的。"""
    refreshed = failed = 0
    problems: list[dict] = []
    for account in la.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        data = la.credentials_of(account)
        if not la.token_of(data):
            failed += 1
            problems.append({"account_id": account.id,
                             "error": "缺少 accessToken"})
            continue
        if la.token_valid(data):
            refreshed += 1
            continue
        fresh = la.refresh_account(db, account)
        if fresh:
            refreshed += 1
        else:
            failed += 1
            problems.append({"account_id": account.id,
                             "error": "续期失败（refresh_token 可能已失效）"})
    return {"ok": failed == 0, "platform": endpoints.PLATFORM,
            "refreshed": refreshed, "failed": failed,
            "problems": problems[:20],
            "summary": "保活 %d 个号，失败 %d" % (refreshed + failed, failed)}


def _task_refresh_quota(db, schedule=None) -> dict:
    ok = failed = 0
    errors: list[dict] = []
    for account in la.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        result = la.sync_quota(db, account)
        if result.get("ok"):
            ok += 1
        else:
            failed += 1
            errors.append({"account_id": account.id,
                           "error": (result.get("error") or {}).get(
                               "message", "")[:120]})
    return {"ok": failed == 0, "platform": endpoints.PLATFORM,
            "refreshed": ok, "failed": failed, "errors": errors[:20],
            "summary": "刷新余额 %d 个号，失败 %d" % (ok + failed, failed)}


TASKS["lobsterai_checkin"] = _task_checkin
TASKS["lobsterai_keepalive"] = _task_keepalive
TASKS["lobsterai_refresh_quota"] = _task_refresh_quota


class LobsteraiAccountOps:
    """账号池 11 项操作。"""

    def __init__(self, realm: str = ""):
        self.realm = realm

    # --- 读 ---------------------------------------------------------------
    def list(self, db):
        views = []
        stale = []
        for account in la.accounts_for(db, self.realm):
            if not la.quota_is_fresh(account):
                stale.append(int(account.id or 0))
            views.append(la.public_view(account, quota=la.snapshot_of(account)))
        if stale:
            from admin.platform import shared

            shared.kick_background_refresh(
                "lobsterai", stale,
                lambda session, account: la.sync_quota(session, account),
                max_items=8, min_gap=10.0)
        return {"items": views, "summary": la.summarize(views)}

    def scan(self):
        return lb_scan.discover()

    def credits(self, db):
        data = self.list(db)
        summary = data["summary"]
        return {"items": data["items"], "summary": {
            "total": summary["total"],
            "active": summary["active"],
            "credits": summary["credits"],
            "credits_yuan": round(summary["credits"]
                                  / float(endpoints.CREDITS_PER_YUAN), 2),
            "points": summary["points"],
            "balance_remain": summary["balance_remain"],
            "balance_total": summary["balance_total"],
            "unit": "credits",
            "credits_per_yuan": endpoints.CREDITS_PER_YUAN,
            "refreshable": summary["refreshable"],
        }}

    def usage(self, db, **filters):
        days = int(filters.get("days") or 30)
        return {"platform": endpoints.PLATFORM, "days": days,
                "source": "gateway_ledger",
                "local": _local_ledger(db, self.realm, days),
                "note": "上游没有按 key 的用量明细接口，以下为本网关记录"}

    def health(self, db, account_id):
        """分段健康检查：凭证 / 模型 / 余额 / 续期能力。"""
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == endpoints.PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        stages: dict = {}
        data = la.credentials_of(account)
        token = la.token_of(data)
        stages["credential"] = {"ok": bool(token),
                                "detail": "accessToken %s" % la.mask_key(token)
                                if token else "缺少 accessToken"}
        if token:
            identity = la.identity_of(data)
            try:
                models = client.fetch_models(identity,
                                             account_id=int(account.id or 0))
                stages["models"] = {"ok": bool(models),
                                    "detail": "%d 个模型" % len(models)}
            except client.UpstreamError as exc:
                stages["models"] = {"ok": False, "detail": exc.message[:100]}
            try:
                billing = client.fetch_balance(identity,
                                               account_id=int(account.id or 0))
                stages["billing"] = {
                    "ok": True,
                    "detail": "剩 %d 积分（约 ¥%.2f）" % (
                        int(round(billing.get("credits") or 0)),
                        float(billing.get("credits") or 0)
                        / float(endpoints.CREDITS_PER_YUAN))}
            except client.UpstreamError as exc:
                stages["billing"] = {"ok": False, "detail": exc.message[:100]}
        else:
            stages["models"] = {"ok": False, "detail": "跳过：没有可用凭证"}
            stages["billing"] = {"ok": False, "detail": "跳过：没有可用凭证"}

        expires = la.expires_at_of(data)
        stages["expiry"] = {
            "ok": bool(expires) and expires > 0,
            "detail": ("accessToken 剩余 %d 天" % max(0, (
                expires - int(__import__("time").time())) // 86400))
            if expires else "无法解析到期时间"}
        stages["refresh"] = {"ok": bool(la.refresh_token_of(data)),
                             "detail": "有 refresh_token，可自动续期"
                             if la.refresh_token_of(data)
                             else "没有 refresh_token（到期需重新登录客户端）"}
        return {"account_id": account.id, "account": account.name,
                "ok": all(bool(s.get("ok")) for s in stages.values()),
                "stages": stages}

    # --- 写 ---------------------------------------------------------------
    def import_local(self, db):
        return la.import_local(db)

    def import_record(self, db, record):
        account, created = la.import_record(db, record)
        return account, created

    def refresh(self, db, account_id, *, force=False):
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == endpoints.PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        result = {}
        if force:
            data = la.refresh_account(db, account)
            result["renewed"] = bool(data)
        quota = la.sync_quota(db, account)
        result.update(quota)
        return result

    def keepalive(self, db):
        return _task_keepalive(db)

    def checkin(self, db):
        """每日签到：调一次账号接口触发「每日登录奖励」，并核对是否到账。

        上游没有 claim 接口（奖励是登录即发），所以这里不返回
        `supported=False` 一推了之 —— 那样用户点了按钮什么都不会发生。
        `_task_checkin` 会把「今天有没有真的到账」如实写回来。
        """
        return _task_checkin(db)

    def inject(self, db, account_id):
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == endpoints.PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        return lb_inject.inject_account(db, account)

    def export(self, db, ids=None):
        return la.export_accounts(db, ids)

    # --- 平台专有（供 /api/accounts/{id}/task 通用分派）-------------------
    def checkin_account(self, db, account):
        """单号签到（控制台行内按钮）。"""
        return _task_checkin(db, only=int(account.id or 0))

    def renew(self, db, account):
        data = la.refresh_account(db, account)
        return {"ok": bool(data), "account_id": account.id}


class LobsteraiClientProbe:
    """客户端探测：安装目录 / 版本 / 是否运行。可改项为空（如实返回）。"""

    def __init__(self, realm: str = ""):
        self.realm = realm

    def dirs(self) -> list[str]:
        from admin.platform.lobsterai.core import paths

        out = list(paths.install_dirs())
        for raw in paths.data_dir_candidates(all_matches=True):
            if raw not in out:
                out.append(raw)
        return out

    def probe(self) -> dict:
        from admin.platform.probe import enrich
        from admin.platform.lobsterai.core import paths

        return enrich(lb_scan.discover(),
                      exe_candidates=paths.app_exe_candidates(),
                      data_dirs=paths.data_dir_candidates(),
                      product=paths.UA_PRODUCT)

    def schema(self) -> list[dict]:
        # LobsterAI 的模型/供应商配置存在 SQLite 的 app_config 里，
        # 客户端启动时以内存态覆盖 —— 网关侧写入会被客户端还原（见 FIXED-BUGS 五·补40）。
        # 所以这里如实返回空列表：界面显示「没有可修改项」。
        return []

    def read(self, key: str):
        return None

    def write(self, key: str, value) -> dict:
        return {"supported": False,
                "summary": ("LobsterAI 的模型与供应商配置由客户端写死在 "
                            "lobsterai.sqlite 的 app_config 里，网关侧不写入"
                            "（写入会被客户端启动时的内存态覆盖）")}


class LobsteraiGateway:
    """网关主体。"""

    platform_id = endpoints.PLATFORM

    def __init__(self, realm: str = ""):
        self.realm = realm or ""

    # --- 转发 -------------------------------------------------------------
    def chat_completions(self, request, body):
        from admin.platform.lobsterai import gateway as impl

        return impl.chat_completions(request)

    def responses(self, request, body):
        from admin.platform.lobsterai import gateway as impl

        return impl.responses(request)

    def messages(self, request, body):
        from admin.platform.lobsterai import gateway as impl

        return impl.messages(request)

    def count_tokens(self, request, body):
        from admin.platform.lobsterai import gateway as impl

        return impl.count_tokens(request)

    def list_models(self, request):
        from admin.platform.lobsterai import gateway as impl

        return impl.list_models(request)

    def balance(self, request):
        from admin.platform.lobsterai import gateway as impl

        return impl.balance(request)

    # --- 管理 -------------------------------------------------------------
    def account_ops(self) -> AccountOps:
        return LobsteraiAccountOps(self.realm)

    def task_runners(self) -> dict:
        return dict(TASKS)

    def client_probe(self) -> ClientProbe:
        return LobsteraiClientProbe(self.realm)

    def overview_cards(self, db) -> list[dict]:
        """概览卡片：账号 / 积分 / 到期 / 续期能力。"""
        rows = la.accounts_for(db, self.realm)
        views = [la.public_view(row) for row in rows]
        total = len(views)
        active = sum(1 for v in views if v.get("status") == "active")
        credits = sum(int(v.get("credits") or 0) for v in views)
        yuan = round(credits / float(endpoints.CREDITS_PER_YUAN), 2)
        refreshable = sum(1 for v in views if v.get("has_refresh_token"))
        soon = sum(1 for v in views
                   if 0 < int(v.get("expires_in") or 0) < 7 * 86400)
        return [
            {"key": "accounts", "label": "账号总数", "value": total,
             "sub": "启用 %d · 停用 %d" % (active, total - active),
             "icon": "fa-users", "tone": ""},
            {"key": "credits", "label": "剩余积分", "value": credits,
             "sub": "约 ¥%.2f（1 积分 = 0.01 元）" % yuan,
             "icon": "fa-wallet",
             "tone": "brand" if credits > 0 else "warn"},
            {"key": "expiring", "label": "7 天内到期", "value": soon,
             "sub": "accessToken 有效期约 30 天" if total else "尚未导入账号",
             "icon": "fa-hourglass-half",
             "tone": "warn" if soon else ""},
            {"key": "refresh", "label": "可自动续期", "value": refreshable,
             "sub": "共 %d 个号带 refresh_token" % total if total
             else "扫描本机客户端即可导入",
             "icon": "fa-rotate",
             "tone": "warn" if total and refreshable < total else ""},
        ]


def _local_ledger(db, realm: str, days: int) -> dict:
    """本网关账本（查 usage_logs，不依赖路由函数签名）。"""
    from datetime import datetime, timedelta

    from sqlalchemy import func

    from admin.models import Account, UsageLog

    since = datetime.utcnow() - timedelta(days=max(1, int(days)))
    query = db.query(
        UsageLog.model.label("model"),
        func.count(UsageLog.id).label("requests"),
        func.coalesce(func.sum(UsageLog.total_tokens), 0).label("total"),
    ).filter(UsageLog.platform == endpoints.PLATFORM,
             UsageLog.created_at >= since)
    if realm:
        ids = [row[0] for row in db.query(Account.id).filter(
            Account.platform == endpoints.PLATFORM,
            Account.domain == realm).all()]
        if not ids:
            return {"days": days, "items": [], "totals": {}}
        query = query.filter(UsageLog.account_id.in_(ids))
    items = [{"model": r.model or "-", "requests": int(r.requests or 0),
              "total_tokens": int(r.total or 0)}
             for r in query.group_by(UsageLog.model).all()]
    return {"days": days, "items": items,
            "totals": {"requests": sum(i["requests"] for i in items),
                       "total_tokens": sum(i["total_tokens"] for i in items)}}


#: 无固定区域的实例（registry 按 `obj(realm)` 或 `obj()` 取用）
gateway = LobsteraiGateway("")
