import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta

from admin.db import SchedulerSessionLocal
from admin.models import Schedule, SystemSetting
from admin.config import settings
from admin import maintenance
from sqlalchemy import func, or_
from admin.schedule_timing import ScheduleTiming, timing_of, next_run_at
from collections import Counter

_logger = logging.getLogger(__name__)

from admin.jobs.scheduler import (
    _adapt_runner, _trace_keepalive, _platform_of, _KEEPALIVE_TRACE_MAX,
    _active_accounts, _current_schedule, TASK_RUNNERS, _account_label,
    _background_stopping, _record_keepalive_history, _short_error,
)


def run_refresh_balances(db, schedule=None) -> dict:
    """刷新余额快照 —— **只刷 stale 的，按代理槽并发，有时间预算**。

    ## 为什么重写（2026-11-06 用户实测）

    > 如果 1 并发查 100 个要 10 分钟，然后等下次余额刷新又是 10 分钟。
    > 余额刷新会卡死，无限循环。

    原实现三个问题叠在一起：

      1. `_active_accounts(db, schedule)` **一次性读全表**并常驻内存
         （每个 ORM 对象还带几百 KB 的 auth_json）—— 几千个号直接卡住；
      2. 每轮都**全量重扫**，不管快照是不是刚更新过 —— 于是永远刷不完，
         下一轮又从头开始，看起来就是「无限循环」；
      3. 串行 + `account_slot` 的全局单飞锁，1 个 IP 上一个一个来。

    现在：

      · **只刷 stale**：`balance_synced_at` 落后 `stale_minutes`（默认 60）
        或从来没刷过的号。刚刷过的直接跳过 —— 池子再大也不会重复劳动；
      · **按主键分批**（`iter_account_batches`），不把号池读进内存；
      · **按代理槽并发**：并发上限 = Σ(节点 max_concurrency)，
        一个节点同时只跑它自己能承受的数量；
      · **时间预算**（默认 8 分钟）：到点就停，剩下的下一轮接着刷。
        **不追求一轮刷完** —— 这才是「不卡死」的正解。
    """
    from admin.models import Account
    from admin.platform import shared as platform_shared
    from admin import proxy_pool
    from admin.routers import accounts as acc_router

    started = time.monotonic()

    # ---- 参数：任务显式配置 > 全局默认 > 环境变量 > 内置默认 ----
    # 全局默认来自「定时任务 → 全局出口与并发」（SystemSetting 单键 JSON，
    # 2026-11-07 新增）：给所有没单独配置的任务统一出口/节奏，单个任务
    # 填了值仍然以任务自己的为准。
    gp = _schedule_global_proxy(db)
    stale_minutes = (int(getattr(schedule, "stale_minutes", 0) or 0)
                     or int(gp.get("stale_minutes") or 0)
                     or _env_int("ADMIN_BALANCE_STALE_MINUTES", 60))
    budget_minutes = (int(getattr(schedule, "time_budget_minutes", 0) or 0)
                      or int(gp.get("time_budget_minutes") or 0)
                      or _env_int("ADMIN_BALANCE_BUDGET_MINUTES", 8))
    pool_name = (str(getattr(schedule, "proxy_pool", "") or "")
                 or str(gp.get("proxy_pool") or ""))
    configured = (int(getattr(schedule, "concurrency", 0) or 0)
                  or int(gp.get("concurrency") or 0))

    slots = proxy_pool.slots(db, pool_name)
    auto = len(slots) if slots else _env_int("ADMIN_BALANCE_CONCURRENCY", 4)
    workers = configured or auto
    workers = max(1, min(64, workers))

    deadline = started + budget_minutes * 60
    cutoff = datetime.utcnow() - timedelta(minutes=max(1, stale_minutes))

    storage = (getattr(schedule, "platform", "") or "workbuddy").strip() or "workbuddy"
    counters = {"ok": 0, "fail": 0, "skipped": 0, "stale": 0, "budget_hit": False}
    failed_names: list[str] = []
    skip_reasons = Counter()

    # 槽位分配：每个 worker 线程按下标拿一个出口，销毁前不会变
    # （同一线程内的所有请求走同一个 IP，比每条请求换 IP 更像真人）
    def slot_for(index: int) -> str:
        if not slots:
            return ""
        return slots[index % len(slots)]["url"]

    def worker(session, account):
        nonlocal counters
        if time.monotonic() > deadline:
            counters["budget_hit"] = True
            return {"account_id": account.id, "ok": True, "skipped": "budget"}
        reason = maintenance._reason(account)
        if reason:
            return {"account_id": account.id, "ok": True, "skipped": reason}
        # 槽位按账号 id 取模：同一个号固定走同一个出口（避免「同一个号
        # 每次换 IP」这种比不用代理更可疑的形状）
        url = slots[account.id % len(slots)]["url"] if slots else ""
        # **认证证据保护**（issue #196「相关的错误分类与状态写入问题」）。
        #
        # `accounts._refresh_balance()` 失败时会先调
        # `_remember_upstream_error()`，它无条件重写 `last_err_at /
        # last_err_msg / last_upstream_error`；后面的 `on_error` 钩子
        # （`maintenance.note_failure`）还会再写一次 `last_upstream_error`。
        # 对一个 `renew_dead` / `session_dead` 的号来说，这三样正是
        # 「续签已被吊销」的唯一证据：余额探测一失败就被换成一句普通的
        # 积分错误，面板再也看不出这个号需要重新登录，`_looks_login_dead()`
        # 按时间做的判断也失去依据。
        #
        # `renew_dead` 的号是**会被**这里探到的：`_looks_login_dead()` 对它
        # 显式返回 False（它还得继续出流量），所以「反正是死号不会进来」
        # 这个假设不成立。
        auth_dead = (getattr(account, "cool_kind", "") or "") in ("renew_dead",
                                                                  "session_dead")
        evidence = ((getattr(account, "last_err_msg", "") or ""),
                    getattr(account, "last_err_at", None),
                    getattr(account, "last_upstream_error", "") or "") if auth_dead else None
        ok = acc_router._refresh_balance(
            account, with_expiry=True, proxy=url,
            on_error=lambda error: maintenance.note_failure(session, account, error))
        if evidence is not None and not ok:
            account.last_err_msg = (evidence[0] or account.last_err_msg or "")[:255]
            account.last_err_at = evidence[1]
            account.last_upstream_error = evidence[2]
        try:
            session.commit()
        except Exception:  # noqa: BLE001
            session.rollback()
        endpoint_id = slots[account.id % len(slots)]["endpoint_id"] if slots else None
        if ok:
            proxy_pool.mark_ok(session, endpoint_id)
        return {"account_id": account.id, "ok": ok,
                "account": _account_label(account),
                "error": "" if ok else (getattr(account, "last_err_msg", "") or "")[:120],
                "endpoint_id": endpoint_id}

    # ---- 只捞 stale 的 id，按批处理 ----
    seen = 0
    for batch_ids in platform_shared.iter_account_batches(
            db, storage=storage, status="active",
            batch=max(workers * 4, 40)):
        if _background_stopping():
            break
        if time.monotonic() > deadline:
            counters["budget_hit"] = True
            break
        # 过滤：只要 stale 的（`balance_synced_at` 空或早于 cutoff）。
        #
        # 顺便在 SQL 层就排掉「冷却 / 熔断 / 降权中」的号 —— 它们进去也是
        # 被 `_reason()` 跳过，白白占一轮的 stale 配额。池子上千时，
        # 光这一条就能把每轮的无效往返砍掉一大块。
        now_utc = datetime.utcnow()
        stale_ids = [int(row[0]) for row in
                     (db.query(Account.id)
                      .filter(Account.id.in_(batch_ids),
                              Account.status == "active",
                              or_(Account.balance_synced_at.is_(None),
                                  Account.balance_synced_at < cutoff),
                              or_(Account.cool_until.is_(None),
                                  Account.cool_until <= now_utc),
                              or_(Account.breaker_until.is_(None),
                                  Account.breaker_until <= now_utc))
                      .order_by(Account.id.asc()).all())]
        if not stale_ids:
            continue
        counters["stale"] += len(stale_ids)
        seen += len(stale_ids)
        rows = platform_shared.run_account_batch(
            stale_ids, worker, concurrency=workers, label="refresh-balances")
        for row in rows:
            if row.get("skipped"):
                counters["skipped"] += 1
                skip_reasons[str(row["skipped"])] += 1
                continue
            if row.get("ok"):
                counters["ok"] += 1
            else:
                counters["fail"] += 1
                if len(failed_names) < 10:
                    failed_names.append(row.get("account") or str(row.get("account_id")))

    elapsed = round(time.monotonic() - started, 1)
    totals = db.query(
        func.coalesce(func.sum(Account.credits_expiring), 0),
        func.coalesce(func.sum(Account.credits_expiring_soon), 0),
    ).filter(Account.status == "active").one()

    summary = ("刷新成功 %d 个" % counters["ok"])
    if counters["stale"]:
        summary += "（本轮 stale %d 个" % counters["stale"]
        if counters["budget_hit"]:
            summary += "，到 %d 分钟预算，剩余下轮继续" % budget_minutes
        summary += "）"
    if counters["skipped"]:
        summary += "，%d 个跳过" % counters["skipped"]
    if counters["fail"]:
        summary += "，%d 个失败：%s" % (counters["fail"], "、".join(failed_names[:3]))
    summary += " · %s" % ("%d 个出口" % len(slots) if slots else "直连")
    summary += " · 并发 %d · 用时 %ss" % (workers, elapsed)

    return {
        "task": "refresh_balances", "ok": True,
        "refreshed": counters["ok"], "failed": counters["fail"],
        "skipped": counters["skipped"], "skip_reasons": dict(skip_reasons),
        "stale_pending": counters["stale"],
        "budget_hit": counters["budget_hit"],
        "concurrency": workers, "proxy_slots": len(slots),
        "proxy_pool": pool_name or "直连",
        "credits_expiring": int(totals[0] or 0),
        "credits_expiring_soon": int(totals[1] or 0),
        "failed_accounts": failed_names,
        "elapsed_s": elapsed,
        "summary": summary,
    }


