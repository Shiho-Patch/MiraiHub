"""千问办公 Gateway 契约实现：账号池 11 项 + 任务 + 探测 + 概览卡片。

## 这个平台有哪几件事「确实不适用」

契约要求 11 项操作**都能被调用**（缺方法无法和「忘了实现」区分开），所以：

| 能力 | 结论 | 依据 |
|---|---|---|
| `scan` / `import_local` | **不支持** | 上游没有本机客户端明文凭证，登录态在客户端进程内存里 |
| `checkin` | **没有签到协议** | 千问办公不做签到，额度只有三池钱包 |
| `inject` | **不做注入** | 凭证由上游 device flow 签发，没有可写回的客户端文件 |

三者都返回 `{"supported": False, "reason": ...}` 或明确报错，**绝不伪造成功**
—— 假的成功比明确的「不支持」更糟。
"""
from __future__ import annotations

import json
import logging

from admin.platform.gateway import AccountOps, ClientProbe, Gateway
from admin.platform.qwenwork.core import client
from admin.platform.qwenwork.services import accounts as qwen_accounts
from admin.platform.qwenwork.services import chat as qwen_chat

logger = logging.getLogger("admin.platform.qwenwork.platform_gateway")

PLATFORM = qwen_accounts.PLATFORM


def _apply_usage(account, credits: dict) -> bool:
    """把额度写回统一列（与 `sync_quota` 同口径）。返回是否真的写了。

    `balance_remain` 只放 **monthly + longterm**（对外口径）：daily 自
    2026-11-01 起上游停发、恒 0，混进来只会让「剩余额度」看着像少了一截。

    `unverified`（钱包全 0 且交叉验证读失败）时**不写**：读不到 ≠ 0，
    写 0 会让这个号被选号逻辑当成额度耗尽摘出池子（见 services/accounts.py
    的 `_bad_read_result`）。
    """
    from datetime import datetime

    if credits.get("unverified"):
        logger.warning("千问办公账号 %s 额度读数无法交叉验证：保留已知余额，不写 0",
                       getattr(account, "id", "?"))
        return False
    remaining = float(credits.get("remaining") or 0)
    total = float(credits.get("total") or 0)
    account.balance_remain = int(round(remaining))
    account.balance_total = int(round(total))
    account.credits_synced_at = datetime.utcnow()
    account.last_sync_at = datetime.utcnow()
    account.credits_snapshot = json.dumps(credits, ensure_ascii=False)[:20000]
    return True


