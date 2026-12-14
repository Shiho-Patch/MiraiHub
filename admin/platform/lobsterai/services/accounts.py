"""LobsterAI 凭证与账号池。

## 一个号只有一套凭证，但它是**有寿命的 JWT**

| 字段 | 用途 | 备注 |
|---|---|---|
| `token`（`eyJ…`） | `/api/proxy/v1/*` 模型调用 + 所有 `/api/*` | accessToken，约 30 天 |
| `refresh_token` | 换新的 accessToken | 约 180 天 |
| `user_id` / `installation_uuid` | 模型与余额接口的 query 参数 | 缺了会降级成匿名口径 |

和 QuWork 最大的不同：QuWork 的 `sk-…` 永不过期（所以 `ensure_token` 只挡空值），
LobsterAI 的 accessToken **会过期**，所以 `ensure_token()` 在临期时会真的去
`/api/auth/refresh` 续一次 —— 否则用户会看到「昨天还能用、今天全 401」。

## 额度口径：积分（credits），不是美元

`/api/user/profile-summary` 回 `totalCreditsRemaining = 1344.9858`，
而 `/api/models/pricing-catalog` 里 `creditsPerYuan = 100`。

所以 1 积分 = 0.01 元。账号表的 `balance_remain` / `balance_total` 是**整数列**，
统一存**积分取整**（`round(credits)`）—— 换算成元再存会丢两位精度，
而「把 1344.98 写成 13」这种静默截断是最难查的一类账错。
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.lobsterai.core import client, endpoints

logger = logging.getLogger("admin.platform.lobsterai.accounts")
PLATFORM = endpoints.PLATFORM

#: 额度快照新鲜窗口（秒）。TTL 内直接读快照，避免列表接口打上游。
QUOTA_TTL = 120
#: accessToken 提前多少秒续期（30 天寿命，提前 1 天足够）
REFRESH_AHEAD_SECONDS = 86400


# ---------------------------------------------------------------------------
# 凭证读写
# ---------------------------------------------------------------------------
def credentials_of(account: Account) -> dict:
    try:
        data = json.loads(account.auth_json or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def token_of(data: dict) -> str:
    """模型调用用的 accessToken。"""
    return str(data.get("token") or data.get("access_token") or "")


def refresh_token_of(data: dict) -> str:
    return str(data.get("refresh_token") or "")


def realm_of(account: Account) -> str:
    return str(getattr(account, "domain", "") or "")


def mask_key(value: str, keep: int = 8) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= keep * 2:
        return text[:keep] + "***"
    return text[:keep] + "*" * 8 + text[-6:]


def key_identity(key: str) -> str:
    import hashlib

    return "lb-tk-" + hashlib.sha256(str(key or "").encode()).hexdigest()[:12]


def identity_of(data: dict) -> dict:
    """把 auth_json 里与设备/身份相关的字段打包给 client 用。"""
    return {
        "token": token_of(data),
        "user_id": str(data.get("user_id") or ""),
        "yid": str(data.get("yid") or ""),
        "installation_uuid": str(data.get("installation_uuid") or ""),
        "version": str(data.get("version") or ""),
        "first_keyfrom": str(data.get("first_keyfrom") or ""),
        "latest_keyfrom": str(data.get("latest_keyfrom")
                              or data.get("first_keyfrom") or ""),
    }


def expires_at_of(data: dict) -> int:
    """accessToken 的到期时间（秒）；优先读落库值，读不到就解 JWT。"""
    stored = int(data.get("expires_at") or 0)
    if stored:
        return stored
    from admin.platform.lobsterai.services import scan as lb_scan

    return lb_scan.token_expires_at(token_of(data))


def token_valid(data: dict) -> bool:
    """这个 token 现在还能用吗（含提前续期窗口）。"""
    if not token_of(data):
        return False
    expires = expires_at_of(data)
    if not expires:
        # 解不出 exp：当作「未知但可用」，交给上游 401 来判定，
        # 别在本地把能用的号拦掉
        return True
    return expires - time.time() > REFRESH_AHEAD_SECONDS


def ensure_token(db: Session, account: Account) -> dict:
    """确认这个号有可用的 accessToken；临期就续一次。

    续期失败**不清号**（可能是上游临时故障），只把旧 token 交出去 ——
    真过期了上游会回 401，上层会冷却换号。
    """
    data = credentials_of(account)
    if not token_of(data):
        raise client.UpstreamError(
            "账号缺少 accessToken，请重新扫描本机或粘贴凭证",
            status=401, kind="auth")
    if token_valid(data):
        return data
    fresh = refresh_account(db, account)
    return fresh or data


def refresh_account(db: Session, account: Account) -> dict | None:
    """调 `/api/auth/refresh` 续期，成功则写回 `auth_json`。"""
    data = credentials_of(account)
    refresh = refresh_token_of(data)
    if not refresh:
        logger.info("LobsterAI 号 %s 没有 refresh_token，无法续期", account.id)
        return None
    try:
        payload = client.refresh_token(refresh,
                                       account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        logger.info("LobsterAI 续期失败 acc=%s：%s", account.id,
                    exc.message[:120])
        return None
    access = str(payload.get("accessToken") or "")
    if not access:
        return None
    data["token"] = access
    if payload.get("refreshToken"):
        data["refresh_token"] = str(payload["refreshToken"])
    from admin.platform.lobsterai.services import scan as lb_scan

    data["expires_at"] = lb_scan.token_expires_at(access)
    _apply_user(data, payload.get("user") or {})
    account.auth_json = json.dumps(data, ensure_ascii=False)
    account.last_sync_at = datetime.utcnow()
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    return data


def _apply_user(data: dict, user: dict) -> None:
    """把上游回的 user（或本机 auth_user）里认得的字段写进凭证。"""
    if not isinstance(user, dict):
        return
    for source, target in (("userId", "user_id"), ("id", "user_id"),
                           ("yid", "yid"), ("phone", "phone"),
                           ("nickname", "nickname"),
                           ("accountMode", "account_mode")):
        value = user.get(source)
        if value in (None, ""):
            continue
        data.setdefault(target, str(value))


# ---------------------------------------------------------------------------
# 额度
# ---------------------------------------------------------------------------
def quota_is_fresh(account: Account) -> bool:
    synced = getattr(account, "credits_synced_at", None)
    if synced is None:
        return False
    return (datetime.utcnow() - synced).total_seconds() < QUOTA_TTL


def snapshot_of(account: Account) -> dict:
    try:
        snap = json.loads(account.credits_snapshot or "{}")
    except (ValueError, TypeError):
        snap = {}
    return snap if isinstance(snap, dict) else {}


def apply_balance(account: Account, billing: dict) -> None:
    """积分 → 整数列（**不能直接写浮点**，整数列会静默截断）。"""
    remain = int(round(float(billing.get("credits") or 0)))
    account.balance_remain = remain
    # 上游只给「剩余」，没有「总额」概念（订阅+活动+赠送是分项），
    # 所以总额记「剩余」——不要编一个上限出来
    account.balance_total = remain
    account.credits_synced_at = datetime.utcnow()
    account.balance_synced_at = datetime.utcnow()
    account.last_sync_at = datetime.utcnow()
    account.credits_snapshot = json.dumps(billing, ensure_ascii=False)[:20000]


def sync_quota(db: Session, account: Account) -> dict:
    """刷新余额（+ 可选：用最新身份刷新一次凭证）。"""
    try:
        data = ensure_token(db, account)
    except client.UpstreamError as exc:
        return {"ok": False, "error": exc.to_dict()}
    identity = identity_of(data)
    try:
        billing = client.fetch_balance(identity,
                                       account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        return {"ok": False, "error": exc.to_dict()}
    apply_balance(account, billing)
    _apply_user(data, {"userId": billing.get("user_id"),
                       "nickname": billing.get("nickname")})
    account.auth_json = json.dumps(data, ensure_ascii=False)
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    return {"ok": True, "billing": billing}


def account_points(account: Account) -> int:
    """积分口径 = `balance_remain`（整列，1 积分 = 0.01 元）。"""
    return int(getattr(account, "balance_remain", 0) or 0)


# ---------------------------------------------------------------------------
# 账号池
# ---------------------------------------------------------------------------
def accounts_for(db: Session, realm: str = "") -> list[Account]:
    query = db.query(Account).filter(Account.platform == PLATFORM)
    if realm:
        query = query.filter(Account.domain == realm)
    return query.order_by(Account.id.asc()).all()


def select(db: Session, realm: str = "", mark_picked: bool = False) -> Account | None:
    """最简单的选号（网关热路径用 `shared.select_account`，这里只给管理接口）。"""
    now = datetime.utcnow()
    for account in accounts_for(db, realm):
        if (getattr(account, "status", "") or "") != "active":
            continue
        cool = getattr(account, "cool_until", None)
        if cool and cool > now:
            continue
        if mark_picked:
            account.last_used_at = now
            db.commit()
        return account
    return None


def public_view(account: Account, *, quota: dict | None = None) -> dict:
    """给前端的视图（**不含任何完整令牌**）。"""
    data = credentials_of(account)
    snap = quota if quota is not None else snapshot_of(account)
    remaining = expires_at_of(data)
    return {
        "id": account.id,
        "name": account.name,
        "uid": account.uid,
        "realm": realm_of(account),
        "status": getattr(account, "status", "") or "",
        "api_key": mask_key(token_of(data)),
        "base_url": endpoints.SERVER_BASE + endpoints.PROXY_PREFIX,
        "balance_remain": int(getattr(account, "balance_remain", 0) or 0),
        "balance_total": int(getattr(account, "balance_total", 0) or 0),
        "credits": int(getattr(account, "balance_remain", 0) or 0),
        "credits_yuan": round(float(
            getattr(account, "balance_remain", 0) or 0)
            / float(endpoints.CREDITS_PER_YUAN), 2),
        "points": account_points(account),
        "phone": str(data.get("phone") or ""),
        "user_id": str(data.get("user_id") or ""),
        "account_mode": str(data.get("account_mode") or ""),
        "has_refresh_token": bool(refresh_token_of(data)),
        "expires_at": remaining or None,
        "expires_in": max(0, remaining - int(time.time())) if remaining else 0,
        "quota_live": bool(snap),
        "billing": snap if isinstance(snap, dict) else {},
        "last_sync_at": account.last_sync_at.isoformat()
        if account.last_sync_at else None,
    }


def summarize(rows: list[dict]) -> dict:
    total = len(rows)
    active = sum(1 for r in rows if r.get("status") == "active")
    return {
        "total": total,
        "active": active,
        "disabled": total - active,
        "balance_remain": sum(int(r.get("balance_remain") or 0) for r in rows),
        "balance_total": sum(int(r.get("balance_total") or 0) for r in rows),
        "credits": sum(int(r.get("credits") or 0) for r in rows),
        "points": sum(int(r.get("points") or 0) for r in rows),
        "refreshable": sum(1 for r in rows if r.get("has_refresh_token")),
    }


# ---------------------------------------------------------------------------
# 导入 / 导出
# ---------------------------------------------------------------------------
def _upsert(db: Session, record: dict) -> tuple[Account, bool]:
    token = str(record.get("token") or record.get("access_token") or "")
    if not token:
        raise ValueError("凭证缺少 token（LobsterAI 的 accessToken / eyJ…）")
    uid = str(record.get("uid") or key_identity(token))
    existing = (db.query(Account)
                .filter(Account.platform == PLATFORM, Account.uid == uid)
                .first())
    created = existing is None
    if created:
        existing = Account(platform=PLATFORM, uid=uid, status="active")
        db.add(existing)
    data = credentials_of(existing) if not created else {}
    data["token"] = token
    data["uid"] = uid
    if record.get("refresh_token"):
        data["refresh_token"] = str(record["refresh_token"])
    for key in ("user_id", "yid", "phone", "nickname", "account_mode",
                "installation_uuid", "first_keyfrom", "version"):
        value = record.get(key)
        if value not in (None, ""):
            data[key] = str(value)
    if record.get("points") is not None:
        data["points"] = int(record.get("points") or 0)
    from admin.platform.lobsterai.services import scan as lb_scan

    data["expires_at"] = lb_scan.token_expires_at(token)
    existing.auth_json = json.dumps(data, ensure_ascii=False)
    existing.name = str(record.get("name") or existing.name
                        or "LobsterAI %s" % str(token)[-6:])
    existing.domain = str(record.get("realm") or existing.domain or "")
    existing.status = "active"
    existing.last_sync_at = datetime.utcnow()
    db.commit()
    db.refresh(existing)
    return existing, created


def import_record(db: Session, record: dict) -> tuple[Account, bool]:
    """导入一条凭证。返回 `(账号, 是否新建)`。"""
    if not isinstance(record, dict):
        raise ValueError("凭证必须是对象")
    return _upsert(db, record)


def import_local(db: Session, *, sync: bool = True) -> dict:
    """把本机客户端里的 accessToken 全部导入（幂等）。

    `sync=True` 时顺手刷一次余额 —— 导入是用户主动触发的低频操作，
    多一次上游调用换来「导完立刻看到积分」值得。刷不到也不影响导入结果
    （首次导入显示 0 积分，后端任务会在 TTL 后补上）。
    """
    from admin.platform.lobsterai.services import scan as lb_scan

    candidates = lb_scan.import_candidates()
    imported: list[dict] = []
    errors: list[str] = []
    for candidate in candidates:
        try:
            account, created = _upsert(db, candidate)
            entry = {"id": account.id, "name": account.name,
                     "created": created,
                     "api_key": mask_key(candidate["token"])}
            if sync:
                quota = sync_quota(db, account)
                if quota.get("ok"):
                    entry["credits"] = int(
                        round(float((quota.get("billing") or {})
                                    .get("credits") or 0)))
                else:
                    entry["quota_error"] = (
                        (quota.get("error") or {}).get("message") or "")[:120]
            imported.append(entry)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc)[:160])
    ok = bool(imported)
    return {
        "ok": ok,
        "imported": len(imported),
        "scanned": len(candidates),
        "created": sum(1 for row in imported if row["created"]),
        "updated": sum(1 for row in imported if not row["created"]),
        "items": imported,
        "errors": errors,
        "reason": "" if ok else ("no_plain_credential" if not candidates else
                                 "import_failed"),
        "hint": "" if ok else ("没读到 accessToken：先在客户端登录一次"
                               "（登录成功才会写 lobsterai.sqlite 的 "
                               "kv.auth_tokens），或到「导入」里粘贴 eyJ…"),
    }


def export_accounts(db: Session, ids=None) -> dict:
    """导出（含明文令牌，调用方负责 `export_guard` 脱敏）。"""
    rows = accounts_for(db)
    if ids:
        wanted = {int(i) for i in ids}
        rows = [row for row in rows if int(row.id) in wanted]
    accounts = []
    for account in rows:
        data = credentials_of(account)
        accounts.append({
            "id": account.id,
            "name": account.name,
            "uid": account.uid,
            "platform": PLATFORM,
            "realm": realm_of(account),
            "token": token_of(data),
            "refresh_token": refresh_token_of(data),
            "user_id": str(data.get("user_id") or ""),
            "yid": str(data.get("yid") or ""),
            "phone": str(data.get("phone") or ""),
            "installation_uuid": str(data.get("installation_uuid") or ""),
            "credits": account_points(account),
            "status": account.status,
            "balance_remain": account.balance_remain,
            "balance_total": account.balance_total,
        })
    return {"format": "backup", "platform": PLATFORM, "exported_at":
            datetime.utcnow().isoformat() + "Z", "accounts": accounts,
            "count": len(accounts)}


def stats(db: Session) -> dict:
    views = [public_view(row) for row in accounts_for(db)]
    return summarize(views)
