"""千问办公凭证与账号池。

## 凭证形态（`Account.auth_json`）

    {
      "token": "eyJ…",                     # access token（JWT）
      "refresh_token": "…",                # **必须有**，否则这个号过期即报废
      "expires_at": 1794...,                # 秒；不可靠时以 JWT 的 exp 为准
      "refresh_token_expires_at": 1794...,
      "uid": "…",                          # COSY 身份 JSON 必需，没有它发不出对话
      "name": "…",
      "email": "…",
      "machine_id": "…",                   # 账号级 UUID，一机一值
      "source": "device" / "import" / "export"
    }

## 24 小时提前量（**这条是账号报废级的**）

recon §3.4 的实测结论：refresh_token **只在 access 有效期内可用**。跨过 access
过期点之后，再刷新会得到 `401 INVALID_REFRESH_TOKEN` /
`invalid_grant:令牌未激活或缺少用户ID`，整个号只能人工重登。
所以这里不是「快过期才刷」（5 分钟窗口那种写法），而是**提前 24 小时**。

## RT 轮换

每次刷新都返回新 RT，必须落盘；旧 RT 不会立即作废（实测同一 RT 并发 3 次均 200），
但不能当保证。刷新被**明确判死**（401/403 或文案命中 `INVALID_REFRESH_TOKEN` /
`invalid_grant`）时打「凭证退场」标记，之后不再反复撞刷新端点 ——
access 没到期前这个号还能继续用。
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from admin.models import Account
from admin.account_tags import dump_tags, parse_tags
from admin.security import clean_display_name
from admin.platform.qwenwork.core import client, endpoints

logger = logging.getLogger("admin.platform.qwenwork.accounts")

PLATFORM = endpoints.PLATFORM

#: 刷新提前量：**24 小时**（不是 5 分钟）。见模块 docstring。
REFRESH_AHEAD_S = 24 * 3600
#: 额度快照新鲜窗口（秒）。列表是高频读，每次全量拉上游会打爆它。
QUOTA_TTL = 60
#: 钱包坏读的重试间隔（recon §8.4 写的 400ms）
CREDIT_RETRY_DELAY_S = 0.4
#: 判定「坏读」的余额阈值：`quota.remaining > 0.005` 说明钱包读数不可信
MISREAD_EPSILON = 0.005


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
    return str(data.get("token") or "")


def refresh_token_of(data: dict) -> str:
    return str(data.get("refresh_token") or "")


def uid_of(data: dict) -> str:
    return str(data.get("uid") or "")


def machine_id_of(data: dict) -> str:
    """机器标识（COSY 头要带）。没有就生成一个 —— **调用方负责落盘**。

    每次签名换一个新机器 id 是明显的脚本特征（上游按「同账号不同设备」计数），
    所以导入时一定先写一个稳定的值。
    """
    mid = str(data.get("machine_id") or "")
    return mid or str(uuid.uuid4())


def is_retired(data: dict) -> bool:
    """「凭证退场」标记：刷新端点已明确判死，别再撞它。"""
    return bool(data.get("refresh_retired_at"))


def _epoch(value) -> int:
    """到期时间归一成 epoch 秒。

    上游单位不统一（毫秒 / 秒 / 数字串 / ISO 串），判据只有一条：
    数字 > 1e11 当毫秒。
    """
    if value is None or value == "" or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        number = float(value)
        return int(number / 1000.0 if number > 1e11 else number)
    text = str(value).strip()
    if not text:
        return 0
    if text.replace(".", "", 1).isdigit():
        return _epoch(float(text))
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return 0


def token_expiry(data: dict) -> int:
    """access token 的到期时刻（epoch 秒）。

    JWT 的 `exp` **优先**于 `expires_at`：上游下发的 `expires_at` 偶发缺失或
    与令牌不一致，而 exp 是令牌自己承认的过期点（recon §3.4）。
    """
    jwt = client.jwt_expiry(token_of(data))
    return int(jwt or _epoch(data.get("expires_at")))


def ensure_token(db: Session, account: Account, *, force: bool = False) -> dict:
    """保证 access token 可用：临期就刷新，刷不动抛 `UpstreamError(kind="auth")`。

    `force=True` 跳过「还没到期就直接用」的短路：上游回 401 时本地
    `expires_at` 往往还在有效期里（令牌被轮换 / 另一端登录顶掉都不改这个字段）。
    """
    data = credentials_of(account)
    token = token_of(data)
    now = int(time.time())
    expires = token_expiry(data)

    if not force:
        if token and expires and expires - now > REFRESH_AHEAD_S:
            return data
        if token and not expires:
            # 不知道有效期的令牌（非 JWT 且无 expires_at）：当作可用，
            # 真被上游拒了由调用方的 401 分支强制刷新。
            return data

    refresh = refresh_token_of(data)
    if is_retired(data) and not force:
        raise client.UpstreamError(
            "该账号的 refresh_token 已被上游判死（退场标记），access 到期后只能重新授权",
            status=401, kind="auth",
            detail="refresh_retired_at=%s" % data.get("refresh_retired_at"))
    if not refresh:
        raise client.UpstreamError("凭证缺少 refresh_token，需要重新授权",
                                   status=401, kind="auth")

    try:
        # 两种 refresh_token 走两个端点，不能混：
        #   · `ory_rt_…`  客户端 OAuth（Hydra）签的，走 `/auth/oauth/token`；
        #   · 其它（设备流）走 `deviceToken/refresh`。
        # 把 OAuth 的 RT 丢给 deviceToken 端点，上游回 INVALID_REFRESH_TOKEN，
        # 会被误判成「这个号废了」并打上退场标记 —— 那是把好号写死。
        if refresh.startswith("ory_"):
            from admin.platform.qwenwork.services import client_auth

            fresh = client_auth.oauth_refresh(refresh)
        else:
            fresh = client.refresh_device_token(refresh)
    except client.UpstreamError as exc:
        text = ("%s %s" % (exc.message, exc.detail)).lower()
        retired = exc.status in (401, 403) or any(
            mark in text for mark in client.RETIRED_MARKS)
        if retired:
            data["refresh_retired_at"] = int(time.time())
            data["refresh_retired_reason"] = str(exc.message)[:200]
            account.auth_json = json.dumps(data, ensure_ascii=False)
            try:
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
        raise client.UpstreamError("令牌续期失败：%s" % exc.message,
                                   status=exc.status or 401, kind="auth",
                                   detail=exc.detail) from exc

    data["token"] = fresh.get("token") or ""
    # RT 轮换必须落盘：新 RT 没写回去，下一次刷新就用旧值，几次之后彻底刷不动
    if fresh.get("refresh_token"):
        data["refresh_token"] = fresh["refresh_token"]
        # 拿到新 RT 说明这个号又活了 —— 不清退场标记的话，重登之后仍被判不可刷新
        data.pop("refresh_retired_at", None)
        data.pop("refresh_retired_reason", None)
    expires = client.jwt_expiry(data["token"]) or _epoch(fresh.get("expires_at"))
    if expires:
        data["expires_at"] = int(expires)
    refresh_expires = _epoch(fresh.get("refresh_token_expires_at"))
    if refresh_expires:
        data["refresh_token_expires_at"] = int(refresh_expires)
    account.auth_json = json.dumps(data, ensure_ascii=False)
    account.last_sync_at = datetime.utcnow()
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    logger.info("千问办公账号 %s 令牌已续期（新 RT 已落盘）", account.id)
    return data


def apply_context(data: dict, context: dict) -> dict:
    """把 account-context 的 uid / 名称 / 邮箱补进凭证（就地修改并返回）。"""
    root = context.get("data") if isinstance(context.get("data"), dict) else context
    user = root.get("user") if isinstance(root, dict) else None
    if isinstance(user, dict):
        data["uid"] = str(data.get("uid") or user.get("id") or "")
        data["name"] = str(data.get("name") or user.get("name")
                            or user.get("username") or "")
        data["email"] = str(data.get("email") or user.get("email") or "")
        data["tier"] = str(user.get("tier") or "")
        # 企业版标记（`data.user.is_biz`，见 docs/qwenwork-upstream-recon.md §account-context）。
        # 以前这里只存 tier、把 is_biz 丢了，于是号池里「企业版 / 个人版」完全分不开。
        # 取值口径放宽：上游可能是 true / 1 / "1" / "true"，都算企业版。
        data["is_biz"] = _truthy(user.get("is_biz"))
    plan = root.get("plan") if isinstance(root, dict) else None
    if isinstance(plan, dict):
        data["plan"] = str(plan.get("name") or plan.get("pid") or "")
    return data


#: 企业版账号默认打的标签（与人工在后台打的同名标签一致，便于筛选/批量操作）。
ENTERPRISE_TAG = "企业版"


def _truthy(value) -> bool:
    """上游布尔字段的宽松判定：True / 1 / "1" / "true" / "yes" 都算真。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes", "y", "on")


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------
def import_record(db: Session, record: dict, *,
                  profile: dict | None = None,
                  allow_no_refresh: bool = False) -> dict:
    """导入一条凭证（设备授权结果 / 备份还原 / 手工粘贴都走这里）。

    `profile` 可由调用方预先批量取好再传进来（批量导入的主要耗时就是这次
    上游往返，逐条串行拉会让人以为「导入卡死」）。

    `allow_no_refresh` 只给**浏览器接力登录**开（2026-12-23 起网页登录只给会话
    凭证、不给 refresh_token）：这类号能用到 access 过期为止，到期只能重登。
    设备授权/备份还原仍然必须有 RT —— 那条链路能续期，没必要退化成一次性号。
    """
    if not isinstance(record, dict):
        raise ValueError("凭证必须是对象")
    # 设备流响应里 access token 有两个名字（`token` / `device_token`）
    token = str(record.get("token") or record.get("device_token")
                or record.get("access_token") or "").strip()
    if not token:
        raise ValueError("凭证缺少 token")
    refresh = str(record.get("refresh_token") or "").strip()
    if not refresh and not allow_no_refresh:
        # 没有 RT 的号 24 小时后就报废（recon §3.3 把 RT 缺失视为失败）。
        # 收进来只会变成「一个必然过期且救不回来的号」。
        raise ValueError(
            "凭证缺少 refresh_token：千问办公靠它续期，没有 RT 的号过期后无法恢复")

    payload = {
        "token": token,
        "refresh_token": refresh,
        "expires_at": _epoch(record.get("expires_at")) or client.jwt_expiry(token),
        "refresh_token_expires_at": _epoch(record.get("refresh_token_expires_at")),
        "uid": str(record.get("uid") or record.get("user_id") or ""),
        "name": str(record.get("name") or ""),
        "email": str(record.get("email") or ""),
        "machine_id": str(record.get("machine_id") or ""),
        "source": str(record.get("source") or "import"),
    }
    if not refresh:
        # 没有 RT 的号：打上「不可续期」标记，续期任务会跳过它而不是反复撞刷新端点
        payload["renewable"] = False
    if not payload["machine_id"]:
        # **一号一设备码**：按 uid 稳定派生（客户端授权导入就是这条路），
        # 绝不能落回「整机共用一个」——那样多号在上游眼里是同一台设备。
        from admin.platform.qwenwork.services import identity

        payload["machine_id"] = identity.derive_machine_id(
            payload["uid"], payload.get("machine_salt") or "")

    # 补 uid / 昵称：设备授权只回 uid，昵称要另外查；手工粘贴的 token 可能两样都缺。
    # uid 是 COSY 身份 JSON 的必需输入，没有它**发不出任何对话请求**。
    if profile is None and (not payload["uid"] or not payload["name"]):
        try:
            profile = client.fetch_account_context(token)
        except client.UpstreamError as exc:
            if not payload["uid"]:
                raise ValueError("无法校验凭证：%s" % exc.message) from exc
            profile = {}
    if profile:
        apply_context(payload, profile)
    if not payload["expires_at"]:
        payload["expires_at"] = int(time.time()) + 3600

    account = _upsert(db, payload)
    return {"ok": True, "account_id": account.id, "uid": payload["uid"],
            "name": account.name, "account": account}


