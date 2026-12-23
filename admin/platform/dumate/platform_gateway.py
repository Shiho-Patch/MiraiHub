"""DuMate Gateway 契约实现：账号池 12 项 + 定时任务 + 探测 + 概览卡片。

## 三个必须照做的点（漏了就过不了 `tests/test_gateway_contract.py`）

1. `platform_id` **类属性**必须声明 —— 它是 Protocol 的一部分，
   缺了 `isinstance(gw, Gateway)` 直接判 False，而错误信息只说「不满足协议」
2. 方法签名与 `admin/platform/gateway.py` 的 Protocol 一致
3. `install()` 幂等（重复调用安静返回）

## 列表接口不许同步打上游

额度是**展示数据**。`list()` 只读 `credits_snapshot` 立刻返回，过期号交给
`shared.kick_background_refresh()` 在后台刷（单飞 + 限频 + 绝不冒泡）。
在请求线程里对每个号串行拉一次上游额度，号一多就是「点一下账号池，先转两秒」。

## 本机扫描如实返回不支持

DuMate 的登录态只存在于浏览器 cookie 里，本机**没有明文 cookie 目录**
（桌面客户端的凭证在原生层加密）。所以 `scan()` / `import_local()` 明确回
`{"supported": False, "reason": ...}` —— 伪造一个「扫到了」比什么都不做更糟。
"""
from __future__ import annotations

import json
import logging

from admin.platform.gateway import AccountOps, ClientProbe, Gateway
from admin.platform.dumate.core import catalog, client, endpoints
from admin.platform.dumate.services import accounts as dm_accounts
from admin.platform.dumate.services import checkin as dm_checkin

logger = logging.getLogger("admin.platform.dumate.platform_gateway")

PLATFORM = endpoints.PLATFORM

#: 本机扫描不支持的固定说明（三处返回同一个口径，前端不会显示三种说法）
SCAN_UNSUPPORTED = {
    "supported": False,
    "platform": PLATFORM,
    "reason": "DuMate 的登录态只存在于浏览器 cookie，本机没有明文 cookie 目录",
    "hint": ("在浏览器登录 https://www.dumate.cn 后，从 DevTools → Network → "
             "任意 /api/dumate/* 请求里复制整行 Cookie（需含 BDUSS 与 "
             "bce-long-term-sessionid），再到「导入凭证」粘贴。"),
}


# ---------------------------------------------------------------------------
# 定时任务
# ---------------------------------------------------------------------------
def _task_keepalive(db, schedule=None) -> dict:
    """保活：逐个号换一次 token（顺带证明 cookie 还活着）。"""
    del schedule
    refreshed = failed = 0
    problems: list[dict] = []
    for account in dm_accounts.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        try:
            dm_accounts.ensure_token(db, account, force=True)
            refreshed += 1
        except client.UpstreamError as exc:
            failed += 1
            problems.append({"account_id": account.id,
                             "account": account.name,
                             "error": exc.message[:160]})
    return {"ok": failed == 0, "platform": PLATFORM,
            "refreshed": refreshed, "failed": failed,
            "problems": problems[:20],
            "summary": "保活 %d 个号，失败 %d" % (refreshed + failed, failed)}


def _task_refresh_quota(db, schedule=None) -> dict:
    """刷新额度写回列（账号池显示真实积分余额）。"""
    del schedule
    ok = failed = 0
    errors: list[dict] = []
    for account in dm_accounts.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        result = dm_accounts.sync_quota(db, account)
        if result.get("ok"):
            ok += 1
        else:
            failed += 1
            errors.append({"account_id": account.id,
                           "error": str(result.get("error") or "")[:160]})
    return {"ok": failed == 0, "platform": PLATFORM,
            "refreshed": ok, "failed": failed, "errors": errors[:20],
            "summary": "刷新额度 %d 个号，失败 %d" % (ok + failed, failed)}


