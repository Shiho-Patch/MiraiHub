"""DuMate 凭证与账号池。

## 凭证形态（落 `Account.auth_json`）

    {
      "cookies": {"BDUSS": "...", "bce-long-term-sessionid": "...", ...},
      "account_id": "1000123456",   # = cookie 的 bce-login-accountid
      "token": "<网关 token>",       # 由 cookie 换得，1h 有效
      "expires_at": 1794...,        # epoch 秒
      "device_id": "1|windows.<64hex>",
      "machine_seed": "<uuid>",     # 设备 ID 的 HMAC key，丢了设备身份就变
      "name": "昵称",
      "uid": "账号标识",
      "source": "cookie|import|export"
    }

## cookie 里到底要哪些键

* `BDUSS` —— **必需**，百度主登录态，缺它直接判未登录
* `bce-long-term-sessionid` 或 `bce-sessionid` —— **必需**，`/api/dumate/*`
  缺它一律 401
* `bce-login-accountid` —— 强烈建议，是 `X-Dumate-Account-Id` 的来源
* `bce-user-info` —— 它的值就是 `csrftoken`（签到要用）

**没有 `bdstoken`**：整条链路不存在这个键（recon §2.1 明确标注未找到）。
所以别去猜「第二段换票」，只有 `token/get` 一次换取。

## token 缓存的三条纪律

1. **提前 5 分钟刷新**（`REFRESH_SKEW`）：等到真过期，发出去的请求就 401 了
2. **并发单飞**：同一账号的刷新用一把进程内锁串起来，否则 20 个并发请求
   会同时打 `token/get` 20 次
3. **401 立刻清缓存、且不换域**：401 是「cookie 死了」，不是「这个域不健康」，
   换域只会多一次白撞
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.dumate.core import client, device, endpoints

logger = logging.getLogger("admin.platform.dumate.accounts")

PLATFORM = endpoints.PLATFORM

#: 提前刷新的窗口（秒）
REFRESH_SKEW = 300
#: 额度快照新鲜期（秒）。账号池列表是高频读，每次全量拉上游会打爆它。
QUOTA_TTL = 60

#: 判「像登录态」的必需键
COOKIE_REQUIRED = ("BDUSS",)
#: 会话键（有其一即可）
COOKIE_SESSION_KEYS = ("bce-long-term-sessionid", "bce-sessionid")
#: 账号 ID 的来源键
COOKIE_ACCOUNT_KEY = "bce-login-accountid"
#: csrftoken 的来源键（其值即 csrftoken）
COOKIE_CSRF_KEY = "bce-user-info"


# ---------------------------------------------------------------------------
# 凭证读写
# ---------------------------------------------------------------------------
def credentials_of(account: Account) -> dict:
    try:
        data = json.loads(account.auth_json or "{}")
    except (TypeError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def cookies_of(data: dict) -> dict:
    raw = data.get("cookies")
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if k and v is not None}
    # 兼容「扁平存」的老数据：顶层就是 cookie 键值
    flat = {k: v for k, v in data.items()
            if isinstance(v, str) and ("-" in k or k.isupper())}
    return {str(k): str(v) for k, v in flat.items()}


def cookie_header(data: dict) -> str:
    """整行 cookie：`k=v; k=v`（上游要求**原样重放**，不逐键取用）。"""
    cookies = cookies_of(data)
    return "; ".join("%s=%s" % (k, v) for k, v in cookies.items() if v)


def account_id_of(data: dict) -> str:
    value = str(data.get("account_id") or "").strip()
    if value:
        return value
    return str(cookies_of(data).get(COOKIE_ACCOUNT_KEY) or "").strip()


def csrf_of(data: dict) -> str:
    explicit = str(data.get("csrftoken") or "").strip()
    if explicit:
        return explicit
    return str(cookies_of(data).get(COOKIE_CSRF_KEY) or "")


def device_of(data: dict) -> str:
    """设备 ID（缺失时就地生成并写回 `data`，调用方负责落库）。"""
    device_id, _seed = device.ensure_device_id(data)
    return device_id


def token_of(data: dict) -> str:
    return str(data.get("token") or "")


def expires_of(data: dict) -> int:
    try:
        return int(data.get("expires_at") or 0)
    except (TypeError, ValueError):
        return 0


def realm_of(account: Account) -> str:
    """本平台是**单区**（`REALMS=("",)`），恒返回空串。"""
    return ""


# ---------------------------------------------------------------------------
# token 缓存（单飞 + 提前 5 分钟）
# ---------------------------------------------------------------------------
_TOKEN_CACHE: dict[int, dict] = {}
_TOKEN_LOCKS: dict[int, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(account_id: int) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _TOKEN_LOCKS.get(account_id)
        if lock is None:
            lock = threading.Lock()
            _TOKEN_LOCKS[account_id] = lock
        if len(_TOKEN_LOCKS) > 2048:
            # 号池被反复删除重建时不至于把锁表撑爆
            for key in list(_TOKEN_LOCKS)[:1024]:
                if not _TOKEN_LOCKS[key].locked():
                    _TOKEN_LOCKS.pop(key, None)
        return lock


def forget_token(account_id: int) -> None:
    _TOKEN_CACHE.pop(int(account_id or 0), None)


def token_is_usable(data: dict) -> bool:
    """本地判断「这个 token 还能用吗」。

    `expires_at` 缺失（0）时**仍然放行** —— 上游真失效会回 401，
    由 `ensure_token(force=True)` 重试；这里当成「不知道，先试」，
    比提前判死导致每分钟换一次票要好。
    """
    token = token_of(data)
    if not token:
        return False
    expires = expires_of(data)
    if not expires:
        return True
    return expires - int(time.time()) > REFRESH_SKEW


def ensure_token(db: Session, account: Account, *, force: bool = False) -> dict:
    """保证 token 可用：过期就换，换不动抛 `UpstreamError(kind="auth")`。

    `force=True` 跳过「还没到期就直接用」的短路 —— 上游回 401 时本地
    `expires_at` 往往还在有效期里（被别处登录顶掉 / 服务端轮换都不会改它）。
    """
    account_pk = int(getattr(account, "id", 0) or 0)
    if not force:
        cached = _TOKEN_CACHE.get(account_pk)
        if cached and token_is_usable(cached):
            return cached

    lock = _lock_for(account_pk)
    with lock:
        # 双重检查：等锁期间别的线程可能已经刷好了
        if not force:
            cached = _TOKEN_CACHE.get(account_pk)
            if cached and token_is_usable(cached):
                return cached
        data = credentials_of(account)
        # 设备身份必须落库复用：每次换一个等于「同一个号在无数台机器上登录」
        device_of(data)
        if not force and token_is_usable(data):
            _TOKEN_CACHE[account_pk] = data
            return data
        return _exchange(db, account, data)


def _exchange(db: Session, account: Account, data: dict) -> dict:
    """cookie → token，并写回 auth_json。"""
    cookie = cookie_header(data)
    if not cookie:
        raise client.UpstreamError("凭证里没有 cookie，请重新导入",
                                   status=401, kind="auth")
    account_pk = int(getattr(account, "id", 0) or 0)
    try:
        result = client.fetch_token(cookie)
    except client.UpstreamError as exc:
        if exc.kind == "auth" or exc.status == 401:
            # cookie 已死：立刻清缓存（否则后续请求会反复拿这个死 token）
            _TOKEN_CACHE.pop(account_pk, None)
            raise client.UpstreamError(
                "cookie 已失效，需要重新登录百度账号后重新导入：%s"
                % exc.message, status=401, code=exc.code, kind="auth",
                detail=exc.detail) from exc
        raise
    token = str(result.get("token") or "")
    if not token:
        raise client.UpstreamError("换取网关 token 失败：没有 token",
                                   status=502, kind="auth")
    data["token"] = token
    data["expires_at"] = int(result.get("expires_at") or 0)
    data.setdefault("source", "cookie")
    account.auth_json = json.dumps(data, ensure_ascii=False)
    account.last_sync_at = datetime.utcnow()
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    _TOKEN_CACHE[account_pk] = data
    return data


# ---------------------------------------------------------------------------
# cookie 解析
# ---------------------------------------------------------------------------
def parse_cookie_text(text) -> dict:
    """把粘贴进来的东西解析成 `{cookie 键: 值}`。

    支持三种常见形态（用户从 DevTools / 客户端 / 备份文件里拿到的东西）：
      1. 整行：`BDUSS=xxx; bce-long-term-sessionid=yyy`
      2. JSON 对象：`{"BDUSS": "...", ...}` 或 `{"cookies": {...}}`
      3. 浏览器导出的数组：`[{"name": "BDUSS", "value": "..."}, ...]`
    """
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("没有提供 cookie")
    if raw.startswith("{") or raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ValueError("cookie JSON 解析失败：%s" % str(exc)[:120]) from exc
        return _cookies_from_json(parsed)
    out: dict = {}
    for chunk in raw.replace("\r", "").replace("\n", ";").split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        key, _, value = part.partition("=")
        key = key.strip()
        if key:
            out[key] = value.strip()
    return out


def _cookies_from_json(parsed) -> dict:
    if isinstance(parsed, dict):
        nested = parsed.get("cookies")
        if isinstance(nested, dict):
            return {str(k): str(v) for k, v in nested.items() if v is not None}
        if isinstance(nested, list):
            return _cookies_from_list(nested)
        flat = {}
        for key, value in parsed.items():
            if value is None or isinstance(value, (dict, list)):
                continue
            flat[str(key)] = str(value)
        return flat
    if isinstance(parsed, list):
        return _cookies_from_list(parsed)
    raise ValueError("cookie JSON 必须是对象或数组")


def _cookies_from_list(items) -> dict:
    out: dict = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = item.get("value")
        if name and value is not None:
            out[name] = str(value)
    return out


def validate_cookies(cookies: dict) -> None:
    """判「像不像登录态」。缺必需键时给出**具体缺哪个**，不要笼统报错。"""
    missing = [key for key in COOKIE_REQUIRED if not cookies.get(key)]
    if missing:
        raise ValueError("cookie 缺少必需键：%s（百度主登录态，"
                         "从 console 域登录后复制整行 cookie）"
                         % "、".join(missing))
    if not any(cookies.get(key) for key in COOKIE_SESSION_KEYS):
        raise ValueError("cookie 缺少会话键：%s 或 %s（进入过 console 域后"
                         "才会种下这个 cookie）"
                         % (COOKIE_SESSION_KEYS[0], COOKIE_SESSION_KEYS[1]))


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------
def import_cookie(db: Session, text, *, name: str = "") -> dict:
    """从粘贴的 cookie 建账号（本平台**唯一**的凭证来源）。

    `account_id` 优先取 cookie 的 `bce-login-accountid`；没有就拉一次
    `user/info` 拿 `bceAccountId`。两者都拿不到时**拒绝导入** ——
    `X-Dumate-Account-Id` 是对话头的必需项，缺了它每个请求都会
    `required headers invalid`，而账号看上去「导入成功」。
    """
    cookies = parse_cookie_text(text)
    validate_cookies(cookies)
    return _store(db, cookies, name=name, source="cookie")


def import_record(db: Session, record: dict) -> tuple[Account, bool]:
    """导入一条已有记录（备份 / 导出还原）。返回 `(账号, 是否新建)`。"""
    if not isinstance(record, dict):
        raise ValueError("凭证必须是对象")
    raw_cookies = record.get("cookies")
    if isinstance(raw_cookies, dict):
        cookies = {str(k): str(v) for k, v in raw_cookies.items() if v}
    else:
        cookie_text = str(record.get("cookie") or record.get("cookies") or "")
        if not cookie_text:
            raise ValueError("凭证缺少 cookies")
        cookies = parse_cookie_text(cookie_text)
    validate_cookies(cookies)
    payload = _store(db, cookies, name=str(record.get("name") or ""),
                     source=str(record.get("source") or "import"),
                     account_id=str(record.get("account_id") or ""),
                     uid=str(record.get("uid") or ""),
                     device_id=str(record.get("device_id") or ""),
                     machine_seed=str(record.get("machine_seed") or ""),
                     expires_at=int(record.get("expires_at") or 0),
                     token=str(record.get("token") or ""))
    return payload["account"], payload["created"]


def _store(db: Session, cookies: dict, *, name: str = "", source: str = "cookie",
           account_id: str = "", uid: str = "", device_id: str = "",
           machine_seed: str = "", expires_at: int = 0,
           token: str = "") -> dict:
    account_id = (account_id or str(cookies.get(COOKIE_ACCOUNT_KEY) or "")
                  ).strip()
    uid = (uid or "").strip()
    display = str(name or "").strip()
    if not account_id or not uid or not display:
        # 一次上游往返把三个缺失项一起补（失败不阻断有值的场景）
        try:
            info = client.fetch_user_info(cookie_header({"cookies": cookies}))
        except client.UpstreamError as exc:
            info = {}
            if not account_id:
                raise ValueError(
                    "cookie 里没有 %s，且 user/info 拉取失败（%s）："
                    "无法确定 X-Dumate-Account-Id，该账号无法对话"
                    % (COOKIE_ACCOUNT_KEY, exc.message[:120])) from exc
        account_id = account_id or str(info.get("account_id") or "")
        uid = uid or str(info.get("uid") or "")
        display = display or str(info.get("name") or "")
    uid = uid or account_id
    if not account_id:
        raise ValueError("无法确定账号 ID（cookie 缺 %s）" % COOKIE_ACCOUNT_KEY)

    payload = {
        "cookies": cookies,
        "account_id": account_id,
        "token": token,
        "expires_at": int(expires_at or 0),
        "device_id": device_id,
        "machine_seed": machine_seed,
        "name": display or ("DuMate %s" % account_id[-4:]),
        "uid": uid,
        "source": source,
    }
    # 设备身份必须与导出来的一致：换了 device_id 等于换了台机器
    device.ensure_device_id(payload)

    existing = None
    if uid:
        existing = (db.query(Account)
                    .filter(Account.platform == PLATFORM,
                            Account.uid == uid).first())
    created = existing is None
    account = existing or Account(platform=PLATFORM, uid=uid,
                                  name=payload["name"], status="active")
    if created:
        db.add(account)
    account.name = payload["name"] or account.name or "DuMate"
    account.uid = uid
    account.domain = ""
    account.auth_json = json.dumps(payload, ensure_ascii=False)
    account.status = "active"
    account.last_sync_at = datetime.utcnow()
    db.commit()
    db.refresh(account)
    # token 缓存里可能有旧号的残留（同 uid 重新导入时会命中旧 id）
    forget_token(account.id)
    try:
        from admin.platform import shared as _shared

        _shared.schedule_import_refresh(PLATFORM, [account.id])
    except Exception:  # noqa: BLE001 - 补刷排队失败不影响导入结果
        pass
    return {"account": account, "created": created, "account_id": account_id,
            "uid": uid, "name": payload["name"], "source": source}


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
def accounts_for(db: Session, realm: str = "") -> list[Account]:
    """本平台单区：`realm` 参数只为与其它平台签名一致，忽略。"""
    del realm
    return (db.query(Account)
            .filter(Account.platform == PLATFORM)
            .order_by(Account.id.asc()).all())


def select(db: Session, realm: str = "", mark_picked: bool = False
           ) -> Account | None:
    """选一个可用账号（跳过冷却/禁用）。"""
    now = datetime.utcnow()
    for account in accounts_for(db, realm):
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
    """给前端的账号视图（**不含 cookie / token**）。"""
    data = credentials_of(account)
    devices = device.mask_device_id(device_of(data))
    quota = usage if isinstance(usage, dict) else {}
    return {
        "id": account.id,
        "platform": PLATFORM,
        "name": account.name,
        "uid": account.uid,
        "realm": "",
        "status": getattr(account, "status", "") or "",
        "plan": "订阅中" if quota.get("is_subscribed") else "",
        "balance_remain": int(account.balance_remain or 0),
        "balance_total": int(account.balance_total or 0),
        "balance_unit": "points",
        "points_remain": quota.get("remain"),
        "points_total": quota.get("total"),
        "points_used": quota.get("used"),
        "device_id": devices,
        "has_token": bool(token_of(data)),
        "has_csrf": bool(csrf_of(data)),
        "cookie_keys": len(cookies_of(data)),
        "expires_at": _iso(account.credits_expire_at),
        "credits_synced_at": _iso(account.credits_synced_at),
        "last_sync_at": _iso(account.last_sync_at),
        "created_at": _iso(account.created_at),
        "last_used_at": _iso(account.last_used_at),
        "quota_live": bool(quota),
    }


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def summarize(rows: list[dict]) -> dict:
    total = len(rows)
    active = sum(1 for r in rows if r.get("status") == "active")
    return {
        "total": total,
        "active": active,
        "disabled": total - active,
        "cooling": 0,
        "balance_remain": sum(int(r.get("balance_remain") or 0) for r in rows),
        "balance_total": sum(int(r.get("balance_total") or 0) for r in rows),
        "points_unit": "points",
    }


def snapshot_of(account: Account) -> dict:
    """读 `credits_snapshot`（列表接口用它，**不打上游**）。"""
    try:
        snap = json.loads(account.credits_snapshot or "{}")
    except (TypeError, ValueError):
        return {}
    return snap if isinstance(snap, dict) else {}


def quota_is_fresh(account: Account) -> bool:
    synced = getattr(account, "credits_synced_at", None)
    if synced is None:
        return False
    return (datetime.utcnow() - synced).total_seconds() < QUOTA_TTL


# ---------------------------------------------------------------------------
# 额度同步
# ---------------------------------------------------------------------------
def sync_quota(db: Session, account: Account) -> dict:
    """拉额度并写回统一列（余额 = `totalPoints - usedPoints`，单位积分）。

    字段缺失时**不写 0**：0 会被选号层读成「额度用完」，
    把好好的号从候选里摘掉。
    """
    try:
        data = ensure_token(db, account)
        quota = client.fetch_quota(cookie_header(data),
                                   csrf=csrf_of(data), device_id=device_of(data))
    except client.UpstreamError as exc:
        if exc.kind == "auth" or exc.status == 401:
            # 401 时先强制换一次票：本地 expires_at 常常还在有效期内
            try:
                data = ensure_token(db, account, force=True)
                quota = client.fetch_quota(
                    cookie_header(data), csrf=csrf_of(data),
                    device_id=device_of(data))
            except client.UpstreamError as retry_exc:
                return _quota_failure(retry_exc, need_login=True)
        else:
            return _quota_failure(exc)

    remain = quota.get("remain")
    total = quota.get("total")
    if remain is not None:
        account.balance_remain = int(round(float(remain)))
    if total is not None:
        account.balance_total = int(round(float(total)))
    account.credits_synced_at = datetime.utcnow()
    account.last_sync_at = datetime.utcnow()
    expire_at = None
    for item in quota.get("subscription") or []:
        value = item.get("points_expire_at") or item.get("expire_at")
        if isinstance(value, (int, float)) and value > 0:
            expire_at = max(expire_at or 0, int(value))
    if expire_at:
        try:
            account.credits_expire_at = datetime.utcfromtimestamp(float(expire_at))
        except (OSError, OverflowError, ValueError):
            account.credits_expire_at = None
    account.credits_snapshot = json.dumps({
        "unit": "points",
        "remain": remain,
        "total": total,
        "used": quota.get("used"),
        "is_subscribed": quota.get("is_subscribed"),
        "throttled": quota.get("throttled"),
        "subscription": quota.get("subscription") or [],
        "incremental": quota.get("incremental") or [],
    }, ensure_ascii=False)[:20000]
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    return {"ok": True, "remain": remain, "total": total,
            "used": quota.get("used"),
            "is_subscribed": quota.get("is_subscribed")}


def _quota_failure(exc, *, need_login: bool = False) -> dict:
    text = str(getattr(exc, "message", "") or "额度刷新失败")
    kind = str(getattr(exc, "kind", "") or "")
    return {"ok": False, "error": text, "message": text, "kind": kind,
            "status": int(getattr(exc, "status", 0) or 0),
            "code": str(getattr(exc, "code", "") or ""),
            "need_login": bool(need_login or kind == "auth"),
            "retryable": bool(getattr(exc, "retryable", lambda: False)())
            and not need_login,
            "detail": str(getattr(exc, "detail", "") or "")[:400]}


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------
def export_record(account: Account, *, reveal: bool = False) -> dict:
    """单号 → 可导出记录（与 `import_record` 严格对称）。

    `reveal=True` 带完整 cookies / device_id / machine_seed —— 换机器搬号池
    时**三个都得带上**：少了 `machine_seed` 设备身份会变（上游判换机），
    少了 `cookies` 就没法换票。
    """
    data = credentials_of(account)
    cookies = cookies_of(data)
    record: dict = {
        "platform": PLATFORM,
        "uid": str(account.uid or data.get("uid") or ""),
        "name": str(getattr(account, "name", "") or data.get("name") or ""),
        "status": getattr(account, "status", "") or "",
        "balance_remain": int(getattr(account, "balance_remain", 0) or 0),
        "balance_total": int(getattr(account, "balance_total", 0) or 0),
        "account_id": account_id_of(data),
        "expires_at": expires_of(data),
        "device_id": device.mask_device_id(device_of(data)) if not reveal else "",
    }
    if reveal:
        if not cookies:
            return {}
        record["cookies"] = cookies
        record["device_id"] = str(data.get("device_id") or "")
        record["machine_seed"] = str(data.get("machine_seed") or "")
        record["token"] = token_of(data)
        record["source"] = str(data.get("source") or "export")
    return record


def export_accounts(db: Session, ids=None, *, reveal: bool = False) -> dict:
    rows = accounts_for(db)
    if ids:
        wanted = {int(i) for i in ids}
        rows = [row for row in rows if int(row.id) in wanted]
    records = [r for r in (export_record(row, reveal=reveal) for row in rows) if r]
    return {
        "format": "jsonl",
        "platform": PLATFORM,
        "mode": "backup" if reveal else "plain",
        "count": len(records),
        "exported_at": int(time.time()),
        "accounts": records,
        "text": "\n".join(json.dumps(item, ensure_ascii=False)
                          for item in records),
        "note": ("完整凭证含 cookie 与设备标识，请私密保存" if reveal else
                 "已脱敏：不含 cookie，不能直接导入还原同一账号"),
    }


def import_batch(db: Session, text) -> dict:
    """批量导入（JSONL / JSON 数组，与 `export_accounts` 的 `text` 对称）。"""
    raw = str(text or "").strip()
    if not raw:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0,
                "total": 0, "errors": ["没有提供任何凭证"]}
    records: list[dict] = []
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, list):
        records = [r for r in parsed if isinstance(r, dict)]
    elif isinstance(parsed, dict):
        records = [parsed]
    else:
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    if not records:
        return {"ok": False, "added": 0, "updated": 0, "failed": 0, "total": 0,
                "errors": ["没有解析出任何账号记录（应为 JSONL 或 JSON 数组）"]}
    added = updated = failed = 0
    errors: list[str] = []
    for record in records:
        try:
            _account, created = import_record(db, record)
            if created:
                added += 1
            else:
                updated += 1
        except Exception as exc:  # noqa: BLE001 - 单条失败不阻断其余
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            failed += 1
            errors.append("跳过一条：%s" % str(exc)[:120])
    return {"ok": failed == 0, "added": added, "updated": updated,
            "failed": failed, "total": len(records), "errors": errors[:20]}


def new_identity() -> str:
    """新账号的占位 uid（`import_record` 没给 uid 时用）。"""
    return "dm-" + uuid.uuid4().hex[:12]