def _prefetch_profiles(records: list[dict], workers: int = 16) -> dict[int, dict]:
    """并发预取每条记录的 account-context。

    批量导入唯一的上游往返就是这一步；串行拉 500 个号要好几分钟，
    前端一直显示「导入中」。取失败的**不放进结果**，交给
    `import_record` 自己再试一次（保持原来的报错语义）。
    """
    from concurrent.futures import ThreadPoolExecutor

    todo = []
    for index, record in enumerate(records):
        token = str(record.get("token") or record.get("device_token")
                    or record.get("access_token") or "")
        if token:
            todo.append((index, token))
    if not todo:
        return {}

    def _one(item):
        index, token = item
        try:
            return index, client.fetch_account_context(token)
        except Exception:  # noqa: BLE001 - 单条失败不阻断整批
            return index, None

    out: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(todo)))) as pool:
        for index, profile in pool.map(_one, todo):
            if profile:
                out[index] = profile
    return out


def import_batch(db: Session, text: str) -> dict:
    """批量导入（JSONL 或 JSON 数组，与 `export` 的输出严格对称）。"""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0, "total": 0,
                "errors": ["没有提供任何凭证"]}
    records: list[dict] = []
    try:
        parsed = json.loads(text)
    except Exception:  # noqa: BLE001
        parsed = None
    if isinstance(parsed, list):
        records = [row for row in parsed if isinstance(row, dict)]
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(obj, dict):
                records.append(obj)
    if not records:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0, "total": 0,
                "errors": ["没有解析出任何账号记录（应为 JSONL 或 JSON 数组）"]}

    added = updated = failed = 0
    errors: list[str] = []
    profiles = _prefetch_profiles(records)
    for index, record in enumerate(records):
        uid = str(record.get("uid") or record.get("user_id") or "")
        existed = bool(uid) and db.query(Account).filter(
            Account.platform == PLATFORM, Account.uid == uid).first() is not None
        try:
            import_record(db, record, profile=profiles.get(index))
            if existed:
                updated += 1
            else:
                added += 1
        except Exception as exc:  # noqa: BLE001 - 单条失败不阻断其余
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            failed += 1
            errors.append("跳过一条：%s" % str(exc)[:120])
    return {"ok": failed == 0, "added": added, "updated": updated,
            "failed": failed, "total": len(records), "errors": errors[:20]}