def _env_int(name: str, default: int) -> int:
    import os

    try:
        return int(os.getenv(name, default) or default)
    except (TypeError, ValueError):
        return default


def _schedule_global_proxy(db) -> dict:
    """「全局出口与并发」默认值（SystemSetting 单键 JSON）。

    读不到 / 坏数据一律返回全零 dict —— 零值在调用侧的含义是
    「这项没配，继续往下落（环境变量 / 内置默认）」。
    任务执行时才查库（一条主键查询，不在请求热路径上），改完立即生效。
    """
    from admin.models import SystemSetting

    try:
        row = db.query(SystemSetting).filter(
            SystemSetting.key == "schedule:global_proxy").first()
        if not row or not row.value:
            return {}
        data = json.loads(row.value)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 配置读不出来不能挡任务
        return {}


def run_refresh_credits(db, schedule=None) -> dict:
    """refresh_credits（从 run_task 抽出，行为不变）。"""
    from admin.routers import accounts as acc_router
    from admin.models import Account
    ok = fail = 0
    skipped = Counter()
    failed_names: list[str] = []
    # 逐号重采积分包明细 → 写回到期快照。选号的「先用快过期的」这条
    # 规则完全建立在这份快照上，所以它必须按自己的节奏刷新，
    # 而不是搭在余额刷新里「顺便做」—— 余额刷新频率高、开销敏感，
    # 一旦为了省钱把 with_expiry 关掉，调度依据就悄悄归零了
    # （这个 bug 真实发生过）。
    for a in _active_accounts(db, schedule):
        if _background_stopping():
            break
        with maintenance.account_slot(a, db) as reason:
            if reason:
                skipped[reason] += 1
                continue
            try:
                sess = None
                try:
                    from admin.backend import AccountSession
                    sess = AccountSession(a.auth_json)
                    packages = sess.fetch_credit_details()
                    a.auth_json = sess.updated_json()
                finally:
                    if sess is not None:
                        try:
                            sess.close()
                        except Exception:
                            pass
                acc_router._sync_credit_snapshot(a, packages)
                collection = getattr(packages, "metadata", None)
                if collection and not collection["complete"]:
                    fail += 1
                    failed_names.append(_account_label(a))
                else:
                    ok += 1
            except Exception as error:
                maintenance.note_failure(db, a, error)
                fail += 1
                failed_names.append(_account_label(a))
            db.commit()
    rows = _active_accounts(db, schedule)
    expiring_soon = sum(int(a.credits_expiring_soon or 0) for a in rows)
    soonest = min((a.credits_soonest_expire_at for a in rows
                   if a.credits_soonest_expire_at), default=None)
    soonest_txt = ""
    if soonest is not None:
        import datetime as _dt
        left = (soonest - _dt.datetime.utcnow()).total_seconds() / 86400.0
        soonest_txt = (f"，最近一个 {int(left)} 天后到期" if left >= 1
                       else "，最近一个 24 小时内到期")
    return {"task": "refresh_credits", "ok": True, "refreshed": ok, "failed": fail,
            "skipped": sum(skipped.values()), "skip_reasons": dict(skipped),
            "credits_expiring_soon": expiring_soon,
            "failed_accounts": failed_names[:10],
            "summary": (f"已更新 {ok} 个账号的积分到期快照"
                        + (f"，7 天内到期 {expiring_soon} 积分" if expiring_soon else "")
                        + soonest_txt
                        + (f"，{fail} 个失败：{'、'.join(failed_names[:3])}"
                           if fail else "")
                        + (f"，{sum(skipped.values())} 个因保护或占用跳过" if skipped else ""))}


def run_sync_models(db, schedule=None) -> dict:
    """sync_models（从 run_task 抽出，行为不变）。"""
    from admin.routers import models as models_router
    res = models_router._do_sync_models(db)
    if isinstance(res, dict) and "summary" not in res:
        res["summary"] = (f"新增 {res.get('added', 0)} 个、"
                          f"更新 {res.get('updated', 0)} 个，"
                          f"共 {res.get('total_in_db', 0)} 个模型")
    return res


#: 任务名 -> 执行函数。
#:
#: **这是给平台模块导出的注册表**：平台通过 `Gateway.task_runners()`
#: 声明自己支持哪些任务，调度层据此分派，不再硬编码任务名。
def _annotate_jar_staleness(db, uid: str, result: dict) -> dict:
    """把 jar 新鲜度写进重登结果（**只在失败时有意义**）。

    抽成公共函数是因为有两条路径会重登：保活里的临时补救
    （`_try_jar_relogin`）和独立调度任务（`run_jar_relogin`）。两边各写一份
    判断，迟早会有一边忘记更新 —— 而这块正好是「面板上看不出为什么失败」
    的病灶（issue #196 A/C）。

    任何异常都吞掉：新鲜度是**注释**，不能因为它拿不到就把重登结论丢了。
    """
    if not isinstance(result, dict) or result.get("applied"):
        return result
    try:
        from admin.platform.workbuddy.core import oneid_jar

        _cookies, saved_at = oneid_jar.load(db, uid)
        result["jar_stale"] = not oneid_jar.fresh(db, uid)
        result["jar_age_days"] = (round((time.time() - saved_at) / 86400, 1)
                                  if saved_at else None)
    except Exception:                                          # noqa: BLE001
        _logger.debug("jar 新鲜度判定失败 uid=%s", uid[:8], exc_info=True)
    return result


def _jar_failure_label(result: dict) -> str:
    """把重登结果压成一句**能指导下一步**的失败原因。

    三种失败必须能分开，否则运维只能一律「重新登录」：

      * 没有 jar      → 从来没导入过，要先导入；
      * jar 太久没更新 → 补一次导入大概率就好（`jar_stale=True`）；
      * jar 是新的还被拒 → 会话已被上游撤销，只能人工重登。

    只输出 verdict / 计数 / 天数，**不含任何 token 或 cookie 明文**。
    """
    verdict = (result.get("verdict")
               or result.get("apply_error")
               or "?")[:120]
    if verdict == "BACKOFF":
        # 不是失败，是「刚试过，还没到下一次」。混进 CHAIN-ERR 会让运维
        # 以为链路坏了，从而手动重登 —— 而手动重登恰恰是最容易被扫到的动作。
        return "退避中（同一号 6 小时内最多 1 次、每天最多 2 次）"
    if not result.get("jar_stale"):
        return verdict
    age = result.get("jar_age_days")
    if age is None:
        return f"{verdict}（jar 超出新鲜度窗口）"
    return f"{verdict}（jar 已 {age} 天未更新）"


# ---------------------------------------------------------------------------
# 保活节奏：轮换 vs 探活（issue #296）
# ---------------------------------------------------------------------------

#: `SystemSetting` 里记录「某号上次轮换 refreshToken 的时刻」。
#: 用键值表而不是给 `accounts` 加列：这是一条**有界**的运维台账（每号一行），
#: 没有迁移成本，坏数据删掉即可。
_ROTATED_KEY = "keepalive:rotated:{}"

#: `SystemSetting` 里记录「某号上次探 jar 的时刻」。
_JAR_PROBE_KEY = "keepalive:jar_probe:{}"


def _rotation_due(db, account, *, force: bool = False, now: float | None = None) -> bool:
    """这一轮该不该**真的轮换** refreshToken。

    ## 为什么需要节流

    保活每 4 小时跑一轮、每轮对全池强制 `_refresh()` —— 那是每号每天 6 次
    refreshToken 轮换。上游官方客户端是**按 ~24 小时固定节奏**刷的，多出来的
    那几次既不延长任何有效期，又给「同一出口 IP 上一批号整齐轮换」这个形状
    添了 6 倍样本。issue #296 里 12 个号同一分钟登录、同一天被一起清退，
    这类时间相关性是最容易被聚类的信号。

    参考实现（`workbuddy2api-panel`）的做法是 `KeepaliveRefreshWindow`：
    排程到点只刷「剩余寿命 ≤ 7 天」的号，手动「全部保活」不受限制。
    这里按同一思路换成时间维度：**至少隔 `KEEPALIVE_ROTATE_MIN_HOURS` 小时
    才轮换一次**，中间的轮次只探活（`fetch_balance` / 账号信息）——
    探活同样打上游、同样让会话保持活跃，但**不动 refreshToken**。

    `force=True`（面板手动保活 / 平台 keepalive 直调）永远轮换：
    用户点按钮问的是「现在还能不能续」，被节流挡回去等于不回答。
    """
    if force:
        return True
    hours = float(getattr(settings, "KEEPALIVE_ROTATE_MIN_HOURS", 12) or 0)
    if hours <= 0:
        return True
    try:
        row = db.get(SystemSetting, _ROTATED_KEY.format(getattr(account, "id", 0)))
        last = float(row.value) if row is not None and row.value else 0.0
    except (TypeError, ValueError):
        last = 0.0
    stamp = time.time() if now is None else now
    return (stamp - last) >= hours * 3600


