"""WorkBuddy 凭证刷新的**唯一入口** —— 单飞 + 60s 宽限 + 写回/失败双检 + CAS 落库。

对齐参考实现 `workbuddy2api-panel`：

* `internal/upstream/client.go::refresh` —— `refreshMu` + `refreshing`（同 RT 单飞）
  + `renewed`（60s 结果宽限）+ `applyRefresh` 的「写回前双检 / 失败侧双检」：
  锁外期间别人已经换新 token ⇒ 本次结果作废；**失败时若 token 已变，本次失败只是
  并发落败，不该判死**。
* `internal/upstream/verify.go::VerifySessionByRefresh` —— 401 只能靠 refresh 求证，
  `alive` / `dead` / `inconclusive` 三态，**inconclusive 绝不计死**（refresh 端点
  自己也挂在 `/v2/*` 上，边缘拦截时它同样回 HTML 页）。
* `internal/auth/auth.go::SaveAtomicRetry` —— 刷新成功必须落盘，否则重启拿旧 RT
  去刷就是真死。

为什么我们必须统一走这里
------------------------
`converter.CredentialManager._refresh()` 在 DB 模式（`path is None`）下**只更新内存**
`_cached`，落库完全靠调用方 `updated_json()` + commit。于是任何
「建会话 → 调接口 → 不回写」的路径（余额/资料探测、封号复核、真实积分回填、媒体
服务……）都会把上游轮换出来的新 refreshToken 扔掉，库里留着**已被消费**的旧 RT；
下一次刷新（保活或对话）就撞 `invalid_grant: refresh token revoked`，整条 RT 链
作废，账号从此恒 401 —— 这就是「老是退登」的直接成因。

本模块的三条硬约束
------------------
1. **刷新成功必须落库**：CAS（`id + auth_json == 读到的原值`）写回，写不进去说明
   别的写者赢了 —— 采纳它的那份，绝不覆盖。
2. **失败先看 token 是否已被别人换新**：变了就是并发落败，返回 `alive`，不罚号。
3. **只有应用层明确拒绝才算 `dead`**：网络错 / 5xx / 429 / 网关 401 HTML / WAF
   一律 `inconclusive`（既不判活也不判死）。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass

_logger = logging.getLogger(__name__)

#: 刷新成功后结果的复用窗口：拿着同一个 RT 的后来者在这段时间内直接复用结果，
#: 不再向上游花第二次 RT（与参考实现 `refreshGrace` 同口径）。
REFRESH_GRACE_SECONDS = 60.0

#: 在途单飞的等待上限。超过就按 inconclusive 处理（宁可晚一轮再判，也不误杀）。
REFRESH_WAIT_SECONDS = 45.0

#: `renewed` 表超过该条数时清理过期项，防止长期运行累积。
_RENEWED_MAX = 256

VERDICT_ALIVE = "alive"
VERDICT_DEAD = "dead"
VERDICT_INCONCLUSIVE = "inconclusive"
#: 没到临期窗口，压根没打上游（保活排程的常态）。
VERDICT_SKIPPED = "skipped"

#: 只有这些「死法」是应用层明确拒绝 —— OAuth 语义上的终态。
_DEAD_KINDS = ("revoked", "expired", "invalid_grant", "12153")


@dataclass
class RefreshOutcome:
    """一次刷新/求证的结论。"""

    verdict: str = VERDICT_INCONCLUSIVE
    #: 当前应当使用的凭证（成功=新的；失败/跳过=库里那份）。
    auth_json: str = ""
    #: 这次是否真的换了 access token。
    rotated: bool = False
    #: 新凭证是否已落库（CAS 成功）。
    persisted: bool = False
    #: 命中 60s 宽限 / 在途单飞 / 别人先写赢 —— 本次**没有**独立打上游。
    reused: bool = False
    #: refresh 失败的死法（revoked / expired / invalid_grant / 12153 /
    #: gateway401 / unknown），仅供日志与面板区分。
    dead_kind: str = ""
    status: int = 0
    error: str = ""
    #: 复用给调用方的会话（`keep_session=True` 时非空），避免调用方再建设话时
    #: 触发第二次刷新。
    session: object | None = None

    @property
    def alive(self) -> bool:
        return self.verdict in (VERDICT_ALIVE, VERDICT_SKIPPED)


class _Call:
    """一次在途刷新：`done` 置位后 `result` 可读。"""

    __slots__ = ("done", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: "_Result | None" = None


@dataclass
class _Result:
    ok: bool
    rt_used: str = ""
    auth_json: str = ""
    rotated: bool = False
    error: str = ""
    status: int = 0
    kind: str = "unknown"
    session: object | None = None


_STATE = threading.Lock()
_INFLIGHT: dict[str, _Call] = {}
_RENEWED: dict[str, tuple[float, str]] = {}


# ---------------------------------------------------------------------------
# 凭证解析小工具（不建会话，纯读）
# ---------------------------------------------------------------------------

def _doc(auth_json: str) -> dict:
    try:
        doc = json.loads(auth_json or "{}")
    except (TypeError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _auth_of(doc: dict) -> dict:
    auth = doc.get("auth")
    return auth if isinstance(auth, dict) else doc


def _token_of(auth: dict, *names: str) -> str:
    for name in names:
        value = auth.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _refresh_token_of(auth_json: str) -> str:
    return _token_of(_auth_of(_doc(auth_json)), "refreshToken", "refresh_token")


def _access_token_of(auth_json: str) -> str:
    return _token_of(_auth_of(_doc(auth_json)), "accessToken", "access_token", "token")


def _expires_at(auth: dict) -> float:
    """access token 到期时刻（Unix 秒）。取不到返回 0。

    单位口径与 `converter.CredentialManager._is_expired` 一致：`expiresAt`
    ≥ 1e11 视为毫秒，否则视为秒；都没有时回落到 JWT 的 `exp`。
    """
    try:
        value = float(auth.get("expiresAt") or auth.get("expires_at") or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value > 100_000_000_000:
        value /= 1000.0
    if value:
        return value
    try:
        import jwt

        claims = jwt.decode(_token_of(auth, "accessToken", "access_token", "token"),
                            options={"verify_signature": False})
        return float(claims.get("exp") or 0)
    except Exception:                                          # noqa: BLE001
        return 0.0


def access_token_expired(auth_json: str, within_seconds: float = 0.0) -> bool:
    """access token 是否已过期（或将在 `within_seconds` 内过期）。

    取不到到期时间一律按「已过期」处理 —— 宁可多刷一次，也不能让一个到期时间
    不明的凭证静默躺到 401（参考实现 `NeedsRefresh` 的同款兜底）。
    """
    auth = _auth_of(_doc(auth_json))
    if not auth:
        return True
    expires_at = _expires_at(auth)
    if not expires_at:
        return True
    return time.time() + float(within_seconds or 0) >= expires_at


def _key(uid: str, rt: str) -> str:
    """单飞/宽限的键：账号 + **当前 refresh token**。

    RT 进键是为了把「持有旧快照的调用方」与「已换新的调用方」区分开。
    """
    return f"{uid}\n{rt}"


# ---------------------------------------------------------------------------
# 库读写（永远用独立短会话读最新已提交值，CAS 写回）
# ---------------------------------------------------------------------------

def _read_auth_json(db, account_id: int, fallback: str = "") -> str:
    """读**最新已提交**的 `auth_json`。

    用独立会话而不是 `db.refresh(account)`：调用方的 `db` 可能已经开了事务
    （MySQL REPEATABLE READ 下会一直给它旧快照），锁内重读拿到的仍是旧 RT。
    """
    if not account_id:
        return fallback
    try:
        from sqlalchemy.orm import Session as _Session

        from admin.models import Account

        bind = db.get_bind()
        with _Session(bind=bind, expire_on_commit=False) as probe:
            row = (probe.query(Account.auth_json)
                   .filter(Account.id == account_id).first())
            if row and row[0]:
                return row[0]
    except Exception:                                          # noqa: BLE001
        _logger.debug("读取最新凭证失败 account=%s", account_id, exc_info=True)
    return fallback


def _cas_write(db, account_id: int, original: str, updated: str) -> bool:
    """`WHERE id=? AND auth_json=<读到的原值>` 写回；写不进去 = 别的写者赢了。"""
    if not account_id or not updated or updated == original:
        return False
    from admin.models import Account

    try:
        changed = (db.query(Account)
                   .filter(Account.id == account_id, Account.auth_json == original)
                   .update({Account.auth_json: updated}, synchronize_session=False))
        db.commit()
        return bool(changed)
    except Exception:                                          # noqa: BLE001
        _logger.warning("凭证落库失败 account=%s", account_id, exc_info=True)
        try:
            db.rollback()
        except Exception:                                      # noqa: BLE001
            pass
        return False


# ---------------------------------------------------------------------------
# 会话构造
# ---------------------------------------------------------------------------

def _build_session(auth_json: str, *, proxy: str = "", enterprise_id: str = ""):
    """按给定凭证建会话，并**准备好出站头但不再触发第二次刷新**。"""
    from admin.platform.workbuddy.core.backend import AccountSession

    sess = AccountSession(auth_json, enterprise_id=enterprise_id or "", proxy=proxy)
    try:
        headers = sess.cm._headers_without_refresh()
        try:
            sess._apply_device_headers(headers)
        except Exception:                                      # noqa: BLE001
            pass
        sess._gateway_headers = headers
    except Exception:                                          # noqa: BLE001
        sess._gateway_headers = sess.get_headers()
    return sess


def _close(sess) -> None:
    if sess is None:
        return
    try:
        sess.close()
    except Exception:                                          # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 刷新执行与失败分类
# ---------------------------------------------------------------------------

def _classify_failure(error: str, status: int) -> tuple[str, str]:
    """`(verdict, dead_kind)`。

    只有应用层明确拒绝（invalid_grant / revoked / expired / 12153，且不是 5xx /
    429 / 网关拦截页）才判 `dead`；其余一律 `inconclusive` —— 参考实现踩过的坑：
    把「refresh 也失败」一律当死号，等于在同一层再误杀一次。
    """
    from admin.networking import upstream_errors

    text = str(error or "")
    status = int(status or upstream_errors.http_status(text) or 0)
    kind = upstream_errors.refresh_dead_kind(text)
    if kind == "gateway401" or status >= 500 or status == 429:
        return VERDICT_INCONCLUSIVE, kind
    if kind in _DEAD_KINDS:
        return VERDICT_DEAD, kind
    return VERDICT_INCONCLUSIVE, kind


def _do_refresh(original: str, *, proxy: str, enterprise_id: str) -> _Result:
    rt = _refresh_token_of(original)
    try:
        from admin.platform.workbuddy.core.backend import AccountSession

        sess = AccountSession(original, enterprise_id=enterprise_id or "", proxy=proxy)
    except Exception as exc:                                   # noqa: BLE001
        return _Result(ok=False, rt_used=rt, error=f"会话构造失败：{exc}")

    try:
        before = _token_of(_auth_of(sess.cm._session()), "accessToken", "access_token")
        sess.cm.force_refresh()
        updated = sess.updated_json()
        after = _token_of(_auth_of(sess.cm._session()), "accessToken", "access_token")
        return _Result(ok=True, rt_used=rt, auth_json=updated,
                       rotated=bool(after and after != before), session=sess)
    except Exception as exc:                                   # noqa: BLE001
        _close(sess)
        text = str(exc)
        status = int(getattr(exc, "http_status", 0) or 0)
        from admin.networking import upstream_errors

        if not status:
            status = upstream_errors.http_status(text)
        return _Result(ok=False, rt_used=rt, error=text, status=status,
                       kind=upstream_errors.refresh_dead_kind(text))


def _sweep_renewed_locked() -> None:
    if len(_RENEWED) <= _RENEWED_MAX:
        return
    cutoff = time.monotonic() - 2 * REFRESH_GRACE_SECONDS
    for key, (at, _json) in list(_RENEWED.items()):
        if at < cutoff:
            _RENEWED.pop(key, None)


def _apply_reused(db, account_id: int, original: str, auth_json: str, *,
                  proxy: str, enterprise_id: str, keep_session: bool) -> RefreshOutcome:
    """把宽限/单飞里拿到的结果落到库（若库里还旧），并按需给出会话。"""
    persisted = False
    current = auth_json
    if auth_json and auth_json != original:
        persisted = _cas_write(db, account_id, original, auth_json)
        if not persisted:
            current = _read_auth_json(db, account_id, auth_json)
    outcome = RefreshOutcome(verdict=VERDICT_ALIVE, auth_json=current,
                             persisted=persisted, reused=True)
    if keep_session and current:
        outcome.session = _build_session(current, proxy=proxy,
                                        enterprise_id=enterprise_id)
    return outcome


def _failure_outcome(db, account_id: int, original: str, res: _Result, *,
                     proxy: str, enterprise_id: str, keep_session: bool) -> RefreshOutcome:
    """失败侧双检：库里 RT 已经变了 ⇒ 这次只是并发落败，不罚号。"""
    current = _read_auth_json(db, account_id, original)
    if current and res.rt_used and _refresh_token_of(current) != res.rt_used:
        outcome = RefreshOutcome(verdict=VERDICT_ALIVE, auth_json=current,
                                 reused=True,
                                 error=f"并发落败（别的写者已换新 RT）：{res.error[:160]}")
        if keep_session and current:
            outcome.session = _build_session(current, proxy=proxy,
                                            enterprise_id=enterprise_id)
        return outcome
    verdict, kind = _classify_failure(res.error, res.status)
    return RefreshOutcome(verdict=verdict, auth_json=current or original,
                          dead_kind=kind, status=res.status,
                          error=str(res.error or "")[:400])


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def refresh_credentials(db, account, *, force: bool = False,
                        within_seconds: float = 0.0, proxy: str = "",
                        enterprise_id: str | None = None,
                        keep_session: bool = False) -> RefreshOutcome:
    """在按 uid 的锁内刷新一次凭证；成功必落库，失败按三态分类。

    `force=False` 时只有 access token 已过期 / 将在 `within_seconds` 内过期
    （或到期时间不明）才打上游 —— 这就是保活排程的「临期窗口」口径。
    `force=True` 是「现在到底还能不能续」的问句（面板手动保活、401 求证）。

    并发口径与参考实现一致：**同 (uid, 当前 RT) 单飞，网络 I/O 不持任何锁**。
    早先这里把 `auth_locks` 的 64 分片锁整段包住刷新（含网络往返），一是同片的
    其它账号会被一起卡住，二是锁内重读会让后来者拿到**已换新的 RT**、单飞键对不上，
    等于单飞形同虚设。现在改成：先读最新已提交凭证 → 用 (uid, RT) 在途表选主 →
    主线程锁外发 HTTP，跟随者等事件复用结果。
    """
    account_id = int(getattr(account, "id", 0) or 0)
    uid = str(getattr(account, "uid", "") or "")
    if enterprise_id is None:
        enterprise_id = str(getattr(account, "enterprise_id", "") or "")

    original = _read_auth_json(db, account_id,
                               str(getattr(account, "auth_json", "") or ""))
    if not original:
        return RefreshOutcome(verdict=VERDICT_INCONCLUSIVE, error="账号凭证为空")
    if not force and not access_token_expired(original, within_seconds):
        outcome = RefreshOutcome(verdict=VERDICT_SKIPPED, auth_json=original)
        if keep_session:
            outcome.session = _build_session(original, proxy=proxy,
                                            enterprise_id=enterprise_id)
        return outcome

    rt = _refresh_token_of(original)
    if not rt:
        return RefreshOutcome(verdict=VERDICT_INCONCLUSIVE, auth_json=original,
                              error="凭证里没有 refreshToken，无法续期")

    key = _key(uid, rt)
    with _STATE:
        cached = _RENEWED.get(key)
        call = _INFLIGHT.get(key)
        leader = call is None
        if leader:
            call = _Call()
            _INFLIGHT[key] = call
    if cached and time.monotonic() - cached[0] < REFRESH_GRACE_SECONDS:
        if leader:
            with _STATE:
                _INFLIGHT.pop(key, None)
            call.result = _Result(ok=True, rt_used=rt, auth_json=cached[1])
            call.done.set()
        return _apply_reused(db, account_id, original, cached[1], proxy=proxy,
                             enterprise_id=enterprise_id, keep_session=keep_session)

    if not leader:
        call.done.wait(REFRESH_WAIT_SECONDS)
        res = call.result
        if res is None:
            return RefreshOutcome(verdict=VERDICT_INCONCLUSIVE, auth_json=original,
                                  error="等待同账号在途刷新超时")
        if res.ok:
            return _apply_reused(db, account_id, original, res.auth_json,
                                 proxy=proxy, enterprise_id=enterprise_id,
                                 keep_session=keep_session)
        _close(res.session)
        return _failure_outcome(db, account_id, original, res, proxy=proxy,
                                enterprise_id=enterprise_id,
                                keep_session=keep_session)

    # 主线程：网络 I/O 不持任何锁。
    res = _do_refresh(original, proxy=proxy, enterprise_id=enterprise_id)
    with _STATE:
        _INFLIGHT.pop(key, None)
        if res.ok:
            _RENEWED[key] = (time.monotonic(), res.auth_json)
            _sweep_renewed_locked()
    call.result = res
    call.done.set()

    if res.ok:
        persisted = _cas_write(db, account_id, original, res.auth_json)
        if persisted:
            current = res.auth_json
            session = res.session
        else:
            # 别的写者先落库：采纳它那份，别把人家刚换的 token 覆盖掉。
            current = _read_auth_json(db, account_id, res.auth_json)
            _close(res.session)
            session = None
        outcome = RefreshOutcome(verdict=VERDICT_ALIVE, auth_json=current,
                                 rotated=res.rotated, persisted=persisted,
                                 reused=not persisted)
        if keep_session:
            outcome.session = session or _build_session(
                current, proxy=proxy, enterprise_id=enterprise_id)
        elif session is not None:
            _close(session)
        return outcome

    _close(res.session)
    return _failure_outcome(db, account_id, original, res, proxy=proxy,
                            enterprise_id=enterprise_id,
                            keep_session=keep_session)


def verify_session_by_refresh(db, account, *, proxy: str = "",
                              enterprise_id: str | None = None) -> RefreshOutcome:
    """用一次强制 refresh 求证会话是否真的失效（网关 401 的唯一可靠判据）。

    `alive` = 401 只是那次被拦（风控/边缘抖动），调用方应清零计数；
    `dead` = 上游应用层明确拒绝，需重登；`inconclusive` = 没有判词，不许罚号。
    """
    outcome = refresh_credentials(db, account, force=True, proxy=proxy,
                                  enterprise_id=enterprise_id, keep_session=False)
    return outcome


def persist_if_rotated(db, account_id: int, original_auth_json: str, sess) -> bool:
    """会话用完后：只要凭证变了（刷新过 / 补了设备档案）就 CAS 落库。

    给那些「建会话 → 调接口」的旁路（封号复核、真实积分回填、媒体服务、健康
    检查的失败分支……）兜底。**刷新不落库 = 把新 RT 扔掉**，下一次刷新必撞
    `invalid_grant: refresh token revoked`。
    """
    if sess is None or not account_id:
        return False
    try:
        updated = sess.updated_json()
    except Exception:                                          # noqa: BLE001
        return False
    if not updated or updated == (original_auth_json or ""):
        return False
    return _cas_write(db, account_id, original_auth_json or "", updated)


def persist_rotated_standalone(account_id: int, original_auth_json: str,
                               sess) -> bool:
    """没有现成 db 会话的旁路（媒体服务 / 封号复核 / 积分回填）用独立短会话落库。"""
    if sess is None or not account_id:
        return False
    try:
        from admin.db import SessionLocal

        session = SessionLocal()
    except Exception:                                          # noqa: BLE001
        return False
    try:
        return persist_if_rotated(session, account_id, original_auth_json, sess)
    finally:
        try:
            session.close()
        except Exception:                                      # noqa: BLE001
            pass


def bind_persist(sess, account_id: int, original_auth_json: str):
    """给会话挂上「关闭前把轮换后的凭证落库」的钩子。

    旁路任务（媒体生成、封号复核、真实积分回填……）都是「建会话 → 调接口 → 关
    会话」，中间任何一次 401 重试都可能触发 refresh。挂上这个钩子后，无论会话
    怎么结束，轮换出的新 refreshToken 都不会被扔掉 —— 库里留着已被消费的旧 RT
    就是下一次 `invalid_grant: refresh token revoked` 的入场券。

    `AccountSession.__exit__` 调的是 `self.close()`，实例属性优先于类方法，钩子
    因此对 `with` 语句同样生效。
    """
    if sess is None or not account_id:
        return sess
    original_close = sess.close

    def _close():
        try:
            persist_rotated_standalone(account_id, original_auth_json, sess)
        except Exception:                                      # noqa: BLE001
            _logger.debug("会话关闭时落库凭证失败 account=%s", account_id,
                          exc_info=True)
        return original_close()

    try:
        sess.close = _close
    except Exception:                                          # noqa: BLE001
        pass
    return sess