def _upsert(db: Session, payload: dict) -> Account:
    """按 `(platform, uid)` 幂等写入。"""
    uid = payload["uid"]
    existing = None
    if uid:
        existing = db.query(Account).filter(
            Account.platform == PLATFORM, Account.uid == uid).first()
    if existing is None:
        existing = Account(platform=PLATFORM,
                           name=clean_display_name(payload["name"] or uid or "千问办公"),
                           uid=uid or "", status="active")
        db.add(existing)
    existing.name = clean_display_name(
        payload["name"] or existing.name or uid or "千问办公")
    existing.uid = uid or existing.uid
    existing.domain = ""
    existing.auth_json = json.dumps(payload, ensure_ascii=False)
    existing.status = "active"
    existing.last_sync_at = datetime.utcnow()
    # 企业版：上游 `is_biz` 为真时写 `enterprise_id` + 默认打「企业版」标签。
    # 标签只在**还没有**标签时写：人工在后台打的标签不能被一次重新授权冲掉。
    if _truthy(payload.get("is_biz")):
        if not (existing.enterprise_id or "").strip():
            existing.enterprise_id = str(payload.get("uid") or uid or "")
        if not (getattr(existing, "tags", "") or "").strip():
            existing.tags = dump_tags([ENTERPRISE_TAG])
    db.commit()
    db.refresh(existing)
    # 入库后后台补刷额度：导入/授权落库原来只写凭证，余额保持 0，
    # 用户得手动点一次「刷新额度」才看到数字。
    try:
        from admin.platform import shared as _shared

        _shared.schedule_import_refresh(PLATFORM, [existing.id])
    except Exception:  # noqa: BLE001 - 补刷排队失败不影响导入结果
        pass
    return existing


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
def accounts_for(db: Session) -> list[Account]:
    return (db.query(Account).filter(Account.platform == PLATFORM)
            .order_by(Account.id.asc()).all())


