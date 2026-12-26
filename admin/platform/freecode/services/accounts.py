"""freecode 账号服务：凭证存取、续签、本机导入、设备码登录。

## 凭证形状（存 `accounts.auth_json`）

    {
      "refresh_token": "fc_rt_…",        # 唯一长期凭证；每次刷新都会轮换
      "access_token": "eyJ…",            # 短期（expires_in ≈ 3600s），只作缓存
      "expires_at": 1767...,             # access 到期 Unix 秒
      "dpop_jwk": {"kty":"EC","crv":"P-256","x":…,"y":…,"d":…},
      "installation_id": "h1_…",         # x-freecode-installation 头
      "identity": "<base64url>",         # x-freecode-machine-identity 头
      "scope": "openid profile …",
      "issued_at": 1767...
    }

## 为什么每次刷新都要回写客户端 session.json

freecode 的 refresh_token 是**一次性轮换**的：我们刷新拿到新 token 之后，
客户端手里那个就废了 —— 它下次刷新会 401，用户看到「登录已失效」。
所以刷新成功后，只要本机还有 freecode 的登录态（同一个 installation），
就把新 token 用同一把 OSCrypt 密钥加密写回去（先备份 `.bak-miraihub`）。
写不进去只是告警：网关自己能用就行，别因为客户端文件被占用就整条链断掉。
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from admin.models import Account
from admin.platform.shared import PlatformRejected

from ..core import client, endpoints, paths, protocol

logger = logging.getLogger("admin.platform.freecode.accounts")

#: access 到期前多久就续（秒）
REFRESH_AHEAD_SECONDS = 300
#: 续签失败后的退避秒数
REFRESH_FAIL_BACKOFF = 120

_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()
#: 设备码登录的临时 DPoP 私钥（device_code → jwk）
_PENDING: dict[str, dict] = {}


def _lock_for(account_id: int) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(account_id)
        if lock is None:
            lock = threading.Lock()
            _locks[account_id] = lock
        return lock


# ---------------------------------------------------------------------------
# 凭证读写
# ---------------------------------------------------------------------------
def load(account: Account) -> dict:
    """读账号凭证。坏 JSON 当空凭证，不炸整条链。"""
    try:
        data = json.loads(account.auth_json or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def save(db, account: Account, data: dict) -> None:
    account.auth_json = json.dumps(data, ensure_ascii=False)
    account.last_sync_at = _utcnow()
    try:
        db.commit()
    except Exception:  # noqa: BLE001 - 并发写冲突交给上层重读
        db.rollback()
        raise


def _utcnow():
    import datetime

    return datetime.datetime.utcnow()


def expires_at_of(data: dict) -> float:
    try:
        return float(data.get("expires_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def needs_refresh(data: dict, *, ahead: int = REFRESH_AHEAD_SECONDS) -> bool:
    if not data.get("access_token"):
        return True
    return expires_at_of(data) - ahead <= time.time()


def usable(data: dict) -> bool:
    """有没有资格去上游：只要能刷新就算可用（access 过期可以续）。"""
    return bool(data.get("refresh_token") and data.get("dpop_jwk"))


def account_key_of(account: Account) -> str:
    """设备/冷却用的稳定键：同一 installation 视为同一设备。"""
    data = load(account)
    return str(data.get("installation_id") or account.uid or ("acc:%s" % account.id))


def _new_identity(installation_id: str) -> str:
    try:
        return protocol.machine_identity()
    except Exception:  # noqa: BLE001 - 取不到就留空，头里不带
        logger.warning("FreeCode 机器身份生成失败，本次不带 machine-identity", exc_info=True)
        return ""


# ---------------------------------------------------------------------------
# 续签
# ---------------------------------------------------------------------------
def refresh_account(db, account: Account, *, force: bool = True) -> dict:
    """用 refresh_token 换 access。**不抛**，返回 `{ok, reason, ...}`。

    失败写 `last_err_msg`，并在 `refresh_failed_at` 上做退避；调用方决定
    是继续用旧票还是报错。
    """
    data = load(account)
    if not usable(data):
        return {"ok": False, "reason": "no_credential",
                "error": "账号缺少 refresh_token 或 DPoP 私钥，请重新导入 / 重新授权"}
    if not force and not needs_refresh(data):
        return {"ok": True, "reason": "fresh", "expires_at": expires_at_of(data)}
    lock = _lock_for(int(account.id or 0))
    with lock:
        # 拿锁后重读：并发里可能别人已经续过
        db.refresh(account)
        current = load(account)
        if not force and not needs_refresh(current):
            return {"ok": True, "reason": "fresh", "expires_at": expires_at_of(current)}
        try:
            payload = client.refresh(
                str(current.get("refresh_token") or ""),
                current.get("dpop_jwk") or {},
                installation_id=str(current.get("installation_id") or ""),
                identity=str(current.get("identity") or ""))
        except client.UpstreamError as exc:
            logger.warning("FreeCode 续签失败 acc=%s：%s", account.id, exc.message)
            current["refresh_failed_at"] = time.time()
            current["refresh_err"] = exc.message[:200]
            if exc.kind == "auth":
                current["refresh_dead"] = 1
            try:
                save(db, account, current)
            except Exception:  # noqa: BLE001 - 落库失败不影响返回
                logger.debug("续签失败状态落库失败 acc=%s", account.id, exc_info=True)
            return {"ok": False, "reason": exc.kind, "fatal": exc.kind == "auth",
                    "error": exc.message}
        except Exception as exc:  # noqa: BLE001 - 网络/协议异常一律当失败
            logger.warning("FreeCode 续签异常 acc=%s：%s", account.id, exc, exc_info=True)
            return {"ok": False, "reason": "exception", "error": str(exc)}
        updated = dict(current)
        updated["access_token"] = str(payload.get("access_token") or "")
        new_refresh = str(payload.get("refresh_token") or "")
        if new_refresh:
            updated["refresh_token"] = new_refresh
        try:
            ttl = int(payload.get("expires_in") or 3600)
        except (TypeError, ValueError):
            ttl = 3600
        updated["expires_at"] = time.time() + ttl
        updated["issued_at"] = time.time()
        updated.pop("refresh_failed_at", None)
        updated.pop("refresh_err", None)
        updated.pop("refresh_dead", None)
        if payload.get("scope"):
            updated["scope"] = str(payload.get("scope"))
        save(db, account, updated)
        _sync_app_session(updated, previous_refresh=str(current.get("refresh_token") or ""))
        logger.info("FreeCode 续签成功 acc=%s ttl=%ss", account.id, ttl)
        return {"ok": True, "reason": "refreshed", "expires_at": updated["expires_at"]}


def ensure_token(db, account: Account, *, force: bool = False) -> dict:
    """保证 `access_token` 可用；续不上且旧票未过期就沿用旧票。

    旧票真的过期了才抛 401 —— 这一点和 marvis 一致：宁可用快过期的票试一次，
    也别提前把号判死。
    """
    data = load(account)
    if not usable(data):
        raise PlatformRejected(401, "FreeCode 账号缺少登录凭证，请重新导入或扫码授权",
                               kind="auth", code="freecode_no_credential")
    if not force and not needs_refresh(data):
        return data
    if data.get("refresh_dead"):
        raise PlatformRejected(401, "FreeCode 账号的 refresh_token 已失效，请重新登录",
                               kind="auth", code="freecode_refresh_dead")
    result = refresh_account(db, account, force=force)
    data = load(account)
    if result.get("ok"):
        return data
    if expires_at_of(data) > time.time() + 5:
        logger.warning("FreeCode 续签未成功 acc=%s，本次沿用旧票：%s",
                       account.id, result.get("error"))
        return data
    raise PlatformRejected(401, "FreeCode 登录已过期，请重新授权：%s"
                           % (result.get("error") or "续签失败"),
                           kind="auth", code="freecode_refresh_failed")


# ---------------------------------------------------------------------------
# 回写客户端登录态（尽力而为）
# ---------------------------------------------------------------------------
def _sync_app_session(data: dict, previous_refresh: str = "") -> None:
    """把轮换后的 refresh_token 写回 freecode 自己的 session.json。

    **必须先比对**：桌面端自己也会续签并轮换，如果它已经写了更新的 token，
    我们再拿旧值覆盖就会把它踢下线。只有文件里还是「我们刚用过的那一枚」才写回。
    """
    try:
        session_path = paths.session_file()
        if not session_path.exists():
            return
        local_state = paths.local_state_file()
        if not local_state.exists():
            return
        key = protocol.oscrypt_key(local_state.read_text(encoding="utf-8"))
        if not key:
            return
        if previous_refresh:
            current_blob = str((json.loads(session_path.read_text(encoding="utf-8")) or {})
                               .get("protectedSessionToken") or "")
            if current_blob:
                try:
                    plain_now = protocol.oscrypt_decrypt(current_blob, key)
                    if isinstance(plain_now, bytes):
                        plain_now = plain_now.decode("utf-8", "replace")
                    text_now = plain_now[5:] if plain_now.startswith("fcv3:") else plain_now
                    token_now = str((json.loads(text_now) or {}).get("refreshToken") or "")
                except Exception:  # noqa: BLE001 - 解不开就当没变化，照旧写回
                    token_now = ""
                if token_now and token_now != previous_refresh:
                    logger.debug("freecode 客户端已自行轮换令牌，跳过回写以免顶掉它的登录")
                    return
        plain = "fcv3:" + json.dumps({
            "refreshToken": data.get("refresh_token"),
            "dpopPrivateJwk": data.get("dpop_jwk"),
        }, ensure_ascii=False, separators=(",", ":"))
        blob = protocol.oscrypt_encrypt(plain, key)
        raw = json.loads(session_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        raw["protectedSessionToken"] = blob
        backup = session_path.with_suffix(".json.bak-miraihub")
        if not backup.exists():
            backup.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        session_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001 - 客户端文件被动过也不影响网关
        logger.debug("回写 freecode 客户端登录态失败", exc_info=True)


# ---------------------------------------------------------------------------
# 本机导入
# ---------------------------------------------------------------------------
def read_local_session() -> dict | None:
    """读本机 freecode 登录态 → `{refresh_token, dpop_jwk}`；没有返回 None。"""
    session_path = paths.session_file()
    if not session_path.exists():
        return None
    local_state = paths.local_state_file()
    if not local_state.exists():
        return None
    raw = json.loads(session_path.read_text(encoding="utf-8"))
    blob = str((raw or {}).get("protectedSessionToken") or "")
    if not blob:
        return None
    key = protocol.oscrypt_key(local_state.read_text(encoding="utf-8"))
    if not key:
        raise PlatformRejected(400, "读不到 freecode 的 OSCrypt 密钥（Local State 不完整）",
                               code="freecode_no_oskey")
    try:
        plain = protocol.oscrypt_decrypt(blob, key)
    except RuntimeError as exc:
        raise PlatformRejected(400, "freecode 登录态解密失败：%s" % exc,
                               code="freecode_decrypt_failed") from None
    if not plain:
        raise PlatformRejected(400, "freecode 登录态解密失败（密钥不匹配）",
                               code="freecode_decrypt_failed")
    if isinstance(plain, bytes):
        plain = plain.decode("utf-8", "replace")
    text = plain[5:] if plain.startswith("fcv3:") else plain
    try:
        payload = json.loads(text)
    except ValueError:
        raise PlatformRejected(400, "freecode 登录态格式不认识",
                               code="freecode_bad_session") from None
    refresh_token = str((payload or {}).get("refreshToken") or "")
    jwk = (payload or {}).get("dpopPrivateJwk") or {}
    if not refresh_token or not jwk:
        raise PlatformRejected(400, "freecode 登录态里缺 refreshToken / dpopPrivateJwk",
                               code="freecode_bad_session")
    return {"refresh_token": refresh_token, "dpop_jwk": jwk}


def installation_id_of() -> str:
    """本机 installation id（客户端安装时生成，头里必须带）。"""
    try:
        path = paths.installation_file()
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            value = str((data or {}).get("installationId") or "")
            if value:
                return value
    except Exception:  # noqa: BLE001 - 缺了就用稳定的本地值兜底
        logger.debug("读 freecode installation.json 失败", exc_info=True)
    return "h1_" + hashlib.sha256(("miraihub:freecode:%s" % paths.home()).encode()).hexdigest()[:32]


def credential_from_local(refresh_token: str, jwk: dict) -> dict:
    installation_id = installation_id_of()
    return {
        "refresh_token": str(refresh_token),
        "dpop_jwk": jwk,
        "installation_id": installation_id,
        "identity": _new_identity(installation_id),
        "issued_at": time.time(),
    }


def profile_uid(profile: dict) -> str:
    """上游账号唯一键：`fc:<profile.id>`。取不到返回空串。"""
    pid = str((profile or {}).get("id") or "").strip()
    return ("fc:" + pid) if pid else ""


def adopt_profile(db, account, data: dict | None = None):
    """用上游 `profile.id` 归并同号多行（同一个号登录两次会产生两行）。

    我们的历史 uid 是 `fc:<refresh_token 的 sha256>` —— 每次设备码授权都会拿到
    新的 refresh_token，于是同一个上游账号被当成新号。这里拿 access token 问一次
    `/api/workspace/profile`，改成稳定的 `fc:<profile.id>`；如果已有同 uid 的行，
    把新凭证并进旧行并删掉新行，返回存活的那一行。拿不到 profile 就原样返回。
    """
    data = data if isinstance(data, dict) and data else load(account)
    token = str(data.get("access_token") or "")
    jwk = data.get("dpop_jwk") or {}
    if not token or not isinstance(jwk, dict) or not jwk:
        return account
    try:
        profile = client.account_profile(
            token, jwk, installation_id=str(data.get("installation_id") or ""),
            identity=str(data.get("identity") or ""))
    except Exception:  # noqa: BLE001 - 归并是锦上添花，不能拖垮导入
        logger.debug("FreeCode 读取 profile 失败 acc=%s", account.id, exc_info=True)
        return account
    uid = profile_uid(profile)
    if not uid or uid == account.uid:
        return account
    other = (db.query(Account)
             .filter(Account.platform == endpoints.PLATFORM, Account.uid == uid,
                     Account.id != account.id)
             .order_by(Account.id.asc()).first())
    if other is not None:
        merged = {**load(other), **data, "refresh_dead": 0}
        save(db, other, merged)
        if (other.name or "") in ("", "FreeCode") and account.name:
            other.name = account.name
        db.delete(account)
        db.commit()
        logger.info("FreeCode 去重：%s 与 %s 是同一个上游账号（%s），保留 %s",
                    account.id, other.id, uid, other.id)
        return other
    old = account.uid
    account.uid = uid
    db.commit()
    logger.info("FreeCode 账号 %s 的 uid 改为上游 profile.id：%s → %s",
                account.id, old, uid)
    return account

def import_local(db) -> dict:
    """把本机 freecode 的登录态导入成账号（已存在则刷新凭证）。"""
    local = read_local_session()
    if not local:
        raise PlatformRejected(404, "本机没有找到 freecode 登录态（先在客户端登录）",
                               code="freecode_not_logged_in")
    credential = credential_from_local(local["refresh_token"], local["dpop_jwk"])
    uid = "fc:" + hashlib.sha256(credential["refresh_token"].encode()).hexdigest()[:20]
    account = db.query(Account).filter(Account.platform == endpoints.PLATFORM,
                                       Account.uid == uid).first()
    created = account is None
    if created:
        account = Account(platform=endpoints.PLATFORM, name="FreeCode（本机）",
                          uid=uid, status="active",
                          auth_json=json.dumps(credential, ensure_ascii=False))
        db.add(account)
        db.commit()
        db.refresh(account)
    else:
        save(db, account, {**load(account), **credential, "refresh_dead": 0})
    result = refresh_account(db, account, force=True)
    if not result.get("ok"):
        logger.warning("FreeCode 导入后首次续签失败 acc=%s：%s",
                       account.id, result.get("error"))
    else:
        account = adopt_profile(db, account)
    return {"account_id": account.id, "created": created, "ok": bool(result.get("ok")),
            "error": result.get("error", "")}


# ---------------------------------------------------------------------------
# 设备码登录（没有本机客户端时用）
# ---------------------------------------------------------------------------
def _with_referral(url: str, code: str) -> str:
    """给授权页 URL 拼上 `ref`，让网页端种下 referral cookie。"""
    if not url or not code:
        return url
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k != "ref"]
    query.append(("ref", code))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query), parts.fragment))


def start_device_login(invite=None) -> dict:
    """申请设备码。返回 user_code / verification_uri，用户去浏览器授权。

    `invite` 可以是平台设置 dict 或邀请码/链接字符串；能解析出 12 位码时，
    授权页会带上 `?ref=…`，新号在浏览器里注册时由上游 referral intake
    记录邀请关系。解析不到就按普通的授权页走。
    """
    from . import invite as invite_service

    ref = invite_service.referral_code(invite)
    installation_id = installation_id_of()
    identity = _new_identity(installation_id)
    jwk = protocol.new_private_jwk()
    payload = client.device_code(installation_id=installation_id, identity=identity,
                                 dpop_jwk=jwk)
    device_code_value = str(payload.get("device_code") or "")
    if not device_code_value:
        raise PlatformRejected(502, "上游没有返回 device_code", code="freecode_device_code")
    _PENDING[device_code_value] = {
        "jwk": jwk, "created": time.time(),
        "installation_id": installation_id, "identity": identity,
    }
    # 只留最近 20 条，防止长期开着页面把内存撑大
    if len(_PENDING) > 20:
        for key in sorted(_PENDING, key=lambda k: _PENDING[k]["created"])[:-20]:
            _PENDING.pop(key, None)
    try:
        interval = int(payload.get("interval") or 5)
    except (TypeError, ValueError):
        interval = 5
    return {
        "device_code": device_code_value,
        "user_code": str(payload.get("user_code") or ""),
        "verification_uri": _with_referral(
            str(payload.get("verification_uri")
                or payload.get("verification_url") or ""), ref),
        "expires_in": int(payload.get("expires_in") or 600),
        "interval": max(2, interval),
    }


def poll_device_login(db, device_code_value: str) -> dict:
    """轮询一次。pending 返回 `{ok: False, pending: True}`。"""
    pending = _PENDING.get(str(device_code_value or ""))
    if not pending:
        raise PlatformRejected(400, "设备码已过期，请重新发起授权", code="freecode_no_pending")
    if time.time() - float(pending.get("created") or 0) > 900:
        _PENDING.pop(str(device_code_value), None)
        raise PlatformRejected(400, "设备码已超过 15 分钟，请重新发起授权",
                               code="freecode_pending_expired")
    try:
        payload = client.poll_device_token(
            str(device_code_value), installation_id=pending["installation_id"],
            identity=pending["identity"], dpop_jwk=pending.get("jwk"))
    except client.UpstreamError as exc:
        if exc.kind == "pending":
            return {"ok": False, "pending": True, "reason": exc.code or "authorization_pending"}
        raise PlatformRejected(exc.status or 502, exc.message, kind="auth",
                               code=exc.code or "freecode_device_poll") from None
    _PENDING.pop(str(device_code_value), None)
    credential = credential_from_local(str(payload.get("refresh_token") or ""),
                                       pending["jwk"])
    credential["access_token"] = str(payload.get("access_token") or "")
    try:
        ttl = int(payload.get("expires_in") or 3600)
    except (TypeError, ValueError):
        ttl = 3600
    credential["expires_at"] = time.time() + ttl
    if payload.get("scope"):
        credential["scope"] = str(payload.get("scope"))
    uid = "fc:" + hashlib.sha256(credential["refresh_token"].encode()).hexdigest()[:20]
    account = db.query(Account).filter(Account.platform == endpoints.PLATFORM,
                                       Account.uid == uid).first()
    created = account is None
    if created:
        account = Account(platform=endpoints.PLATFORM, name="FreeCode", uid=uid,
                          status="active",
                          auth_json=json.dumps(credential, ensure_ascii=False))
        db.add(account)
        db.commit()
        db.refresh(account)
    else:
        save(db, account, {**load(account), **credential, "refresh_dead": 0})
    _sync_app_session(credential)
    account = adopt_profile(db, account, credential)
    return {"ok": True, "pending": False, "account_id": account.id, "created": created}


def pending_of(device_code_value: str) -> dict:
    """本地查一次设备码状态（**不碰上游**）：控制台 GET status 的兜底。"""
    pending = _PENDING.get(str(device_code_value or ""))
    if not pending:
        return {"ok": False, "pending": False, "expired": True}
    age = max(0.0, time.time() - float(pending.get("created") or 0))
    return {"ok": True, "pending": True, "age": int(age),
            "installation_id": pending.get("installation_id", "")}


def cancel_device_login(device_code_value: str) -> bool:
    """丢掉一个待授权设备码（上游没有撤销接口，只能本地丢弃）。"""
    return _PENDING.pop(str(device_code_value or ""), None) is not None


def make_pkce_pair() -> tuple[str, str]:
    """给未来的授权码流程留的占位（当前只用设备码）。"""
    verifier = secrets.token_urlsafe(48)
    return verifier, protocol.b64u(hashlib.sha256(verifier.encode()).digest())