"""轻量后台定时任务调度器（无第三方依赖）。

用守护线程每 15s 轮询 schedules 表，到点（next_run_at <= now）的任务就执行，
执行完更新 last_run_at / next_run_at / last_result。

支持的任务：
  - refresh_balances：遍历 active 账号刷新余额（统计平台总积分）
  - sync_models：从后端拉取最新模型列表并 upsert 倍率
"""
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

#: last_result 是 TEXT，存得下完整 JSON；但仍给一个上限，
#: 防止某个任务的明细异常膨胀把这一行撑爆。
_RESULT_LIMIT = 20000


def _account_label(a) -> str:
    """给账号起个**人认得出**的短标签。

    后台只显示 `acc12` 的话，会看到「acc12 没领成功」还得自己去号池里
    对 id，等于没说。优先用账号名（多数是手机号或昵称），没有才退回 id。
    手机号做脱敏：中间四位打码，既够辨认又不把完整号码写进结果里
    （结果会被截图、也会随日志流转）。
    """
    name = str(getattr(a, "name", "") or "").strip()
    if name:
        if len(name) == 11 and name.isdigit():
            return f"{name[:3]}****{name[-4:]}"
        return name[:20]
    return f"账号#{getattr(a, 'id', '?')}"


def _short_error(e) -> str:
    """把异常压成一句可读原因（去掉类名前缀与多余空白）。"""
    msg = str(e).strip() or e.__class__.__name__
    return msg[:160]


#: 逐号保活轨迹最多记多少个号。池子上千时，全量记会把一条 SystemSetting
#: 撑到几百 KB —— 这条记录是排障用的，不需要全量。
_KEEPALIVE_TRACE_MAX = 60


def _trace_keepalive(trace: list[dict], account, outcome: str, note: str = "") -> None:
    """记一条逐号保活轨迹（issue #196 D）。

    `outcome` 是**机器可读的分类**，不是给眼睛看的话：面板按它分列，
    所以必须是固定取值（`rotated` / `unchanged` / `probe_only` /
    `jar_relogin_ok` / `jar_relogin_fail` / `dead` / `dead_disabled` /
    `skipped:*`）。

    `note` 只放已脱敏的短原因（verdict、状态码），**不含 token / cookie**。
    """
    if len(trace) >= _KEEPALIVE_TRACE_MAX:
        return
    trace.append({
        "id": getattr(account, "id", None),
        "label": _account_label(account),
        "outcome": outcome,
        "note": (note or "")[:160],
    })


def _record_keepalive_history(db, round_row: dict) -> None:
    """把这一轮保活压进**有界**历史（`keepalive:history`）。

    为什么不能只靠 `schedules.last_result`：它是「最近一次」的单槽，
    每轮覆盖。现场要回答的问题是「这个号连续几轮到底是被跳过、执行了，
    还是刷新成功但 token 没变」—— 单槽一个字都答不了（issue #196 D）。

    体积控制：只留最近 `KEEPALIVE_HISTORY_ROUNDS` 轮；万一某轮特别长，
    再压到最近 3 轮。这条记录只做排障，不做审计，宁可少留不可撑爆行。
    """
    try:
        key = "keepalive:history"
        row = db.get(SystemSetting, key)
        try:
            history = json.loads(row.value) if (row is not None and row.value) else []
        except (TypeError, ValueError):
            history = []
        if not isinstance(history, list):
            history = []
        history.append(round_row)
        keep = max(1, int(getattr(settings, "KEEPALIVE_HISTORY_ROUNDS", 20) or 20))
        history = history[-keep:]
        payload = json.dumps(history, ensure_ascii=False)
        if len(payload) > _RESULT_LIMIT:
            history = history[-3:]
            payload = json.dumps(history, ensure_ascii=False)
        if row is None:
            db.add(SystemSetting(key=key, value=payload))
        else:
            row.value = payload
        db.commit()
    except Exception:                                          # noqa: BLE001
        # 历史是**附加信息**：写不进去也不能让保活这一轮白跑。
        _logger.debug("保活历史写入失败", exc_info=True)


def _next_task_run_at(schedule, now: datetime, result: dict | None = None, *,
                      completed_at: datetime | None = None) -> datetime:
    """Honor a task's bounded retry delay from completion, not its start."""
    raw = result.get("retry_after_seconds") if isinstance(result, dict) else None
    if raw is not None:
        try:
            seconds = max(1, min(3600, int(raw)))
            return (completed_at or now) + timedelta(seconds=seconds)
        except (TypeError, ValueError, OverflowError):
            pass
    return next_run_at(schedule, now)


#: 结果里可能出现的「逐项明细」字段名。
#:
#: ⚠️ 各平台/各任务用的名字**不统一**：WorkBuddy 用 `detail`，Loomy 原来用
#: `items`，还有 `accounts` / `rows` / `failed`。原来的裁剪逻辑只认 `detail`，
#: 于是 Loomy 的 100 条明细完全砍不掉，最后走到「按字节硬截断」——
#: 截出来的是**非法 JSON**，前端 `JSON.parse` 失败，只能把整段原文糊出来
#: （就是「结果样式有问题 / 一整坨 json」）。这里把所有可能的字段都列上，
#: 按体积从大到小砍，保证结构永远完整。
_DETAIL_FIELDS = ("detail", "items", "accounts", "rows", "results", "failed")


def _slim_detail(entry) -> object:
    """把一条明细压缩到「前端画表只需要的那几个标量」。

    明细里最占地方的是嵌套结构（上游原始响应、凭证片段）。
    截断时先把这些去掉，往往一条就从几 KB 降到几百字节，
    这样能保住**更多条数**，而不是一刀砍到 0 条。
    """
    if not isinstance(entry, dict):
        return str(entry)[:200]
    keep = {}
    for key, value in entry.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            keep[key] = value[:200] if isinstance(value, str) else value
        elif isinstance(value, list) and len(value) <= 6:
            keep[key] = value
    return keep