def get_account(db: Session, account_id) -> Account | None:
    return db.query(Account).filter(
        Account.id == int(account_id), Account.platform == PLATFORM).first()


def export_record(account: Account, *, reveal: bool = False) -> dict:
    """单个号 → 可导出记录（与 `import_record` 对称）。

    千问办公的凭证只能来自设备授权，所以导出的真实用途是**换机器搬号池**。
    `reveal=True` 才带 token / refresh_token / machine_id ——
    少了 `machine_id`，搬过去的号会被上游当成「换了设备」。
    """
    data = credentials_of(account)
    token = token_of(data)
    record: dict = {
        "platform": PLATFORM,
        "uid": str(account.uid or data.get("uid") or ""),
        "name": str(getattr(account, "name", "") or data.get("name") or ""),
        "status": getattr(account, "status", "") or "",
        "balance_remain": int(getattr(account, "balance_remain", 0) or 0),
        "balance_total": int(getattr(account, "balance_total", 0) or 0),
        "expires_at": int(token_expiry(data) or 0),
        "refresh_retired": is_retired(data),
    }
    email = str(data.get("email") or "")
    if email:
        if reveal:
            record["email"] = email
        else:
            local, _, domain = email.partition("@")
            record["email"] = ("%s***@%s" % (local[:2], domain)) if domain else "***"
    if reveal:
        if not token:
            return {}
        record["token"] = token
        record["refresh_token"] = refresh_token_of(data)
        record["refresh_token_expires_at"] = int(
            _epoch(data.get("refresh_token_expires_at")) or 0)
        record["machine_id"] = machine_id_of(data)
        record["source"] = str(data.get("source") or "export")
    return record