def _task_reconcile(db, schedule=None) -> dict:
    """积分对账：把上游真实扣费补回 `usage_logs.credits`（每 30 分钟一轮）。

    上游 `/points/records/usage` 只给金额不给模型名，本地日志有模型没金额，
    两边按「同账号 + 时间差 ≤120s」配对。回看 6 小时足够覆盖调度间隔。
    """
    del schedule
    from admin.platform.dumate.services import billing

    matched = filled = failed = 0
    errors: list[dict] = []
    for account in dm_accounts.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        try:
            result = billing.reconcile(db, account, hours=6)
        except Exception as exc:  # noqa: BLE001 - 单号失败不影响其它号
            failed += 1
            errors.append({"account_id": account.id,
                           "error": "%s: %s" % (type(exc).__name__, str(exc)[:140])})
            continue
        matched += int(result.get("matched") or 0)
        filled += float(result.get("points_filled") or 0)
    return {"ok": failed == 0, "platform": PLATFORM,
            "matched": matched, "points_filled": round(filled, 2),
            "failed": failed, "errors": errors[:20],
            "summary": "积分对账：配对 %d 条，补 %.2f 分，失败 %d"
                       % (matched, filled, failed)}


#: 任务名 → 执行函数（admin 的调度器只认这张表，不认识具体任务语义）
TASKS = {
    "dumate_checkin": dm_checkin.run_daily_checkin,
    "dumate_keepalive": _task_keepalive,
    "dumate_refresh_quota": _task_refresh_quota,
    # 积分对账：上游只给「扣了多少分」、不给模型名，靠这个任务把真实扣费
    # 补回本地 usage_logs（否则日志里「积分」列永远是空的）。
    "dumate_reconcile": _task_reconcile,
}