class QwenworkAccountOps:
    """账号池 11 项操作。"""

    # ---- 列表 ----
    def list(self, db, *, page: int | None = None, page_size: int = 50,
             search: str = "", status: str = "", sort: str = "id_desc",
             min_credits=None, max_credits=None):
        """账号列表（读 DB 快照，过期账号交给后台刷）。

        为什么不在这里同步拉上游：列表是高频读（每次切平台、每次刷页面），
        逐个账号拉一次钱包接口会让接口变成「等上游」。额度是展示数据，
        不该挡住整页渲染。过期账号记下来丢给 `kick_background_refresh`。
        """
        from admin.models import Account
        from admin.platform.shared import (apply_account_filters, account_order,
                                           summarize_accounts_sql)

        def _base_query():
            return db.query(Account).filter(Account.platform == PLATFORM)

        query = apply_account_filters(
            _base_query(), Account, search=search, status=status,
            min_credits=min_credits, max_credits=max_credits)
        query = account_order(query, Account, sort)
        paginated = page is not None
        if paginated:
            from sqlalchemy import func as _func

            total = int(query.with_entities(
                _func.count(Account.id)).scalar() or 0)
            rows = (query.offset((max(1, page) - 1) * page_size)
                    .limit(page_size).all())
        else:
            rows = query.all()

        views = [qwen_accounts.public_view(account) for account in rows]
        stale_ids = [int(account.id or 0) for account in rows
                     if not qwen_accounts.quota_is_fresh(account)]
        if stale_ids:
            from admin.platform import shared

            shared.kick_background_refresh(
                PLATFORM, stale_ids, self._refresh_usage, max_items=8,
                min_gap=10.0)
        if not paginated:
            return {"items": views, "summary": qwen_accounts.summarize(views)}
        # tab 计数不吃状态筛选
        agg_query = apply_account_filters(
            _base_query(), Account, search=search, status="",
            min_credits=min_credits, max_credits=max_credits)
        return {"items": views,
                "summary": summarize_accounts_sql(agg_query, Account),
                "paginated": True, "total": total,
                "page": max(1, page), "page_size": page_size}

    @staticmethod
    def _refresh_usage(session, account) -> None:
        """后台刷新单个账号的额度快照（由 `kick_background_refresh` 调用）。"""
        qwen_accounts.sync_quota(session, account)

    # ---- 扫描本机 ----
    def scan(self):
        """上游没有本机客户端明文凭证 → 如实返回不支持。

        千问办公的登录态在客户端进程内存里，磁盘上不留可读的 token；
        本机扫描只能看到「装了客户端」，拿不到凭证 —— 所以这条路是死路，
        收票只能走设备授权。
        """
        return {
            "supported": False,
            "items": [],
            "data_dirs": [],
            "reason": "no_local_credential",
            "hint": ("千问办公的登录态在客户端进程内存里，磁盘上没有可读的 token。"
                     "请在控制台点「授权登录」（设备码），凭证由服务端轮询取回。"),
        }

    # ---- 导入 ----
    def import_local(self, db):
        """本机导入：明确报错并指向设备授权，不假装成功。"""
        raise ValueError(
            "千问办公不支持本机导入：上游没有本机明文凭证。"
            "请改用设备授权登录（POST /api/qwenwork/auth/start），"
            "或粘贴 device flow 返回的 token JSON。")

    def import_record(self, db, record):
        if not isinstance(record, dict):
            raise ValueError("凭证必须是对象")
        return qwen_accounts.import_record(db, record)

    # ---- 刷新 ----
    def refresh(self, db, account_id, *, force=False):
        account = qwen_accounts.get_account(db, account_id)
        if account is None:
            raise ValueError("账号不存在")
        if force:
            # force 的语义是「立刻重新拉一遍」，不是「强制刷 token」——
            # 强制刷 token 会把一个还没到期的好号白白轮换掉 RT。
            account.credits_synced_at = None
        result = qwen_accounts.sync_quota(db, account)
        if not result.get("ok"):
            # 透传 kind / need_login / retryable：上层靠它区分
            # 「稍后再刷」与「这个号要重新授权」
            message = str(result.get("message") or result.get("error") or "额度刷新失败")
            out = {"ok": False, "error": message, "message": message}
            for key in ("kind", "status", "code", "need_login", "retryable", "detail"):
                if key in result:
                    out[key] = result[key]
            out.setdefault("need_login", False)
            out.setdefault("retryable", False)
            return out
        return {"ok": True, "balance_remain": result["remain"],
                "balance_total": result["total"],
                "paid": result.get("paid"),
                "pools": result.get("pools"),
                "misread": result.get("misread"),
                "reset_at": result.get("reset_at")}

    # ---- 保活 ----
    def keepalive(self, db):
        """批量续期：临期账号提前换 token。

        千问办公的 RT **只在 access 有效期内可用**（recon §3.4），所以保活不是
        「续命优化」而是**必需项**：无流量窗口跨过 access 过期点，整个号就报废
        需要人工重登。keepalive 会按 `REFRESH_AHEAD_S`（24h）提前刷新。
        """
        ok = 0
        failed = []
        for account in qwen_accounts.accounts_for(db):
            if (getattr(account, "status", "") or "") != "active":
                continue
            try:
                qwen_accounts.ensure_token(db, account)
                ok += 1
            except client.UpstreamError as exc:
                failed.append({"account_id": account.id, "account": account.name,
                               "error": exc.message[:160],
                               "need_login": exc.kind == "auth"})
        return {"ok": not failed, "refreshed": ok, "failed": failed}

    def refresh_quota_all(self, db):
        """批量刷额度（定时任务用；单号失败不阻断其余）。"""
        ok = 0
        failed = []
        for account in qwen_accounts.accounts_for(db):
            result = qwen_accounts.sync_quota(db, account)
            if result.get("ok"):
                ok += 1
            else:
                failed.append({"account_id": account.id, "account": account.name,
                               "error": str(result.get("error") or "")[:160]})
        return {"ok": not failed, "refreshed": ok, "failed": failed}

    # ---- 签到 ----
    def checkin(self, db):
        """千问办公**没有签到协议**，如实返回不支持（不伪造成功）。

        2026-12-23 实机复核（带着真实账号 token 打上游）：

            POST /api/v1/adapter/user/daily-credit-notice/claim  → 404 page not found
            POST https://daily.gateway.qwenwork.cn/…/claim       → 401 INVALID_TOKEN
                （daily 表是另一套收据体系，要网关会话 Cookie + x-csrf-token）

        客户端里能摸积分的只有「兑换码」一个手投入口（`redeem`），见
        `QwenworkAccountOps.redeem`。所以这里不给假按钮。
        """
        return {"supported": False,
                "reason": "千问办公没有签到协议（daily-credit 接口在 prod 网关是 404），"
                          "能赚积分的只有兑换码"}

    # ---- 兑换码 ----
    def redeem(self, db, account_id, code):
        """兑换积分码（手动）。成功后会顺手刷新一次额度快照。"""
        account = qwen_accounts.get_account(db, account_id)
        if account is None:
            raise ValueError("账号不存在")
        data = qwen_accounts.ensure_token(db, account)
        token = qwen_accounts.token_of(data)
        result = client.redeem_code(token, code,
                                    account_id=int(getattr(account, "id", 0) or 0))
        try:
            qwen_accounts.sync_quota(db, account)
        except Exception:  # noqa: BLE001 - 兑换成功但刷额度失败，不影响本次结果
            logger.debug("兑换后刷新额度失败", exc_info=True)
        return {"ok": True, "result": result}

    # ---- 每日免费积分（定时任务；上游没有就自动停手）----
    def claim_daily(self, db, *, force: bool = False):
        """每账号每天最多领一次；遇到「环境没有这个接口（404）」就记下来不再打。

        参考实现的取舍（`qwenwork2api/server.mjs::claimAccount`）：每小时试一次，
        `404 page not found` 说明这套环境没有领取入口 —— 那不是账号失败，
        别每小时白打一次上游，也别在面板上显示「登录已失效」。
        """
        today = time.strftime("%Y-%m-%d")
        claimed, skipped, failed = 0, 0, []
        for account in qwen_accounts.accounts_for(db):
            if (getattr(account, "status", "") or "") != "active":
                continue
            data = qwen_accounts.credentials_of(account)
            record = data.get("claim") if isinstance(data.get("claim"), dict) else {}
            if not force:
                if record.get("date") == today and record.get("ok"):
                    skipped += 1
                    continue
                if record.get("unsupported"):
                    skipped += 1
                    continue
            try:
                token = qwen_accounts.token_of(qwen_accounts.ensure_token(db, account))
                result = client.claim_daily_credit(
                    token, account_id=int(getattr(account, "id", 0) or 0))
            except client.UpstreamError as exc:
                unsupported = exc.status == 404
                record = {"date": today, "ok": False, "unsupported": unsupported,
                          "message": exc.message[:160], "at": int(time.time())}
                data["claim"] = record
                account.auth_json = json.dumps(data, ensure_ascii=False)
                try:
                    db.commit()
                except Exception:  # noqa: BLE001
                    db.rollback()
                if unsupported:
                    skipped += 1
                else:
                    failed.append({"account_id": account.id, "account": account.name,
                                   "error": exc.message[:160]})
                continue
            record = {"date": today, "ok": True, "credits": result.get("credits"),
                      "message": str(result.get("message") or "")[:160],
                      "at": int(time.time())}
            data["claim"] = record
            account.auth_json = json.dumps(data, ensure_ascii=False)
            try:
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
            claimed += 1
            if record.get("credits"):
                try:
                    qwen_accounts.sync_quota(db, account)
                except Exception:  # noqa: BLE001
                    logger.debug("领取后刷额度失败", exc_info=True)
        return {"ok": not failed, "claimed": claimed, "skipped": skipped,
                "failed": failed}

    # ---- 额度 ----
    def credits(self, db):
        items = []
        for account in qwen_accounts.accounts_for(db):
            data = qwen_accounts.credentials_of(account)
            snapshot = qwen_accounts.public_view(account)
            live = None
            if qwen_accounts.quota_is_fresh(account):
                live = {"remaining": snapshot["balance_remain"],
                        "total": snapshot["balance_total"],
                        "paid": snapshot["paid_remain"],
                        "daily": snapshot["daily_remain"],
                        "monthly": snapshot["monthly_remain"],
                        "longterm": snapshot["longterm_remain"],
                        "misread": snapshot["misread"],
                        "source": "snapshot"}
            else:
                try:
                    live = qwen_accounts.credits_of(account)
                    _apply_usage(account, live)
                    db.commit()
                except Exception:  # noqa: BLE001 - 单号失败不阻断整页
                    db.rollback()
                    live = None
            items.append({
                "id": account.id,
                "name": account.name,
                "uid": account.uid,
                "plan": str(data.get("plan") or snapshot.get("plan") or ""),
                "remaining": (live or {}).get("remaining"),
                "total": (live or {}).get("total"),
                "paid": (live or {}).get("paid"),
                "daily": (live or {}).get("daily"),
                "monthly": (live or {}).get("monthly"),
                "longterm": (live or {}).get("longterm"),
                "misread": bool((live or {}).get("misread")),
                "reset_at": (live or {}).get("reset_at"),
                "token_expires_at": qwen_accounts.token_expiry(data),
                "refresh_retired": qwen_accounts.is_retired(data),
            })
        rows = [{"status": "active" if item.get("remaining") is not None else "disabled",
                 "balance_remain": float(item.get("remaining") or 0),
                 "balance_total": float(item.get("total") or 0),
                 "paid_remain": float(item.get("paid") or 0)} for item in items]
        return {"items": items, "unit": "credits",
                "summary": qwen_accounts.summarize(rows),
                "note": "剩余额度只算 monthly + longterm：daily 池上游已停发（恒 0）"}

    # ---- 用量 ----
    def usage(self, db, **filters):
        """用量：上游积分 + 本网关账本。

        上游**没有**按会话的用量明细接口（`/algo` 族只有对话 SSE 与模型表），
        所以这里给两个来源：积分快照（上游口径）与本网关按模型聚合的 token。
        """
        days = int(filters.get("days") or 30)
        items = []
        for account in qwen_accounts.accounts_for(db):
            snapshot = qwen_accounts.public_view(account)
            items.append({
                "account_id": account.id,
                "account": account.name,
                "remaining": snapshot["balance_remain"],
                "total": snapshot["balance_total"],
                "paid": snapshot["paid_remain"],
                "reset_at": snapshot["expires_at"],
                "misread": snapshot["misread"],
                "synced_at": snapshot["last_sync_at"],
            })
        return {"days": days, "source": "upstream_credits",
                "total": len(items), "credits": items,
                "local": _local_ledger(db, days),
                "note": "千问办公上游不提供按会话的用量明细；"
                        "上面是积分快照，下面是本网关账本。"}

    # ---- 健康检查 ----
    def health(self, db, account_id):
        account = qwen_accounts.get_account(db, account_id)
        if account is None:
            raise ValueError("账号不存在")
        stages: dict = {}
        data = qwen_accounts.credentials_of(account)
        # 先试着续期一次：一个「只是过了 24h 没流量」的好号，不该被判成坏号。
        # 续期失败也继续测 —— 那时 token 段会如实写出失败原因。
        refresh_note = ""
        try:
            data = qwen_accounts.ensure_token(db, account)
        except client.UpstreamError as exc:
            refresh_note = "；续期失败：%s" % exc.message[:60]
        token = qwen_accounts.token_of(data)
        expires = qwen_accounts.token_expiry(data)
        view = qwen_accounts.public_view(account)
        stages["token"] = {
            "ok": bool(token),
            "detail": ("%s…（%d 位，剩余 %d 小时%s%s）" % (
                token[:6], len(token), max(0, int((expires - _now()) // 3600)),
                "，刷新已判死" if qwen_accounts.is_retired(data) else "",
                refresh_note) if token else "缺失"),
        }
        try:
            context = client.fetch_account_context(
                token, account_id=int(account.id or 0))
            root = context.get("data") if isinstance(context.get("data"), dict) else context
            user = root.get("user") if isinstance(root, dict) else {}
            stages["account"] = {"ok": True,
                                 "detail": "uid=%s tier=%s" % (
                                     (user or {}).get("id") or "",
                                     (user or {}).get("tier") or "")}
        except client.UpstreamError as exc:
            stages["account"] = {"ok": False, "detail": exc.message[:100]}
        try:
            catalog = client.fetch_model_catalog(
                token, uid=qwen_accounts.uid_of(data),
                machine_id=qwen_accounts.machine_id_of(data),
                account_id=int(account.id or 0))
            info = qwen_chat.describe_catalog_health(catalog)
            stages["models"] = {
                "ok": info["models"] > 0,
                "detail": "%d 个档位%s" % (
                    info["models"], "（静态兜底）" if info["fallback"] else ""),
            }
        except client.UpstreamError as exc:
            stages["models"] = {"ok": False, "detail": exc.message[:100]}
        # 探活：区分「凭证被整体拒」与「额度耗尽（对话 402 但探活仍 200）」
        probe = client.ping(token, account_id=int(account.id or 0))
        stages["chat"] = {
            "ok": bool(probe.get("ok")),
            "detail": ("pong（对话链路可达%s）" % (
                "，额度可能已耗尽"
                if float(view["balance_remain"] or 0) <= 0 else ""))
            if probe.get("ok") else str(probe.get("message") or "探活失败")[:100],
        }
        try:
            credits = qwen_accounts.credits_of(account)
            applied = _apply_usage(account, credits)
            db.commit()
            stages["credits"] = {
                "ok": bool(applied),
                "detail": ("读数无法交叉验证：保留已知余额（%s）"
                           % (credits.get("verify_error") or "上游读失败"))
                          if not applied else
                          "剩余 %s / %s（%s%s）" % (
                              credits.get("remaining"), credits.get("total"),
                              credits.get("source"),
                              "，坏读已交叉验证" if credits.get("misread") else ""),
            }
        except client.UpstreamError as exc:
            db.rollback()
            stages["credits"] = {"ok": False, "detail": exc.message[:100]}
        return {"account_id": account.id, "account": account.name,
                "ok": all(stage.get("ok") for stage in stages.values()),
                "stages": stages}

    # ---- 注入客户端 ----
    def inject(self, db, account_id):
        """千问办公没有「注入客户端」概念（凭证由 device flow 签发）。"""
        return {"supported": False,
                "summary": "千问办公的凭证由上游设备授权签发，没有可写回的客户端文件。"}

    # ---- 导出 ----
    def export(self, db, ids=None):
        rows = qwen_accounts.accounts_for(db)
        if ids:
            wanted = {int(i) for i in ids}
            rows = [row for row in rows if row.id in wanted]
        accounts = []
        for account in rows:
            record = qwen_accounts.export_record(account, reveal=True)
            if record:
                accounts.append(record)
        return {"format": "backup", "platform": PLATFORM,
                "exported_at": int(_now()), "accounts": accounts,
                "note": "含 refresh_token 与 machine_id：machine_id 丢了，"
                        "搬过去的号会被上游当成换了设备"}


def _now() -> float:
    import time

    return time.time()


class QwenworkClientProbe:
    """本机探测。

    千问办公**不读本机客户端**（没有明文凭证），所以这里如实返回「未安装 /
    无可改项」：给一个空 schema，而不是编几个改不动的字段。
    """

    def dirs(self) -> list[str]:
        return []

    def probe(self) -> dict:
        return {
            "platform": PLATFORM,
            "installed": False,
            "data_dirs": [],
            "accounts_found": 0,
            "note": ("千问办公的登录态在客户端进程内存里，本网关不读本机客户端；"
                     "凭证请走设备授权（/api/qwenwork/auth/start）。"),
        }

    def schema(self) -> list[dict]:
        return []

    def read(self, key: str):
        return None

    def write(self, key: str, value) -> dict:
        return {"supported": False,
                "summary": "千问办公没有可写的客户端参数（本网关不读本机客户端）。"}


class QwenworkGateway:
    """网关主体。"""

    #: 协议要求（`Gateway.platform_id`）。缺了它 `isinstance(gw, Gateway)` 会判
    #: False，而错误信息只写「不满足协议」，看不出是缺一个属性。
    platform_id = PLATFORM

    # ---- 转发 ----
    def chat_completions(self, request, body):
        from admin.platform.qwenwork import gateway as qwen_gateway

        return qwen_gateway.chat_completions(request)

    def responses(self, request, body):
        from admin.platform.qwenwork import gateway as qwen_gateway

        return qwen_gateway.responses(request)

    def messages(self, request, body):
        from admin.platform.qwenwork import gateway as qwen_gateway

        return qwen_gateway.messages(request)

    def count_tokens(self, request, body):
        from admin.platform.qwenwork import gateway as qwen_gateway

        return qwen_gateway.count_tokens(request)

    # ---- 目录 ----
    def list_models(self, request):
        from admin.platform.qwenwork import gateway as qwen_gateway

        return qwen_gateway.list_models(request)

    def balance(self, request):
        from admin.platform.qwenwork import gateway as qwen_gateway

        return qwen_gateway.balance(request)

    # ---- 契约 ----
    def account_ops(self) -> AccountOps:
        return QwenworkAccountOps()

    # ---- 凭证有效期 ----
    def credential_expiry(self, auth_json) -> dict:
        """access 到期 + 能否续期（admin 的续期看板读这个）。"""
        from admin.platform import shared

        data = shared.parse_auth_json(auth_json)
        if not data:
            return shared.credential_window()
        expires = shared.seconds_from(
            data.get("expires_at") or data.get("expiresAt"))
        jwt = client.jwt_expiry(str(data.get("token") or ""))
        if jwt:
            # JWT 的 exp 比上游下发的 expires_at 可信（recon §3.4）
            expires = float(jwt)
        has_refresh = bool(data.get("refresh_token")) and not data.get(
            "refresh_retired_at")
        refresh_expires = shared.seconds_from(
            data.get("refresh_token_expires_at")
            or data.get("refreshExpiresAt")) or expires
        return shared.credential_window(
            expires_at=expires, refresh_expires_at=refresh_expires or None,
            has_refresh=has_refresh)

    def renewal_guard_days(self) -> int:
        """提前 24h 刷新 → 续期看板按 1 天告警才来得及。"""
        return 1

    def task_runners(self) -> dict[str, object]:
        ops = self.account_ops()
        return {
            "qwenwork_keepalive": ops.keepalive,
            "qwenwork_refresh_quota": ops.refresh_quota_all,
            "qwenwork_checkin": ops.claim_daily,
        }

    def client_probe(self) -> ClientProbe:
        return QwenworkClientProbe()

    # ---- 概览卡片 ----
    def overview_cards(self, db) -> list[dict]:
        rows = qwen_accounts.accounts_for(db)
        total = len(rows)
        active = sum(1 for row in rows if (getattr(row, "status", "") or "") == "active")
        remaining = 0.0
        granted = 0.0
        retired = 0
        plan = ""
        for account in rows:
            snapshot = qwen_accounts.public_view(account)
            remaining += float(snapshot.get("balance_remain") or 0)
            granted += float(snapshot.get("balance_total") or 0)
            retired += 1 if snapshot.get("refresh_retired") else 0
            plan = plan or str(snapshot.get("plan") or "")

        def _num(value: float) -> str:
            return "{:,.0f}".format(value) if value >= 100 else "{:,.2f}".format(value)

        return [
            {"key": "accounts", "label": "账号总数", "value": total,
             "sub": "启用 %d%s" % (active,
                                   ("，退场 %d" % retired) if retired else ""),
             "icon": "fa-users", "tone": "warn" if retired else ""},
            {"key": "credits", "label": "可用积分",
             "value": _num(remaining),
             "sub": "含月度 + 长期池（总额 %s）" % _num(granted),
             "icon": "fa-wallet",
             "tone": "danger" if remaining <= 0 else "brand"},
            {"key": "plan", "label": "套餐", "value": plan or "未同步",
             "sub": "月度池月初刷新", "icon": "fa-id-badge", "tone": ""},
            {"key": "mode", "label": "接入方式", "value": "COSY 签名",
             "sub": "device-auth 授权，三协议互转", "icon": "fa-key", "tone": ""},
        ]


def _local_ledger(db, days: int) -> dict:
    """本网关账本（直接查 usage_logs，不依赖路由函数签名）。"""
    from datetime import datetime, timedelta

    from sqlalchemy import func

    from admin.models import UsageLog

    since = datetime.utcnow() - timedelta(days=max(1, int(days)))
    query = db.query(
        UsageLog.model.label("model"),
        func.count(UsageLog.id).label("requests"),
        func.coalesce(func.sum(UsageLog.prompt_tokens), 0).label("prompt"),
        func.coalesce(func.sum(UsageLog.completion_tokens), 0).label("completion"),
        func.coalesce(func.sum(UsageLog.total_tokens), 0).label("total"),
    ).filter(UsageLog.platform == PLATFORM, UsageLog.created_at >= since)

    items = [{"model": row.model or "—", "requests": int(row.requests or 0),
              "prompt_tokens": int(row.prompt or 0),
              "completion_tokens": int(row.completion or 0),
              "total_tokens": int(row.total or 0)}
             for row in query.group_by(UsageLog.model).all()]
    items.sort(key=lambda item: item["total_tokens"], reverse=True)
    return {"days": days, "items": items,
            "totals": {"requests": sum(item["requests"] for item in items),
                       "total_tokens": sum(item["total_tokens"] for item in items)}}


#: 定时任务表（`__init__` 的 `extra.task_runners` 与 admin 调度器同源）。
TASKS = {
    "qwenwork_keepalive": "续期临期凭证（提前 24h，跨过 access 过期点就再也刷不动）",
    "qwenwork_refresh_quota": "刷新积分快照（月度/长期池）",
    # 名字必须落 `_checkin` 后缀：调度器按后缀给「每日签到 · 平台」与 1440 分钟，
    # 换成别的后缀会掉成英文任务名（见 admin/scheduler.py::_default_spec）。
    "qwenwork_checkin": "每日签到（领取免费积分；上游没有该接口时自动停手）",
}


#: 模块级实例（`registry.load_platform_gateway` 按 `pkg.mod:attr` 取它）
gateway = QwenworkGateway()