def select(db: Session, *, mark_picked: bool = False) -> Account | None:
    """选一个可用账号（跳过冷却/禁用）。管理接口的「挑个号试试」用它。"""
    now = datetime.utcnow()
    for account in accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        cool_until = getattr(account, "cool_until", None)
        if cool_until and cool_until > now:
            continue
        if mark_picked:
            account.last_used_at = now
            db.commit()
        return account
    return None


def public_view(account: Account, *, usage: dict | None = None) -> dict:
    """给前端的账号视图（**不含 token**）。"""
    data = credentials_of(account)
    snapshot = usage if isinstance(usage, dict) else _snapshot(account)
    # 快照里没有就从统一列回落到 DB 值：只读快照会让「刚导入、还没刷过额度」
    # 的号显示成 0，看起来像没额度。
    remaining = float(snapshot.get("remaining") or snapshot.get("paid")
                      or getattr(account, "balance_remain", 0) or 0)
    total = float(snapshot.get("total")
                  or getattr(account, "balance_total", 0) or 0)
    return {
        "id": account.id,
        # 前端按账号归属平台选接口（刷新/删除/禁用），少了这个字段就会
        # 一律退回默认平台的路由。
        "platform": PLATFORM,
        "name": account.name,
        "uid": account.uid,
        "realm": "",
        "status": getattr(account, "status", "") or "",
        "plan": str(snapshot.get("plan") or data.get("plan") or ""),
        "balance_remain": remaining,
        "balance_total": total,
        # 标签（企业版等）；平台自己的视图也要带上，否则平台页看不到标签。
        "tags": parse_tags(getattr(account, "tags", "")),
        "is_biz": _truthy(data.get("is_biz")),
        "paid_remain": float(snapshot.get("paid") or 0),
        "daily_remain": snapshot.get("daily"),
        "monthly_remain": snapshot.get("monthly"),
        "longterm_remain": snapshot.get("longterm"),
        "balance_unit": "credits",
        "misread": bool(snapshot.get("misread")),
        "unit_price_factor": snapshot.get("rate"),
        "expires_at": account.credits_expire_at.isoformat()
        if getattr(account, "credits_expire_at", None) else None,
        "token_type": token_of(data)[:3],
        "has_refresh": bool(refresh_token_of(data)),
        "refresh_retired": is_retired(data),
        "machine_id": str(data.get("machine_id") or "")[:8],
        "last_sync_at": account.last_sync_at.isoformat()
        if account.last_sync_at else None,
        "created_at": account.created_at.isoformat()
        if account.created_at else None,
        "last_used_at": account.last_used_at.isoformat()
        if account.last_used_at else None,
        "quota_live": bool(usage),
    }