# ---------------------------------------------------------------------------
# 账号池
# ---------------------------------------------------------------------------
class DumateAccountOps:
    """账号池 12 项操作（`AccountOps` 的 11 项 + 本平台的 `checkin_account`）。"""

    def __init__(self, realm: str = ""):
        self.realm = realm

    # ---- 读 ----
    def list(self, db, *, page: int | None = None, page_size: int = 50,
             search: str = "", status: str = "", sort: str = "id_desc",
             min_credits=None, max_credits=None):
        """账号列表（**只读 DB 快照**，过期号丢后台刷）。"""
        from admin.models import Account
        from admin.platform.shared import (account_order, apply_account_filters,
                                          summarize_accounts_sql)

        query = apply_account_filters(
            db.query(Account).filter(Account.platform == PLATFORM), Account,
            search=search, status=status, min_credits=min_credits,
            max_credits=max_credits)
        query = account_order(query, Account, sort)
        paginated = page is not None
        if paginated:
            from sqlalchemy import func as _func

            total = int(query.with_entities(
                _func.count(Account.id)).scalar() or 0)
            rows = query.offset((max(1, page) - 1) * page_size).limit(
                page_size).all()
        else:
            rows = query.all()

        views = []
        stale: list[int] = []
        for account in rows:
            snap = dm_accounts.snapshot_of(account)
            views.append(dm_accounts.public_view(account, usage=snap))
            if not dm_accounts.quota_is_fresh(account):
                stale.append(int(account.id or 0))
        if stale:
            from admin.platform import shared

            shared.kick_background_refresh(
                PLATFORM, stale, self._refresh_one, max_items=8, min_gap=10.0)

        if not paginated:
            return {"items": views, "summary": dm_accounts.summarize(views)}
        agg = apply_account_filters(
            db.query(Account).filter(Account.platform == PLATFORM), Account,
            search=search, status="", min_credits=min_credits,
            max_credits=max_credits)
        return {"items": views,
                "summary": summarize_accounts_sql(agg, Account),
                "paginated": True, "total": total,
                "page": max(1, page), "page_size": page_size}

    @staticmethod
    def _refresh_one(session, account) -> None:
        """后台刷新单个号的额度快照（`kick_background_refresh` 回调）。"""
        dm_accounts.sync_quota(session, account)

    def scan(self):
        return dict(SCAN_UNSUPPORTED)

    def import_local(self, db):
        """本机导入：**如实不支持**（没有明文 cookie 目录，不伪造成功）。"""
        del db
        return {"ok": False, "imported": 0, "scanned": 0,
                "reason": "no_local_cookie",
                "supported": False,
                "hint": SCAN_UNSUPPORTED["hint"]}

    def import_record(self, db, record):
        """导入单条记录。返回 `(账号, 是否新建)`。

        支持三种输入：`{cookies: {...}}`、`{cookie: "BDUSS=...; ..."}`、
        以及带 `text` 的批量形态（交给 `import_batch`）。
        """
        if isinstance(record, dict) and record.get("text") and not record.get(
                "cookies") and not record.get("cookie"):
            result = dm_accounts.import_batch(db, record["text"])
            account = None
            if result.get("added") or result.get("updated"):
                account = dm_accounts.select(db)
            return account, bool(result.get("added"))
        return dm_accounts.import_record(db, record)

    # ---- 写 ----
    def refresh(self, db, account_id, *, force=False):
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        if force:
            # 强制刷新时先丢掉 token 缓存：否则会拿一个「本地没过期、
            # 上游已经死掉」的旧 token 再撞一次 401
            dm_accounts.forget_token(account.id)
        result = dm_accounts.sync_quota(db, account)
        if not result.get("ok"):
            return result
        return {"ok": True, "balance_remain": result.get("remain"),
                "balance_total": result.get("total"),
                "used": result.get("used"),
                "unit": "points",
                "is_subscribed": result.get("is_subscribed")}

    def keepalive(self, db):
        return _task_keepalive(db)

    def checkin(self, db):
        """全池签到（平台卡片 / 定时任务入口）。"""
        return dm_checkin.run_daily_checkin(db, None, self.realm)

    def credits(self, db):
        """额度总览。积分口径：`totalPoints - usedPoints`。"""
        items = []
        for account in dm_accounts.accounts_for(db):
            snap = dm_accounts.snapshot_of(account)
            items.append({
                "id": account.id,
                "name": account.name,
                "unit": "points",
                "remain": snap.get("remain"),
                "total": snap.get("total"),
                "used": snap.get("used"),
                "is_subscribed": snap.get("is_subscribed"),
                "throttled": snap.get("throttled"),
                "subscription": snap.get("subscription") or [],
                "balance_remain": int(account.balance_remain or 0),
                "balance_total": int(account.balance_total or 0),
                "expires_at": account.credits_expire_at.isoformat()
                if getattr(account, "credits_expire_at", None) else None,
            })
        return {
            "items": items,
            "unit": "points",
            "summary": {
                "total": len(items),
                "active": sum(1 for row in dm_accounts.accounts_for(db)
                              if (getattr(row, "status", "") or "") == "active"),
                "points_remain": sum(int(row["balance_remain"]) for row in items),
                "points_total": sum(int(row["balance_total"]) for row in items),
            },
            "account_ops": "points",
        }

    def usage(self, db, **filters):
        """用量：上游流水 + 本网关账本。

        上游 `points/records/usage` **必须带 `startAt`/`endAt`（Unix 秒）**，
        缺了回 `参数错误:StartAt`。所以这里按 `days` 自己算窗口。
        """
        import time as _time

        days = int(filters.get("days") or 30)
        end_at = int(_time.time())
        start_at = end_at - max(1, days) * 86400
        upstream: list[dict] = []
        problems: list[dict] = []
        for account in dm_accounts.accounts_for(db):
            data = dm_accounts.credentials_of(account)
            cookie = dm_accounts.cookie_header(data)
            if not cookie:
                continue
            try:
                records = client.fetch_records(
                    cookie, start_at, end_at,
                    csrf=dm_accounts.csrf_of(data), page=1, limit=50)
            except client.UpstreamError as exc:
                problems.append({"account_id": account.id,
                                 "error": exc.message[:120]})
                continue
            upstream.append({
                "account_id": account.id,
                "account": account.name,
                "consumed": records.get("consumed"),
                "total_count": records.get("total_count"),
                "items": records.get("items")[:50],
            })
        return {"platform": PLATFORM, "days": days,
                "window": {"start_at": start_at, "end_at": end_at},
                "source": "upstream_points_records + gateway_ledger",
                "total": len(upstream), "upstream": upstream,
                "problems": problems[:20],
                "local": _local_ledger(db, days),
                "note": "上游 `consumedPoints` 是窗口内总扣费（单位积分）；"
                        "本地账本按 token 聚合，两边口径不同，不要直接相加。"}

    def health(self, db, account_id):
        """分段健康检查：credential / token / quota / models / chat。"""
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        data = dm_accounts.credentials_of(account)
        stages: dict = {}

        cookie = dm_accounts.cookie_header(data)
        stages["credential"] = {
            "ok": bool(cookie),
            "detail": "%d 个 cookie 键（BDUSS %s）" % (
                len(dm_accounts.cookies_of(data)),
                "有" if dm_accounts.cookies_of(data).get("BDUSS") else "缺"),
        }
        token = dm_accounts.token_of(data)
        stages["token"] = {
            "ok": bool(token),
            "detail": ("%s…（%d 位）" % (token[:6], len(token))
                       if token else "尚未换取（首个请求时自动换）"),
        }
        # 换票（真正验证 cookie 还活着）
        try:
            data = dm_accounts.ensure_token(db, account)
            stages["token"]["ok"] = True
            stages["token"]["detail"] = "token %s…（有效期至 %s）" % (
                dm_accounts.token_of(data)[:6],
                dm_accounts.expires_of(data) or "未知")
        except client.UpstreamError as exc:
            stages["token"] = {"ok": False, "detail": exc.message[:120]}

        # 额度
        try:
            quota = client.fetch_quota(
                dm_accounts.cookie_header(data), csrf=dm_accounts.csrf_of(data),
                device_id=dm_accounts.device_of(data))
            remain = quota.get("remain")
            stages["quota"] = {
                "ok": remain is None or float(remain) > 0,
                "detail": "余额 %s / 共 %s %s" % (
                    remain, quota.get("total"), "积分"),
            }
        except client.UpstreamError as exc:
            stages["quota"] = {"ok": False, "detail": exc.message[:120]}

        # 模型目录（上游真清单）
        try:
            raw = client.fetch_models(dm_accounts.token_of(data))
            rows = catalog.upstream_models_payload(raw)
            stages["models"] = {"ok": bool(rows),
                                "detail": "%d 个模型" % len(rows)}
        except client.UpstreamError as exc:
            stages["models"] = {"ok": False, "detail": exc.message[:120]}

        # 对话链路：用最小请求探一次（只读，不产生正文）
        try:
            if not dm_accounts.token_of(data):
                raise client.UpstreamError("没有 token", status=401, kind="auth")
            stages["chat"] = {"ok": True,
                              "detail": "请求头与端点已就绪（未发送真实对话）"}
        except client.UpstreamError as exc:
            stages["chat"] = {"ok": False, "detail": exc.message[:120]}

        return {"account_id": account.id, "account": account.name,
                "ok": all(bool(stage.get("ok")) for stage in stages.values()),
                "stages": stages}

    def inject(self, db, account_id):
        """把 cookie 写回客户端 —— **本平台不做**（桌面端凭证在原生层加密）。"""
        del db, account_id
        return {"supported": False,
                "summary": "DuMate 的登录态由浏览器与桌面客户端各自持有，"
                           "本网关只做转发，不回写客户端。"}

    def export(self, db, ids=None):
        """导出（默认脱敏；`reveal` 由路由层按二次确认传进来）。"""
        return dm_accounts.export_accounts(db, ids)

    # ---- 平台专有 ----
    def checkin_account(self, db, account):
        return dm_checkin.checkin_account(db, account)