def _mark_rotation(db, account, *, now: float | None = None) -> None:
    """记下这次轮换的时刻（写失败不影响保活：节流失效只是退回原节奏）。"""
    key = _ROTATED_KEY.format(getattr(account, "id", 0))
    value = str(time.time() if now is None else now)
    try:
        row = db.get(SystemSetting, key)
        if row is None:
            db.add(SystemSetting(key=key, value=value))
        else:
            row.value = value
        db.commit()
    except Exception:                                          # noqa: BLE001
        _logger.debug("轮换时间落库失败 account=%s", getattr(account, "id", "?"),
                      exc_info=True)


def _jar_probe_due(db, account, *, now: float | None = None) -> bool:
    """jar 探活是否到期（默认 12 小时一次，见 `JAR_PROBE_MIN_HOURS`）。"""
    hours = float(getattr(settings, "JAR_PROBE_MIN_HOURS", 12) or 0)
    if hours <= 0:
        return True
    try:
        row = db.get(SystemSetting, _JAR_PROBE_KEY.format(getattr(account, "id", 0)))
        last = float(row.value) if row is not None and row.value else 0.0
    except (TypeError, ValueError):
        last = 0.0
    stamp = time.time() if now is None else now
    return (stamp - last) >= hours * 3600


def _mark_jar_probe(db, account, *, now: float | None = None) -> None:
    key = _JAR_PROBE_KEY.format(getattr(account, "id", 0))
    value = str(time.time() if now is None else now)
    try:
        row = db.get(SystemSetting, key)
        if row is None:
            db.add(SystemSetting(key=key, value=value))
        else:
            row.value = value
        db.commit()
    except Exception:                                          # noqa: BLE001
        _logger.debug("jar 探活时间落库失败 account=%s",
                      getattr(account, "id", "?"), exc_info=True)