def _snapshot(account: Account) -> dict:
    try:
        snap = json.loads(getattr(account, "credits_snapshot", "") or "{}")
    except (ValueError, TypeError):
        return {}
    return snap if isinstance(snap, dict) else {}


def summarize(rows: list[dict]) -> dict:
    total = len(rows)
    active = sum(1 for row in rows if row.get("status") == "active")
    return {
        "total": total,
        "active": active,
        "disabled": total - active,
        "cooling": 0,
        "balance_remain": sum(float(row.get("balance_remain") or 0) for row in rows),
        "balance_total": sum(float(row.get("balance_total") or 0) for row in rows),
        "paid_remain": sum(float(row.get("paid_remain") or 0) for row in rows),
    }


def quota_is_fresh(account: Account) -> bool:
    synced = getattr(account, "credits_synced_at", None)
    if synced is None:
        return False
    return (datetime.utcnow() - synced).total_seconds() < QUOTA_TTL


# ---------------------------------------------------------------------------
# 额度
# ---------------------------------------------------------------------------
def _pool(raw: dict, key: str):
    node = raw.get(key)
    if isinstance(node, dict):
        value = node.get("total_balance")
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return None


def _wallets(raw: dict) -> list[dict]:
    node = raw.get("active_wallets")
    rows = node.get("wallets") if isinstance(node, dict) else None
    return [row for row in rows or [] if isinstance(row, dict)]