# ---------------------------------------------------------------------------
# 客户端探测
# ---------------------------------------------------------------------------
class DumateClientProbe:
    """客户端探测：本机没有可读的 DuMate 私有配置，如实返回。"""

    def __init__(self, realm: str = ""):
        self.realm = realm

    def dirs(self) -> list[str]:
        """安装/数据目录候选（存在才返回）。

        只查桌面客户端的**默认安装位**，不递归扫盘 —— 扫描本机登录态这件事
        本平台做不到（凭证在原生层加密），所以这里只回答「装在哪」。
        """
        import os

        candidates = [
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "DuMate"),
            os.path.join(os.environ.get("APPDATA", ""), "qianfan-desktop-app"),
            os.path.join(os.environ.get("PROGRAMFILES", ""), "DuMate"),
            os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), "DuMate"),
        ]
        return [path for path in candidates if path and os.path.isdir(path)]

    def probe(self) -> dict:
        dirs = self.dirs()
        return {
            "platform": PLATFORM,
            "installed": bool(dirs),
            "dirs": dirs,
            "scan_supported": False,
            "reason": SCAN_UNSUPPORTED["reason"],
            "hint": SCAN_UNSUPPORTED["hint"],
            "auth_mode": "import-only",
            "upstream": {
                "web": endpoints.web_base(),
                "gateway": endpoints.gateway_base(),
                "chat_path": endpoints.CHAT_PATH,
            },
        }

    def schema(self) -> list[dict]:
        """可改项：本平台没有（客户端配置由客户端自管，改了会与登录态打架）。"""
        return []

    def read(self, key: str):
        del key
        return None

    def write(self, key: str, value) -> dict:
        del key, value
        return {"supported": False,
                "summary": "DuMate 客户端参数由客户端自管，网关侧只读。"}


