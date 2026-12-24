"""风控封号（11140 等 account_fault）自动复核与解封。

为什么需要这个模块
------------------
1. ``_classify_error`` 把 11140/14017/14015/14016 归为 ``account_fault``，
   处置是**冷却 30 分钟**，冷却到期后账号自然回到选号池 —— 这条路本身
   会自动恢复。但两条相邻路径不会：
     * 风控封号常常连 token 刷新一起拒（401/403 / invalid_grant），
       于是账号被 ``session_dead`` **永久禁用**（status=disabled），
       而保活任务会跳过非 active 账号 —— 没有任何东西再碰它，
       唯一的出路是人工逐个点启用。这就是「自动解封还没做进去」。
     * 现有探测（保活的 fetch_models、登录校验的 fetch_balance）打的都是
       余额/模型列表接口 —— 这些接口对风控号**常常照样放行**，探测「成功」
       证明不了「还能用模型」。
2. 所以复核先真调余额/账号信息这两条已认证端点，确认「登录态还在」；
   **解封必须以真实模型探测成功为准**（修复批次 3 · D7，审查 L-2）——
   原实现只要余额/资料接口放行就解封，而这两个接口对风控号常常照样放行，
   结果 11140 号每 30 分钟被解封一次、再被用户请求撞回去，反复上下线。
   只有两条可信探测都明确 401/403 才记录为登录态失效。
   `ADMIN_BAN_RECHECK_REQUIRE_MODEL=0` 可退回旧行为（可信探测通过即解封）。

做什么
------
``run_ban_recheck``（由调度器每 30 分钟跑一次，也可在后台手动触发）：

* 候选 = 已禁用（人工停用除外）+ 冷却到期的 account_fault 号；
* 逐号先探测余额/账号信息，必要时再做真实模型探测（只带账号凭据和明确的会话标识）；
  - 通过 → 自动解封：恢复 active、清全部失败计数与冷却；
  - 仍 11140/授权类 → 维持禁用/重新冷却，复核间隔指数退避（封顶可配）；
  - 登录态死亡 → 维持禁用，等人工重登（这不是风控，探测无意义）；
  - 网络抖动 → 状态不动，本轮白跑，不算失败次数。

防滥用上游：每号探测间隔 ≥ BAN_RECHECK_MIN_INTERVAL（默认 30 分钟），
连续仍封则 ×2 退避至 BAN_RECHECK_MAX_INTERVAL（默认 6 小时）封顶；
WAF 出口保护期间整体跳过；与前台对话共用单号在途租约。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta

from admin.config import settings
from admin.routing.pool import POOL

_logger = logging.getLogger("admin.ban_recheck")

#: 进程内退避台账：account_id -> [连续封号次数, 上次探测时间戳]。
#: 部署是单进程（main.py 起一个 uvicorn），重启后从最小间隔重新开始，
#: 最多多探一次，可接受 —— 不值得为它加一列数据库迁移。
_backoff: dict[int, list] = {}
_backoff_lock = threading.Lock()


def _require_model_probe() -> bool:
    """解封是否必须真实模型探测成功（默认是）。"""
    raw = os.getenv("ADMIN_BAN_RECHECK_REQUIRE_MODEL", "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _probe_model(db) -> str | None:
    """挑探测用的模型：优先免费非图像模型，其次任一启用模型。

    只在 **WorkBuddy 自己的**模型清单里挑（D3）：原来跨平台取，可能挑中
    Qoder 的 `dfmodel` / Marvis 的 `main-auto` 发给腾讯上游 —— 探测必然失败，
    失败还会被当成「仍被风控」记退避。
    """
    from admin.platform.workbuddy import scoping as wb_scope

    free = wb_scope.free_models(db, "workbuddy")
    if free:
        return sorted(free)[0]
    enabled = wb_scope.enabled_models(db, "workbuddy")
    return sorted(enabled)[0] if enabled else None


def _probe_headers(sess, uid: str, body: dict) -> dict:
    """Identity + a fresh trace for one ban-recheck probe.

    The probe is a real billed call, so it must declare who is calling and carry
    its own `X-Conversation-Request-ID`; otherwise upstream records a row with an
    empty 使用端 and an invented `crb-` id.
    """
    del sess, uid, body
    try:
        from admin.platform.workbuddy.core import upstream_identity as identity
        h = identity.identity_headers(identity.purpose_for("chat"))
        h.update(identity.trace_headers())
        return h
    except Exception:
        return {}


def probe_model_capability(auth_json: str, uid: str, model: str,
                          account_id: int = 0) -> dict:
    """对一个账号发 1 token 的真实对话请求，判定「还能不能用模型」。

    返回 ``{"ok": bool, "kind": str, "code": str|None, "message": str}``。
    ok=True 仅代表对话端点放行（风控解除）；网络错误返回 kind="transport"，
    调用方不应据此改变账号状态。
    """
    import httpx
    from admin.platform.workbuddy.core import backend
    from admin.networking import upstream_errors
    from admin.platform.workbuddy.routers.proxy import _classify_error, _extract_http_status

    body = {"model": model, "stream": True, "max_tokens": 1,
            "messages": [{"role": "user", "content": "hi"}]}
    try:
        sess = backend.AccountSession(auth_json)
        from admin.accounts import credential_refresh

        # 探测里任何一次 401 重试都会 refresh：轮换出的新 refreshToken 必须落库，
        # 否则库里留着已被消费的旧 RT，下一次刷新必撞
        # `invalid_grant: refresh token revoked`（整条 RT 链作废）。
        credential_refresh.bind_persist(sess, int(account_id or 0), auth_json)
        try:
            headers = sess.get_headers(extra=_probe_headers(sess, uid, body))
            with sess.http_client(timeout=20) as client:
                with client.stream("POST", f"{settings.BACKEND}/v2/chat/completions",
                                   headers=headers, json=body) as r:
                    if r.status_code >= 400:
                        detail = r.read()
                        text = detail[:65536].decode(errors="ignore") if isinstance(detail, bytes) else str(detail)[:65536]
                        info = upstream_errors.error_info(text, r.status_code)
                        return {"ok": False, "kind": _classify_error(r.status_code, text),
                                "code": info["code"],
                                "message": (info["message"] or text)[:200], "status": r.status_code}
                    # 200：读一小段确认是 SSE 而不是 200 包错误信封。
                    chunk = next(r.iter_bytes(4096), b"")
            text = chunk.decode(errors="ignore") if isinstance(chunk, bytes) else str(chunk)
            kind = _classify_error(200, text or "")
            if kind not in ("client", "transport") and (text or "").strip():
                info = upstream_errors.error_info(text, 200)
                return {"ok": False, "kind": kind, "code": info["code"],
                        "message": (info["message"] or text)[:200], "status": 200}
            return {"ok": True, "kind": "", "code": None, "message": "", "status": 200}
        finally:
            try:
                sess.close()
            except Exception:
                pass
    except httpx.RequestError as e:
        return {"ok": False, "kind": "transport", "code": None,
                "message": f"probe transport error: {e}", "status": 0}
    except Exception as e:
        # get_headers 内部会刷新 token；风控封号可能连刷新接口一起拒
        #（异常文本带 HTTP 401/403 或 invalid_grant），同样要能分类。
        msg = str(e)
        status = _extract_http_status(msg)
        kind = _classify_error(status, msg)
        if kind == "transport":
            return {"ok": False, "kind": "transport", "code": None,
                    "message": msg[:200], "status": 0}
        info = upstream_errors.error_info(getattr(e, "raw_body", "") or msg, status)
        return {"ok": False, "kind": kind, "code": info["code"],
                "message": msg[:200], "status": status or 0}


def probe_trusted_auth(auth_json: str, account_id: int = 0) -> dict:
    """Check balance/profile before interpreting a model-route 401.

    The model list or chat route can reject a shared request shape.  Balance
    and account-profile endpoints are the trusted session probes: either one
    succeeding proves that the bearer credential is still accepted.
    """
    import re
    from admin.platform.workbuddy.core import backend

    sess = None
    errors = []
    try:
        sess = backend.AccountSession(auth_json)
        from admin.accounts import credential_refresh

        credential_refresh.bind_persist(sess, int(account_id or 0), auth_json)
        for fn in (sess.fetch_balance, sess.fetch_account_profile):
            try:
                value = fn()
                if value:
                    return {"ok": True, "kind": "", "message": ""}
            except Exception as exc:
                errors.append(exc)
        statuses = []
        for error in errors:
            match = re.search(r"HTTP\s+(\d{3})", str(error))
            statuses.append(int(match.group(1)) if match else 0)
        if statuses and all(status in (401, 403) for status in statuses):
            return {"ok": False, "kind": "session_dead",
                    "status": statuses[0], "message": "trusted probes both rejected the credential"}
        return {"ok": False, "kind": "transport", "status": 0,
                "message": "trusted probe was inconclusive"}
    finally:
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass


def _record_banned(account_id: int) -> float:
    """记一次「复核仍被封」，返回下次应等待的秒数（指数退避、封顶可配）。"""
    minimum = max(60, settings.BAN_RECHECK_MIN_INTERVAL)
    ceiling = max(minimum, settings.BAN_RECHECK_MAX_INTERVAL)
    with _backoff_lock:
        count = _backoff.get(account_id, [0, 0.0])[0] + 1
        _backoff[account_id] = [count, time.time()]
        return min(minimum * (2 ** min(count - 1, 10)), ceiling)


def _probe_wait_seconds(account_id: int) -> float:
    """按退避台账算该账号还差多少秒才可复核；没台账（未探过/已解封）为 0。"""
    with _backoff_lock:
        entry = _backoff.get(account_id)
    if not entry:
        return 0.0
    count, last = entry
    minimum = max(60, settings.BAN_RECHECK_MIN_INTERVAL)
    ceiling = max(minimum, settings.BAN_RECHECK_MAX_INTERVAL)
    interval = min(minimum * (2 ** min(count - 1, 10)), ceiling)
    return max(0.0, last + interval - time.time())


def _clear_backoff(account_id: int) -> None:
    with _backoff_lock:
        _backoff.pop(account_id, None)


def _is_11140(acc) -> bool:
    """该账号最近的失败证据是否属于 11140。

    为什么单独判断：`account_fault` 是一族错误（11140 / 14017 / 14015 / 14016），
    只有 11140 是「临时风控、可自行恢复」的。把它们混在一起复核，会用
    N 次上游请求去验证 N 个永远不会自愈的号，拖慢真正该解封的 11140 号。

    证据来源按可靠性排序：
      1. `last_upstream_error`（结构化 JSON，含 code）
      2. `last_err_msg`（文本，含 "11140"）
    """
    raw = getattr(acc, "last_upstream_error", "") or ""
    if raw:
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            code = str(data.get("code") or "").strip()
            if code:
                return code == "11140"
    message = getattr(acc, "last_err_msg", "") or ""
    return "11140" in message


def _should_probe(acc, now: datetime) -> tuple[bool, str]:
    """账号是否需要本轮复核，返回 (是否, 原因标签)。

    **只处理 11140 特价风控**：上游的 account_fault 家族里，只有 11140
    被实测确认是「临时风控，过一阵能自己恢复」。14017 / 14015 / 14016
    是授权层面的硬失败（凭证/权限问题），复核它们只是反复打上游、
    拿同样的失败回来，还会把复核预算耗光，拖慢真正能解封的那批。

    判据看 `last_upstream_error` 里的业务码，而不是 cool_kind：
    cool_kind 只记「按什么规则冷却」，同一个 account_fault 下混着多个码，
    靠它分不出到底是 11140 还是 14017。
    """
    if not _is_11140(acc):
        return False, "not_11140"
    if acc.status != "active":
        if (acc.cool_kind or "") == "manual_disabled":
            return False, "manual"
        # 上轮复核已确认登录态死亡：等人工重登，低频复查即可。
        if (acc.last_err_msg or "").startswith("复核确认登录态失效"):
            last = acc.last_err_at
            ceiling = max(60, settings.BAN_RECHECK_MAX_INTERVAL)
            if last and (now - last).total_seconds() < ceiling:
                return False, "relogin_needed"
            return True, "relogin_stale"
        # 退避期内（进程台账）或失败证据太新 → 等；老号（无时间戳）立即复核。
        if _probe_wait_seconds(acc.id) > 0:
            return False, "backoff"
        last = acc.last_err_at
        if last and (now - last).total_seconds() < max(60, settings.BAN_RECHECK_MIN_INTERVAL):
            return False, "backoff"
        return True, "disabled"
    if (acc.cool_kind or "") == "account_fault":
        # 冷却已到期但标记还在：选号随时会再踩它，先探一遍最划算。
        if not acc.cool_until or acc.cool_until <= now:
            return True, "fault_expired"
        return False, "cooling"
    return False, "healthy"


def _unban(db, acc) -> None:
    """自动解封：恢复 active 并清掉所有失败/冷却状态。"""
    acc.status = "active"
    acc.cool_until = None
    acc.cool_kind = ""
    acc.err_count = 0
    acc.breaker_fails = 0
    acc.consecutive_fails = 0
    acc.session_dead_fails = 0
    acc.breaker_until = None
    acc.degrade_until = None
    acc.last_err_at = None
    acc.last_err_msg = ""
    acc.last_upstream_error = ""
    db.commit()


def run_ban_recheck(db) -> dict:
    """复核所有风控禁用/冷却号；真实模型探测通过即自动解封。"""
    from admin.models import Account

    if not settings.BAN_RECHECK_ENABLED:
        return {"task": "ban_recheck", "ok": True, "summary": "封号自动复核未启用"}
    if POOL.waf.active():
        return {"task": "ban_recheck", "ok": True, "deferred": True,
                "retry_after": max(1, POOL.waf.remaining()),
                "summary": "出口保护期间暂停封号复核"}

    from admin.platform.workbuddy import scoping as wb_scope

    now = datetime.utcnow()
    # 复核用的是 WorkBuddy 协议（`backend.AccountSession` + 11140 判据），
    # 只看 WorkBuddy 账号（D2）；其它平台的登录态复核见 `_recheck_platform_auth`。
    rows = wb_scope.filter_workbuddy(db.query(Account)).all()
    candidates = [(a, _should_probe(a, now)) for a in rows]
    candidates = [(a, why) for a, (yes, why) in candidates if yes]

    model = _probe_model(db)

    unbanned, still_banned, dead, skipped = [], [], 0, 0
    gap = min(60.0, max(0.0, settings.KEEPALIVE_ACCOUNT_GAP))
    for acc, why in candidates:
        # 与 POOL.acquire_account 同一身份键（空 UID 账号 = "id:<id>"）。
        uid = POOL.key_for(acc)
        if not POOL.inflight.acquire_maintenance(uid):
            skipped += 1
            continue
        try:
            # 固定 gap 会让「N 个号每隔整 3 秒探测一次」形成根号状的尖峰。
            # 抖动一下：既保留节流，又不留整齐的机器节奏。
            from admin import humanize as _humanize

            time.sleep(_humanize.human_gap(gap, floor=gap * 0.4))
            trusted = probe_trusted_auth(acc.auth_json, acc.id)
            if trusted["ok"] and not _require_model_probe():
                _clear_backoff(acc.id)
                _unban(db, acc)
                unbanned.append(f"#{acc.id}")
                _logger.info("ban_recheck: trusted balance/profile probe restored id=%s uid=%s",
                             acc.id, (acc.uid or "")[:12])
                continue
            if trusted["ok"]:
                # 登录态确认还在，但这证明不了「还能用模型」（风控号的余额接口照样放行）。
                # 解封以 1 token 的真实模型探测为准（D7）。
                if not model:
                    skipped += 1
                    continue
                result = probe_model_capability(acc.auth_json, acc.uid or "", model, acc.id)
                if not result["ok"] and result["kind"] != "account_fault":
                    # 可信探测已证明凭证有效，模型路由的 401 / 网关错误属于不确定证据：
                    # 不判登录态死亡、不记退避，本轮跳过。
                    skipped += 1
                    continue
            elif trusted["kind"] == "transport":
                skipped += 1
                continue
            elif trusted["kind"] == "session_dead":
                # The two authenticated probes are authoritative.  Do not let
                # a model route that happens to return 200 override a pair of
                # explicit 401/403 responses from the account's own endpoints.
                result = {"ok": False, "kind": "session_dead",
                          "message": trusted.get("message") or "trusted probes rejected the credential",
                          "status": trusted.get("status") or 401}
            elif model:
                # The trusted probes were inconclusive (for example a gateway
                # error without an HTTP auth status); a model probe can still
                # provide useful evidence, but transport errors never change
                # account state.
                result = probe_model_capability(acc.auth_json, acc.uid or "", model, acc.id)
            else:
                skipped += 1
                continue
        finally:
            POOL.inflight.release_maintenance(uid)

        if result["ok"]:
            _clear_backoff(acc.id)
            _unban(db, acc)
            unbanned.append(f"#{acc.id}")
            _logger.info("ban_recheck: 自动解封 id=%s uid=%s（此前 %s）",
                         acc.id, (acc.uid or "")[:12], why)
            continue
        if result["kind"] == "session_dead":
            # 登录态真的死了：不是风控，等人工重登，复核没有意义。
            _clear_backoff(acc.id)
            acc.last_err_at = datetime.utcnow()
            acc.last_err_msg = (f"复核确认登录态失效，需重新登录：{result['message'][:150]}")[:255]
            db.commit()
            dead += 1
            continue
        if result["kind"] == "account_fault":
            interval = _record_banned(acc.id)
            acc.last_err_at = datetime.utcnow()
            acc.last_err_msg = (f"复核仍被风控拦截（{result['code'] or result['kind']}），"
                                f"{int(interval // 60)} 分钟后再试：{result['message'][:120]}")[:255]
            if acc.status == "active":
                # account_fault 冷却到期重探仍封：重新冷却，别让用户请求去踩。
                acc.cool_until = datetime.utcnow() + timedelta(seconds=interval)
                acc.cool_kind = "account_fault"
            db.commit()
            still_banned.append(f"#{acc.id}")
            continue
        # transport / 其它瞬时故障：本轮白跑，不改任何状态、不计退避。
        skipped += 1

    platform_restored = _recheck_platform_auth(db)

    summary = f"封号复核：解封 {len(unbanned)} 个，仍封 {len(still_banned)} 个"
    if dead:
        summary += f"，登录态失效 {dead} 个（待重登）"
    if skipped:
        summary += f"，{skipped} 个跳过"
    if platform_restored:
        summary += f"，其它平台登录态复核恢复 {len(platform_restored)} 个"
    return {"task": "ban_recheck", "ok": True,
            "unbanned": unbanned, "still_banned": still_banned,
            "session_dead": dead, "skipped": skipped,
            "platform_restored": platform_restored, "summary": summary}


def _recheck_platform_auth(db, *, limit: int = 20) -> list[str]:
    """非 WorkBuddy 平台「登录态被拒而自动停用」的号：用平台自己的健康检查复核（D7）。

    只处理 `account_health.note_auth_failure` 停用的号（`cool_kind=session_dead`
    且错误文案以 `AUTH_FAIL_PREFIX` 开头）—— 人工停用、其它原因停用的号一律不碰，
    所以在各平台接入 `note_auth_failure` 之前这里不会改动任何现有数据。
    健康检查通过即恢复 active；不通过保持现状（不加重处罚）。
    每轮最多 `limit` 个；同一个号两次复核间隔按 `_record_banned` 的指数退避。
    `ADMIN_BAN_RECHECK_PLATFORMS=0` 关闭。
    """
    raw = os.getenv("ADMIN_BAN_RECHECK_PLATFORMS", "1").strip().lower()
    if raw in ("0", "false", "off", "no"):
        return []
    from sqlalchemy import not_

    from admin.accounts import account_health
    from admin.models import Account
    from admin.platform.workbuddy import scoping as wb_scope

    restored: list[str] = []
    try:
        rows = (db.query(Account)
                .filter(Account.status == "disabled", Account.cool_kind == "session_dead",
                        # `ban_kind=personal` = 用户本人的主力号（2026-11-30）：
                        # 它被停用是刻意的，复核路程必须完全绕开它。
                        not_(Account.ban_kind == "personal"),
                        not_(wb_scope.workbuddy_cond()))
                .order_by(Account.id).all())
    except Exception:  # noqa: BLE001 - 复核失败不影响主流程
        _logger.exception("ban_recheck: 读取其它平台停用账号失败")
        return []
    checked = 0
    for acc in rows:
        if checked >= limit:
            break
        if not (acc.last_err_msg or "").startswith(account_health.AUTH_FAIL_PREFIX):
            continue
        if _probe_wait_seconds(acc.id) > 0:
            continue
        checked += 1
        _record_banned(acc.id)   # 先记一次探测时间：失败时按指数退避，成功时下面清掉
        try:
            res = account_health.check_account(db, acc)
        except Exception:  # noqa: BLE001
            _logger.exception("ban_recheck: 平台健康检查异常 id=%s", acc.id)
            continue
        if not res.get("healthy"):
            continue
        acc.status = "active"
        acc.cool_kind = ""
        acc.cool_until = None
        acc.session_dead_fails = 0
        acc.last_err_at = None
        acc.last_err_msg = ""
        db.commit()
        _clear_backoff(acc.id)
        restored.append(f"#{acc.id}")
        _logger.info("ban_recheck: 平台登录态复核通过，恢复 id=%s platform=%s",
                     acc.id, acc.platform)
    return restored