def _dump_result(result: dict) -> str:
    """序列化任务结果。

    这里**绝不能截断 JSON 字符串**：以前是 `json.dumps(...)[:500]`，
    一截断就成了非法 JSON，前端 `JSON.parse` 直接失败，看到的是
    一段被腰斩的原始文本 —— 正是「别只显示一堆 json 数据」的成因之一。

    裁剪顺序（每一步都重新序列化，命中上限就停）：
      1. 明细数组去嵌套 → 逐步减少条数（50 / 30 / 10 / 0）；
      2. 仍然超长 → 丢掉全部明细，只留计数与 summary；
      3. 最后才动字节（正常情况下永远走不到这一步）。
    """
    try:
        text = json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        try:
            text = json.dumps(result, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            return json.dumps({"ok": False, "error": "结果无法序列化"},
                              ensure_ascii=False)
    if len(text) <= _RESULT_LIMIT:
        return text

    # ---- 1) 逐个明细字段压缩 + 减条 ----
    slim = dict(result)
    for field in _DETAIL_FIELDS:
        value = slim.get(field)
        if isinstance(value, list) and value:
            slim[field] = [_slim_detail(item) for item in value]
    for keep in (50, 30, 10, 0):
        candidate = dict(slim)
        for field in _DETAIL_FIELDS:
            value = candidate.get(field)
            if isinstance(value, list):
                candidate[field] = value[:keep] if keep else []
                if keep and len(value) > keep:
                    candidate["detail_truncated"] = True
        try:
            text = json.dumps(candidate, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            continue
        if len(text) <= _RESULT_LIMIT:
            return text
        slim = candidate

    # ---- 2) 丢掉全部明细，只留标量与 summary ----
    head = {key: value for key, value in slim.items()
            if not isinstance(value, list)}
    head["detail_truncated"] = True
    try:
        text = json.dumps(head, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = json.dumps({"ok": False, "error": "结果过大且无法序列化"},
                          ensure_ascii=False)
    if len(text) <= _RESULT_LIMIT:
        return text

    # ---- 3) 极端兜底：保住 JSON 结构，只留一句话 ----
    return json.dumps({
        "ok": head.get("ok", True),
        "summary": str(head.get("summary") or "")[:400],
        "detail_truncated": True,
        "note": "结果过大，已省略明细",
    }, ensure_ascii=False)



_current = threading.local()


def _current_schedule():
    """当前正在执行的 Schedule（线程内）。

    有些老 runner 的签名是 `()`（`run_growth_tasks` / `run_refresh_growth_tasks`），
    拿不到 schedule 就不知道该跑哪个平台的账号，历史上它们干脆全表跑一遍，
    结果把 Trae/Qoder/Loomy 的号也塞进 WorkBuddy 专属任务里。
    调度器在调用 runner 前把 schedule 放到线程变量里，这些函数即可读取。
    """
    return getattr(_current, "schedule", None)


def _platform_of(schedule) -> str:
    """该定时任务作用于哪个平台。老数据（platform 为空）按 workbuddy 处理。"""
    value = str(getattr(schedule, "platform", "") or "").strip()
    from admin.platform.registry import DEFAULT_PLATFORM
    return value or DEFAULT_PLATFORM


def _active_accounts(db, schedule=None, *, platform_only: bool = True):
    """取该任务应当处理的账号。

    **平台隔离是必须的**：任务体都是 WorkBuddy 专属的（积分包、签到、
    成长任务、猫猫旅行）。若不加平台条件，`refresh_balances` 会把 Trae
    的号也拉一遍 —— 那些号没有 WorkBuddy 的积分接口，只会稳定报错，
    刷满日志并让健康度统计失真。

    `platform_only=False` 用于确实与平台无关的任务（例如同步 Key 状态）。
    """
    from admin.models import Account
    query = db.query(Account).filter(Account.status == "active")
    if platform_only:
        query = query.filter(Account.platform == _platform_of(schedule))
    return query.all()


TASK_RUNNERS = {}
_global_tasks = set()
_platform_tasks = None


def __getattr__(name):
    # 兼容旧管理脚本引用 scheduler.run_*，执行器由平台模块维护。
    if _platform_tasks is not None:
        return getattr(_platform_tasks, name)
    raise AttributeError(name)


def _adapt_runner(fn):
    """把任意签名的 runner 适配成 `(db, schedule) -> dict`。

    **已经适配过的直接返回**：WorkBuddy 的 `task_runners()` 把
    `scheduler.TASK_RUNNERS` 整表再交回来，于是同一个 runner 会被适配两次。
    第二次 `inspect.signature` 顺着 `__wrapped__` 看到原始函数的空签名
    （`run_growth_tasks()`），得出「不需要 db」的结论，调用时不传参 ——
    表现就是「runner() missing 1 required positional argument: 'db'」。

    `run_growth_plan` 有额外关键字参数，直接透传 `db` 即可（其余都有默认值）；
    不接受参数的（`run_growth_tasks` 等）要挡住多余的实参。
    """
    import inspect

    if getattr(fn, "_wb_adapted", False):
        return fn
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}

    names = list(params)
    takes_db = bool(names) and names[0] in ("db", "session")
    # 是否接受第二个位置参数（schedule）
    positional = [p for p in params.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    takes_schedule = len(positional) >= 2 or any(
        p.kind == p.VAR_POSITIONAL for p in params.values())

    def runner(db, schedule=None):
        if takes_db and takes_schedule:
            return fn(db, schedule)
        if takes_db:
            return fn(db)
        return fn()

    runner.__wrapped__ = fn
    runner.__name__ = getattr(fn, "__name__", "runner")
    runner._wb_adapted = True
    return runner


def run_task(task: str, db, schedule: "Schedule | None" = None) -> dict:
    """执行某个任务。

    **调度层不认识任何具体任务名** —— 全部通过 `TASK_RUNNERS` 分派。
    要加新任务，平台模块调 `register_task(名字, 函数)` 即可，
    本函数一行都不用改（见 `admin/platform/gateway.py` 的职责边界）。
    """
    from admin.pool import POOL
    if POOL.waf.active():
        return {"task": task, "ok": True, "deferred": True,
                "retry_after": max(1, POOL.waf.remaining()),
                "summary": "出口保护期间暂停后台上游任务"}

    # Trae 的任务由它自己的模块声明（见 admin/trae/__init__.py）；
    # 这里先查平台注册的 runner，再查全局表 —— 平台专属优先，
    # 这样同名任务也能被平台覆盖。
    runner = _platform_runner(task, schedule)
    from admin.platform.registry import DEFAULT_PLATFORM
    if runner is None and (_platform_of(schedule) == DEFAULT_PLATFORM or task in _global_tasks):
        runner = TASK_RUNNERS.get(task)
    if runner is None:
        return {"task": task, "ok": False,
                "error": "该平台未注册此任务：%s" % task,
                "summary": "未知任务类型"}
    previous = getattr(_current, "schedule", None)
    _current.schedule = schedule
    try:
        return runner(db, schedule)
    finally:
        _current.schedule = previous


def _platform_runner(task: str, schedule):
    """从平台网关取任务执行器；平台没登记就是 None。

    ## 必须用 `load_platform_gateway`

    `PlatformSpec` 上只有字符串字段 `platform_gateway`（形如
    `"pkg.mod:Attr"`），没有 `load_gateway()` 方法。
    原来这里写了 `spec.load_gateway()`，AttributeError 被 except 吞掉，
    于是**平台声明的任务一次都不会被执行**（Trae/Qoder 的签到就是这样失效的）。

    ## 为什么要适配 realm

    `load_platform_gateway(spec, spec.realm)` 会按区域实例化
    （Trae/Qoder 都是两个区共用一套实现）。
    """
    try:
        from admin.platform import registry

        platform = _platform_of(schedule)
        if not platform:
            return None
        realm_hint = str(getattr(schedule, "realm", "") or "").strip().lower()
        spec = registry.get(platform)
        # 「platform 是区级 id 还是落库平台名」不能只看 registry 命中：
        # Qoder 中国版的对外 id 恰好就是落库名 `qoder`（registry 直接命中
        # cn spec），只看命中会把双区任务锁死在中国版。**storage 等于
        # platform 本身 = 落库平台名**，才走多区/通配分支。
        if spec is not None and spec.storage() != platform:
            # 任务绑的是**区级对外 id**（qoder-intl / trae-cn）：只跑这个区
            gateway = registry.load_platform_gateway(spec, spec.realm)
        else:
            candidates = [sp for sp in registry.all_platforms()
                          if sp.storage() == platform]
            if spec is None and not candidates:
                return None
            spec = next((sp for sp in candidates if sp.realm == realm_hint), None)
            if spec is not None:
                gateway = registry.load_platform_gateway(spec, spec.realm)
            else:
                # **多区落库平台 + 任务未绑区（2026-11-07 修复）**：
                # 此前恒落默认区（qoder→cn），国际版账号的签到/保活整批
                # 漏跑（Qoder 9 个 intl 号每次 refreshed=0 就是这么来的）。
                # 不带区实例化，让平台 runner 按**账号自己的区**跑。
                if spec is None:
                    spec = candidates[0]
                gateway = registry.load_platform_gateway(spec, "")
        if gateway is None:
            _logger.debug("平台 %s 没有管理契约，无法取任务", platform)
            return None
        runners = gateway.task_runners() or {}
        runner = runners.get(task)
        if runner is None:
            _logger.debug("平台 %s 未登记任务 %s", platform, task)
            return None
        # 统一签名：平台给的是 (db, schedule[, realm])，这里收成 (db, schedule)
        return _adapt_runner(runner)
    except Exception:  # noqa: BLE001 - 平台加载失败不能挡住其它任务
        _logger.debug("平台 runner 解析失败 task=%s", task, exc_info=True)
        return None


def _schedule_realm(schedule) -> str:
    """任务绑定的区（N-9，纯函数）：`cn` / `intl` / `""`（不限区）。

    优先读 `schedules.realm` 列（2026-11-24 新增）；任务直接绑在区级对外 id
    （`trae-intl` / `qoder-cn`）上时从 platform 推断；`domain` 是历史写法，只作兜底。
    """
    if schedule is None:
        return ""
    bound = str(getattr(schedule, "realm", "") or "").strip().lower()
    if not bound:
        plat = str(getattr(schedule, "platform", "") or "").strip().lower()
        if plat.endswith("-intl"):
            bound = "intl"
        elif plat.endswith("-cn"):
            bound = "cn"
    if not bound:
        bound = str(getattr(schedule, "domain", "") or "").strip().lower()
    return bound if bound in ("cn", "intl") else ""


def register_task(name: str, runner) -> None:
    """供平台模块登记自己的任务执行器。

    签名约定 `(db, schedule) -> dict`。若平台给的函数签名不同，
    这里自动适配（见 `_adapt_runner`）。
    """
    TASK_RUNNERS[name] = _adapt_runner(runner)
    _global_tasks.add(name)


def _bootstrap_runners():
    global _platform_tasks
    from admin.platform.loader import BUILTIN
    from admin.platform.registry import DEFAULT_PLATFORM
    package = "admin.platform." + DEFAULT_PLATFORM
    if package in BUILTIN:
        import importlib
        try:
            _platform_tasks = importlib.import_module(package + ".services.tasks")
            _platform_tasks._fill_task_runners()
        except ImportError:
            _logger.warning("默认平台未安装，跳过旧版任务")


_FAILURE_BACKOFF_MINUTES = 5


def _run_one(s: Schedule, db, now: datetime):
    """认领 → 复核仍到期 → 执行（修复批次 3 · D6）。

    认领见 `admin.schedule_claim`：手动执行、多 worker、换代重叠时同一个任务
    只会有一处在跑。任何异常都在这里记日志、回滚、按 `_FAILURE_BACKOFF_MINUTES`
    推后 next_run_at，不再冒到 `_loop` 里被静默吞掉、也不再拖垮本轮后面的任务。
    """
    from admin import schedule_claim

    sid = s.id
    task = s.task
    try:
        claim = schedule_claim.try_claim(sid, source="scheduler",
                                         session_factory=SchedulerSessionLocal)
    except Exception:  # noqa: BLE001 - 认领失败（多半是库不可用）就跳过本轮
        _logger.exception("定时任务认领失败，本轮跳过 id=%s task=%s", sid, task)
        return
    if claim is None:
        _logger.info("定时任务正在别处执行，本轮跳过 id=%s task=%s", sid, task)
        return
    try:
        # 重新读一次：别的进程 / 手动执行可能刚跑完、已把 next_run_at 推后。
        # 先 commit 结束当前事务 —— MySQL REPEATABLE READ 下才能读到别人刚提交的值。
        try:
            db.commit()
            db.refresh(s)
        except Exception:  # noqa: BLE001 - 任务被删了 / 读失败：本轮不跑
            _logger.info("定时任务复核读取失败，本轮跳过 id=%s task=%s", sid, task, exc_info=True)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            return
        if not s.enabled or (s.next_run_at is not None and s.next_run_at > now):
            return
        if getattr(db, "expire_on_commit", True) is False:
            db.commit()  # 已经取得认领租约，不带着复核读事务等待子任务。
        _run_one_body(s, db, now)
    except Exception as exc:  # noqa: BLE001 - 单个任务失败不影响调度循环
        _logger.exception("定时任务执行异常 id=%s task=%s（%d 分钟后重试）",
                          sid, task, _FAILURE_BACKOFF_MINUTES)
        try:
            db.rollback()
            row = db.get(Schedule, sid)
            if row is not None:
                row.last_result = json.dumps(
                    {"ok": False, "error": _short_error(exc)}, ensure_ascii=False)[:2000]
                row.last_run_at = now
                row.next_run_at = datetime.utcnow() + timedelta(minutes=_FAILURE_BACKOFF_MINUTES)
                db.commit()
        except Exception:  # noqa: BLE001
            _logger.exception("定时任务异常结果落库失败 id=%s", sid)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
    finally:
        claim.release()


def _run_one_body(s: Schedule, db, now: datetime):
    from admin.pool import POOL
    if POOL.waf.active() and s.task != "keepalive_tokens":
        s.next_run_at = now + timedelta(seconds=max(15, POOL.waf.remaining()))
        s.last_result = _dump_result({"task": s.task, "ok": True, "deferred": True,
                                     "summary": "出口保护期间顺延任务，保护解除后重试"})
        db.commit()
        return
    if s.task == "run_growth_plan":
        start_growth_plan(s, db)
        return
    # 保活是「每天在指定本地整点执行」而非「每 N 分钟执行」。
    #
    # 原实现（有 bug，已修）：`if not _is_keepalive_hour(now): 顺延到下一天; return`
    # —— 只要那一小时里服务不在线（重启 / 部署 / 夜里没人用），
    # 下次轮询就把 next_run_at 顺延到**第二天**，而 last_run_at 不动。
    # 结果是「每天 22 点刚好错过 → 永远错过」：实测 09-20 之后连续 18 天
    # 一次都没跑过，而界面上每天都显示「下次 22:00」，看起来完全正常。
    # 这直接导致 xx 个账号登录态失效后无人发现。
    #
    # 现在的语义是**到期窗口**：只要现在距上次成功执行已超过一个周期
    # （或超过了今天的计划时刻），就补跑一次。这样错过整点只会「晚跑」，
    # 不会「永远不跑」。
    if s.task == "keepalive_tokens" and timing_of(s).mode == "preset":
        from admin.models import SystemSetting
        pending = db.get(SystemSetting, "keepalive:pending")
        if not (pending and pending.value not in ("", "[]")) and not _keepalive_due(s, now):
            # 还没到今天的计划时刻。**但没有直接顺延**：
            #
            # 续期窗口（refreshToken，60 天）是账号唯一的死亡线，而这条预设
            # 节奏一旦在整点错过就是一整天。所以这里多做一件事：如果按兜底
            # 周期（ADMIN_RENEWAL_SWEEP_SECONDS）该扫了，且确实有号的窗口
            # 快见底/解析不出，就把 run_task 立刻跑一遍 —— 而不是等 22:00。
            #
            # 没有紧急号时一行都不打上游（`_renewal_urgent_ids` 只读凭证、
            # 不打网络），所以这个检查本身是零成本的。
            if _renewal_sweep_due(db, now):
                try:
                    urgent = _renewal_urgent_ids(db)
                except Exception:      # noqa: BLE001 - 扫描失败不影响正常排期
                    urgent = []
                _mark_renewal_sweep(db, now)
                if urgent:
                    result = run_task(s.task, db, s)
                    payload = dict(result)
                    payload["summary"] = (
                        "续期窗口兜底：" + str(result.get("summary") or "")
                        + f"（触发账号 {'、'.join('#' + str(i) for i in urgent[:5])}"
                        + (" 等" if len(urgent) > 5 else "") + "）")
                    s.last_result = _dump_result(payload)
                    s.last_run_at = now
                    s.next_run_at = _next_keepalive_at(now)
                    db.commit()
                    return
            s.next_run_at = _next_keepalive_at(now)
            db.commit()
            return
        # 到期（可能已经迟到）→ 照常执行；执行后把 next 排到下一个计划时刻
        result = run_task(s.task, db, s)
        s.last_result = _dump_result(result)
        s.last_run_at = now
        s.next_run_at = now + timedelta(minutes=1) if result.get("retry_pending") else _next_keepalive_at(now, skip_today=True)
        db.commit()
        return
    result = {}
    try:
        result = run_task(s.task, db, s)
        s.last_result = _dump_result(result)
    except Exception as e:  # 单个任务失败不影响调度循环
        _logger.exception("定时任务失败 id=%s task=%s", s.id, s.task)
        # 任务内部可能把会话留在失败状态（如 IntegrityError），紧接着的 commit
        # 会抛 PendingRollbackError。先探一下：会话健康就保留任务已做的写入
        # （与原行为一致），坏了才回滚。
        try:
            db.flush()
        except Exception:  # noqa: BLE001
            db.rollback()
        s.last_result = json.dumps(
            {"ok": False, "error": _short_error(e)}, ensure_ascii=False)[:2000]
    s.last_run_at = now
    s.next_run_at = (now + timedelta(minutes=1) if s.task == "keepalive_tokens"
                     and result.get("retry_pending") else _next_task_run_at(
                         s, now, result, completed_at=datetime.utcnow()))
    db.commit()


#: 上次平台任务补种的时间（monotonic）。新平台接入 / 新账号导入后，
#: 不必重启进程就能拿到定时任务 —— 导入成功路径也会立刻补一次，这里只是兜底。
_last_platform_seed = 0.0


#: 调度循环每轮之间的等待（秒）。
_ROUND_SLEEP = 15.0
#: 封口后跳过派发时的等待：比正常轮询短一些，恢复（若有）能更快接上。
_CLOSED_SLEEP = 5.0

#: 停止信号：进程内调度线程与独立调度进程共用。置位后循环在下一轮退出。
_stop_event = threading.Event()

#: 独立调度进程的心跳键。主进程据此让位，避免两个调度器互相抢任务。
SCHEDULER_HEARTBEAT_KEY = "scheduler:heartbeat"
#: 心跳多久算过期（秒）。一轮 15 秒，给三个周期的余量。
HEARTBEAT_STALE_SECONDS = 45.0


def request_stop() -> None:
    """请求调度循环退出（幂等）。独立进程的信号处理器与测试都调它。"""
    _stop_event.set()


def stop_requested() -> bool:
    return _stop_event.is_set()


def _background_stopping() -> bool:
    from admin.lifecycle import get_lifecycle
    return stop_requested() or get_lifecycle().snapshot()["phase"] in (
        "draining", "stopping", "stopped", "failed")


def reset_stop() -> None:
    """清掉停止信号（测试与"重开调度"用）。"""
    _stop_event.clear()


def _short_iso(now: float | None = None) -> str:
    return datetime.fromtimestamp(now if now is not None else time.time()).strftime(
        "%Y-%m-%d %H:%M:%S")


def write_heartbeat(source: str = "service") -> None:
    """写一次"独立调度进程还活着"的心跳。

    主进程启动时会读它：发现外部调度在跑就让位，不再起进程内调度线程 ——
    这样"拆分进程"是显式动作，不需要两边同时改；外部进程没起来时主进程
    照旧自己跑，行为不会悄悄退化。
    """
    payload = json.dumps({"pid": os.getpid(), "source": source,
                          "at": time.time()}, ensure_ascii=False)
    try:
        with SchedulerSessionLocal() as db:
            row = db.get(SystemSetting, SCHEDULER_HEARTBEAT_KEY)
            if row is None:
                db.add(SystemSetting(key=SCHEDULER_HEARTBEAT_KEY, value=payload))
            else:
                row.value = payload
            db.commit()
    except Exception:  # noqa: BLE001 - 心跳失败只影响让位判断，不影响调度
        _logger.debug("写调度心跳失败（忽略）", exc_info=True)


def clear_heartbeat() -> None:
    """进程正常退出时清掉心跳，主进程下次启动就能立刻自己接管。"""
    try:
        with SchedulerSessionLocal() as db:
            db.query(SystemSetting).filter(
                SystemSetting.key == SCHEDULER_HEARTBEAT_KEY).delete(
                    synchronize_session=False)
            db.commit()
    except Exception:  # noqa: BLE001
        _logger.debug("清理调度心跳失败（忽略）", exc_info=True)


def external_scheduler_alive() -> dict | None:
    """外部独立调度进程是否还活着：返回心跳内容，否则 None。"""
    try:
        with SchedulerSessionLocal() as db:
            row = db.get(SystemSetting, SCHEDULER_HEARTBEAT_KEY)
            raw = row.value if row is not None else ""
        if not raw:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        beat = float(data.get("at") or 0)
        if time.time() - beat > HEARTBEAT_STALE_SECONDS:
            return None
        return data
    except Exception:  # noqa: BLE001 - 读不到就按"没有外部调度"处理
        return None


def inproc_mode() -> bool | None:
    """进程内调度开关：True 强制开、False 强制关、None 表示自动判断。

    取值顺序：后台面板**显式覆盖** → 实时读 `WB_SCHEDULER_INPROC` → `auto`。

    为什么不是直接读 settings：`admin/config.py` 在导入时就把 `.env` 快照成了
    `settings.SCHEDULER_INPROC`，之后再改环境变量（容器注入、测试、父进程传的
    环境）就看不到了。这里只在"面板确实有人改过"时用面板值，其余一律实时读
    环境变量 —— 两条通道互不遮蔽。

      * `auto`（默认）—— 有外部调度进程就让它跑，否则主进程自己跑；
      * `0` —— 主进程永远不跑定时任务（对话专用进程）；
      * `1` —— 主进程总是跑（外部进程同步存在时会重复，仅排障用）。
    """
    raw = ""
    try:
        from admin.runtime_settings import override_of

        overridden, value = override_of("SCHEDULER_INPROC")
        if overridden:
            raw = str(value or "").strip().lower()
    except Exception:  # noqa: BLE001 - 读不到面板就只看环境变量
        raw = ""
    if not raw:
        raw = (os.getenv("WB_SCHEDULER_INPROC") or "auto").strip().lower()
    if raw in ("0", "false", "off", "no", "never", "disabled"):
        return False
    if raw in ("1", "true", "on", "yes", "always"):
        return True
    return None


def _scheduler_round(db, *, background=False) -> dict:
    """调度器的一轮：封口后跳过新派发；真派发时整轮持有 job 租约。

    为什么必须这样切（优雅退出任务 2）：

    * **封口后跳过新派发**：服务已经在排空，再起一批上游任务只会让排空永远
      等不到零；而且这一批会与新实例抢同一个号池。
    * **只在真正派发的那一轮取 job 租约**：租约覆盖「已经开始的有限写入」，
      写完（含异常）立刻释放，于是 wait_empty() 会等它，但不会因为
      「调度线程一直活着」而永远等不到零 —— 常驻循环本身绝不算一个 Job。
    * 取租约与封口之间还有竞态窗口：take_job_lease() 返回 None 时本轮
      什么都不做（绝不运行没被计数的工作）。

    返回 {"due": 到期数, "dispatched": 实际派发数, "reason": idle|closed|ok}，
    测试与诊断都读这三个字段。
    """
    from admin import jobrunner

    if jobrunner.admission_closed():
        return {"due": 0, "dispatched": 0, "reason": "closed"}

    now = datetime.utcnow()
    global _last_platform_seed
    if time.monotonic() - _last_platform_seed > 900:
        _last_platform_seed = time.monotonic()
        try:
            ensure_platform_schedules(db)
        except Exception:  # noqa: BLE001 - 兜底失败不能停调度
            _logger.exception("平台定时任务兜底补种失败")
    if background:
        from admin.jobs.dispatcher import dispatch_due
        return dispatch_due(db, now, _run_one, stop_requested)
    schedules = db.query(Schedule).filter(Schedule.enabled == 1).all()
    # 先启动独立的成长巡检线程，再执行原有同步任务。旧的一次性
    # 成长任务可能很长，不能让它拖延已经到期的每日活跃巡检。
    schedules.sort(key=lambda s: s.task != "run_growth_plan")
    due = [s for s in schedules if s.next_run_at is None or s.next_run_at <= now]
    if not due:
        return {"due": 0, "dispatched": 0, "reason": "idle"}

    lease = jobrunner.take_job_lease()
    if lease is None:
        _logger.info("调度轮次遇封口，跳过 %d 个到期任务", len(due))
        return {"due": len(due), "dispatched": 0, "reason": "closed"}
    try:
        dispatched = 0
        for s in due:
            if stop_requested() or jobrunner.admission_closed():
                break
            _run_one(s, db, now)
            dispatched += 1
    finally:
        jobrunner.release_job_lease(lease)
    return {"due": len(due), "dispatched": dispatched,
            "reason": "ok" if dispatched == len(due) else "closed"}


def _loop():
    global _scheduler_started
    try:
        _run_loop()
    finally:
        with _scheduler_lock:
            _scheduler_started = False


def _run_loop():
    while not _stop_event.is_set():
        from admin import jobrunner

        if jobrunner.admission_closed():
            # 封口后跳过新派发：也不再为「只是看一眼有没有到期」去开数据库会话。
            _stop_event.wait(_CLOSED_SLEEP)
            continue
        db = None
        try:
            db = SchedulerSessionLocal()
            _scheduler_round(db, background=True)
        except Exception:
            # 数据库短暂不可用（如 MySQL 重启）时跳过本轮，下一轮再试。
            # 原先的写法在 `SchedulerSessionLocal()` 本身抛异常时会引用未赋值的 db，
            # 让异常从 except 块里再次抛出并终止调度线程。
            # 必须留日志（审查 C-3）：原来 `pass` 一行不留，任务整轮中断无从排查。
            _logger.warning("调度轮次异常，下一轮重试", exc_info=True)
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass
        _stop_event.wait(_ROUND_SLEEP)


def seed_defaults(db):
    """首次启动若无任何任务则写入默认任务（含每日签到）。"""
    if db.query(Schedule).count() == 0:
        now = datetime.utcnow()
        db.add(Schedule(name="整点刷新平台总积分", task="refresh_balances",
                        interval_minutes=60, enabled=1, next_run_at=now))
        # 积分到期快照：选号「先用快过期的」完全依赖它，单独成一个任务，
        # 免得被人为了省开销把 with_expiry 关掉时连调度依据一起搞丢。
        db.add(Schedule(name="每 2 小时更新积分到期快照", task="refresh_credits",
                        interval_minutes=120, enabled=1,
                        next_run_at=now + timedelta(minutes=3)))
        db.add(Schedule(name="每日同步模型列表", task="sync_models",
                        interval_minutes=1440, enabled=1, next_run_at=now))
        db.add(Schedule(name="每日签到领取积分", task="daily_checkin",
                        interval_minutes=1440, enabled=1, next_run_at=now))
        db.add(Schedule(name="每日更新成长任务列表", task="refresh_growth_tasks",
                        interval_minutes=1440, enabled=1, next_run_at=now))
        db.add(Schedule(name="每日自动做成长任务", task="run_growth_tasks",
                        interval_minutes=1440, enabled=1,
                        next_run_at=now + timedelta(seconds=_platform_tasks._GROWTH_MIN_AFTER_REFRESH)))
        db.commit()


def ensure_credit_schedule(db):
    """补齐「积分到期快照」定时任务（幂等）。

    为什么必须有独立任务：选号策略里的「先用快过期的」读的是
    `accounts.credits_expiring_soon` / `credits_soonest_expire_at`。
    这两个值只在积分快照刷新时更新 —— 如果没人刷，它们会一直停在旧值，
    表现就是「明明有积分快到期了，调度却一直不动」，而且**没有任何报错**，
    属于最难发现的一类故障。默认每 2 小时一次：官方积分按自然日推进，
    2 小时的粒度足够让「7 天内到期」提前被看见，又不会把上游打得太密。
    """
    row = db.query(Schedule).filter(Schedule.task == "refresh_credits").first()
    if row is None:
        now = datetime.utcnow()
        db.add(Schedule(name="每 2 小时更新积分到期快照", task="refresh_credits",
                        interval_minutes=120, enabled=1,
                        next_run_at=now + timedelta(minutes=3)))
        db.commit()


def ensure_growth_plan_schedule(db):
    """逐账号成长巡检：每小时检查到站礼物，每天只补一次成功对话。"""
    if db.query(Schedule).filter(Schedule.task == "run_growth_plan").first() is None:
        db.add(Schedule(name="WorkBuddy 成长计划巡检", task="run_growth_plan",
                        interval_minutes=60, enabled=1,
                        next_run_at=datetime.utcnow() + timedelta(minutes=5)))
        db.commit()


def start_growth_plan(schedule, db):
    """独立后台线程执行，立即运行按钮和调度循环均无需等待整批账号。"""
    from admin import jobrunner
    from admin.growth_plan import _Lease, run_growth_plan

    # 这份工作会脱离请求/调度轮次跑到线程里，所以租约要在**启动线程之前**取。
    # 已封口时返回 None：本轮不派发（已经开始的巡检自己跑完并释放）。
    job_lease = jobrunner.take_job_lease()
    if job_lease is None:
        return {"task": "run_growth_plan", "ok": True, "deferred": True,
                "summary": "服务正在排空，本轮不派发成长巡检"}
    lease = _Lease(db)
    if not lease.acquire():
        # 不覆盖正在执行的进度；略延后其它同类型任务，避免每15秒重复调度。
        jobrunner.release_job_lease(job_lease)
        if schedule.next_run_at is None or schedule.next_run_at <= datetime.utcnow():
            schedule.next_run_at = datetime.utcnow() + timedelta(minutes=1)
            db.commit()
        return {"ok": True, "running": True, "summary": "成长计划正在执行"}
    try:
        sid = schedule.id
        lease_value = lease.value
        started = datetime.utcnow()
        initial = {"task": "run_growth_plan", "ok": True, "running": True,
                   "summary": "成长计划已开始，正在逐账号检查"}
        schedule.last_result = _dump_result(initial)
        schedule.last_run_at = started
        # 进程意外退出后租约十分钟过期，调度器可自动恢复。
        schedule.next_run_at = started + timedelta(minutes=10)
        db.commit()
    except Exception:
        db.rollback()
        lease.release()
        jobrunner.release_job_lease(job_lease)
        raise

    def worker(job_lease):
        # 线程边界**显式接收**租约：谁启动线程谁交出所有权，线程自己在 finally
        # 里释放 —— 正常结束与异常都走同一条路径。
        try:
            with SchedulerSessionLocal() as worker_db:
                worker_lease = _Lease(worker_db)
                worker_lease.value = lease_value

                def progress(result):
                    row = worker_db.get(Schedule, sid)
                    if row:
                        row.last_result = _dump_result(result)
                        worker_db.commit()

                try:
                    result = run_growth_plan(worker_db, progress=progress, lease=worker_lease)
                except Exception as exc:
                    worker_db.rollback()
                    worker_lease.release()
                    result = {"ok": False, "error": f"成长巡检失败（{type(exc).__name__}）"}
                row = worker_db.get(Schedule, sid)
                if row:
                    # 刷新以保留执行期间用户修改的间隔/启停配置。
                    worker_db.refresh(row)
                    row.last_result = _dump_result(result)
                    finished = datetime.utcnow()
                    row.next_run_at = (finished + timedelta(minutes=1) if result.get("pending")
                                       else next_run_at(row, finished))
                    worker_db.commit()
        finally:
            jobrunner.release_job_lease(job_lease)

    thread = threading.Thread(target=worker, args=(job_lease,), daemon=True,
                              name="wb-growth-plan")
    try:
        thread.start()
    except Exception:
        # 线程没起来：进程内租约与数据库租约都在同一条所有权上，就地释放。
        lease.release()
        jobrunner.release_job_lease(job_lease)
        schedule.last_result = _dump_result({"ok": False, "error": "成长巡检线程启动失败"})
        db.commit()
        raise
    return initial


def ensure_daily_checkin(db):
    """已存在其它任务但缺每日签到时，补一个默认签到任务（幂等）。

    保证「定期自动签到」在任意已运行实例上都有配置：今天已领的账号会被跳过，
    活动结束（EventEnded）时调度器自动把 stop_after 置为今天，不会误发请求触发风控。
    """
    if db.query(Schedule).filter(Schedule.task == "daily_checkin").count() == 0:
        now = datetime.utcnow()
        db.add(Schedule(name="每日签到领取积分", task="daily_checkin",
                        interval_minutes=1440, enabled=1, next_run_at=now))
        db.commit()


def ensure_daily_activity_schedule(db):
    """补齐「每日活跃对话」定时任务（幂等）。

    ## 为什么这个任务必须有（2026-11-06 用户实测反馈）

    > 被 11140 的账号都是那种用过我们系统之后没怎么继续经常用的账号。

    上游看的是账号**自己的**行为画像。我们闲置的号：token 天天刷，
    但只打 `/userinfo`、`/balance`、`/points` 这类管理接口，**一条对话都没有**
    —— 这就是最典型的「机器在养号」形状，比不发请求更容易被判风控。

    所以除了 token 保活，还要每天让每个号**真的说一句话**。
    间隔 24 小时 + 任务启动漂移，避免整点批量。

    环境变量 `ADMIN_DAILY_ACTIVITY=0` 可关闭。
    """
    if db.query(Schedule).filter(Schedule.task == "daily_activity").count():
        return
    from datetime import timedelta

    from admin import humanize

    now = datetime.utcnow()
    # 首次触发往后推一个随机量（0~90 分钟），别和别的任务挤在同一分钟
    first = now + timedelta(seconds=max(0.0, humanize.human_start_delay(5400.0)))
    db.add(Schedule(name="每日活跃对话（模拟真人使用）", task="daily_activity",
                    interval_minutes=1440, enabled=1, next_run_at=first))
    db.commit()


def ensure_growth_schedules(db):
    """补齐成长任务相关定时任务（幂等）。

    两个任务必须成对存在且有先后顺序：
      - refresh_growth_tasks：先刷新任务列表
      - run_growth_tasks：    几分钟后再执行
    执行任务排在后面是硬性要求，见 _platform_tasks._GROWTH_MIN_AFTER_REFRESH 的说明。

    这里用 next_run_at 保证先后：刷新任务排在 now，执行任务排在 now+延迟；
    若执行任务已存在但时间早于刷新任务，直接顺延。
    """
    now = datetime.utcnow()
    changed = False

    refresh = (db.query(Schedule)
               .filter(Schedule.task == "refresh_growth_tasks").first())
    if refresh is None:
        refresh = Schedule(name="每日更新成长任务列表", task="refresh_growth_tasks",
                           interval_minutes=1440, enabled=1, next_run_at=now)
        db.add(refresh)
        db.flush()  # 拿到 id / 默认值
        changed = True

    run = db.query(Schedule).filter(Schedule.task == "run_growth_tasks").first()
    if run is None:
        base = refresh.next_run_at or now
        db.add(Schedule(name="每日自动做成长任务", task="run_growth_tasks",
                        interval_minutes=1440, enabled=1,
                        next_run_at=base + timedelta(seconds=_platform_tasks._GROWTH_MIN_AFTER_REFRESH)))
        changed = True
    else:
        # 已存在则校正先后：执行必须晚于刷新
        base = refresh.next_run_at or now
        want = base + timedelta(seconds=_platform_tasks._GROWTH_MIN_AFTER_REFRESH)
        if timing_of(run).mode == "preset" and (run.next_run_at is None or run.next_run_at < want):
            run.next_run_at = want
            changed = True

    if changed:
        db.commit()


#: 旧版本给保活任务写的 interval_minutes（「每天一次」）。
#: 存量记录里等于这个值 = 用户从没改过间隔。
_KEEPALIVE_DAILY_MINUTES = 1440
#: 保活间隔的下限（分钟）。再短就是无意义的刷票，也容易撞上游限流。
_KEEPALIVE_MIN_INTERVAL_MINUTES = 30
#: 配置读不出来时的兜底间隔（分钟）。
_KEEPALIVE_FALLBACK_INTERVAL_MINUTES = 240


def keepalive_default_interval_minutes() -> int:
    """保活任务的默认执行间隔（分钟）；0 表示保留「每天一个本地整点」。

    ## 为什么默认 4 小时（#190）

    `preset` 模式下 `next_run_at()` 对保活只认 `_next_keepalive_at()` 的整点
    预设，`interval_minutes` 不参与计算 —— 界面上把 1440 改成 120，实际仍然
    一天一次，用户完全看不出区别。而部署观测里，低流量账号从最后一次成功
    上游活动到 `refresh token revoked`(12153) 只有 5.2~6.0 小时，23~24 小时的
    空档长得足以让凭证在两轮保活之间被吊销。

    所以默认改成 interval 模式 + 240 分钟：空档 4 小时（抖动 ±7 分钟），
    短于观测到的失效窗口。老节奏用 `ADMIN_KEEPALIVE_INTERVAL_MINUTES=0` 保留。
    """
    try:
        minutes = int(getattr(settings, "KEEPALIVE_INTERVAL_MINUTES",
                              _KEEPALIVE_FALLBACK_INTERVAL_MINUTES))
    except (TypeError, ValueError):
        minutes = _KEEPALIVE_FALLBACK_INTERVAL_MINUTES
    if minutes <= 0:
        return 0
    return max(_KEEPALIVE_MIN_INTERVAL_MINUTES, minutes)


def ensure_keepalive_schedule(db):
    """补齐 / 修正 token 保活定时任务（幂等）。

    ## 默认节奏：每 4 小时（#190，2026-12-12）

    保活的目的是让账号的上游会话别闲置到被吊销，所以节奏要短于吊销窗口。
    现在默认写成 **interval 模式 + `KEEPALIVE_INTERVAL_MINUTES`（240）分钟**，
    而不是「每天一个整点」—— 后者在 `preset` 模式下会让 `interval_minutes`
    变成摆设（`next_run_at()` 直接 `return _next_keepalive_at(now)`）。

    ## 老节奏没删

    「每天在 `ADMIN_KEEPALIVE_HOURS` 整点跑」仍然是可用的显式选项，三种方式
    回到它：`ADMIN_KEEPALIVE_INTERVAL_MINUTES=0`、界面把周期选成「系统预设」
    （timing_config 里写明 preset）、或直接改库。

    ## 存量记录迁移

    旧版本建的是空 `timing_config` + `interval_minutes=1440`。空值代表
    「用户没选过周期」，所以升级时迁移到 interval 模式；但间隔数字要分清：

      * 还是 1440（从没改过）→ 用新默认 240；
      * 被用户改过（#190 里的 120）→ **保留用户的数字**，只切模式，
        让它真的按填的分钟数跑；
      * `timing_config` 里显式写了周期（preset / daily / weekly / monthly）
        → 一个字都不动。

    迁移只做一次：写完 timing_config 后本函数后续启动会走上面的早退分支。
    `next_run_at` 只**向前**对齐 —— 推迟本来就该执行的保活是危险的。
    """
    if not settings.KEEPALIVE_ENABLED:
        # 显式关闭：若存在则禁用（不删除，保留后台可见与手动触发能力）
        row = db.query(Schedule).filter(Schedule.task == "keepalive_tokens").first()
        if row is not None and row.enabled:
            row.enabled = 0
            db.commit()
        return

    minutes = keepalive_default_interval_minutes()
    row = db.query(Schedule).filter(Schedule.task == "keepalive_tokens").first()
    if row is None:
        now = datetime.utcnow()
        if minutes > 0:
            db.add(Schedule(name="每日 token 保活刷新", task="keepalive_tokens",
                            interval_minutes=minutes, enabled=1,
                            timing_config=ScheduleTiming(mode="interval").json(),
                            next_run_at=now + timedelta(minutes=minutes)))
        else:
            db.add(Schedule(name="每日 token 保活刷新", task="keepalive_tokens",
                            interval_minutes=_KEEPALIVE_DAILY_MINUTES, enabled=1,
                            next_run_at=_next_keepalive_at(now)))
        db.commit()
        return

    # ---- 存量记录 ----
    raw_timing = (getattr(row, "timing_config", "") or "").strip()
    if raw_timing and timing_of(row).mode != "preset":
        return  # 用户指定的周期不被启动时的系统预设覆盖。
    if minutes <= 0 or raw_timing:
        # 「每天整点」的旧节奏（显式 opt-out 或显式选了 preset）：只做时区自愈。
        #
        # 旧版本用 **UTC** 的小时来计算 next_run_at，与现在的「本地时区」语义
        # 不符（22 点被算成 UTC 22:00 = 北京次日 06:00）。部署新版后，库里那条
        # 旧记录会把下次执行排到「按新语义看还早得很」的时刻 —— 逻辑修好了却
        # 仍然不跑。更糟的是它可能已经逾期很久（曾经一次是 18 天）。
        #
        # 这里只做「**向前**对齐」：
        #   * 已经到期（含逾期很久）→ 把 next_run_at 设为现在，立即补跑；
        #   * 尚未到期但存量时间明显偏晚 → 拉回按新语义算出的计划时刻；
        #   * 绝不往后推 —— 推迟本来就该执行的保活是危险的。
        now = datetime.utcnow()
        want = now if _keepalive_due(row, now) else _next_keepalive_at(now)
        if row.next_run_at is None or row.next_run_at > want:
            if row.next_run_at is None or row.next_run_at - want > timedelta(minutes=1):
                row.next_run_at = want
                db.commit()
        return

    # ---- 迁移：空 timing_config 的保活记录 → interval 模式（一次性）----
    now = datetime.utcnow()
    legacy = int(getattr(row, "interval_minutes", 0) or _KEEPALIVE_DAILY_MINUTES)
    if legacy and legacy != _KEEPALIVE_DAILY_MINUTES:
        # 用户改过这个数字（例如 #190 里的 120）→ 尊重它，只把模式切过来。
        minutes = max(_KEEPALIVE_MIN_INTERVAL_MINUTES, int(legacy))
    row.interval_minutes = minutes
    row.timing_config = ScheduleTiming(mode="interval").json()
    # 首次排期从「上次成功执行 + 间隔」推：没跑过的立刻补一轮，已经过了这个点
    # 也立刻补 —— 但绝不把 next_run_at 往后推。
    if row.last_run_at is not None:
        due = row.last_run_at + timedelta(minutes=minutes)
        want = due if due > now else now + timedelta(minutes=1)
    else:
        want = now + timedelta(minutes=1)
    if row.next_run_at is None or row.next_run_at > want:
        row.next_run_at = want
    db.commit()


def _local_now() -> datetime:
    """当前**本地**时间。

    为什么需要：调度器其它地方统一用 `datetime.utcnow()`（库里存的也是 UTC），
    但 `ADMIN_KEEPALIVE_HOURS=22` 在配置注释里明确写的是「本地时区」，
    用户理解就是「晚上 10 点」。原实现直接拿 UTC 的 hour 去比，
    于是 22 点实际打到了 **UTC 22:00 = 北京次日 06:00** —— 用户设的夜间保活
    变成了清晨，与他「在没人用号的时候做」的意图不符。
    """
    return datetime.now()


def _tz_offset() -> timedelta:
    """本地时间与 UTC 的偏移（`本地 - UTC`）。

    **必须用同一瞬间的两个时钟来求**：`datetime.now()`（本地）与
    `datetime.utcnow()`（UTC）。早先的写法是
    `_local_now() - now`（把「真实当前时间」减去**调用方传入的时间**），
    两者不是同一瞬间 —— 于是偏移量变成了「真实时刻 − 参数」这个毫无意义的差值，
    判断自然全错（测试里表现为「已过计划时刻却算成没到」）。
    """
    return datetime.now() - datetime.utcnow()


def _next_keepalive_at(now: datetime, *, skip_today: bool = False) -> datetime:
    """返回下一个保活时刻（**UTC naive**，与 Schedule.next_run_at 同口径）。

    `now` 传入的是 UTC naive（调度循环统一用 utcnow）。
    这里把 now 换成本地时间判断「今天该跑的小时过没过」，再换回 UTC 存储。

    ## 为什么不是整点（2026-11-06）

    原实现严格落在 `22:00:00` —— 一台每天同一秒开始批量刷 token 的机器。
    现在按配置的小时 + **±28 分钟的随机偏移**，秒也随机：
    「今晚 22:14:37」和「明晚 21:36:02」看起来才像人手动点的保活。

    偏移用 `ADMIN_KEEPALIVE_JITTER_MINUTES` 调整，设 0 回到整点。

    ## skip_today（任务刚跑完时）

    抖动是双向的：22:00:04 跑完一次后，正的抖动会把「今天 22:19:47」
    算成「下一个时刻」，于是同一晚再跑一轮全池换票 —— 实际执行间隔
    变成 19 分钟而不是 24 小时。任务刚跑完时必须从明天算起，
    所以调用方用 `skip_today=True`。
    """
    import os
    import random

    tz = _tz_offset()
    now_local = now + tz
    hours = sorted(set(h for h in settings.KEEPALIVE_HOURS if 0 <= h <= 23)) or [22]
    try:
        spread = max(0.0, float(os.getenv("ADMIN_KEEPALIVE_JITTER_MINUTES", "28")))
    except ValueError:
        spread = 28.0

    def _shift(moment: datetime) -> datetime:
        if spread <= 0:
            return moment
        return moment + timedelta(minutes=random.uniform(-spread, spread),
                                  seconds=random.uniform(-59, 59))

    # 刚跑完：候选日整体后移一天，否则正抖动会把下一轮排回同一晚。
    base_local = now_local + timedelta(days=1) if skip_today else now_local
    for h in hours:
        cand_local = base_local.replace(hour=h, minute=0, second=0, microsecond=0)
        shifted = _shift(cand_local)
        # 抖动后可能落在「已经过去」—— 那就退回整点，避免任务被判当场到期
        if shifted > now_local:
            return shifted - tz
        if cand_local > now_local:
            return cand_local - tz
    nxt = (now_local + timedelta(days=1)).replace(
        hour=hours[0], minute=0, second=0, microsecond=0)
    shifted = _shift(nxt)
    return (shifted if shifted > now_local else nxt) - tz


def _keepalive_due(s: "Schedule", now: datetime) -> bool:
    """保活现在是否该跑。

    判据（任一成立即到期）：

    1. 已到/已过**今天**的计划时刻，且今天还没成功跑过
       —— 覆盖「22:00 那一刻服务不在线，23:30 才起来」的情况；
    2. 距上次成功执行已超过 `周期 + 宽限`（24h + 6h）
       —— 兜底「计划时刻总是错过」的极端情况，保证至少一天跑一次。

    这样错过整点只会**晚跑**，不会像原实现那样无限顺延。
    """
    tz = _tz_offset()
    now_local = now + tz
    hours = sorted(set(h for h in settings.KEEPALIVE_HOURS if 0 <= h <= 23)) or [22]
    today_plan_local = now_local.replace(
        hour=hours[0], minute=0, second=0, microsecond=0)
    today_plan = today_plan_local - tz          # 换回 UTC 比较

    last = s.last_run_at
    if last is not None:
        # 今天已经跑过（且是在今天的计划时刻之后跑的）→ 不重复
        if last >= today_plan:
            return False
        # 兜底：距上次超过 周期+宽限，即使计划时刻算错也要补一次
        grace = timedelta(hours=6)
        if now - last >= timedelta(days=1) + grace:
            return True
    # 计划时刻已到（今天还没跑）→ 到期
    return now >= today_plan


def _is_keepalive_hour(now: datetime) -> bool:
    """当前（本地）小时是否命中保活整点。

    .. deprecated:: 判断「该不该跑」请用 `_keepalive_due`。
       保留本函数只因它出现在既有调用方与文档里；语义已改为**本地时区**。
    """
    hours = set(settings.KEEPALIVE_HOURS)
    return _local_now().hour in hours


# ---------------------------------------------------------------------------
# 续期窗口兜底（renewal sweep）
# ---------------------------------------------------------------------------

def _renewal_urgent_ids(db) -> list[int]:
    """找出「续期窗口快要/已经见底」的账号。

    判据来自各平台的 `Gateway.credential_expiry()`：续期窗口的剩余天数
    低于该平台的告急阈值，或干脆解析不出来。

    为什么这件事不能只交给每日保活：保活是**预设整点**触发，错过就是一整天
    （历史上积压过 18 天）。而续期窗口是账号唯一的死亡线 —— 短期令牌过期
    刷新就回来，窗口过期则真的只能重新授权登录。兜底扫描把它变成
    「最多晚 N 秒」。

    只回 idle 名单，不在这里打上游：真正的刷新由保活那把全局锁串行执行，
    并发刷新是明显的机器特征，也可能触发上游风控。
    """
    from admin.credential_expiry import STATE_UNKNOWN, credential_expiry, renews_guard_days
    from admin.models import Account

    guard = renews_guard_days()
    urgent: list[int] = []
    # 老数据的 platform 可能是空串（历史行），`Account.platform == "workbuddy"`
    # 会把它们漏掉。这里不再按平台过滤 —— 有没有续期窗口由各平台自己回答，
    # 不支持的平台会返回 supported=False，直接跳过即可。
    rows = (db.query(Account)
            .filter(Account.status == "active")
            .order_by(Account.id.asc()).all())
    for acc in rows:
        info = credential_expiry(acc)
        if not info.get("supported"):
            continue
        if not info.get("has_refresh"):
            # 没有续期令牌的号根本救不回来，别浪费一次上游请求。
            continue
        days = info.get("refresh_days_left")
        if info.get("refresh_state") == STATE_UNKNOWN:
            # 解析不出到期时间（凭证格式异常）→ 值得试一次刷新，
            # 刷新成功会把两条时间线都写正。
            urgent.append(acc.id)
        elif days is not None and days < guard:
            urgent.append(acc.id)
    return urgent


def _renewal_sweep_due(db, now: datetime) -> bool:
    """兜底扫描现在该不该跑（按 SystemSetting 记录的上一轮时间）。"""
    from admin.models import SystemSetting

    interval = int(getattr(settings, "RENEWAL_SWEEP_SECONDS", 0) or 0)
    if interval <= 0:
        return False
    row = db.get(SystemSetting, "keepalive:renewal_sweep_at")
    try:
        last = float(row.value) if row else 0
    except (TypeError, ValueError):
        last = 0
    return (now.timestamp() - last) >= interval


def _mark_renewal_sweep(db, now: datetime) -> None:
    from admin.models import SystemSetting

    row = db.get(SystemSetting, "keepalive:renewal_sweep_at")
    if row is None:
        db.add(SystemSetting(key="keepalive:renewal_sweep_at",
                             value=str(now.timestamp())))
    else:
        row.value = str(now.timestamp())
    db.commit()


_scheduler_lock = threading.Lock()
_scheduler_started = False


#: 定时任务的默认周期与名称后缀。
#:
#: 为什么不再只认 `*_checkin` / `*_keepalive`：平台 `task_runners()` 声明的
#: 任务远不止这两个，整点刷新余额、积分到期快照、模型同步、成长任务都需要在
#: 库里有一条 Schedule 才会被调度线程执行。只种签到等于「平台接进来了，但只有
#: 签到会跑」。这里按任务名给出默认周期，已存在的记录一律不覆盖（用户改过的
#: 周期优先）。
from admin.platform.registry import SCHEDULE_META as _TASK_SCHEDULE_META, SUPERSEDED_TASKS


def _retire_superseded_schedules(db) -> list[int]:
    """把被新任务取代的旧任务**停用**（保留行，仍可手动触发）。

    为什么不直接删行：旧任务是兼容入口 —— 「立即运行」和排查历史仍然要用它；
    删了会让用户以为功能没了。停用只影响自动排期。
    """
    retired: list[int] = []
    for old_task, new_task in SUPERSEDED_TASKS.items():
        replacement = (db.query(Schedule)
                       .filter(Schedule.task == new_task, Schedule.enabled == 1)
                       .first())
        if replacement is None:
            continue
        rows = (db.query(Schedule)
                .filter(Schedule.task == old_task, Schedule.enabled == 1).all())
        for row in rows:
            row.enabled = 0
            retired.append(row.id)
    if retired:
        db.commit()
        _logger.info("已停用被取代的定时任务 id=%s（新任务 %s 接管）",
                     retired, [pair[1] for pair in SUPERSEDED_TASKS.items()])
    return retired


def _schedule_meta(task: str, label: str) -> tuple[str, int]:
    """任务名 → (展示名, 周期分钟)。

    表里没有的任务名会把**原始 task 名**直接拼进展示名
    （`loomy_onboarding · Loomy`）—— 那就是「列表里出现英文」的成因。
    所以新增平台任务时，务必在平台包的 `SCHEDULE_META` 里补一条中文名；
    漏了也只是名字难看，不影响执行。

    这里同时**复用前端那套中文名**（`TASK_LABELS`），并按后缀兜底，
    避免「同一个任务在定时任务页叫中文、在别处叫英文」。
    """
    from admin.platform.loader import load_platforms
    load_platforms()
    name = str(task)
    if name in _TASK_SCHEDULE_META:
        title, minutes = _TASK_SCHEDULE_META[name]
        return f"{title} · {label}", minutes
    if name.endswith("_checkin"):
        return f"每日签到 · {label}", 1440
    if name.endswith("_keepalive"):
        return f"会话保活 · {label}", 360
    if name.endswith("_refresh_quota"):
        return f"刷新额度 · {label}", 360
    if name.endswith("_onboarding"):
        return f"新手任务领积分 · {label}", 1440
    if name.endswith("_activity"):
        return f"每日活跃对话 · {label}", 1440
    if name.endswith("_ban_recheck"):
        return f"失效账号复检 · {label}", 120
    return f"{name} · {label}", 360


def ensure_schedule_titles(db) -> int:
    """把**已经入库**的英文任务名改写成中文（幂等）。

    只在「平台任务名是原始英文」时改写 —— 用户手动改过名字的（`name`
    里已含中文）一律不动。这修的是历史遗留：`loomy_onboarding (Loomy)`
    这种直接用 task 名当标题的行。
    """
    fixed = 0
    try:
        # 必须先装载平台：否则 `registry.get()` 拿不到 spec，label 会退化成
        # 落库名（`· loomy` 而不是 `· Loomy`）—— 中文名对了但大小写难看。
        from admin.platform.loader import load_platforms

        load_platforms()
    except Exception:  # noqa: BLE001 - 平台装载失败也要继续，只是名字丑一点
        _logger.debug("定时任务名本地化：平台装载失败", exc_info=True)
    try:
        rows = db.query(Schedule).all()
    except Exception:  # noqa: BLE001 - 读不到就算了
        return 0
    for row in rows:
        task = str(row.task or "")
        current = str(row.name or "")
        if not task or not current:
            continue
        # 判断「这个名字是不是还没翻译」：取 ` · ` 之前的主体，
        # 只要**不含中文**就说明它是原始 task 名拼出来的（`loomy_onboarding · Loomy`）。
        # 之前用「名字里有 · 就跳过」把这类种子行全跳过了 —— 正是要改的那批。
        head = current.split("·")[0].strip()
        if any("\u4e00" <= ch <= "\u9fff" for ch in head):
            continue  # 已经是中文标题（或用户自己改过），不动
        platform = str(row.platform or "")
        if not platform:
            continue
        try:
            from admin.platform import registry

            spec = registry.get(platform)
            label = getattr(spec, "label", "") or platform
        except Exception:  # noqa: BLE001
            label = platform
        title, _minutes = _schedule_meta(task, label)
        if title and title != current:
            row.name = title
            fixed += 1
    if fixed:
        db.commit()
        _logger.info("已把 %d 条定时任务名本地化", fixed)
    return fixed


def ensure_platform_schedules(db):
    """把**各平台**的签到 / 保活任务补进定时任务表（幂等）。

    为什么需要：`seed_defaults` 只种 WorkBuddy 的任务；Qoder / Loomy / Trae
    的任务虽然由平台 `task_runners()` 声明、也能在「新建任务」里选到，
    但库里默认一条都没有 —— 看到的仍是「只有 WorkBuddy 的定时任务」。

    规则：
      · 只处理 `*_checkin` / `*_keepalive`；
      · 同 (platform, task) 已存在则跳过（不覆盖用户改过的周期）；
      · 签到每天一次、保活每 6 小时一次；
      · 平台没有可用账号时不建，免得列表里塞一堆必然失败的任务。
    """
    from admin.models import Account
    from admin.platform import registry
    from admin.platform.loader import load_platforms

    try:
        load_platforms()
    except Exception:  # noqa: BLE001
        return []
    created = []
    now = datetime.utcnow()
    seen_storage = set()
    for platform_id in registry.ids():
        spec = registry.get(platform_id)
        if spec is None or not spec.enabled:
            continue
        storage = str(spec.storage()).lower()
        # 同一 storage 的多个区只种一次（trae-cn / trae-intl 共用 runner）
        if storage in seen_storage:
            continue
        seen_storage.add(storage)
        try:
            gateway = registry.load_platform_gateway(spec, spec.realm)
            runners = (gateway.task_runners() if gateway else {}) or {}
        except Exception:  # noqa: BLE001
            continue
        has_account = (db.query(Account.id)
                       .filter(Account.platform == storage,
                               Account.status == "active").first()) is not None
        if not has_account:
            continue
        # 平台 `task_runners()` 声明的任务**全部**补种（不只是签到/保活）：
        # 各平台只声明自己的任务，不会把 WorkBuddy 的成长任务带进来。
        for task in runners:
            name = str(task)
            # ban_recheck 是全局任务，已有 ensure_ban_recheck_schedule 负责，
            # 这里再按平台种一遍只会变成 N 条重复探测。
            if name == "ban_recheck":
                continue
            exists = (db.query(Schedule)
                      .filter(Schedule.task == name,
                              Schedule.platform == storage).first())
            if exists is not None:
                continue
            title, minutes = _schedule_meta(name, spec.label)
            is_checkin = name.endswith("_checkin")
            db.add(Schedule(
                name=title,
                task=name,
                platform=storage,
                interval_minutes=minutes,
                enabled=1,
                # 签到错开 5 分钟先跑；其余 15 分钟后排队，避免启动瞬间并发
                next_run_at=now + (timedelta(minutes=5) if is_checkin
                                   else timedelta(minutes=15)),
            ))
            created.append("%s/%s" % (storage, name))
    if created:
        db.commit()
        _logger.info("已补种平台定时任务：%s", ", ".join(created))
    # 补种之后再看有没有「被新任务取代」的旧任务：`created` 为空也要跑 ——
    # 老库里两条任务都已经存在，只补种是永远治不好「双跑」的。
    try:
        _retire_superseded_schedules(db)
    except Exception:  # noqa: BLE001 - 停用旧任务失败不能挡住补种
        _logger.exception("停用被取代的定时任务失败")
    return created



def ensure_ban_recheck_schedule(db):
    """补齐「风控封号复核」定时任务（幂等）。

    每 30 分钟一轮；真正的探测频率由 admin/ban_recheck.py 的退避控制
    （每号 ≥ BAN_RECHECK_MIN_INTERVAL，持续仍封则指数退避）。
    ADMIN_BAN_RECHECK_ENABLED=0 时禁用任务（保留后台手动触发能力）。
    """
    row = db.query(Schedule).filter(Schedule.task == "ban_recheck").first()
    if not settings.BAN_RECHECK_ENABLED:
        if row is not None and row.enabled:
            row.enabled = 0
            db.commit()
        return
    if row is None:
        db.add(Schedule(name="风控封号复核与自动解封", task="ban_recheck",
                        interval_minutes=30, enabled=1,
                        next_run_at=datetime.utcnow() + timedelta(minutes=2)))
        db.commit()


def ensure_jar_relogin_schedule(db):
    """补齐「登录 cookie 自动重登」定时任务（幂等）。

    ## 为什么需要这一步（issue #196 B）

    `run_jar_relogin` 从 #190 起就在 `TASK_RUNNERS` 里注册好了，但**从来
    没有人给它播种一条 `schedules` 行**：`_fill_task_runners()` 只让任务名
    可被分发，不产生排期。于是任何一台机器上

        SELECT count(*) FROM schedules WHERE task='jar_relogin';   -- 0

    重登代码一直在库里，却永远不会自己跑。issue 里那条现场查询不是「这台
    部署漏了一步」，而是所有安装都这样 —— 已安装的库不会有人去手工加，
    新装的库也不会。

    所以这里补一条幂等播种：缺就建，已存在就一个字不动（用户调过的周期、
    停用状态都不覆盖）。默认周期与 `_JAR_RELOGIN_MIN_INTERVAL`（6 小时）
    对齐 —— 排得比单号退避更密只是空转。

    `ADMIN_JAR_RELOGIN_ENABLED=0` 时只停用、不删除，保留后台手动触发能力。
    """
    row = db.query(Schedule).filter(Schedule.task == "jar_relogin").first()
    if not settings.JAR_RELOGIN_ENABLED:
        if row is not None and row.enabled:
            row.enabled = 0
            db.commit()
        return
    if row is not None:
        return
    minutes = max(30, int(settings.JAR_RELOGIN_INTERVAL_MINUTES or 360))
    db.add(Schedule(name="登录 cookie 自动重登", task="jar_relogin",
                    interval_minutes=minutes, enabled=1,
                    # 错开启动瞬间：让保活先把 token 刷一遍，重登面对的
                    # 才是「刷不动」的号，而不是「还没刷」的号。
                    next_run_at=datetime.utcnow() + timedelta(minutes=15)))
    db.commit()
    _logger.info("已补种定时任务：jar_relogin（每 %d 分钟）", minutes)


def bootstrap_schedules() -> None:
    """播种 / 补种所有默认定时任务（幂等）。

    主进程与独立调度进程共用这一份：拆进程之后两边都不能少这一步，否则
    「每日签到」之类的默认任务在新库上会凭空消失。
    """
    db = None
    try:
        db = SchedulerSessionLocal()
        if _platform_tasks is not None:
            seed_defaults(db)
            ensure_daily_checkin(db)
            ensure_growth_schedules(db)
            ensure_keepalive_schedule(db)
            ensure_credit_schedule(db)
            ensure_ban_recheck_schedule(db)
            ensure_jar_relogin_schedule(db)
            ensure_growth_plan_schedule(db)
            ensure_daily_activity_schedule(db)
        # 各平台（Qoder / Loomy / Trae）的签到与会话保活：缺就补一条
        try:
            ensure_platform_schedules(db)
        except Exception:  # noqa: BLE001 - 补种失败不能挡住调度线程
            _logger.exception("平台定时任务补种失败")
        # 把历史上用原始 task 名当标题的行改写成中文（幂等，只动英文行）
        try:
            ensure_schedule_titles(db)
        except Exception:  # noqa: BLE001
            _logger.exception("定时任务名本地化失败")
        # DeepSeek's time-limited compensation endpoint expired; retire old
        # schedules so a legacy database never keeps polling it.
        db.query(Schedule).filter(Schedule.task.in_(("claim_benefits", "claim_compensation"))).delete(
            synchronize_session=False)
        db.commit()
        if _platform_tasks is not None:
            from admin.growth_center import import_last_run
            import_last_run(db)
    except Exception:  # noqa: BLE001 - 播种失败不能挡住调度线程，但必须留痕
        _logger.exception("定时任务播种 / 补种失败（调度线程照常启动）")
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def start_scheduler():
    """在 FastAPI 启动时调用：播种默认任务并拉起守护线程。

    幂等：重复调用只会有一个调度线程。uvicorn --reload 或多 worker 场景下
    会多次触发 startup，没有这个守卫就会起多个线程、把定时任务重复执行。

    拆分进程（`WB_SCHEDULER_INPROC`）：
      * 默认 auto —— 发现独立调度进程在跑（心跳新鲜）就**不再**起进程内线程，
        把定时任务整块让出去；没发现就照旧自己跑，行为不会悄悄退化；
      * `0` —— 对话专用进程，永远不跑定时任务；
      * `1` —— 强制进程内跑（排障用，与外部进程并存会重复执行，
        但 schedule_claim 的 DB 租约仍能挡住同一个任务并发）。

    返回是否真的启动了进程内调度线程。
    """
    global _scheduler_started
    mode = inproc_mode()
    if mode is False:
        _logger.info("进程内调度已关闭（WB_SCHEDULER_INPROC=0）：定时任务请由 "
                     "`python -m admin.scheduler_service` 单独运行")
        return False
    if mode is None:
        holder = external_scheduler_alive()
        if holder is not None:
            _logger.info("检测到独立调度进程（pid %s，心跳 %s）：本进程只处理 HTTP/SSE，"
                         "不再启动进程内调度",
                         holder.get("pid"), _short_iso(holder.get("at")))
            return False
    with _scheduler_lock:
        if _scheduler_started:
            return False
        _scheduler_started = True
        reset_stop()
    bootstrap_schedules()
    t = threading.Thread(target=_loop, daemon=True, name="wb-scheduler")
    t.start()
    return True


# 模块加载时装表。放在文件末尾 —— 此处所有 runner 函数都已定义。
# 不用装饰器自动注册：那会让「哪些任务支持」散落在文件各处，
# 而这张表要能被 `admin/workbuddy/__init__.py` 一眼读完。
_bootstrap_runners()