# ---------------------------------------------------------------------------
# 网关主体
# ---------------------------------------------------------------------------
class DumateGateway:
    """网关主体。"""

    #: Protocol 要求（缺了 `isinstance(gw, Gateway)` 判 False）
    platform_id = PLATFORM

    def __init__(self, realm: str = ""):
        self.realm = realm or ""

    # ---- 转发（全部委托给 gateway.py，热路径不在这里）----
    def chat_completions(self, request, body):
        from admin.platform.dumate import gateway as impl

        return impl.chat_completions(request)

    def responses(self, request, body):
        from admin.platform.dumate import gateway as impl

        return impl.responses(request)

    def messages(self, request, body):
        from admin.platform.dumate import gateway as impl

        return impl.messages(request)

    def count_tokens(self, request, body):
        from admin.platform.dumate import gateway as impl

        return impl.count_tokens(request)

    # ---- 目录 ----
    def list_models(self, request):
        """管理端「同步模型」用 —— **只返回上游真清单**。

        以前这里转发到 `gateway.list_models`（上游 + 内置合并），于是首次
        同步会把 33 条内置候选全部写成 `platform=dumate` 的模型行：界面里
        因此出现 `gpt-6-2-astra`、`gpt-6-sol` 这些**上游根本没有**的名字
        （2026-12-23 用户实测调用直接 404 `model does not exist`）。
        """
        from admin.platform.dumate import gateway as impl

        return impl.upstream_models(request)

    def balance(self, request):
        from admin.platform.dumate import gateway as impl

        return impl.balance(request)

    # ---- 契约 ----
    def account_ops(self) -> AccountOps:
        return DumateAccountOps(self.realm)

    def task_runners(self) -> dict:
        return dict(TASKS)

    def client_probe(self) -> ClientProbe:
        return DumateClientProbe(self.realm)

    # ---- 凭证有效期 ----
    def credential_expiry(self, auth_json) -> dict:
        """DuMate 的凭证是 **cookie**，没有可续期的 refresh token。

        所以 `renewable` 恒为 False：cookie 一死只能重新登录百度账号。

        **不要再拿网关 token 的 `expires_at` 当凭证有效期**（2026-12-23 用户
        反馈「令牌 0 天」）：那个 1 小时的票是「换票缓存的寿命」，和账号能活多久
        无关，显示成 0 天会让人以为账号马上过期。cookie 会话的真实寿命由
        百度决定（`BDUSS` 是会话 cookie，BCE 的 `bce-login-expire-time` 只有
        30 分钟，是控制台会话不是账号），拿不到就如实报「未知」。
        """
        from admin.platform import shared

        data = shared.parse_auth_json(auth_json)
        if not data:
            return shared.credential_window()
        # 只有显式导入过 `session_expires_at` 才报到期，其余一律「未知」。
        expires = shared.seconds_from(data.get("session_expires_at"))
        return shared.credential_window(
            expires_at=expires, refresh_expires_at=None, has_refresh=False)

    def renewal_guard_days(self) -> int:
        # cookie 不会自己续期，提前 7 天提示「该重新登录了」没有意义 —— 
        # 用 0 表示不参与续期提醒，面板不会挂一个永远点不动的按钮。
        return 0

    # ---- 概览卡片 ----
    def overview_cards(self, db) -> list[dict]:
        rows = dm_accounts.accounts_for(db)
        total = len(rows)
        active = sum(1 for row in rows
                     if (getattr(row, "status", "") or "") == "active")
        remain = 0
        cap = 0
        subscribed = 0
        for account in rows:
            snap = dm_accounts.snapshot_of(account)
            try:
                remain += int(float(snap.get("remain") or 0))
            except (TypeError, ValueError):
                pass
            try:
                cap += int(float(snap.get("total") or 0))
            except (TypeError, ValueError):
                pass
            if snap.get("is_subscribed"):
                subscribed += 1
        return [
            {"key": "accounts", "label": "账号总数", "value": total,
             "sub": "启用 %d · 停用 %d" % (active, total - active),
             "icon": "fa-users", "tone": ""},
            {"key": "points", "label": "可用积分", "value": remain,
             "sub": "总额度 %s 积分" % cap if cap else "尚未同步额度",
             "icon": "fa-wallet",
             "tone": "warn" if total and remain <= 0 else "brand"},
            {"key": "subscribe", "label": "订阅账号", "value": subscribed,
             "sub": "共 %d 个号" % total if total else "尚未导入账号",
             "icon": "fa-crown",
             "tone": "brand" if subscribed else ""},
            {"key": "mode", "label": "接入方式",
             "value": "%d 个模型" % len(catalog.models()),
             "sub": "网页 cookie → Bearer；OpenAI 直通 + 三协议互转",
             "icon": "fa-network-wired", "tone": ""},
        ]