def _context_remaining(context: dict) -> float:
    root = context.get("data") if isinstance(context.get("data"), dict) else context
    quota = root.get("quota") if isinstance(root, dict) else None
    if isinstance(quota, dict):
        try:
            return float(quota.get("remaining") or 0)
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def credits_of(account: Account) -> dict:
    """读积分三池，并按 recon §8.4 做坏读交叉验证。

    `/user/wallets` 会**偶发返回三池全 0 的坏读**（同一时刻 account-context 的
    `quota.remaining` 报 100）。处理规则：

        1. 三池全 0 且 active_wallets 为空 → 等 400ms 重试一次
        2. 仍全 0 → 读 `account-context` 的 `quota.remaining`（权威口径）
        3. remaining > 0.005 → 判定坏读：total = remaining，**各池置 null**
           （不要编池分配 —— `quota.remaining` 只给总数，分不出池）
           否则如实报 0（真耗尽也是 0）

    对外只报 `monthly + longterm`：daily 自 2026-11-01 起上游停发，恒 0，
    显示出来只会误导。
    """
    data = credentials_of(account)
    token = token_of(data)
    if not token:
        raise client.UpstreamError("凭证缺少 token，需要重新授权",
                                   status=401, kind="auth")
    raw = client.fetch_wallets(token, account_id=int(account.id or 0))
    daily, monthly, longterm = (_pool(raw, "daily_credits"),
                                _pool(raw, "monthly_credits"),
                                _pool(raw, "longterm_credits"))
    active = _wallets(raw)

    if not active and not any(value for value in (daily, monthly, longterm)):
        time.sleep(CREDIT_RETRY_DELAY_S)
        raw = client.fetch_wallets(token, account_id=int(account.id or 0))
        daily, monthly, longterm = (_pool(raw, "daily_credits"),
                                    _pool(raw, "monthly_credits"),
                                    _pool(raw, "longterm_credits"))
        active = _wallets(raw)

    result = {
        "unit": "credits",
        "daily": daily,
        "monthly": monthly,
        "longterm": longterm,
        "active_wallets": active,
        "expiring_soon": _expiring(raw),
        "reset_at": _earliest_valid_to(active),
        "fetched_at": int(time.time()),
        "misread": False,
        "source": "wallets",
    }
    if not active and not any(value for value in (daily, monthly, longterm)):
        result.update(_bad_read_result(account, token))
    else:
        paid = float(monthly or 0) + float(longterm or 0)
        result["total"] = sum(float(value or 0) for value in (daily, monthly, longterm))
        result["paid"] = paid
        result["remaining"] = paid
    return result


