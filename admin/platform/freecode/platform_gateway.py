"""FreeCode Gateway 契约实现（账号池 / 任务 / 客户端探测 / 卡片）。

## 这个平台「额度」是什么

FreeCode 的免费模型（`free` = DeepSeek 4.1 Flash 12-14）不是按美元计费，
而是**账号槽位 + 时间窗**：`/api/workspace/account-slots/status` 返回当前
账号还能开几个并发、什么时候重置。所以这里没有 `balance_remain` 美元，
账号卡片的额度位显示「槽位」；拿不到就留空，绝不编数字。
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime

from admin.models import Account
from admin.platform.freecode.core import client, endpoints, paths
from admin.platform.freecode.services import accounts as fa
from admin.platform.freecode.services import invite as invite_service

logger = logging.getLogger("admin.platform.freecode.platform_gateway")


def accounts_for(db):
    return (db.query(Account)
            .filter(Account.platform == endpoints.PLATFORM)
            .order_by(Account.id.asc())
            .all())


def account_of(db, account_id: int) -> Account | None:
    return (db.query(Account)
            .filter(Account.id == int(account_id),
                    Account.platform == endpoints.PLATFORM)
            .first())


_LIVE_MODELS: dict = {"at": 0.0, "items": []}
LIVE_MODELS_TTL = 300


def _model_entry(model_id: str, label: str) -> dict:
    for item in endpoints.MODELS:
        if item.get("id") == model_id:
            return {**item, "name": label or item.get("name") or model_id}
    return {"id": model_id, "name": label or model_id, "context": 200_000,
            "max_output": 32_768, "capabilities": ["text"]}


def live_models(db, *, ttl: int = LIVE_MODELS_TTL, force: bool = False) -> list[dict]:
    """上游当前可用模型（`/api/workspace/funded-models`），进程内缓存 5 分钟。

    FreeCode 的模型目录是**账号级**的（funded-models），官方客户端也不硬编码；
    所以这里用任意一个能续签的号去问一次，失败就退回静态目录。
    """
    now = time.time()
    cache = _LIVE_MODELS
    if not force and cache.get("items") and now - float(cache.get("at") or 0) < ttl:
        return [dict(item) for item in cache["items"]]
    for account in accounts_for(db):
        if (account.status or "") != "active":
            continue
        try:
            data = fa.ensure_token(db, account, force=False)
            token = str(data.get("access_token") or "")
            if not token:
                continue
            payload = client.funded_models(
                token, data.get("dpop_jwk") or {},
                installation_id=str(data.get("installation_id") or ""),
                identity=str(data.get("identity") or ""))
        except Exception:  # noqa: BLE001 - 模型列表不是关键路径
            logger.debug("FreeCode 模型目录查询失败 acc=%s", account.id, exc_info=True)
            continue
        raw = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(raw, list):
            continue
        items = [_model_entry(str(item.get("id") or ""),
                              str(item.get("label") or item.get("name") or ""))
                 for item in raw if isinstance(item, dict) and item.get("id")]
        if items:
            _LIVE_MODELS.update({"at": now, "items": items})
            return [dict(item) for item in items]
    if cache.get("items"):
        return [dict(item) for item in cache["items"]]
    return [dict(item) for item in endpoints.MODELS]

def public_view(account: Account) -> dict:
    data = fa.load(account)
    expires_at = fa.expires_at_of(data)
    expires_in = max(0, int(expires_at - time.time())) if expires_at else 0
    slots = data.get("slots") if isinstance(data.get("slots"), dict) else {}
    return {
        "id": int(account.id or 0),
        "platform": endpoints.PLATFORM,
        "name": account.name or "",
        "uid": account.uid or "",
        "status": account.status or "active",
        "expires_at": expires_at,
        "expires_in": expires_in,
        "expired": bool(expires_at and expires_at <= time.time()),
        "token_ok": bool(data.get("access_token")),
        "refresh_dead": bool(data.get("refresh_dead")),
        "installation_id": str(data.get("installation_id") or ""),
        "scope": str(data.get("scope") or ""),
        "slots": slots,
        "model": endpoints.MODELS[0]["name"],
        "last_used_at": account.last_used_at.isoformat() if account.last_used_at else "",
        "last_err_msg": account.last_err_msg or "",
    }


def summarize(views: list[dict]) -> dict:
    active = [v for v in views if v.get("status") == "active"]
    return {
        "total": len(views),
        "active": len(active),
        "expiring": len([v for v in active if 0 < v.get("expires_in", 0) <= 900]),
        "expired": len([v for v in active if v.get("expired")]),
        "dead": len([v for v in active if v.get("refresh_dead")]),
    }


def _quota_of(data: dict) -> dict:
    """把上游槽位响应压成几个数字；结构不认识就原样留着。"""
    slots = data.get("slots") if isinstance(data.get("slots"), dict) else {}
    out = {"raw": slots} if slots else {}
    for key in ("limit", "used", "remaining", "available", "total"):
        value = slots.get(key)
        if isinstance(value, (int, float)):
            out[key] = value
    return out


def _usage_today(data: dict) -> dict:
    """凭证里缓存的每日额度（`usage.today`）；没有就空字典。"""
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    today = usage.get("today") if isinstance(usage.get("today"), dict) else {}
    return today


def _usage_percent(data: dict):
    """(剩余百分比, 已用百分比, 重置时间字符串)；没有 usedRatio 返回 (None, None, "")。

    精确到 0.001%：上游给的是 0.0005608333 这种小数，乘 100 后保留三位
    （99.944%），不要四舍五入成整数，否则小用量永远显示 100%。
    """
    today = _usage_today(data)
    try:
        ratio = float(today.get("usedRatio"))
    except (TypeError, ValueError):
        return None, None, ""
    ratio = min(1.0, max(0.0, ratio))
    return (round((1.0 - ratio) * 100.0, 3), round(ratio * 100.0, 3),
            str(today.get("resetsAt") or ""))


def _profile_of(data: dict) -> dict:
    """凭证里缓存的 bootstrap user（tier/email/expiresAt）；没有就空字典。"""
    profile = data.get("profile") if isinstance(data.get("profile"), dict) else {}
    return profile


def _promotion_of(data: dict):
    """凭证里缓存的 funded-models.promotion，压成展示用的字典。

    上游活动额度也是 usedRatio 口径（0..1），和每日额度一样按百分比展示；
    没有 usedRatio 就返回 None，绝不编一个 0% 的活动条。
    """
    promo = data.get("promotion") if isinstance(data.get("promotion"), dict) else {}
    if not promo:
        return None
    try:
        ratio = float(promo.get("usedRatio"))
    except (TypeError, ValueError):
        return None
    ratio = min(1.0, max(0.0, ratio))
    return {
        "label": str(promo.get("label") or promo.get("model") or "活动额度"),
        "model": str(promo.get("model") or ""),
        "remaining": round((1.0 - ratio) * 100.0, 3),
        "used": round(ratio * 100.0, 3),
        "resets_at": str(promo.get("resetsAt") or ""),
        "available": promo.get("available") is not False,
    }


def _apply_usage(account: Account, usage: dict) -> None:
    """把每日额度写进统一列：total=100、remain=剩余百分比。

    只认 `today.usedRatio`；没有就什么都不写 —— 别拿并发槽位冒充额度。
    """
    if not isinstance(usage, dict):
        return
    today = usage.get("today") if isinstance(usage.get("today"), dict) else {}
    try:
        ratio = float(today.get("usedRatio"))
    except (TypeError, ValueError):
        return
    ratio = min(1.0, max(0.0, ratio))
    account.balance_total = 100.0
    account.balance_remain = round((1.0 - ratio) * 100.0, 3)


def _apply_slots(account: Account, slots: dict) -> None:
    """把槽位写进统一列 —— 列表页的「剩余/总额」就靠它。

    FreeCode 没有美元余额，额度就是并发槽位：total=limit、remain=limit-active。
    上游只给 `remaining` 不给 `limit` 时**不写**：留空比编一个数字诚实。
    """
    try:
        limit = int(slots.get("limit") or 0)
        active = int(slots.get("active") or 0)
    except (TypeError, ValueError):
        return
    if limit <= 0:
        return
    account.balance_total = limit
    account.balance_remain = max(0, limit - max(0, active))


# ---------------------------------------------------------------------------
# 任务
# ---------------------------------------------------------------------------
def _task_keepalive(db, schedule=None) -> dict:
    """续签：把快过期的 access 换掉（refresh_token 每次都会轮换）。"""
    ok = failed = 0
    problems: list[dict] = []
    for account in accounts_for(db):
        if (account.status or "") != "active":
            continue
        try:
            fa.ensure_token(db, account, force=True)
            ok += 1
        except Exception as exc:  # noqa: BLE001 - 单个号失败不影响其它号
            failed += 1
            problems.append({"account_id": account.id,
                             "error": str(getattr(exc, "message", exc))[:160]})
    return {"ok": failed == 0, "platform": endpoints.PLATFORM,
            "refreshed": ok, "failed": failed, "problems": problems[:20],
            "summary": "续签 %d 个号，失败 %d" % (ok + failed, failed)}


def _task_refresh_quota(db, schedule=None) -> dict:
    ok = failed = 0
    for account in accounts_for(db):
        if (account.status or "") != "active":
            continue
        result = refresh_account(db, account.id)
        if result.get("ok"):
            ok += 1
        else:
            failed += 1
    return {"ok": failed == 0, "platform": endpoints.PLATFORM,
            "refreshed": ok, "failed": failed,
            "summary": "刷新槽位 %d 个号，失败 %d" % (ok + failed, failed)}


TASKS = {"freecode_keepalive": _task_keepalive,
         "freecode_refresh_quota": _task_refresh_quota}


def refresh_account(db, account_id: int) -> dict:
    """刷新单个号：续令牌 + 拉槽位。**不抛**（返回 `{ok,error}`）。"""
    account = account_of(db, account_id)
    if account is None:
        return {"ok": False, "error": "账号不存在"}
    try:
        data = fa.ensure_token(db, account, force=False)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(getattr(exc, "message", exc))[:200]}
    # 顺手按上游 profile.id 归并：同一个号登录两次会留下两行，刷新到哪一行就并到哪一行。
    account = fa.adopt_profile(db, account, data)
    slots: dict = {}
    usage: dict = {}
    token = str(data.get("access_token") or "")
    jwk = data.get("dpop_jwk") or {}
    install = str(data.get("installation_id") or "")
    ident = str(data.get("identity") or "")
    try:
        slots = client.account_slots(token, jwk, installation_id=install,
                                     identity=ident)
    except Exception:  # noqa: BLE001 - 槽位是展示数据，失败不算刷新失败
        logger.debug("FreeCode 槽位查询失败 acc=%s", account.id, exc_info=True)
    try:
        usage = client.account_usage(token, jwk, installation_id=install,
                                     identity=ident)
    except Exception:  # noqa: BLE001 - 额度同理，失败不拦刷新
        logger.debug("FreeCode 额度查询失败 acc=%s", account.id, exc_info=True)
    profile: dict = {}
    promotion: dict = {}
    try:
        profile = client.account_bootstrap(token, jwk, installation_id=install,
                                           identity=ident)
    except Exception:  # noqa: BLE001 - 套餐信息只用于展示
        logger.debug("FreeCode bootstrap 查询失败 acc=%s", account.id, exc_info=True)
    try:
        catalog = client.funded_models(token, jwk, installation_id=install,
                                       identity=ident)
        promo = catalog.get("promotion") if isinstance(catalog, dict) else None
        if isinstance(promo, dict):
            promotion = promo
    except Exception:  # noqa: BLE001 - 活动额度同理
        logger.debug("FreeCode 活动额度查询失败 acc=%s", account.id, exc_info=True)
    data = fa.load(account)
    changed = False
    if slots:
        data["slots"] = slots
        data["slots_at"] = time.time()
        changed = True
    if usage:
        data["usage"] = usage
        data["usage_at"] = time.time()
        changed = True
    if profile:
        data["profile"] = profile
        data["profile_at"] = time.time()
        changed = True
    if promotion:
        data["promotion"] = promotion
        data["promotion_at"] = time.time()
        changed = True
    if changed:
        fa.save(db, account, data)
        # 统一列同步写：否则账号列表里额度恒为 0。额度优先（真额度），
        # 没有额度才退回槽位，避免「剩余 3」被当成每日额度。
        if usage:
            _apply_usage(account, usage)
        elif slots:
            _apply_slots(account, slots)
        account.credits_synced_at = datetime.utcnow()
        db.commit()
    percent, used, resets = _usage_percent(data)
    return {"ok": True, "account_id": account.id,
            "expires_at": fa.expires_at_of(data),
            "slots": bool(slots), "usage": bool(usage),
            "profile": bool(profile), "promotion": bool(promotion),
            "plan": str(profile.get("tier") or ""),
            "percent": percent, "used_percent": used, "resets_at": resets}


# ---------------------------------------------------------------------------
# 账号操作
# ---------------------------------------------------------------------------
class FreecodeAccountOps:
    def __init__(self, realm: str = ""):
        self.realm = realm

    def list(self, db):
        """账号列表。顺手把凭证里缓存的额度/槽位同步到统一列（不联网）。

        导入之后没人点过「刷新」时，`balance_total/remain` 还是 0 —— 列表页
        的额度位就显示 0。这里只读凭证里已有的 usage（优先）与 slots，不触发
        上游请求。
        """
        accounts = accounts_for(db)
        changed = False
        for account in accounts:
            try:
                data = fa.load(account)
            except Exception:  # noqa: BLE001 - 凭证坏了也不影响列表
                continue
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            slots = data.get("slots") if isinstance(data.get("slots"), dict) else {}
            if not usage and not slots:
                continue
            before = (account.balance_total, account.balance_remain)
            if usage:
                _apply_usage(account, usage)
            elif slots:
                _apply_slots(account, slots)
            changed = changed or before != (account.balance_total, account.balance_remain)
        if changed:
            db.commit()
        views = [public_view(account) for account in accounts]
        return {"items": views, "summary": summarize(views)}

    def credit_details(self, db, account_id: int) -> dict:
        """额度明细（详情抽屉那条接口）。

        FreeCode 没有逐包积分：额度是**每日 allowance**（usedRatio → 百分比，
        UTC 16:00 重置），并发槽位是另一项资源。百分比保留三位小数，和客户端
        Usage 页的「x% left」口径一致。
        """
        account = account_of(db, account_id)
        if account is None:
            raise ValueError("账号不存在或不属于 FreeCode")
        data = fa.load(account)
        slots = data.get("slots") if isinstance(data.get("slots"), dict) else {}
        percent, used, resets = _usage_percent(data)
        updated_at = None
        try:
            stamp = float(data.get("usage_at") or data.get("slots_at") or 0)
        except (TypeError, ValueError):
            stamp = 0.0
        if stamp > 0:
            updated_at = int(stamp * 1000)
        resources: list[dict] = []
        packages: list[dict] = []
        total_capacity = 0.0
        total_remaining = 0.0
        expire_at = resets or None
        if percent is not None:
            total_capacity = 100.0
            total_remaining = percent
            resources.append({
                "packageCode": "daily",
                "packageName": "每日额度",
                "displayName": "每日额度",
                "total": 100.0,
                "remaining": percent,
                "used": used,
                "status": "active",
                "expireAt": expire_at,
                "expireLabel": "每日重置",
                "expireDate": "每日重置",
                "expired": False,
                "expiringSoon": False,
                "daysLeft": None,
                "percent": percent,
                "percentLabel": "剩余 %.3f%%" % percent,
            })
            packages.append({
                "packageCode": "daily",
                "name": "每日额度",
                "packageName": "每日额度",
                "total": 100.0,
                "remain": percent,
                "used": used,
                "pct": percent,
                "percent": percent,
                "unit": "%",
                "deduction_end": "每日重置",
                "expireLabel": "每日重置",
                "percentLabel": "剩余 %.3f%%" % percent,
            })
        promo = _promotion_of(data)
        if promo:
            promo_expire = promo["resets_at"] or None
            resources.append({
                "packageCode": "promotion",
                "packageName": promo["label"],
                "displayName": promo["label"],
                "total": 100.0,
                "remaining": promo["remaining"],
                "used": promo["used"],
                "status": "active" if promo["available"] else "inactive",
                "expireAt": promo_expire,
                "expireLabel": "活动结束" if promo_expire else "长期",
                "expireDate": "活动结束" if promo_expire else "长期",
                "expired": False,
                "expiringSoon": False,
                "daysLeft": None,
                "percent": promo["remaining"],
                "percentLabel": "剩余 %.3f%%" % promo["remaining"],
            })
            packages.append({
                "packageCode": "promotion",
                "name": promo["label"],
                "packageName": promo["label"],
                "total": 100.0,
                "remain": promo["remaining"],
                "used": promo["used"],
                "pct": promo["remaining"],
                "percent": promo["remaining"],
                "unit": "%",
                "deduction_end": "活动结束" if promo_expire else "长期",
                "expireLabel": "活动结束" if promo_expire else "长期",
                "percentLabel": "剩余 %.3f%%" % promo["remaining"],
            })
        try:
            limit = int(slots.get("limit") or 0)
            active = int(slots.get("active") or 0)
        except (TypeError, ValueError):
            limit, active = 0, 0
        if limit > 0:
            remain = max(0, limit - max(0, active))
            slot_pct = round(remain * 100.0 / limit, 1)
            resources.append({
                "packageCode": "slots",
                "packageName": "并发槽位",
                "displayName": "并发槽位",
                "total": limit,
                "remaining": remain,
                "used": max(0, limit - remain),
                "status": "active",
                "expireAt": None,
                "expireLabel": "长期",
                "expireDate": "长期",
                "expired": False,
                "expiringSoon": False,
                "daysLeft": None,
                "percent": slot_pct,
                "percentLabel": "剩余 %g%%" % slot_pct,
            })
            packages.append({
                "packageCode": "slots",
                "name": "并发槽位",
                "packageName": "并发槽位",
                "total": limit,
                "remain": remain,
                "used": max(0, limit - remain),
                "pct": slot_pct,
                "percent": slot_pct,
                "unit": "个",
                "deduction_end": "长期",
                "expireLabel": "长期",
            })
            if percent is None:
                total_capacity = float(limit)
                total_remaining = float(remain)
        profile = _profile_of(data)
        return {
            "id": account.id,
            "account": account.name,
            "source": "platform",
            "plan": str(profile.get("tier") or ""),
            "email": str(profile.get("email") or ""),
            "plan_expires_at": str(profile.get("expiresAt") or ""),
            "error": None,
            "collection": None,
            "packages": packages,
            "credits": {
                "ok": True,
                "account_id": account.id,
                "account_name": account.name,
                "updated_at": updated_at,
                "total_capacity": total_capacity,
                "total_remaining": total_remaining,
                "unit": "percent" if percent is not None else "slots",
                "unit_label": "额度",
                "percent": percent,
                "percent_used": used,
                "soonest_expire_at": expire_at,
                "soonest_days_left": None,
                "expiring_soon_remaining": 0,
                "expired_remaining": 0,
                "expiring_soon": 0,
                "expired": 0,
                "expiring_soon_days": 7,
                "resources": resources,
                "all_resources": resources,
            },
        }

    def scan(self, db=None):
        """扫本机。除了目录信息，还要回 `items` —— 前端的扫描列表只认 `items`，
        只回 `logged_in: true` 的话控制台会显示「发现 0 个客户端账号」。"""
        dirs = paths.existing_dirs()
        local = None
        try:
            local = fa.read_local_session()
        except Exception:  # noqa: BLE001 - 解密失败当「有客户端但没登录态」
            local = None
        logged_in = local is not None
        items: list[dict] = []
        if local:
            import hashlib

            uid = "fc:" + hashlib.sha256(
                str(local.get("refresh_token") or "").encode()).hexdigest()[:20]
            row = None
            if db is not None:
                # uid 可能已按 profile.id 归并过，所以还要比一次 refresh_token。
                local_token = str(local.get("refresh_token") or "")
                for candidate in accounts_for(db):
                    same_uid = candidate.uid == uid
                    if not same_uid:
                        try:
                            same_uid = (str(fa.load(candidate).get("refresh_token") or "")
                                        == local_token)
                        except Exception:  # noqa: BLE001
                            same_uid = False
                    if same_uid:
                        row = candidate
                        break
            expires = ""
            name = "FreeCode（本机）"
            if row is not None:
                name = row.name or name
                try:
                    expires = fa.expires_at_of(fa.load(row)) or ""
                except Exception:  # noqa: BLE001
                    expires = ""
            items.append({"uid": uid, "name": name, "expires": expires,
                          "in_pool": row is not None,
                          "identity": str(local.get("identity") or "")})
        return {"platform": endpoints.PLATFORM,
                "installed": bool(dirs),
                "dirs": dirs,
                "session_file": str(paths.session_file()),
                "logged_in": logged_in,
                "items": items,
                "installation_id": fa.installation_id_of(),
                "summary": ("发现 %d 个本机 FreeCode 账号" % len(items) if items
                            else ("检测到本机已登录的 FreeCode" if logged_in
                                  else "未找到 FreeCode 登录态"))}

    def import_local(self, db):
        return fa.import_local(db)

    def import_record(self, db, record):
        """导入一条：支持 `{refresh_token, dpop_jwk}` 或整段 auth_json。"""
        record = dict(record or {})
        if not record.get("refresh_token") and record.get("auth_json"):
            try:
                nested = json.loads(record["auth_json"])
            except ValueError:
                nested = {}
            if isinstance(nested, dict):
                record = {**record, **nested}
        refresh_token = str(record.get("refresh_token") or "").strip()
        jwk = record.get("dpop_jwk") or record.get("dpopPrivateJwk") or {}
        if not refresh_token or not isinstance(jwk, dict) or not jwk:
            raise ValueError("缺少 refresh_token 或 dpop_jwk（FreeCode 需要两者才能续签）")
        credential = fa.credential_from_local(refresh_token, jwk)
        import hashlib

        uid = "fc:" + hashlib.sha256(refresh_token.encode()).hexdigest()[:20]
        account = (db.query(Account)
                   .filter(Account.platform == endpoints.PLATFORM, Account.uid == uid)
                   .first())
        created = account is None
        name = str(record.get("name") or "FreeCode")
        if created:
            account = Account(platform=endpoints.PLATFORM, name=name, uid=uid,
                              status="active",
                              auth_json=json.dumps(credential, ensure_ascii=False))
            db.add(account)
        else:
            account.auth_json = json.dumps({**fa.load(account), **credential},
                                           ensure_ascii=False)
        db.commit()
        db.refresh(account)
        refresh_account(db, account.id)
        account = fa.adopt_profile(db, account)
        return account, created

    def refresh(self, db, account_id, *, force=False):
        result = refresh_account(db, account_id)
        if force:
            result["checked"] = True
        return result

    def keepalive(self, db):
        return _task_keepalive(db)

    def checkin(self, db):
        """FreeCode 没有签到：额度按时间窗自动重置。"""
        return {"ok": True, "skipped": True,
                "summary": "FreeCode 没有签到，槽位按时间窗自动重置"}

    def credits(self, db):
        data = self.list(db)
        return {"items": data["items"], "summary": {
            "total": data["summary"]["total"],
            "active": data["summary"]["active"],
            "unit": "slots",
            "note": "免费模型按账号槽位 + 时间窗限流，不是美元余额",
        }}

    def usage(self, db, **filters):
        return {"platform": endpoints.PLATFORM,
                "days": int(filters.get("days") or 30),
                "source": "gateway_ledger",
                "note": "上游没有按 key 的用量接口，以下为本网关账本"}

    def health(self, db, account_id):
        account = account_of(db, account_id)
        if account is None:
            raise ValueError("账号不存在")
        data = fa.load(account)
        stages: dict = {"credential": {"ok": fa.usable(data),
                                       "detail": "refresh_token + DPoP 私钥%s"
                                       % ("齐全" if fa.usable(data) else "缺失")}}
        try:
            token = fa.ensure_token(db, account)
            stages["token"] = {"ok": bool(token.get("access_token")),
                               "detail": "access 剩余 %d 秒"
                               % max(0, int(fa.expires_at_of(token) - time.time()))}
        except Exception as exc:  # noqa: BLE001
            stages["token"] = {"ok": False,
                               "detail": str(getattr(exc, "message", exc))[:120]}
        try:
            slots = client.account_slots(
                str(data.get("access_token") or ""), data.get("dpop_jwk") or {},
                installation_id=str(data.get("installation_id") or ""),
                identity=str(data.get("identity") or ""))
            stages["slots"] = {"ok": bool(slots),
                               "detail": "槽位信息已返回" if slots else "上游未返回槽位"}
        except Exception as exc:  # noqa: BLE001
            stages["slots"] = {"ok": False, "detail": str(exc)[:120]}
        return {"account_id": account.id, "account": account.name,
                "ok": all(bool(s.get("ok")) for s in stages.values()),
                "stages": stages}

    def inject(self, db, account_id):
        return {"ok": False, "supported": False,
                "summary": "FreeCode 登录态由客户端自己维护，网关不回写（避免互相顶掉）"}

    def export(self, db, ids=None):
        wanted = {int(x) for x in (ids or [])} if ids else None
        items = []
        for account in accounts_for(db):
            if wanted is not None and int(account.id or 0) not in wanted:
                continue
            data = fa.load(account)
            items.append({"name": account.name, "uid": account.uid,
                          "refresh_token": data.get("refresh_token"),
                          "dpop_jwk": data.get("dpop_jwk"),
                          "installation_id": data.get("installation_id")})
        return {"platform": endpoints.PLATFORM, "count": len(items), "items": items}


class FreecodeClientProbe:
    def dirs(self) -> list[str]:
        return list(paths.existing_dirs())

    def probe(self) -> dict:
        return {"platform": endpoints.PLATFORM, "dirs": self.dirs(),
                "session_file": str(paths.session_file()),
                "session_exists": paths.session_file().exists()}

    def schema(self) -> list[dict]:
        return []

    def read(self, key: str):
        return None

    def write(self, key: str, value) -> dict:
        return {"supported": False, "summary": "FreeCode 客户端参数只读"}


class FreecodeGateway:
    """网关主体。`gateway.py` 才是真正干活的地方，这里只做契约转发。"""

    #: ★ Protocol 要求
    platform_id = endpoints.PLATFORM

    def __init__(self, realm: str = ""):
        self.realm = realm

    def chat_completions(self, request, body):
        from admin.platform.freecode import gateway as impl

        return impl.chat_completions(request)

    def responses(self, request, body):
        from admin.platform.freecode import gateway as impl

        return impl.responses(request)

    def messages(self, request, body):
        from admin.platform.freecode import gateway as impl

        return impl.messages(request)

    def count_tokens(self, request, body):
        from admin.platform.freecode import gateway as impl

        return impl.count_tokens(request)

    def list_models(self, request):
        from admin.platform.freecode import gateway as impl

        return impl.list_models(request)

    def balance(self, request):
        from admin.platform.freecode import gateway as impl

        return impl.balance(request)

    def account_extras(self, db, accounts) -> dict:
        """账号池每行额外字段（通用钩子，见 admin/routers/accounts.py）。

        账号列只显示**账号自己的**邀请码：平台级设置是公开页/平台卡片用的，
        不能再冒充每号码（上游只认网页 cookie，账号 token 取不到每号码）。
        额度百分比来自凭证里缓存的 usage —— 列表刷新时就能显示 99.944%。
        """
        current = invite_service.current(db)
        platform_code = str(current.get("invite_code") or "")
        platform_link = str(current.get("invite_url") or "")
        out: dict = {}
        for account in accounts:
            try:
                data = fa.load(account)
            except Exception:  # noqa: BLE001 - 凭证坏了不影响其它字段
                data = {}
            own = invite_service.account_current(account)
            code = own["invite_code"]
            link = own["invite_url"]
            item: dict = {
                "invite_editable": True,
                "invite_source": "account" if own["enabled"] else "",
                "invite_override_code": own["invite_code"],
                "invite_override_url": own["invite_url"],
                "invite_platform_code": platform_code,
                "invite_platform_url": platform_link,
            }
            if code or link:
                item["invite_code"] = code
                item["invite_url"] = link
            profile = _profile_of(data)
            if profile:
                item["plan"] = str(profile.get("tier") or "")
                item["email"] = str(profile.get("email") or "")
                item["plan_expires_at"] = str(profile.get("expiresAt") or "")
            percent, used, resets = _usage_percent(data)
            if percent is not None:
                item["quota_percent"] = percent
                item["quota_used_percent"] = used
                item["quota_resets_at"] = resets
            slots = data.get("slots") if isinstance(data.get("slots"), dict) else {}
            try:
                limit = int(slots.get("limit") or 0)
                active = int(slots.get("active") or 0)
            except (TypeError, ValueError):
                limit, active = 0, 0
            if limit > 0:
                item["slot_limit"] = limit
                item["slot_active"] = max(0, active)
            if item:
                out[int(account.id)] = item
        return out

    def account_ops(self):
        return FreecodeAccountOps(self.realm)

    def task_runners(self) -> dict:
        return {"freecode_keepalive": _task_keepalive,
                "freecode_refresh_quota": _task_refresh_quota}

    def client_probe(self):
        return FreecodeClientProbe()

    def overview_cards(self, db) -> list[dict]:
        data = FreecodeAccountOps(self.realm).list(db)
        summary = data.get("summary") or {}
        return [{"title": "FreeCode 账号",
                 "value": "%d / %d" % (summary.get("active", 0), summary.get("total", 0)),
                 "hint": "活跃 / 总数；免费模型按槽位限流"}]