def _local_ledger(db, days: int) -> dict:
    """本网关账本（直接查 usage_logs，不依赖路由函数签名）。"""
    from datetime import datetime, timedelta

    from sqlalchemy import func

    from admin.models import UsageLog

    since = datetime.utcnow() - timedelta(days=max(1, int(days)))
    query = (db.query(
        UsageLog.model.label("model"),
        func.count(UsageLog.id).label("requests"),
        func.coalesce(func.sum(UsageLog.prompt_tokens), 0).label("prompt"),
        func.coalesce(func.sum(UsageLog.completion_tokens), 0).label("completion"),
        func.coalesce(func.sum(UsageLog.total_tokens), 0).label("total"),
    ).filter(UsageLog.platform == PLATFORM, UsageLog.created_at >= since))
    items = [{"model": row.model or "—", "requests": int(row.requests or 0),
              "prompt_tokens": int(row.prompt or 0),
              "completion_tokens": int(row.completion or 0),
              "total_tokens": int(row.total or 0)}
             for row in query.group_by(UsageLog.model).all()]
    items.sort(key=lambda entry: entry["total_tokens"], reverse=True)
    return {"days": days, "items": items,
            "totals": {"requests": sum(i["requests"] for i in items),
                       "total_tokens": sum(i["total_tokens"] for i in items)}}


#: 单区实例（registry 按 `obj()` 或 `obj(realm)` 取用）
gateway = DumateGateway("")


# ---------------------------------------------------------------------------
# 自检（导入期不跑；`python -m` 或测试里显式调用）
# ---------------------------------------------------------------------------
def contract_report() -> dict:
    """返回契约自检结果（供排障，不抛异常）。"""
    instance = DumateGateway("")
    required = ("list", "scan", "import_local", "import_record", "refresh",
                "keepalive", "checkin", "credits", "usage", "health", "inject",
                "export")
    ops = instance.account_ops()
    missing = [name for name in required if not callable(
        getattr(ops, name, None))]
    try:
        catalog_count = len(catalog.models())
    except Exception:  # noqa: BLE001
        catalog_count = 0
    return {
        "platform_id": instance.platform_id,
        "gateway": isinstance(instance, Gateway),
        "account_ops": isinstance(ops, AccountOps),
        "client_probe": isinstance(instance.client_probe(), ClientProbe),
        "missing_account_ops": missing,
        "tasks": sorted(instance.task_runners()),
        "catalog_models": catalog_count,
        "catalog_meta": catalog.catalog_meta(),
        "scan_supported": False,
        "json_ok": bool(json.dumps(instance.overview_cards.__doc__ or "")),
    }