def _bad_read_result(account: Account, token: str) -> dict:
    """钱包读数为全 0 时用权威口径兜底（不许编池分配）。

    ## 交叉验证也读失败时 = **未知**，不是 0

    以前这里 `except` 之后返回 `remaining=0.0`，上层 `sync_quota` 会把它写进
    `accounts.balance_remain` —— 一次网络抖动就让这个号「看起来额度耗尽」，
    被选号逻辑摘出池子（`0 不进候选`），甚至被冷却。

    「读不到」和「上游明确说 0」是两回事：后者才该落库。现在读失败时标
    `unverified=True`，上层据此**不覆盖已知余额**。
    """
    try:
        context = client.fetch_account_context(token,
                                              account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        logger.info("千问办公账号 %s 额度交叉验证失败：%s", account.id, exc.message)
        return {"total": 0.0, "paid": 0.0, "remaining": 0.0, "misread": False,
                "unverified": True, "source": "wallets",
                "verify_error": exc.message[:120]}
    remaining = _context_remaining(context)
    if remaining > MISREAD_EPSILON:
        # 坏读：总数可信，分池不可信 → 池全置 null，标 misread
        return {"total": remaining, "paid": remaining, "remaining": remaining,
                "daily": None, "monthly": None, "longterm": None,
                "misread": True, "source": "account_context"}
    return {"total": 0.0, "paid": 0.0, "remaining": 0.0, "misread": False,
            "source": "account_context"}


def _expiring(raw: dict) -> dict:
    node = raw.get("expiring_soon")
    if not isinstance(node, dict):
        return {"count": 0, "total": 0.0, "wallets": []}
    try:
        total = float(node.get("total_balance") or 0)
    except (TypeError, ValueError):
        total = 0.0
    wallets = [row for row in (node.get("wallets") or []) if isinstance(row, dict)]
    return {"count": int(node.get("count") or len(wallets)),
            "total": total, "wallets": wallets}


def _earliest_valid_to(wallets: list[dict]):
    """月度池刷新时刻 = 生效钱包里**最早**的 `valid_to`。"""
    stamps = []
    for row in wallets:
        value = row.get("valid_to")
        epoch = _epoch(value)
        if epoch:
            stamps.append(epoch)
    return min(stamps) if stamps else None


def _quota_failure(exc, *, message: str = "", need_login: bool | None = None) -> dict:
    """额度刷新的失败结果（字段固定，上层按它决定重试还是要求重新授权）。"""
    text = str(message or getattr(exc, "message", "") or "额度刷新失败")
    kind = str(getattr(exc, "kind", "") or "")
    status = int(getattr(exc, "status", 0) or 0)
    if need_login is None:
        need_login = kind == "auth" or status in (401, 403)
    retryable = False
    if not need_login:
        try:
            retryable = bool(exc.retryable())
        except Exception:  # noqa: BLE001 - 非 UpstreamError 按不可重试处理
            retryable = False
    return {"ok": False, "error": text, "message": text, "kind": kind,
            "status": status, "code": str(getattr(exc, "code", "") or ""),
            "need_login": bool(need_login), "retryable": retryable,
            "detail": str(getattr(exc, "detail", "") or "")[:400]}


def sync_quota(db: Session, account: Account) -> dict:
    """拉额度并写回统一列（`balance_remain/total` + `credits_snapshot`）。

    401 时**先强制续期再重试一次**：本地 `expires_at` 还在有效期里、上游却已经
    把令牌作废（另一端登录 / RT 轮换）是常见情形，只报错会表现成
    「号看着没过期，额度永远刷不出来」。
    """
    try:
        data = ensure_token(db, account)
    except client.UpstreamError as exc:
        return _quota_failure(exc)

    try:
        credits = credits_of(account)
    except client.UpstreamError as exc:
        if not (exc.kind == "auth" or exc.status in (401, 403)):
            return _quota_failure(exc)
        if not refresh_token_of(credentials_of(account)):
            return _quota_failure(exc)
        try:
            data = ensure_token(db, account, force=True)
        except client.UpstreamError as renew_exc:
            return _quota_failure(
                renew_exc, need_login=True,
                message="额度查询被上游拒绝，令牌续期也失败（%s）：请重新授权该账号"
                        % renew_exc.message)
        try:
            credits = credits_of(account)
        except client.UpstreamError as retry_exc:
            return _quota_failure(retry_exc)
        logger.info("千问办公账号 %s 额度查询 401，强制续期后重试成功", account.id)

    remaining = float(credits.get("remaining") or 0)
    total = float(credits.get("total") or 0)
    if credits.get("unverified"):
        # 钱包全 0 且交叉验证也读失败：**未知 ≠ 0**。绝不把 0 写进余额列 ——
        # 那会让这个号被选号逻辑当成「额度耗尽」摘出池子。保留上一次已知余额，
        # 只更新同步时间，让下一轮再试。
        logger.warning("千问办公账号 %s 额度读数无法交叉验证（%s）：保留已知余额，不写 0",
                       account.id, credits.get("verify_error") or "?")
        account.last_sync_at = datetime.utcnow()
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        return {"ok": False, "unverified": True,
                "error": "额度读数无法交叉验证：%s" % (credits.get("verify_error") or "?"),
                "message": "额度读数无法交叉验证（上游读失败），保留上次已知余额",
                "retryable": True, "need_login": False,
                "remain": float(account.balance_remain or 0),
                "total": float(account.balance_total or 0)}
    account.balance_remain = int(round(remaining))
    account.balance_total = int(round(total))
    account.last_sync_at = datetime.utcnow()
    account.credits_synced_at = datetime.utcnow()
    reset_at = credits.get("reset_at")
    if reset_at:
        try:
            account.credits_expire_at = datetime.utcfromtimestamp(float(reset_at))
        except (OSError, OverflowError, ValueError):
            account.credits_expire_at = None
    account.credits_snapshot = json.dumps(credits, ensure_ascii=False)[:20000]
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    return {"ok": True, "remain": remaining, "total": total,
            "paid": float(credits.get("paid") or 0),
            "misread": bool(credits.get("misread")),
            "pools": {"daily": credits.get("daily"),
                      "monthly": credits.get("monthly"),
                      "longterm": credits.get("longterm")},
            "reset_at": reset_at,
            "plan": str(data.get("plan") or "")}