def _try_jar_relogin(db, account) -> dict:
    """refresh 已死时，用已存的登录 cookie 走一次纯 HTTP 重登。

    只在**没有 jar** 或**jar 也过期**时返回失败 —— 那才是真的需要人。
    任何异常都吞掉：保活主流程不能因为重登失败而中断。

    **必须走退避**（issue #296）：登录行为本身就是最强的一个信号。
    原实现里保活这条路完全绕过了 `_jar_relogin_allowed` —— 240 分钟一轮、
    每轮每个死号都重登一次，等于每天 6 次，是设计上限（6 小时 1 次、
    每天 2 次）的 3 倍。一个池子里有几个刷不动的号，光这批「重登噪声」
    就够把整池的登录态拖进风控。
    """
    try:
        from admin.platform.workbuddy.core import oneid_jar
        from admin.platform.workbuddy.core.relogin import relogin

        uid = (getattr(account, "uid", "") or "").lower()
        if not uid:
            return {"applied": False, "verdict": "NO-UID"}
        now = time.time()
        if not _jar_relogin_allowed(uid, now):
            return {"applied": False, "verdict": "BACKOFF"}
        cookies, _saved_at = oneid_jar.load(db, uid)
        if not cookies:
            return {"applied": False, "verdict": "NO-JAR"}
        # **jar 新鲜度与 jar 可用性是两件事**（issue #196 A）。
        #
        # `oneid_jar.FRESH_S` / `fresh()` 定义了「多久没续就该重新导入」的窗口，
        # 但此前全仓没有任何调用点 —— 定义等于死代码。现在只在**失败时**
        # 用它注释原因，不用它拦重登：jar 过了窗口也可能还能用，
        # 拦掉等于白丢一次恢复机会。
        _jar_relogin_mark(uid, now)
        result = relogin(uid, cookies, db=db, apply_credential=True)
        return _annotate_jar_staleness(db, uid, result)
    except Exception as exc:                                   # noqa: BLE001
        _logger.warning("jar 重登异常 id=%s: %s", getattr(account, "id", "?"), exc)
        return {"applied": False, "apply_error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# jar 重登（纯 HTTP，零浏览器）
# ---------------------------------------------------------------------------

#: 同一账号两次重登的最小间隔。登录行为本身就是信号，不能一掉就狂登。
_JAR_RELOGIN_MIN_INTERVAL = 6 * 3600
#: 每账号每天最多重登几次（issue #296 里出现过 22:00 重登、22:32 又被 401）。
_JAR_RELOGIN_MAX_PER_DAY = 2
#: 进程内退避台账：uid -> [上次时间, 当日次数, 当日日期]
_jar_relogin_state: dict[str, list] = {}


def _jar_relogin_allowed(uid: str, now: float) -> bool:
    state = _jar_relogin_state.get(uid)
    if not state:
        return True
    last, count, day = state
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    if day != today:
        return True
    return (now - last) >= _JAR_RELOGIN_MIN_INTERVAL and count < _JAR_RELOGIN_MAX_PER_DAY


def _jar_relogin_mark(uid: str, now: float) -> None:
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    last, count, day = _jar_relogin_state.get(uid, [0, 0, today])
    if day != today:
        last, count = 0, 0
    _jar_relogin_state[uid] = [now, count + 1, today]


def _refresh_under_account_lock(db, account, session_factory):
    """在**按 uid 的刷新锁**内重读凭证、建会话、强制刷新，返回 `(sess, changed)`。

    为什么不能只把 `_refresh()` 包进锁里
    ----------------------------------
    上游对 refreshToken **反重放**：同一个 RT 被消费过之后再拿它去刷，
    返回 `12153` 并且**整条 RT 链作废**，那个号从此恒 401，只能人工重登。
    （`linguo2625469/workbuddy2api-panel` PR #217 实测；issue #296 里
    「掉了一两天就踢下线」正是这个形态。）

    所以锁内必须**重新读一次库里的凭证**再建会话：等锁期间别的路径
    （对话请求 / 另一轮任务）可能已经刷过并落库，手里那份旧 `auth_json`
    建出来的会话装的是**已作废的旧 RT**，锁再正确也照样撞。

    为什么不用 `get_headers()`
    -------------------------
    它只在本地 `expiresAt` 临近时才刷。这些号的 `expiresAt` 写着 2027 年，
    于是每天都报「成功 N/N、refreshed=0」，**一个 token 都没动过**。
    官方客户端是按 24h 固定节奏刷的（见 10.8.1），并不看是否临近过期。
    """
    from admin import auth_locks

    with auth_locks.account_lock(uid=getattr(account, "uid", "") or "",
                                 account_id=getattr(account, "id", 0)):
        try:
            db.refresh(account)          # 锁内重读：拿到别的路径刚落库的新 token
        except Exception:                                     # noqa: BLE001
            pass
        sess = session_factory(account.auth_json)
        before = _access_token_of(sess)
        sess.cm._refresh()
        after = _access_token_of(sess)
        account.auth_json = sess.updated_json()
        db.commit()
        return sess, bool(after and after != before)


def run_jar_relogin(db, schedule=None) -> dict:
    """jar 的两条腿：**保活探链**（每个有 jar 的健康号） + **真重登**（已判死的号）。

    为什么要有第一条腿（issue #296）
    ------------------------------
    原实现只在「refresh 已经死了」那一刻才去碰 jar —— 而那时 jar 往往也早就
    因为闲置而失效了。于是「自动重登」永远在赶末班车，用户看到的就是
    「jar 保活不可靠、401 还是 401」。

    真正该做的是让 jar 一直被真实使用：定期把授权链跑一遍（`relogin.probe`，
    停在拿到 code 就收手，不换凭证），既验证「还能不能自动重登」，也把服务端
    滚动过的会话 cookie 回存。间隔由 `JAR_PROBE_MIN_HOURS` 控制（默认 12 小时）。

    第二条腿：对已判定 `renew_dead` / `session_dead` 的号走完整重登，
    拿到一套全新签发的凭证 —— 这是唯一能真正续命的方式。

    **失败不重试到底**：同一号 6 小时 1 次、每天最多 2 次（两条腿共用这套退避，
    见 `_jar_relogin_allowed`）。issue #296 里出现过 22:00 重登、22:32 又被 401
    的现场 —— 无节制重登只会更快被扫。
    """
    from admin.models import Account
    from admin.platform.workbuddy.core import oneid_jar

    now = time.time()
    rows = (db.query(Account)
            .filter(Account.platform == "workbuddy")
            .filter(Account.status.in_(("active", "disabled")))
            .all())

    ok = failed = skipped_nojar = backoff = 0
    probed = probe_dead = 0
    details: list[str] = []

    # 全池扫一遍本身也是一条时间相关信号（见 `keepalive_spread`）。
    # 与保活同构：排程触发才摊开，手动触发要的是立刻出结果。
    plan: dict[str, float] = {}
    if schedule is not None:
        try:
            from admin import keepalive_spread

            plan = keepalive_spread.offsets(
                "jar_relogin",
                [str(acc.uid or acc.id) for acc in rows],
                window_seconds=int(getattr(settings, "JAR_PROBE_SPREAD_MINUTES", 0) or 0) * 60,
                min_gap_seconds=int(getattr(settings, "KEEPALIVE_SPREAD_MIN_GAP_SECONDS", 30) or 0))
        except Exception:                                      # noqa: BLE001
            _logger.debug("jar 任务摊开计划生成失败", exc_info=True)
            plan = {}
    started_at = time.monotonic()

    for acc in rows:
        if _background_stopping():
            break
        uid = (acc.uid or "").lower()
        if not uid:
            continue
        if plan:
            from admin import keepalive_spread

            offset = plan.get(str(acc.uid or acc.id))
            if offset and not keepalive_spread.sleep_until(
                    started_at + offset, stop_check=_background_stopping):
                break

        needs_relogin = (acc.cool_kind or "") in ("renew_dead", "session_dead")
        cookies, _saved_at = oneid_jar.load(db, uid)
        if not cookies:
            # 没有 jar = 只能重新导入 cookie；把结论写到面板上，别让调度空转。
            # 只对「已经判死」的号写这条文案：健康号没有 jar 是**正常**的
            # （官方接力 / 本机扫描进来的号天然没有），不该天天被提醒一次。
            if needs_relogin:
                acc.last_err_msg = ("不可续期且没有已存的登录 cookie："
                                    "请用 scripts/grab_cookie.py 导入一次")[:255]
                skipped_nojar += 1
                db.commit()
            continue
        if not needs_relogin:
            # ---- jar 保活（新增）--------------------------------------------
            #
            # 健康号也要定期让 jar 跑一遍：既验证它还能不能自动重登，
            # 也把滚动后的会话 cookie 回存（`relogin._persist_jar`）。
            # 不做这件事的后果是「jar 只在救火时才被用到，一用就是死的」。
            if acc.status != "active" or not _jar_probe_due(db, acc, now=now):
                continue
            try:
                from admin.platform.workbuddy.core.relogin import probe as jar_probe

                probe_result = jar_probe(uid, cookies, db=db)
            except Exception as exc:                          # noqa: BLE001
                db.rollback()
                details.append(f"#{acc.id}: 探活异常 {type(exc).__name__}")
                continue
            verdict = str(probe_result.get("verdict") or "?")
            if verdict in ("JAR-ALIVE", "NEEDS-SMS"):
                # 只有**拿到结论**才记时刻。链路异常（网络/页面结构变化）不记，
                # 否则一次断网会把这一号压成 12 小时沉默，下一次真跑还不知何时。
                _mark_jar_probe(db, acc, now=now)
            if verdict == "JAR-ALIVE":
                probed += 1
                details.append(f"#{acc.id}: jar 存活（{probe_result.get('by') or '?'}，"
                               f"回存 {probe_result.get('jar_saved') or 0} 条 cookie）")
            elif verdict == "NEEDS-SMS":
                probe_dead += 1
                details.append(f"#{acc.id}: jar 已失效（OneID 会话不在）→ 需人工重新授权")
                fresh = db.get(Account, acc.id)
                if fresh is not None:
                    # 只做提示，不动 status：AT 还能用，摘出池子等于提前处死。
                    fresh.last_err_msg = (
                        "登录 cookie 已失效（自动重登能力中断）："
                        "access token 到期前请重新授权一次，否则无法自动续命")[:255]
                    db.commit()
            else:
                # CHAIN-ERR：链路问题，不代表 jar 死了。只记明细，不写面板。
                details.append(f"#{acc.id}: 探活未完成（{verdict}）")
            continue
        if not _jar_relogin_allowed(uid, now):
            backoff += 1
            continue
        _jar_relogin_mark(uid, now)
        try:
            # 从 `admin.platform.workbuddy.core.relogin` 走，**不能依赖 `scripts/`**：
            # Dockerfile 只 `COPY admin`，scripts 不会被带进镜像 ——
            # 之前这里写 `from scripts.jar_probe import probe`，
            # 在 docker 部署里会 ImportError，功能静默失效。
            from admin.platform.workbuddy.core.relogin import relogin
            result = relogin(uid, cookies, db=db, apply_credential=True)
            result = _annotate_jar_staleness(db, uid, result)
        except Exception as exc:                              # noqa: BLE001
            db.rollback()
            failed += 1
            details.append(f"#{acc.id}: {type(exc).__name__}: {str(exc)[:80]}")
            continue
        if result.get("applied"):
            ok += 1
            details.append(f"#{acc.id}: 重登成功")
            continue
        failed += 1
        # **失败原因要落到面板上**（issue #196 C）。原来这里只 `details.append`，
        # 而 details 只进 `schedules.last_result.details`（截断到 10 条），
        # 号池页面看 `accounts.last_err_msg` —— 于是「为什么不自动恢复」
        # 在真正需要它的那一页上永远是空的。
        label = _jar_failure_label(result)
        details.append(f"#{acc.id}: {label}")
        if (result.get("verdict") or "") in ("NO-ONEID-SESSION", "CHAIN-ERR"):
            message = (f"jar 重登失败（{label}）："
                       f"登录 cookie 已失效，请重新导入")[:255]
            # 用 `db.get` 重新取一次：`relogin` 里可能已经改过这一行，
            # 手里这份 `acc` 是遍历开始时读的旧对象，直接写会覆盖它的结果。
            fresh = db.get(Account, acc.id)
            if fresh is not None:
                fresh.last_err_msg = message
                db.commit()

    summary = f"jar 重登：成功 {ok} / 失败 {failed}"
    if probed:
        summary += f"，{probed} 个 jar 探活正常"
    if probe_dead:
        summary += f"，{probe_dead} 个 jar 已失效"
    if skipped_nojar:
        summary += f"，{skipped_nojar} 个无 cookie"
    if backoff:
        summary += f"，{backoff} 个退避中"
    return {"task": "jar_relogin", "ok": True, "relogged": ok, "failed": failed,
            "no_jar": skipped_nojar, "backoff": backoff,
            "jar_probed": probed, "jar_dead": probe_dead,
            "checked": len(rows), "details": details[:10], "summary": summary}


def _fill_task_runners() -> None:
    """把已定义的函数填进 `TASK_RUNNERS`（幂等）。

    这里的关键是**把签名统一成 `(db, schedule)`**：现有 runner 的签名
    各不相同（有的只要 db、有的不接受参数、`run_growth_plan` 还有
    关键字参数）。统一包装后，平台模块只需 `{任务名: 函数}`，
    调度层永远按 `(db, schedule)` 调用 —— 调用方不必记各家的签名。

    用延迟填表而不是直接写引用，是为了让「表」与「实现」解耦：
    未来平台把自己的 runner 注册进来时，不需要 import 本模块的函数。
    """
    from admin.ban_recheck import run_ban_recheck
    from admin.growth_plan import run_growth_plan

    mapping = {
        "refresh_balances": run_refresh_balances,
        "refresh_credits": run_refresh_credits,
        "sync_models": run_sync_models,
        "daily_checkin": run_daily_checkin,
        "refresh_growth_tasks": run_refresh_growth_tasks,
        "run_growth_tasks": run_growth_tasks,
        "run_growth_plan": run_growth_plan,
        "keepalive_tokens": run_keepalive_tokens,
        "ban_recheck": run_ban_recheck,
        # jar 重登：对「续签已废、AT 还活着」的号，用已存的登录 cookie
        # 纯 HTTP 换一套新凭证。排在保活之后跑，先保活判死、再重登复活。
        "jar_relogin": run_jar_relogin,
        # 每日让每个号真的说一句话：只刷 token 不发对话的号，
        # 在上游眼里就是「机器在养号」，比不发请求更容易吃 11140。
        "daily_activity": _run_daily_activity,
    }
    for name, fn in mapping.items():
        if TASK_RUNNERS.get(name) is None:
            TASK_RUNNERS[name] = _adapt_runner(fn)


def _run_daily_activity(db, schedule=None):
    """调度层包装：把 `run_daily_activity(db)` 的签名对齐成 `(db, schedule)`。"""
    from admin.daily_activity import run_daily_activity

    return run_daily_activity(db)


_KEEPALIVE_DEAD_THRESHOLD = 3


#: 刷新/鉴权返回里代表「服务端会话已被删除」的标记 —— OAuth 标准语义，属**终态**。
#: 与文案式的 12153 抖动区分开：命中这些就没有重试价值，应立即禁用并提示重登。
_AUTH_DEAD_MARKERS = (
    "invalid_grant",
    "offline user session not found",
    "refresh token failed",
    "session not found",
)


class TrustedAuthFailure(RuntimeError):
    """Both trusted authenticated probes rejected the current credential."""

    trusted_auth_failure = True

    def __init__(self, errors):
        self.errors = list(errors)
        from admin.routers.proxy import _extract_http_status
        self.http_status = next(
            (_extract_http_status(str(error)) for error in self.errors
             if _extract_http_status(str(error)) in (401, 403)),
            0,
        )
        self.raw_body = str(self.errors[0])[:65536] if self.errors else ""
        super().__init__("trusted authentication probes both failed: " + self.raw_body)


def _access_token_of(sess) -> str:
    """从 AccountSession 里取当前 accessToken（用于判断是否真的刷新了）。"""
    try:
        return ((sess.cm._session().get("auth") or {}).get("accessToken")) or ""
    except Exception:
        return ""


def _access_token_alive(sess) -> bool:
    """Check trusted authenticated endpoints after refresh fails.

    The model-list route can reject a shared request shape while the bearer
    session remains valid.  Balance and account-profile routes are the
    authoritative probes for this decision; either one succeeding is enough.
    """
    try:
        sess.fetch_balance()
        return True
    except Exception:
        try:
            sess.fetch_account_profile()
            return True
        except Exception:
            return False


def _trusted_token_probe(sess) -> None:
    """Raise only when both trusted authenticated probes fail."""
    errors = []
    try:
        sess.fetch_balance()
        return
    except Exception as first:
        errors.append(first)
    try:
        sess.fetch_account_profile()
        return
    except Exception as second:
        errors.append(second)
    from admin.routers.proxy import _extract_http_status
    statuses = [_extract_http_status(str(error)) for error in errors]
    if statuses and all(status in (401, 403) for status in statuses):
        raise TrustedAuthFailure(errors)
    raise errors[0]


def run_keepalive_tokens(db, schedule=None) -> dict:
    """定时刷新所有活跃账号的 token，保持登录态存活（「保活」）。

    为什么需要：上游的登录态有绝对有效期。如果一个账号长期没有请求，它的
    refresh token 会在某天静默失效 —— 等到真有人来用，才在第一次请求时
    发现要重登。用户感知就是「号池里明明有余额的号，用的时候报错」。

    这也正是参考实现 internal/scheduler/scheduler.go 的 KeepaliveHours
    （默认 [22]，即每晚 22 点）在做的事：主动 refresh 一遍所有 token。

    实现要点（对齐参考实现，也贴合上游真实行为）：
      * **串行 + 节流**：账号之间有 KEEPALIVE_ACCOUNT_GAP 秒间隔。批量并发地
        刷新 token 是一个很明显的机器特征，节流后与真人逐个使用的节奏接近。
      * **只刷新不调用**：不发起对话、不消耗积分、不产生对话记录。
      * **必须真探测（本次修复的关键）**：原来只调 `get_headers()`，
        它只在**本地** expiresAt 临近时才刷新 token —— 而登录态被上游**吊销**时，
        本地 expiresAt 可能还有几千小时，于是保活一路报「存活 ✓」，
        真实请求却 401。这就是「xx 个号失效了但保活说全好」的根因。
        现在优先调余额或账号信息接口：这些接口必须接受登录态，
        能真实回答「这个登录态上游还认不认」。模型列表只用于路由，不作为
        自动禁用账号的唯一依据。
      * **区分 401 与网络抖动**：401/403 是登录态废了（终态）；
        HttpClient Stream error 之类只是抖动，**绝不能**计入失效计数，
        否则一次网络抖动会把好号累计到阈值然后误禁。
      * **连续计数后禁用**：失效达阈值才禁用，避免单次抖动误杀。
      * **成功清零**：探测成功即把 `session_dead_fails` 归零。
      * **轮换与探活分开（issue #296）**：只有到了 `KEEPALIVE_ROTATE_MIN_HOURS`
        才真的去轮换 refreshToken，中间轮次只做可信探针。原实现每轮无条件
        `_refresh()`，等于每号每天 6 次轮换，而官方客户端是 ~24 小时一次 ——
        多出来的次数不延长任何有效期，只放大「一批号整齐轮换」这个时间形状。
      * **账号级时间摊开**：各号落在窗口内自己的哈希偏移上（`keepalive_spread`），
        不再按 id 顺序连成一条每天 6 次的单调突发。手动触发不摊开。

    返回结果摘要，写入 schedules.last_result 供后台查看。
    """

    # ---- 平台分派 ----
    #
    # 原实现直接 `from admin.backend import AccountSession` —— 那是
    # **WorkBuddy 的实现**。`_active_accounts` 已按平台过滤，所以对
    # qoder / loomy 的账号会拿 WorkBuddy 协议探活 -> 必然失败。
    #
    # 现在非 workbuddy 平台走该平台 Gateway 的 `keepalive()`。
    target_platform = _platform_of(schedule)
    if target_platform and target_platform != "workbuddy":
        from admin.platform import registry

        spec = None
        for _pid in registry.ids():
            _item = registry.get(_pid)
            if _item is not None and _item.storage() == target_platform:
                spec = _item
                break
        if spec is not None:
            gateway = registry.load_platform_gateway(spec, spec.realm)
            if gateway is not None:
                result = gateway.account_ops().keepalive(db)
                result.setdefault("platform", target_platform)
                return result

    from admin.backend import AccountSession
    from admin.models import Account
    from admin.models import SystemSetting

    # Persist only contested identities, so a one-minute retry never rotates
    # all already-refreshed accounts again and survives a process restart.
    pending_row = db.get(SystemSetting, "keepalive:pending")
    batch_row = db.get(SystemSetting, "keepalive:batch_started")
    try:
        pending_ids = json.loads(pending_row.value) if pending_row else []
    except (TypeError, ValueError):
        pending_ids = []
    try:
        batch_started = float(batch_row.value) if batch_row else 0
    except (TypeError, ValueError):
        batch_started = 0

    accounts = (db.query(Account).filter(Account.status == "active")
                .filter(Account.platform == "workbuddy")
                .order_by(Account.id.asc()).all())
    if pending_ids and time.time() - batch_started < 20 * 3600:
        accounts = [a for a in accounts if a.id in pending_ids]
    else:
        batch_started = time.time()
    if not accounts:
        if pending_row:
            pending_row.value = "[]"
            db.commit()
        return {"task": "keepalive_tokens", "ok": True, "total": 0, "msg": "没有活跃账号"}

    total = len(accounts)
    ok = 0
    refreshed = 0
    dead_disabled = 0
    failed = 0
    dead_ids: list[int] = []        # 本次判定为「登录态失效」的账号
    errors: list[str] = []
    # 逐号轨迹（issue #196 D）：`schedules.last_result` 每轮覆盖，所以
    # 「连续三轮都没刷成功」在库里查不到任何痕迹。这条轨迹随本轮结果
    # 一起进有界历史，用来区分「没执行 / 被跳过 / 执行了但失败」。
    trace: list[dict] = []

    skipped = Counter()
    pending = []

    # ---- 时间摊开（issue #296）----
    #
    # 全池按 `id asc` 秒级排过去，在上游看是一条单调递增的突发：每个号都在
    # 同一相对位置被刷新，每天 6 轮。加上摊开之后，各号落在窗口内自己的偏移上
    # （哈希确定、跨天换位），同批之间还保证最小间距。
    #
    # 手动触发（`schedule is None`，面板按钮 / 平台直调）**不摊开**：
    # 用户点「立即保活」要的是马上看到结果，不是散在半小时里。
    manual_run = schedule is None
    plan: dict[str, float] = {}
    if not manual_run:
        try:
            from admin import keepalive_spread

            plan = keepalive_spread.offsets(
                "keepalive_tokens",
                [str(a.uid or a.id) for a in accounts],
                window_seconds=int(getattr(settings, "KEEPALIVE_SPREAD_MINUTES", 0) or 0) * 60,
                min_gap_seconds=int(getattr(settings, "KEEPALIVE_SPREAD_MIN_GAP_SECONDS", 30) or 0))
        except Exception:                                      # noqa: BLE001
            _logger.debug("保活摊开计划生成失败", exc_info=True)
            plan = {}
    started_at = time.monotonic()

    for index, a in enumerate(accounts):
        if _background_stopping():
            pending.extend(row.id for row in accounts[index:])
            break
        if plan:
            from admin import keepalive_spread

            offset = plan.get(str(a.uid or a.id))
            if offset and not keepalive_spread.sleep_until(
                    started_at + offset, stop_check=_background_stopping):
                pending.extend(row.id for row in accounts[index:])
                break
        with maintenance.token_slot(a, db) as reason:
            if reason:
                skipped[reason] += 1
                _trace_keepalive(trace, a, f"skipped:{reason}")
                if reason in ("inflight", "background_busy"):
                    pending.append(a.id)
                continue
            sess = None
            try:
                # ---- 轮换 or 只探活（issue #296）-----------------------------
                #
                # 原实现每轮无条件 `_refresh()`：每 4 小时一轮 = 每号每天 6 次
                # refreshToken 轮换，而官方客户端是 ~24 小时一次。多出来的次数
                # 不延长任何有效期，只把「同一出口上整齐轮换」这个形状放大 6 倍。
                #
                # 现在按 `KEEPALIVE_ROTATE_MIN_HOURS` 节流，中间的轮次只做
                # 可信探针（余额 / 账号信息）—— 同样打上游、同样让会话保持活跃，
                # 但不动 refreshToken。手动保活永远轮换（`force`）。
                rotate = _rotation_due(db, a, force=manual_run)
                if rotate:
                    # **在按 uid 的刷新锁内重读凭证再刷**（见 `_refresh_under_account_lock`）。
                    # 只把 `_refresh()` 包进锁是不够的：会话是在锁外建的，
                    # 里面装的可能是别的路径刚消费掉的旧 RT —— 拿旧 RT 再刷
                    # 会撞上游反重放（12153），整条 RT 链作废。
                    sess, changed = _refresh_under_account_lock(db, a, AccountSession)
                    if changed:
                        refreshed += 1
                    # 只有**真的刷新成功**才记轮换时刻：失败必须下一轮继续试，
                    # 否则一次抖动会被节流成 12 小时的沉默。
                    _mark_rotation(db, a)
                else:
                    sess = AccountSession(a.auth_json)
                    changed = False
                # **真探测**：本地 expiresAt 不可信（登录态被吊销时它仍可能是
                # 几千小时之后）。余额或账号信息接口才是登录态的权威判据。
                # Save a rotated token before any optional probe can fail.
                a.auth_json = sess.updated_json()
                db.commit()
                # Cooling/WAF protects business calls; credential renewal is
                # independent and must not clear or extend those protections.
                protected = maintenance._reason(a) in ("waf", "account_cooling")
                if not protected:
                    _trusted_token_probe(sess)
                # **回写刷新后的凭证**。原实现漏了这一步：刷新出来的新 token 只存在
                # 临时文件里，`close()` 一删就没了，库里仍是旧 token ——
                # 等于「刷新了但白刷」，下次请求还得从头再来（或直接失败）。
                a.auth_json = sess.updated_json()
                ok += 1
                # 探测成功 → 清零失效连续计数
                if a.session_dead_fails:
                    a.session_dead_fails = 0
                if not protected:
                    a.last_err_at = None
                    a.last_err_msg = ""
                    # 陈旧证据一并清掉：last_upstream_error 没有时间字段、
                    # 不会自过期，留着会让 _looks_login_dead 把健康号判死。
                    a.last_upstream_error = ""
                db.commit()
                # 「刷成功」有两种形态，历史上都被记成 `ok`，于是查不出
                # 「跑了但一点用没有」（issue #196 D）：上游按固定节奏签发，
                # 同一秒内刷两次拿到同一个 AT 是完全正常的。区分它们之后，
                # 「连续几轮 unchanged」就是「这个号其实没在往前推进」的证据。
                _trace_keepalive(
                    trace, a,
                    ("rotated" if changed else "unchanged") if rotate else "probe_only",
                    "跳过业务探针（冷却/风控）" if protected else "")
            except Exception as e:
                msg = str(e)
                from admin.routers.proxy import _extract_http_status
                # 从异常文本里抠出真实状态码再分类。
                # 传 0 会把 401 归成 transport（网络抖动），于是失效号永远不被发现
                # ——这正是「xx 个号失效、保活却报全好」的最后一环。
                http_status = getattr(e, "http_status", 0) or _extract_http_status(msg)
                trusted_failure = bool(getattr(e, "trusted_auth_failure", False))
                if trusted_failure:
                    # This exception is produced only after both trusted
                    # account/balance probes rejected the credential.  Do not
                    # send it through the shared-401 anomaly gate.
                    from admin.upstream_errors import error_info
                    a.last_upstream_error = json.dumps(
                        error_info(getattr(e, "raw_body", msg), http_status),
                        ensure_ascii=False)
                    kind = "session_dead"
                else:
                    kind = maintenance.note_failure(db, a, e)
                if kind == "session_dead" and not trusted_failure:
                    from admin.upstream_auth_guard import observe
                    if observe(http_status, msg, getattr(a, "uid", "")):
                        kind = "upstream_auth_anomaly"
                # Only explicit session failures count toward disabling. Account
                # restrictions and WAF use the same cooling policy as conversations.
                if kind == "session_dead":
                    # ---- 先试 jar 重登，再谈判死 ----------------------------
                    #
                    # 上游吊销的是 refreshToken 对应的会话（issue #296：
                    # `invalid_grant: refresh token revoked`）。refresh 一旦死，
                    # 后面的 `renew_dead` / 禁用都只是「怎么记录这个坏消息」，
                    # 号本身救不回来。
                    #
                    # 但我们手里有第三样东西：登录时存下的 console 会话 cookie。
                    # 用它重新走一遍授权链，拿到的是**全新签发**的凭证 ——
                    # 不依赖 refreshToken 是否还活着。实测 1~2 秒、零浏览器、零发码。
                    #
                    # 所以 refresh 失败的这一刻就是重登的最佳时机：晚一晚，
                    # accessToken 可能已经被一起踢掉了（实测 exp 前 15 天就 401）。
                    jar_result = _try_jar_relogin(db, a)
                    if jar_result.get("applied"):
                        refreshed += 1
                        ok += 1
                        if a.session_dead_fails:
                            a.session_dead_fails = 0
                        a.last_err_at = None
                        a.last_err_msg = ""
                        a.last_upstream_error = ""
                        db.commit()
                        _trace_keepalive(trace, a, "jar_relogin_ok", "refresh 已死，重登复活")
                        if len(errors) < 5:
                            errors.append(f"#{a.id}: refresh 已死，jar 重登成功复活")
                        continue
                    jar_note = _jar_failure_label(jar_result)
                    # `jar_note` 必须落进结论（issue #196 C）。
                    # 原来它算出来之后就被丢掉了 —— 于是「为什么没自动恢复」
                    # 只留在本轮的 `errors` 里，而面板读的是
                    # `accounts.last_err_msg` 与逐号轨迹，那两处一个字都没有。
                    _trace_keepalive(trace, a, "jar_relogin_fail", jar_note)
                    # 权威判定：登录态被上游**明确拒绝**，重试多少次都一样。
                    #
                    # 两种都算权威：
                    #   * HTTP 401/403；
                    #   * 刷新接口返回的 `invalid_grant` /
                    #     `Offline user session not found` —— 这是 OAuth 标准里
                    #     「该会话已在服务端被删除」的语义，属于**终态**，
                    #     与「文案式 12153 抖动」完全不同。
                    authoritative = (http_status in (401, 403)
                                     or any(m in msg.lower() for m in _AUTH_DEAD_MARKERS))
                    # 但「续签失败」≠「号不可用」：上游吊销离线会话（refresh
                    # invalid_grant）**不必然**吊销已签发的 access token ——
                    # 线上实测 #18：refresh 死了 7 周，access token（60 天长效）
                    # 的真实对话照样 200。只有 access token 实测**也被拒**时，
                    # 这个号才真正无法出流量，才值得禁用；否则保留在池里服务，
                    # 直到 access token 自然过期，探测失败后自会禁用。
                    #
                    # **`sess` 这时可能是 None**（异常在 `_refresh_under_account_lock`
                    # 里抛出，赋值语句没执行完）。原实现直接 `_access_token_alive(None)`，
                    # 内部两处 `sess.fetch_*` 全被 `except` 吞掉 → 恒 False →
                    # 下面 `token_still_alive` 恒不成立，于是这段精心写的
                    # 「保留还能出流量的号」**从来没执行过**，所有 refresh 死的号
                    # 都直接进了 3 振禁用。这里用库里的凭证临时建一个会话来探。
                    probe_sess = sess
                    if probe_sess is None:
                        try:
                            probe_sess = AccountSession(a.auth_json)
                        except Exception:                          # noqa: BLE001
                            probe_sess = None
                    try:
                        token_still_alive = (not trusted_failure and authoritative
                                             and probe_sess is not None
                                             and _access_token_alive(probe_sess))
                    finally:
                        if probe_sess is not None and probe_sess is not sess:
                            try:
                                probe_sess.close()
                            except Exception:                      # noqa: BLE001
                                pass
                    if token_still_alive:
                        a.last_err_at = datetime.utcnow()
                        # `renew_dead` = 「已经救不回来，但此刻还能出流量」。
                        #
                        # 原来这里写空串，于是面板与状态接口都看不出这一层：
                        # 一个续签能力已被上游吊销的号，在界面上和健康号长得
                        # 一模一样 —— 而 access token 一到期就是硬断服。
                        # 落成独立状态之后，运维能按它排重登队列、算倒计时。
                        #
                        # **不设 cool_until**：AT 还能用，必须继续参与选号。
                        # 给它上冷却等于提前执行死刑，把还能出流量的号踢出池子。
                        #
                        # 文案要避开 `_LOGIN_DEAD_MARKERS` 里的「需重新登录」：
                        # 那是「已确认不可用、应从选号排除」的判据，这里正好相反。
                        from admin.upstream_errors import refresh_dead_kind
                        a.cool_kind = "renew_dead"
                        a.cool_until = None
                        # **不清零 `session_dead_fails`**：那个计数是对话侧
                        # 真实 401 攒下来的证据。这里清零等于让一个「AT 其实
                        # 也快不行了」的号永远攒不到阈值 —— 保活每 4 小时清一次，
                        # 对话侧永远凑不满 3，号会长期留在池子里稳定出 401。
                        a.last_err_msg = (
                            f"不可续期（{refresh_dead_kind(msg)}）："
                            f"refresh token 已失效，但 access token 实测仍可用，"
                            f"继续出流量；请尽快重新登录：{msg[:100]}"
                            f"｜自动重登未成功：{jar_note}"
                        )[:255]
                        db.commit()
                        failed += 1
                        _trace_keepalive(trace, a, "renew_dead", jar_note)
                        if len(errors) < 5:
                            errors.append(f"#{a.id}: 续签失败但 token 实测可用，保留（需重登）")
                        continue
                    dead_ids.append(a.id)
                    a.session_dead_fails = (a.session_dead_fails or 0) + 1
                    a.cool_kind = "session_dead"
                    a.last_err_at = datetime.utcnow()
                    if authoritative:
                        a.last_err_msg = (
                            f"登录态被上游拒绝（HTTP {http_status}），需重新登录：{msg[:150]}"
                            f"｜自动重登未成功：{jar_note}"
                        )[:255]
                    else:
                        a.last_err_msg = (
                            f"{msg or 'keepalive 探测失败'}"
                            f"｜自动重登未成功：{jar_note}"
                        )[:255]
                    # Keepalive is a health hint, not the authority for
                    # deleting a credential.  Require repeated failures; a
                    # shared route/header fault must never empty the pool.
                    threshold = max(3, _KEEPALIVE_DEAD_THRESHOLD)
                    if a.session_dead_fails >= threshold:
                        a.status = "disabled"
                        a.cool_until = None
                        a.breaker_until = None
                        a.degrade_until = None
                        dead_disabled += 1
                    db.commit()
                    failed += 1
                    _trace_keepalive(
                        trace, a,
                        "dead_disabled" if a.status == "disabled" else "dead",
                        jar_note)
                    if len(errors) < 5:
                        errors.append(f"#{a.id}: 登录态失效（{kind}"
                                      f"{'，HTTP ' + str(http_status) if authoritative else ''}）")
                else:
                    # Transport failures do not disable credentials; WAF/rate
                    # restrictions and shared auth anomalies have already been
                    # recorded without changing account status.
                    failed += 1
                    _trace_keepalive(trace, a, f"fail:{kind}", msg[:120])
                    if len(errors) < 5:
                        errors.append(f"#{a.id}: {kind} {msg[:90]}")
            finally:
                if sess is not None:
                    try:
                        sess.close()
                    except Exception:
                        pass

    if pending_row is None:
        pending_row = SystemSetting(key="keepalive:pending", value="[]")
        db.add(pending_row)
    pending_row.value = json.dumps(pending)
    if batch_row is None:
        batch_row = SystemSetting(key="keepalive:batch_started", value="0")
        db.add(batch_row)
    batch_row.value = str(batch_started)
    db.commit()
    # 只有「真失效」才值得告警；纯网络失败不该给人「号废了」的错觉
    summary = f"保活成功 {ok}/{total}"
    if refreshed:
        summary += f"，其中 {refreshed} 个刷新了 token"
    if dead_ids:
        # 这里是**纯文本**摘要（直接渲染进表格单元格），不要写 markdown 星号：
        # 前端不会解析，页面上会原样露出 `**`。
        summary += (f"，{len(dead_ids)} 个登录态已失效"
                    f"（{'、'.join('#' + str(i) for i in dead_ids[:5])}"
                    f"{' 等' if len(dead_ids) > 5 else ''}，"
                    f"{dead_disabled} 个已自动禁用，其余待人工重登）")
    if failed and not dead_ids:
        summary += f"，{failed} 个探测失败"
    if pending:
        summary += f"，{len(pending)} 个在途占用待重试（1 分钟后自动补跑）"
    if skipped.get("inactive"):
        summary += f"，{skipped['inactive']} 个账号已停用"
    # 本轮结束后把逐号轨迹压进有界历史（issue #196 D）。
    # `schedules.last_result` 只留「最近一次」，回答不了「连续三轮为什么
    # 都没推进」；历史里带着 outcome 分类，能一眼分开
    # 「没执行 / 被跳过 / 刷新成功但 token 没变 / 失败」。
    _record_keepalive_history(db, {
        "at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "total": total,
        "alive": ok,
        "refreshed": refreshed,
        "dead": len(dead_ids),
        "dead_disabled": dead_disabled,
        "failed": failed,
        "skipped": dict(skipped),
        "truncated": len(trace) >= _KEEPALIVE_TRACE_MAX,
        "accounts": trace,
    })
    return {"task": "keepalive_tokens", "ok": True, "total": total,
            "alive": ok, "refreshed": refreshed, "failed": failed,
            "skipped": sum(skipped.values()), "skip_reasons": dict(skipped),
            "pending_ids": pending, "retry_pending": bool(pending),
            "disabled": dead_disabled, "dead_ids": dead_ids, "errors": errors,
            # 逐号轨迹随结果一起回给调用方/后台：它同时也是
            # `keepalive:history` 里这一轮的正文，两边不该有两套口径。
            "accounts": trace,
            "jar_relogin_failed": sum(1 for row in trace
                                      if row.get("outcome") == "jar_relogin_fail"),
            "summary": summary}



#: 执行成长任务前，若列表刚刷新过不足这个秒数，则等待补足。
#: 上游任务定义与账号进度之间存在同步延迟，刷新列表后立刻执行会拿到
#: 旧的任务定义/进度，导致「新任务没被识别」或「重复触发」。定时任务里
#: 把本任务排在刷新之后几分钟，就是这个原因。
_GROWTH_MIN_AFTER_REFRESH = 180


def run_growth_tasks() -> dict:
    """自动完成号池内所有账号可自动化的成长任务，并领取奖励。

    与后台「批量做任务」按钮走的是同一套逻辑（growth 路由的 run_accounts），
    因此串行执行、节流规则与「执行后自动领取」的行为完全一致。

    过滤规则（与手动执行一致）：
      - 只处理策略表里 actionable 的任务（其余为需客户端完成，跳过）
      - 已 claimed 的跳过，保证幂等，重复跑无副作用
      - 单次失败只记录、不重试，避免对注定失败的任务反复发请求
    """
    from admin.models import Account
    from admin.routers import growth as growth_router

    started = datetime.utcnow()
    db = SchedulerSessionLocal()
    try:
        # 1) 先刷新任务定义，保证本轮基于最新的任务列表与进度
        try:
            growth_router.growth_tasks(refresh=True, db=db)
        except Exception:
            pass  # 刷新失败不阻断执行（可能只是网络抖动，用旧缓存继续）

        # 只跑**本平台**的账号：成长任务是 WorkBuddy 专属的
        # （每日活跃 / 签到 / 猫猫旅行 / 盲盒），拿 Trae/Qoder/Loomy 的号
        # 去跑必然失败 —— 之前没过滤，结果里 6 个其它平台的号全在 failed。
        accounts = (db.query(Account)
                    .filter(Account.status == "active",
                            Account.platform == _platform_of(_current_schedule()))
                    .order_by(Account.id.asc()).all())
        accounts = growth_eligible(accounts)
        ids = [a.id for a in accounts]
        if not ids:
            return {"task": "run_growth_tasks", "ok": True, "accounts": 0,
                    "msg": "没有可用账号（企业版账号没有成长任务）"}

        run_res = growth_router.run_accounts(
            ids, None, db,
            # 整批预算：定时任务在**调度线程**里同步跑，跑多久占多久。
            # 没有这个上限时，xx 个账号最坏能占住调度线程一个多小时，
            # 期间整点刷新余额 / 签到 / token 保活全部停摆
            # （表现为「定时任务卡住了」）。超出预算的账号如实记录、留待下次。
            soft_budget=growth_router._SCHEDULE_SOFT_BUDGET)
    except Exception as e:
        return {"task": "run_growth_tasks", "ok": False, "error": str(e)}
    finally:
        db.close()

    # 汇总（run_accounts 内部已逐个账号执行 + 领取，无需再单独 claim 一遍）
    results = run_res.get("results") or []
    credit = sum((r.get("credit") or 0) for r in results)
    energy = sum((r.get("energy") or 0) for r in results)
    fired = sum(1 for a in results
                for t in (a.get("tasks") or []) if t.get("ok") and not t.get("skipped"))
    failed_acc = [a["account_id"] for a in results if not a.get("ok")]

    # 逐账号明细：失败原因同样要落到具体账号上，而不是只给一个数字
    labels = {a.id: _account_label(a) for a in accounts}
    detail = []
    for r in results:
        aid = r.get("account_id")
        label = labels.get(aid, f"账号#{aid}")
        credit_i = int(r.get("credit") or 0)
        n_done = sum(1 for t in (r.get("tasks") or [])
                     if t.get("ok") and not t.get("skipped"))
        if r.get("ok"):
            detail.append({"account_id": aid, "account": label,
                           "ok": True, "credit": credit_i,
                           "tasks_done": n_done,
                           "reason": f"完成 {n_done} 个任务、+{credit_i} 积分"
                           if n_done else "无待做任务"})
        else:
            failures = [t.get("last_error") or t.get("accept_message") or t.get("skipped")
                        for t in r.get("tasks", []) if not t.get("ok")]
            detail.append({"account_id": aid, "account": label,
                           "ok": False, "credit": credit_i, "tasks_done": n_done,
                           "reason": _short_error(r.get("msg") or r.get("error")
                                                  or next((f for f in failures if f), None)
                                                  or ("奖励领取失败" if r.get("claim_failed") else "未知原因"))})

    result = {
        "task": "run_growth_tasks",
        "ok": True,
        "accounts": len(ids),
        "tasks_done": fired,
        "credit": credit,
        "energy": energy,
        "failed_accounts": failed_acc[:10],
        "elapsed_s": round((datetime.utcnow() - started).total_seconds(), 1),
        "detail": detail,
    }
    result["summary"] = _growth_summary(result)
    return result


def _growth_summary(r: dict) -> str:
    """成长任务结果的一句话摘要。"""
    parts = []
    done = r.get("tasks_done") or 0
    if done:
        parts.append(f"完成 {done} 个任务")
    if r.get("credit"):
        parts.append(f"+{r['credit']} 积分")
    if r.get("energy"):
        parts.append(f"+{r['energy']} 能量")
    if not done:
        parts.append("本轮无待做任务")
    bad = [d for d in (r.get("detail") or []) if not d.get("ok")]
    if bad:
        who = "；".join(f"{d['account']}（{d['reason']}）" for d in bad[:3])
        more = f" 等 {len(bad)} 个" if len(bad) > 3 else ""
        parts.append(f"{len(bad)} 个账号失败：{who}{more}")
    return "，".join(parts)



def run_refresh_growth_tasks() -> dict:
    """刷新成长任务定义缓存。

    任务定义对所有账号一致，所以只需一个可用登录态即可（不遍历账号，
    避免无谓的上游请求）。失败时保留旧缓存，不影响面板使用。
    """
    from admin.routers import growth as growth_router

    try:
        db = SchedulerSessionLocal()
        try:
            data = growth_router.growth_tasks(refresh=True, db=db)
        finally:
            db.close()
    except Exception as e:
        return {"task": "refresh_growth_tasks", "ok": False, "error": str(e)}

    tasks = data.get("tasks") or []
    actionable = sum(1 for t in tasks if t.get("actionable"))
    if data.get("stale"):
        return {"task": "refresh_growth_tasks", "ok": False, "stale": True,
                "total": len(tasks), "actionable": actionable,
                "synced_at": data.get("synced_at"),
                "error": data.get("error") or "上游任务刷新失败",
                "summary": "刷新失败，当前保留旧任务列表"}
    return {
        "task": "refresh_growth_tasks",
        "ok": True,
        "total": len(tasks),
        "actionable": actionable,
        "synced_at": data.get("synced_at"),
        "source_account_id": data.get("source_account_id"),
        "summary": f"共 {len(tasks)} 个任务，其中 {actionable} 个可自动完成",
    }


def growth_eligible(accounts):
    """过滤掉**企业版账号**。

    企业版（`enterpriseId` 非空）在官方客户端里没有「签到 / 成长任务 /
    猫猫旅行」这些活动：它们属于个人版的运营玩法。用企业号去打这些接口
    只会拿到 1002/1003 之类的"无资格"，既浪费请求、又把结果页刷成一片红。

    判据与 `converter.ClientManager.is_enterprise()` 一致：读落库的
    `enterprise_id`，不额外发请求。

    同时过滤掉**非 WorkBuddy 账号**（修复批次 3 · D2）：签到 / 成长任务 /
    猫猫旅行都是 WorkBuddy 专属玩法，调用方漏了平台条件时这里兜底。
    """
    from admin.platform.workbuddy import scoping as wb_scope

    return [a for a in accounts
            if not (getattr(a, "enterprise_id", "") or "").strip() and wb_scope.is_workbuddy(a)]


def run_daily_checkin(db, schedule: "Schedule | None" = None) -> dict:
    """遍历活跃账号执行每日签到领取积分。

    风控要点：
      - 请求只使用账号凭据和该接口实际需要的字段；不合成桌面设备令牌。
      - 若任务配置了 stop_after（下次停止领取时间），到达后直接跳过，不再发领取请求，
        避免活动下线后继续请求触发上游风控。
      - 若某账号领取返回 EventEnded(1003)，自动把 stop_after 设为今天，后续不再尝试。

    结果里除了计数，还逐账号记录「领到多少分 / 没领成功的原因」：
    只给一个 `failed: 3` 等于没说 —— 用户真正想知道的是**哪个号**失败了、**为什么**。

    ## 并发（2026-11-06）

    这里是**纯网络等待**（每号 2 次上游 HTTP），串行时 100 个号要几分钟，
    期间调度线程一直占着，别的任务只能排队 —— 用户看到的就是「签到一跑，
    整个后台发卡」。现在按批取号 + 线程池并发，每个号独立 Session，
    墙钟时间按并发度成比例下降，内存只保留在当前批。

    并发度默认 `ADMIN_CHECKIN_CONCURRENCY`（缺省 6，比平台通用批处理更保守）：
    WorkBuddy 的签到接口对同 IP 高频请求敏感，太快反而整批 429/风控。
    """
    from admin.models import Account
    from admin.backend import AccountSession
    from admin.platform import shared as platform_shared

    now = datetime.utcnow()

    # 停止领取时间：到达则跳过
    if schedule is not None and schedule.stop_after is not None:
        if now > schedule.stop_after:
            return {"task": "daily_checkin", "ok": True,
                    "skipped": "已超过停止领取时间，不再请求",
                    "stop_after": schedule.stop_after.isoformat()}

    storage = _platform_of(schedule)
    # 分批取号：号池再大，内存里也只有一批对象。
    eligible: list[int] = []
    for ids in platform_shared.iter_account_batches(
            db, storage=storage, status="active", batch=200):
        rows = db.query(Account).filter(Account.id.in_(ids)).all()
        # 企业版没有签到活动，先剔掉再判断「有没有账号」
        eligible.extend(a.id for a in growth_eligible(rows))
    if not eligible:
        return {"task": "daily_checkin", "ok": True, "total": 0,
                "msg": "没有可用账号（企业版账号不参与签到）"}

    import os

    def _concurrency() -> int:
        try:
            value = int(os.getenv("ADMIN_CHECKIN_CONCURRENCY", "6") or 6)
        except (TypeError, ValueError):
            value = 6
        return max(1, min(16, value))

    ended_box = {"ended": False}

    def worker(session, a) -> dict:
        """单个账号的签到（跑在线程池里，`session` 是本任务私有的）。"""
        label = _account_label(a)
        try:
            with AccountSession(a.auth_json) as sess:
                st = sess.get_checkin_status()
                if st.get("today_checked_in"):
                    # token 也可能在这里被刷新过，写回
                    a.auth_json = sess.updated_json()
                    session.commit()
                    return {"account_id": a.id, "account": label,
                            "ok": True, "status": "already",
                            "credit": 0, "reason": "今日已领过"}
                res = sess.claim_daily_checkin()
                if res.get("ok"):
                    credit = int(res.get("credit") or 0)
                    from admin.growth_center import record_result
                    reward_record = record_result(
                        session, a.id, {"ok": True, "credit": credit},
                        source="schedule", action="每日打卡")
                    note = ""
                    try:
                        from admin.routers.accounts import _sync_credit_snapshot
                        balance = sess.fetch_balance()
                        a.balance_total = int(balance.get("total") or 0)
                        a.balance_remain = int(balance.get("remain") or 0)
                        from admin.credit_journal import attach_balance
                        attach_balance(session, [reward_record],
                                       a.balance_remain)
                        a.last_sync_at = datetime.utcnow()
                        _sync_credit_snapshot(a, sess.fetch_credit_details())
                    except Exception as error:
                        note = "奖励已领取，余额或到期快照刷新失败"
                        _logger.warning(
                            "签到后资源刷新失败 account_id=%s: %s",
                            a.id, type(error).__name__)
                    a.auth_json = sess.updated_json()
                    session.commit()
                    return {"account_id": a.id, "account": label, "ok": True,
                            "status": "claimed", "credit": credit,
                            "streak_days": int(res.get("streak_days") or 0),
                            "reason": ("+%d 积分" % credit) + (
                                "（%s）" % note if note else "")}
                if res.get("status") == "event_ended":
                    ended_box["ended"] = True
                    a.auth_json = sess.updated_json()
                    session.commit()
                    return {"account_id": a.id, "account": label,
                            "ok": False, "status": "event_ended",
                            "credit": 0, "reason": "活动已结束"}
                reason = res.get("status") or res.get("msg") or "未知原因"
                a.auth_json = sess.updated_json()
                session.commit()
                return {"account_id": a.id, "account": label,
                        "ok": False, "status": "failed", "credit": 0,
                        "reason": str(reason)}
        except Exception as e:  # noqa: BLE001 - 单号失败不影响其它号
            return {"account_id": a.id, "account": label, "ok": False,
                    "status": "error", "credit": 0,
                    "reason": _short_error(e)}

    rows = platform_shared.run_account_batch(
        eligible, worker, concurrency=_concurrency(), label="wb-checkin")

    claimed = skipped_already = failed = 0
    total_credit = 0
    errors: list[str] = []
    detail: list[dict] = []
    for row in rows:
        status = row.get("status")
        if status == "claimed":
            claimed += 1
            total_credit += int(row.get("credit") or 0)
        elif status == "already":
            skipped_already += 1
        else:
            failed += 1
            errors.append("%s:%s" % (row.get("account") or row.get("account_id"),
                                     row.get("reason") or ""))
        if len(detail) < 60:
            detail.append(row)

    ended = ended_box["ended"]
    # 发现活动已结束：自动把停止时间设为今天，防止后续继续请求
    if ended and schedule is not None:
        schedule.stop_after = now
        db.commit()

    result = {
        "task": "daily_checkin",
        "ok": True,
        "total": len(rows),
        "claimed": claimed,
        "skipped_already": skipped_already,
        "failed": failed,
        "credit": total_credit,
        "activity_ended": ended,
        "errors": errors[:10],
        "detail": detail,
        "detail_truncated": len(rows) > len(detail),
    }
    result["summary"] = _checkin_summary(result)
    return result


def _checkin_summary(r: dict) -> str:
    """把签到结果写成一句人话，后台直接显示这句。"""
    if r.get("skipped"):
        return f"已跳过：{r['skipped']}"
    if r.get("msg"):
        return r["msg"]
    parts = []
    claimed = r.get("claimed") or 0
    credit = r.get("credit") or 0
    if claimed:
        parts.append(f"今日新领 {claimed} 个账号，共 +{credit} 积分")
    already = r.get("skipped_already") or 0
    if already:
        parts.append(f"{already} 个今日已领过")
    failed = r.get("failed") or 0
    if failed:
        # 带上具体是哪个号、什么原因 —— 这才是用户要的信息
        bad = [d for d in (r.get("detail") or []) if not d.get("ok")]
        who = "；".join(f"{d['account']}（{d['reason']}）" for d in bad[:3])
        more = f" 等 {len(bad)} 个" if len(bad) > 3 else ""
        parts.append(f"{failed} 个未领成功：{who}{more}" if who
                     else f"{failed} 个未领成功")
    if r.get("activity_ended"):
        parts.append("活动已结束，已自动停止")
    return "，".join(parts) if parts else "无可领取账号"


