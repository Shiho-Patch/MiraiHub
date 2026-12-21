"""星驰站点的三件奖励动作：签到 / 转盘 / 盲盒。

## 为什么合并成一个服务

站点把三件事拆成三个接口，但「今天还能不能做」都能从对应 GET 直接读到：

    GET  /user/checkin        → claimed_today / today / amount
    GET  /lottery             → available_tickets / daily_limit / draws_today
    GET  /lottery/blind-box   → available

所以自动化不需要猜、也不需要依赖本地日志：**先读状态，满足条件才 POST**，
服务端返回的 `CHECKIN_ALREADY_CLAIMED` / `LOTTERY_NO_TICKET` 是第二道幂等。

## 四个入口

| 入口 | 时机 | 调用 |
|---|---|---|
| 注册 / 登录 / 重登 | 登录流程落库后 | `after_login()`（同步签到，转盘/盲盒丢后台） |
| 服务启动 | `_init_after_database_ready()` 之后 | `start_startup_catchup()`（daemon，5 分钟去重） |
| 每 30 分钟 | `xingchi_rewards` 定时任务 | `run_all("schedule")` |
| 控制台手动 | 一键签到 / 一键兑奖 / 单号 | `run_account()` · `run_all("manual")` |

## 签到的「09:00 窗口」

用户口径：**每日 09:00 起 30 分钟窗口，每账号 ±10 分钟**。落地成：

* 每个账号的**到点时刻**由 `(account_id, 站点 today)` 确定性哈希决定，
  覆盖整个 50 分钟区间：`offset = uniform(0, 30) + uniform(-10, +10)`
  → 到点落在 **08:50 ~ 09:40**；
* 09:40 是窗口关闭时刻（之后不再有新的「到点」点）；
* **到点之后的第一轮**才签，未到点不签。

为什么是「到点之后的第一轮」而不是「09:40 前的某一轮」：调度每 30 分钟一跳，
而到点可以落在 09:40，那一跳只能是 10:00。如果卡死 09:40 之前，到点落在
(09:30, 09:40] 的账号（约 1/3）当天就永远等不到那一跳，会整天漏签。
晚一个调度周期；结果里用 `reason=window` / `reason=window_late` 区分，
迟到可以查出来，但不会漏一天。

确定性哈希而不是随机数：进程重启/多轮跑批时同一个账号在同一天永远落在
同一分钟，既不会抖动，也不会因为重启而换时刻。

## 例外（不受窗口限制）

1. 注册 / 登录 / 重登 / 服务启动 / 手动：这些是**用户动作或明确要求**，立即检查；
2. 余额 ≤ 50 且「今天的奖励日志里没有成功签到记录」：立即补签
   （`xingchi_reward_events` 是这条规则的权威日志）。

## 安全（P0）

本模块**不返回、不打印、不落库**任何 token：

* 事件表只有账号 id / 金额 / 错误码；
* `run_account()` 的结果里没有 `new_refresh` / `new_access` / `access_token` /
  `refresh_token` / `key`（回归测试见 `tests/test_xingchi_rewards_slice.py`）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone

from admin.db import SessionLocal
from admin.models import Account, XingchiRewardEvent, XingchiRewardState
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.services import accounts as xaccounts

logger = logging.getLogger("admin.platform.xingchi.rewards")

PLATFORM = xaccounts.PLATFORM

#: 站点按 +08 结算「今天」（`/user/checkin` 的 `today` 字段）。
SITE_TZ = timezone(timedelta(hours=8))

# ---- 每日签到窗口 -------------------------------------------------------
#: 窗口中心（站点时区）。
DAILY_WINDOW_HOUR = 9
#: 每账号的确定性抖动范围（分钟）：叠加在 0~30 分钟的槽位上，
#: 合起来覆盖 09:00-10 到 09:00+30+10，即到点 08:50 ~ 09:40。
DAILY_JITTER_MINUTES = 10
#: 窗口持续时长：09:00 起 30 分钟。09:40 之后不再有新的「到点」点。
DAILY_WINDOW_MINUTES = 30

# ---- 单轮上限（防异常循环）---------------------------------------------
MAX_DRAWS_PER_RUN = 20
MAX_BOXES_PER_RUN = 20

# ---- 并发 / 预算 --------------------------------------------------------
#: 同时跑几个账号。站点的管理面接口很轻，2 个并发足够，也不会触发限流。
RUN_CONCURRENCY = 2
#: 单轮时间预算（秒）。到点就停，剩下的留给下一轮（不追求一轮跑完）。
RUN_BUDGET_SECONDS = 600
#: 定时任务那一轮的预算。调度线程是同步执行任务的，压到 5 分钟，
#: 免得账号多时把整个调度循环卡住十分钟。
SCHEDULE_BUDGET_SECONDS = 300
#: `start_startup_catchup()` 的去重窗口（秒）。
STARTUP_DEDUPE_SECONDS = 300.0
#: 服务启动后延迟多久开始补跑（秒）：先让调度器/迁移把库折腾完。
STARTUP_DELAY_SECONDS = 8.0

# ---- 退避 --------------------------------------------------------------
#: `LOTTERY_BUSY` 之后这个账号多久不再碰转盘/盲盒（秒）。
BUSY_COOLDOWN_SECONDS = 300.0
#: 余额不高于这个值且今天没签到成功 → 立即补签（不看窗口）。
LOW_BALANCE_THRESHOLD = 50.0

#: 这些触发不受 09:00 窗口限制（用户动作 / 明确要求）。
IMMEDIATE_TRIGGERS = frozenset({
    "register", "login", "relogin", "startup", "manual", "checkin", "redeem",
})

#: 「今日已签到」的事件状态。
_CHECKIN_DONE_STATES = ("ok", "already")

# ---- 进程内状态（重启即失效，只用于节流/去重）---------------------------
_INFLIGHT: set[int] = set()
_INFLIGHT_LOCK = threading.Lock()
_BUSY_UNTIL: dict[int, float] = {}
_BUSY_LOCK = threading.Lock()
_STARTUP_LOCK = threading.Lock()
_STARTUP_STATE: dict = {"at": 0.0, "cancel": None, "thread": None}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _clamp(value, low: int, high: int) -> int:
    return max(int(low), min(int(high), _int(value)))


def _load_auth(acc: Account) -> dict:
    try:
        return json.loads(acc.auth_json or "{}")
    except Exception:  # noqa: BLE001 - 坏 JSON 当空凭证处理
        return {}


def _site_now() -> datetime:
    """站点时区（+08）的当前时间（naive）。

    单独抽一个函数是为了让测试能替换「现在」来验证 09:00 窗口，
    不用等真实时间。
    """
    return datetime.now(SITE_TZ).replace(tzinfo=None)


def _site_today(now: datetime | None = None) -> str:
    return (now or _site_now()).strftime("%Y-%m-%d")


def _now_utc() -> datetime:
    """库里统一存 UTC naive（与 `datetime.utcnow()` 同口径）。"""
    return datetime.utcnow()


def _inter_request_delay() -> float:
    """两次 POST 之间的最小间隔（秒）。

    抽奖/开盒是「真花钱」的接口，一口气连发 20 个很容易被站点当成脚本
    （`LOTTERY_BUSY`）。0.25 秒的间隔对 20 次来说只多 5 秒，但稳得多。
    环境变量可覆盖，测试里设 0 保持用例快。
    """
    raw = (os.environ.get("XINGCHI_REWARD_DELAY") or "").strip()
    if not raw:
        return 0.25
    try:
        return max(0.0, min(5.0, float(raw)))
    except ValueError:
        return 0.25


def _reset_runtime_state() -> None:
    """清空进程内的节流/去重状态（测试与「手动重置」用）。"""
    stop_startup_catchup()
    with _INFLIGHT_LOCK:
        _INFLIGHT.clear()
    with _BUSY_LOCK:
        _BUSY_UNTIL.clear()
    with _STARTUP_LOCK:
        _STARTUP_STATE["at"] = 0.0


def _acquire_slot(account_id: int) -> bool:
    """单号单飞：同一账号同时只允许一轮奖励检查。

    为什么需要：启动补跑、30 分钟定时、登录补跑、控制台手动可能在同一秒
    撞上同一个号。站点侧虽然幂等，但两次并发 POST 会互相把对方判成
    `ALREADY_CLAIMED` 并各写一条事件，日志看起来像「签了两次」。
    """
    with _INFLIGHT_LOCK:
        if account_id in _INFLIGHT:
            return False
        _INFLIGHT.add(account_id)
        return True


def _release_slot(account_id: int) -> None:
    with _INFLIGHT_LOCK:
        _INFLIGHT.discard(account_id)


def _mark_busy(account_id: int, seconds: float = BUSY_COOLDOWN_SECONDS) -> None:
    with _BUSY_LOCK:
        _BUSY_UNTIL[account_id] = time.monotonic() + max(1.0, float(seconds))


def _busy_remaining(account_id: int) -> float:
    with _BUSY_LOCK:
        until = _BUSY_UNTIL.get(account_id)
        if until is None:
            return 0.0
        left = until - time.monotonic()
        if left <= 0:
            _BUSY_UNTIL.pop(account_id, None)
            return 0.0
        return left


# ---------------------------------------------------------------------------
# 09:00 窗口
# ---------------------------------------------------------------------------
def _offset_minutes(account_id: int, day: str) -> int:
    """`(account_id, 站点 today)` → 相对 09:00 的确定性分钟偏移（-10 ~ +40）。

    按 lead 的口径拆成两段再相加：`uniform(0, 30) + uniform(-10, +10)`，
    合起来均匀覆盖整个 50 分钟区间（到点 08:50 ~ 09:40）。两段各自从同一个
    digests 的不同字节取，避免「先取模再加减」导致的边缘偏置。
    """
    seed = ("%s|%s" % (_int(account_id), str(day)[:10])).encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    slot = int.from_bytes(digest[:4], "big") % (DAILY_WINDOW_MINUTES + 1)      # 0..30
    jitter = int.from_bytes(digest[4:8], "big") % (DAILY_JITTER_MINUTES * 2 + 1)
    return slot + jitter - DAILY_JITTER_MINUTES                                # -10..40


def checkin_window(account_id: int, day: str) -> tuple[datetime, datetime]:
    """该账号当天的 `(到点时刻, 窗口关闭时刻)`（站点时区 naive）。

    到点 = 09:00 + offset（offset ∈ -10..+40）→ 08:50 ~ 09:40；
    窗口关闭 = 09:40（`09:00 + 30 分钟窗口 + 10 分钟`）。
    """
    try:
        base = datetime.strptime(str(day)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        base = _site_now().replace(hour=0, minute=0, second=0, microsecond=0)
    base = base.replace(hour=DAILY_WINDOW_HOUR, minute=0, second=0, microsecond=0)
    due = base + timedelta(minutes=_offset_minutes(account_id, day))
    end = base + timedelta(minutes=DAILY_WINDOW_MINUTES + DAILY_JITTER_MINUTES)
    return due, end


def checkin_eligible(account_id: int, day: str,
                     now: datetime | None = None) -> tuple[bool, str]:
    """到点没有？返回 `(可签, 原因)`，原因 ∈ `window` / `window_late` / `before_due`。

    「到点之后的第一轮」都算数：调度每 30 分钟一跳，到点落在 09:40 的账号
    只能等到 10:00 那一跳。宁可迟到一轮（`window_late` 会记进事件/日志），
    也不能因为整点错位漏掉一整天。
    """
    due, end = checkin_window(account_id, day)
    moment = now or _site_now()
    if moment < due:
        return False, "before_due"
    if moment <= end:
        return True, "window"
    return True, "window_late"


def _has_checkin_success(db, account_id: int, day: str) -> bool:
    """「今天的奖励日志里有没有成功签到记录」—— 余额 <50 补签规则的依据。"""
    try:
        return db.query(XingchiRewardEvent.id).filter(
            XingchiRewardEvent.account_id == _int(account_id),
            XingchiRewardEvent.day == str(day)[:10],
            XingchiRewardEvent.action == "checkin",
            XingchiRewardEvent.status.in_(_CHECKIN_DONE_STATES),
        ).first() is not None
    except Exception:  # noqa: BLE001 - 查日志失败按「没有」处理，宁可多读一次状态
        return False


def _today_checkin_amount(db, account_id: int, day: str) -> int:
    """今天已经领到的签到金额（`already` 分支用来保住「今日 +300」的展示）。"""
    try:
        rows = db.query(XingchiRewardEvent.amount).filter(
            XingchiRewardEvent.account_id == _int(account_id),
            XingchiRewardEvent.day == str(day)[:10],
            XingchiRewardEvent.action == "checkin",
            XingchiRewardEvent.status.in_(_CHECKIN_DONE_STATES),
        ).all()
        return max([_int(row[0]) for row in rows] or [0])
    except Exception:  # noqa: BLE001
        return 0


def _checkin_allowed(db, account_id: int, day: str, trigger: str,
                     balance: float | None, now: datetime) -> tuple[bool, str]:
    """这一轮该不该发签到 POST。返回 `(允许, 原因)`。"""
    if str(trigger or "").lower() in IMMEDIATE_TRIGGERS:
        return True, "trigger"
    ok, why = checkin_eligible(account_id, day, now)
    if ok:
        return True, why
    if balance is not None and balance <= LOW_BALANCE_THRESHOLD:
        if not _has_checkin_success(db, account_id, day):
            return True, "low_balance"
    return False, "outside_window"


# ---------------------------------------------------------------------------
# 上游客户端：access 优先 / 401-403 才刷新一次
# ---------------------------------------------------------------------------
class _RewardClient:
    """一个账号在一次奖励检查里的上游会话。

    职责只有三件：带上 access_token 发请求、遇到 401/403 在账号写锁内
    **刷新一次并立刻落库**、失败后不再连环重试（避免重试风暴）。
    """

    def __init__(self, db, acc: Account, *, access: str = "", refresh: str = "",
                 deadline_monotonic: float | None = None):
        info = _load_auth(acc)
        # 调用方显式给的优先：注册/登录刚抓到的 token 比库里那份更新。
        self.access = str(access or info.get("access_token") or "").strip()
        self.refresh = str(refresh or info.get("refresh_token") or "").strip()
        self._secrets = {value for name, value in info.items()
                         if str(name).lower() in pg.SECRET_FIELDS
                         and isinstance(value, str) and value}
        self._secrets.update(value for value in (access, refresh, self.access, self.refresh)
                             if isinstance(value, str) and value)
        self._db = db
        self._acc = acc
        self.deadline_monotonic = deadline_monotonic
        self.budget_exceeded = False
        self.refreshed = False
        self.need_login = not (self.access or self.refresh)
        self.credential_persist_failed = False
        #: 本轮读到的余额（`/auth/me` 或签到返回的 new_balance）
        self.balance: float | None = None
        #: 这个余额是不是**上游刚确认**的；DB 快照/本地加减出来的只是展示兜底，
        #: 不能拿去刷新 `balance_synced_at`（否则「刚同步」是假的）。
        self.balance_confirmed = False
        self.balance_read = False

    # -- 请求 ---------------------------------------------------------
    def reason(self, payload, status: int) -> str:
        """Error text may echo a bearer credential; scrub known values before storage."""
        # Scrub before truncation; truncating a long token first would leave
        # a credential prefix that no longer matches the original value.
        reason = _short_reason(payload, status, limit=None)
        for secret in sorted(self._secrets, key=len, reverse=True):
            reason = reason.replace(secret, "[redacted]")
        return reason[:200]

    def _request_timeout(self) -> float | None:
        if self.deadline_monotonic is None:
            return None
        remaining = self.deadline_monotonic - time.monotonic()
        if remaining <= 0:
            self.budget_exceeded = True
            return 0.0
        return min(45.0, max(0.05, remaining))

    def call(self, path: str, *, method: str = "GET",
             body: dict | None = None) -> tuple[int, dict]:
        if self.need_login and not self.access:
            return 0, {}
        timeout = self._request_timeout()
        if timeout == 0:
            return 0, {"reason": "budget_exceeded"}
        status, payload = self._http(path, method=method, body=body, timeout=timeout)
        if status in (401, 403):
            if self.refreshed or not self.refresh:
                self.need_login = True
                return status, payload
            if not self.refresh_access():
                self.need_login = True
                return status, payload
            timeout = self._request_timeout()
            if timeout == 0:
                return 0, {"reason": "budget_exceeded"}
            status, payload = self._http(path, method=method, body=body, timeout=timeout)
            if status in (401, 403):
                self.need_login = True
        return status, payload

    def _http(self, path: str, *, method: str, body: dict | None,
              timeout: float | None = None) -> tuple[int, dict]:
        try:
            kwargs = {"method": method, "token": self.access, "body": body}
            if timeout is not None:
                kwargs["timeout"] = timeout
            # 连接层抖动（status 0 = 请求没拿到响应）重试一次：批量签到几十个号
            # 连着打，尾部必然有一两个被 RST，不重试就会在界面上留一条
            # 「签到失败 HTTP 0」，而号的额度其实没领。
            status, payload = pg._req_with_retry(path, attempts=2, **kwargs)
            if status == 0:
                # 闸门跳过（限流 / 控制面熔断）不是失败：一次上游都没打。
                # 47 个号逐个记一条 info 会把它刷成「一直在请求」的假象。
                if pg._gate_skipped(payload):
                    logger.debug("星驰奖励请求被闸门跳过 account=%s path=%s reason=%s",
                                 getattr(self._acc, "id", "?"), path,
                                 pg._gate_skipped(payload))
                else:
                    logger.info("星驰奖励请求重试后仍失败 account=%s path=%s",
                                getattr(self._acc, "id", "?"), path)
            return status, payload
        except Exception as exc:  # noqa: BLE001 - 网络异常按 0 返回，绝不冒泡
            logger.warning("星驰奖励请求异常 account=%s path=%s：%s",
                           getattr(self._acc, "id", "?"), path, type(exc).__name__)
            return 0, {}

    # -- 刷新 ---------------------------------------------------------
    def ensure_access(self) -> bool:
        """没有 access 但有 refresh 时先换一次（冷启动/新号常见）。"""
        if self.access:
            return True
        if not self.refresh:
            self.need_login = True
            return False
        return self.refresh_access()

    def refresh_access(self) -> bool:
        """在账号锁内用 refresh_token 换 access，并**立刻**落库。

        `refresh_token` 是一次性的：换成功旧值立刻作废，所以必须在同一把
        锁里完成「换 + 落库」，否则并发的 checkin/保活会把新 token 覆盖掉。
        """
        if not self.refresh:
            self.need_login = True
            return False
        self.refreshed = True
        account_id = _int(getattr(self._acc, "id", 0))
        try:
            with xaccounts.account_lock(account_id):
                # 锁内重读：等锁期间别的路径可能已经轮换过 refresh_token。
                # 手里那份旧 RT 打上游只会 401，然后被误判成 need_login。
                fresh = xaccounts._fresh(self._db, self._acc)
                current = str(_load_auth(fresh).get("refresh_token") or "").strip()
                if current:
                    self.refresh = current
                status, payload = self._refresh_call(self.refresh)
                data = (payload.get("data") or {}) if isinstance(payload, dict) else {}
                access = str(data.get("access_token") or "").strip()
                refresh = str(data.get("refresh_token") or "").strip() or self.refresh
                if status != 200 or payload.get("code") != 0 or not access:
                    self.need_login = True
                    return False
                self._secrets.update(value for value in (access, refresh) if value)
                # The upstream has invalidated the old refresh token. Retry the
                # local write once after rollback, but never report a durable
                # refresh if both commits fail.
                try:
                    _merge_auth(self._db, self._acc, access=access, refresh=refresh,
                                strict=True)
                except _CredentialPersistenceError:
                    _merge_auth(self._db, self._acc, access=access, refresh=refresh,
                                strict=True)
                self.access = access
                self.refresh = refresh
                return True
        except _CredentialPersistenceError:
            self.need_login = True
            self.credential_persist_failed = True
            logger.error("星驰奖励续期凭据未能持久化 account=%s", account_id)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("星驰奖励刷新失败 account=%s：%s", account_id,
                           type(exc).__name__)
            self.need_login = True
            return False

    def _refresh_call(self, refresh_token: str) -> tuple[int, dict]:
        """刷新请求**不带** Authorization：站点靠 body 里的 refresh_token 认人。"""
        try:
            timeout = self._request_timeout()
            if timeout == 0:
                return 0, {"reason": "budget_exceeded"}
            return pg._req("/api/v1/auth/refresh", method="POST",
                           body={"refresh_token": refresh_token},
                           **({"timeout": timeout} if timeout is not None else {}))
        except Exception as exc:  # noqa: BLE001
            logger.warning("星驰奖励刷新请求异常 account=%s：%s",
                           getattr(self._acc, "id", "?"), type(exc).__name__)
            return 0, {}

    # -- 余额 ---------------------------------------------------------
    def read_balance(self, *, force: bool = False) -> float | None:
        """读一次余额（`/auth/me`）。同一个会话默认只读一次。

        `force=True` 用于「抽奖/开盒之后」：奖品可能已经加了余额，必须重新
        读一遍，否则返回值、落库值和**余额优先选号的排序键**都是抽奖前的旧值。
        """
        if self.balance_read and not force:
            return self.balance
        self.balance_read = True
        status, payload = self.call("/api/v1/auth/me?timezone=Asia%2FShanghai")
        if status == 200 and isinstance(payload, dict) and payload.get("code") == 0:
            data = payload.get("data") or {}
            try:
                self.balance = float(data.get("balance"))
                self.balance_confirmed = True
            except (TypeError, ValueError):
                self.balance = None
                self.balance_confirmed = False
        return self.balance


# ---------------------------------------------------------------------------
# 落库
# ---------------------------------------------------------------------------
class _CredentialPersistenceError(RuntimeError):
    """A rotated one-time credential could not be durably stored."""


def _merge_auth(db, acc: Account, *, access: str | None = None,
                refresh: str | None = None, balance: float | None = None,
                balance_confirmed: bool = False, strict: bool = False):
    """把本轮**真正拿到**的字段合并回 `auth_json`（写锁 + `_fresh`）。

    绝不做整列覆盖：只改本次确实拿到的键，其余保持库里现值。这样即使
    期间别的线程刚轮换了 token，也不会被调用方手里的旧快照写回去。

    `balance_confirmed=False` 表示这个余额只是 DB/本地推算的兜底值：可以
    更新展示用的 balance 列，但**不能**刷新 `balance_synced_at` —— 否则
    排查时会误以为「刚刚从上游同步过」。
    """
    try:
        with xaccounts.account_lock(_int(getattr(acc, "id", 0))):
            fresh = xaccounts._fresh(db, acc)
            info = _load_auth(fresh)
            changed = False
            rotated = False
            if refresh and str(info.get("refresh_token") or "") != str(refresh):
                info["refresh_token"] = str(refresh)
                changed = rotated = True
            if access and str(info.get("access_token") or "") != str(access):
                info["access_token"] = str(access)
                changed = rotated = True
            if rotated:
                # 时间戳：毫秒，与凭证同步路径同一语义，靠它判断谁更新
                info["token_updated_at"] = int(time.time() * 1000)
            if balance is not None:
                info["balance"] = balance
                fresh.balance_remain = int(round(float(balance)))
                fresh.balance_total = fresh.balance_remain
                # 只有上游确认过才刷新同步时间；DB 快照/本地推算不算。
                if balance_confirmed:
                    fresh.balance_synced_at = _now_utc()
                changed = True
            if not changed:
                return fresh, info
            fresh.auth_json = json.dumps(info, ensure_ascii=False)
            db.add(fresh)
            db.commit()
            return fresh, info
    except Exception as exc:  # noqa: BLE001 - 写回失败不能把整轮奖励判死
        logger.warning("星驰奖励写回失败 account=%s：%s",
                       getattr(acc, "id", "?"), type(exc).__name__)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        if strict:
            # Do not include database exception text; it may include bound
            # parameters or credential-bearing driver diagnostics.
            raise _CredentialPersistenceError("rotated credential persistence failed") from exc
        return acc, _load_auth(acc)


def record_checkin(db, account_id: int, *, amount: int = 0, balance=None,
                   status: str = "ok") -> None:
    """把「绕开本模块的签到」补记进状态表与流水表。

    批量建号走的是 `platform_gateway.provision_fast`（纯 HTTP 直连），不经过
    `run_account`，所以 `xingchi_reward_state` / `xingchi_reward_events` 里
    什么都没有。而账号池的「签到状态」正好读这两张表 —— 于是额度已经到账
    （balance=300），界面却一直显示「未签到」，重启后要等下一轮签到调度才恢复。
    """
    day = _site_today()
    fields: dict = {"day": day, "checkin_status": status,
                    "checkin_amount": _int(amount)}
    if balance is not None:
        fields["balance"] = _int(balance)
    _save_state(db, account_id, fields)
    _save_events(db, account_id, day,
                 [{"action": "checkin", "status": status, "amount": _int(amount)}])


def _save_state(db, account_id: int, fields: dict) -> None:
    """写奖励状态快照（一行，按账号 upsert）。"""
    try:
        row = db.get(XingchiRewardState, _int(account_id))
        if row is None:
            row = XingchiRewardState(account_id=_int(account_id))
            db.add(row)
        for key, value in fields.items():
            if value is not None and hasattr(row, key):
                setattr(row, key, value)
        row.updated_at = _now_utc()
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 展示用状态，失败不影响奖励本身
        logger.warning("星驰奖励状态落库失败 account=%s：%s",
                       account_id, type(exc).__name__)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def _save_events(db, account_id: int, day: str, events: list[dict]) -> int:
    """写动作流水。`events` 里只有账号 id / 金额 / 错误码，没有凭证。"""
    if not events:
        return 0
    try:
        created = _now_utc()
        for event in events:
            index = event.get("prize_index")
            db.add(XingchiRewardEvent(
                account_id=_int(account_id),
                day=str(day)[:10],
                action=str(event.get("action") or "")[:16],
                status=str(event.get("status") or "")[:16],
                amount=_int(event.get("amount")),
                prize_kind=str(event.get("prize_kind") or "")[:16],
                prize_index=-1 if index is None else _int(index, -1),
                reason=str(event.get("reason") or "")[:200],
                created_at=created,
            ))
        db.commit()
        return len(events)
    except Exception as exc:  # noqa: BLE001
        logger.warning("星驰奖励事件落库失败 account=%s：%s",
                       account_id, type(exc).__name__)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return 0


# ---------------------------------------------------------------------------
# 单号主流程
# ---------------------------------------------------------------------------
def run_account(account_id, trigger: str, *, access_token: str = "",
                refresh_token: str = "", checkin_only: bool = False,
                max_draws: int = MAX_DRAWS_PER_RUN,
                max_boxes: int = MAX_BOXES_PER_RUN,
                checkin: bool = True, draw: bool = True, box: bool = True,
                deadline_monotonic: float | None = None) -> dict:
    """跑一个账号的奖励检查（签到 → 转盘 → 盲盒）。

    Args:
        account_id: `accounts.id`
        trigger: register / login / relogin / startup / schedule / manual /
            checkin / redeem。前 6 个（注册、登录、重登、启动、手动、一键签到）
            属于「用户动作或明确要求」，不受 09:00 窗口限制；`schedule` 才走窗口。
        access_token: 调用方手里的最新 access（**优先于库里的**）。
        refresh_token: 同上；没有 access 时用它换一个。
        checkin_only: 只签到、不碰转盘/盲盒（一键签到用）。
        max_draws / max_boxes: 本轮最多各做几次（上限 20，防异常循环）。
        checkin / draw / box: 细粒度开关（一键兑奖时 `checkin=False`）。

    Returns:
        一个**不含任何凭证**的结果字典，见 `_empty_result()` 的键。
    """
    try:
        aid = int(account_id)
    except (TypeError, ValueError):
        return {"account_id": account_id, "ok": False, "trigger": trigger,
                "error": "account_id 无效"}

    if checkin_only:
        draw = box = False
    draws = _clamp(max_draws, 0, MAX_DRAWS_PER_RUN)
    boxes = _clamp(max_boxes, 0, MAX_BOXES_PER_RUN)

    if not _acquire_slot(aid):
        busy = _empty_result(aid, trigger)
        busy.update({
            "skipped": "busy",
            "ok": False,
            "reason": "busy",
            "error": "该账号已有一轮奖励检查在跑",
            "summary": "该账号已有一轮奖励检查在跑",
            "checkin": {"status": "skipped", "amount": 0, "reason": "busy"},
        })
        return busy

    db = None
    try:
        db = SessionLocal()
        return _run_account(db, aid, trigger, access_token=access_token,
                            refresh_token=refresh_token, checkin=checkin,
                            draw=draw, box=box, max_draws=draws, max_boxes=boxes,
                            refresh_counts=not checkin_only,
                            deadline_monotonic=deadline_monotonic)
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能冒出后台线程
        logger.warning("星驰奖励检查异常 account=%s trigger=%s：%s",
                       aid, trigger, type(exc).__name__)
        result = _empty_result(aid, trigger)
        result.update({"ok": False, "error": "奖励检查异常：%s" % type(exc).__name__})
        if db is not None:
            try:
                _save_state(db, aid, {"last_run_at": _now_utc(),
                                      "last_error": result["error"][:300]})
            except Exception:  # noqa: BLE001
                pass
        return result
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
        _release_slot(aid)


def _empty_result(account_id: int, trigger: str) -> dict:
    """单号结果的**固定骨架**（键永远齐全，UI 不用判空）。

    键的语义（也是给控制台的契约）：

        ok            本轮有没有硬错误
        skipped       busy / need_login（非错误提示）
        checkin       {status, amount, reason}
        drawn         抽了几次（int）
        boxes         开了几个（int，`boxes_opened` 是它的兼容别名）
        draw_items    逐次抽奖明细 [{status, kind, amount, index}]
        box_items     逐次开盒明细 [{status, kind, amount, index}]
        prizes        合并后的奖品摘要 [{action, kind, amount}]
        errors        硬错误列表（每项一句话，**不含 token**）
        summary       一行中文摘要（"签到 +300 · 转盘 2 次 · 宝箱 1 个"）
    """
    return {
        "account_id": account_id,
        "email": "",
        "trigger": trigger,
        "day": _site_today(),
        "ok": True,
        "skipped": "",
        "error": "",
        "checkin": {"status": "skipped", "amount": 0, "reason": ""},
        "draw_items": [],
        "box_items": [],
        "drawn": 0,
        "boxes": 0,
        "boxes_opened": 0,   # 兼容别名（= boxes）
        "prizes": [],
        "errors": [],
        "summary": "",
        "tickets_available": 0,
        "tickets_used": 0,
        "boxes_available": 0,
        "balance": None,
    }


def _summary_line(checkin_status: str, amount: int, drawn: int, boxes: int) -> str:
    """一行中文摘要（控制台行内/日志直接用，不含凭证）。"""
    parts: list[str] = []
    label = {
        "ok": "签到 +%d" % _int(amount),
        "already": "今日已签",
        "need_login": "需重新登录",
        "outside_window": "未到签到时间",
        "disabled": "站点未开启签到",
        "failed": "签到失败",
        "skipped": "",
    }.get(str(checkin_status or ""), "")
    if label:
        parts.append(label)
    if drawn:
        parts.append("转盘 %d 次" % _int(drawn))
    if boxes:
        parts.append("宝箱 %d 个" % _int(boxes))
    return " · ".join(parts) if parts else "无可做的奖励动作"


def _run_account(db, account_id: int, trigger: str, *, access_token: str,
                 refresh_token: str, checkin: bool, draw: bool, box: bool,
                 max_draws: int, max_boxes: int,
                 refresh_counts: bool = True,
                 deadline_monotonic: float | None = None) -> dict:
    started = time.monotonic()
    result = _empty_result(account_id, trigger)

    acc = db.get(Account, account_id)
    if acc is None or str(acc.platform or "") != PLATFORM:
        result.update({"ok": False, "missing": True, "error": "账号不存在"})
        return result

    info = _load_auth(acc)
    result["email"] = acc.uid or ""
    now_site = _site_now()
    day = _site_today(now_site)
    result["day"] = day

    events: list[dict] = []
    errors: list[str] = []
    checkin_status = "skipped"
    checkin_reason = ""
    checkin_amount = 0
    tickets_available = None
    tickets_used = None
    boxes_available = None
    boxes_used = None

    client = _RewardClient(db, acc, access=access_token, refresh=refresh_token,
                           deadline_monotonic=deadline_monotonic)
    cached_balance = _cached_balance(info, acc)
    # **不要**把 DB 快照预填进 client.balance：_do_checkin 只有看到 None 才会
    # 调 /auth/me。预填会让「余额<50 补签」永远拿旧快照判断（红队 P1-1）。
    # cached_balance 只在最后读不到实时余额时做展示兜底。

    if not client.ensure_access():
        if client.budget_exceeded:
            checkin_status = "skipped"
            checkin_reason = "budget_exceeded"
            result["skipped"] = "budget_exceeded"
            events.append({"action": "checkin", "status": "skipped",
                           "reason": "budget_exceeded"})
        else:
            checkin_status = "need_login"
            checkin_reason = "need_login"
            result["skipped"] = "need_login"
        if client.budget_exceeded:
            pass
        elif client.credential_persist_failed:
            checkin_reason = "credential_persist_failed"
            result["credential_persist_failed"] = True
            errors.append("续期凭据未能保存，请检查本地数据库并重新登录")
        elif not client.budget_exceeded:
            errors.append("缺少登录凭据，需要重新登录")
        if not client.budget_exceeded:
            events.append({"action": "checkin", "status": "skipped",
                           "reason": checkin_reason})
    else:
        # ---- 1) 签到 ---------------------------------------------------
        if checkin:
            checkin_status, checkin_amount, checkin_reason = _do_checkin(
                db, client, acc, account_id, trigger, now_site, result, events)
            if checkin_status == "failed":
                errors.append("签到失败：%s" % checkin_reason)
            # 站点按 +08 结算，跨天时以站点 `today` 为准
            day = result["day"]

        # ---- 2) 转盘 ---------------------------------------------------
        if draw and not client.budget_exceeded:
            tickets_available, tickets_used = _do_draws(
                client, account_id, max_draws, result, events, errors)
        elif refresh_counts and not client.budget_exceeded:
            # 只兑奖不签到 / 单边兑奖时顺手把「本周已用」刷一下用于展示。
            # `checkin_only`（一键签到）**不读**这两个接口 —— 签到按钮就该只读签到。
            status, payload = client.call("/api/v1/lottery")
            if not client.budget_exceeded:
                tickets_available, tickets_used = _observed_counts(
                    status, payload, "available_tickets", "used_tickets")

        # ---- 3) 盲盒 ---------------------------------------------------
        if box and not client.budget_exceeded:
            boxes_available, boxes_used = _do_boxes(
                client, account_id, max_boxes, result, events, errors)
        elif refresh_counts and not client.budget_exceeded:
            status, payload = client.call("/api/v1/lottery/blind-box")
            if not client.budget_exceeded:
                boxes_available, boxes_used = _observed_counts(
                    status, payload, "available", "used")

        if client.need_login:
            result["skipped"] = "need_login"
            if checkin_status in ("skipped", "failed"):
                checkin_status = "need_login"
            if client.credential_persist_failed:
                result["credential_persist_failed"] = True
                checkin_reason = "credential_persist_failed"
                errors.append("续期凭据未能保存，请检查本地数据库并重新登录")
            elif not errors:
                errors.append("登录凭据已失效，需要重新登录")

    # ---- 4) 余额 -------------------------------------------------------
    draw_items = result.get("draw_items") or []
    box_items = result.get("box_items") or []
    # 抽奖/开盒可能刚加了余额；签到成功但上游没回 new_balance 时也只是本地
    # 推算。这两种情况都必须重新读一次 /auth/me，否则回执、落库和
    # 「余额优先选号」的排序键全是旧值（红队 P1-2）。
    if (not client.budget_exceeded and (client.balance is None or draw_items or box_items
            or (checkin_status == "ok" and not client.balance_confirmed))):
        live = client.read_balance(force=True)
        if live is not None:
            client.balance = live
    balance = client.balance
    if balance is None:
        balance = cached_balance
    result["balance"] = balance

    # ---- 5) 落库 -------------------------------------------------------
    # 只合并「余额」：token 在刷新时已经即时落库，这里再写一遍只会在并发下
    # 把别人刚轮换的新 token 覆盖回旧值。只有上游确认过的余额才刷新
    # balance_synced_at；DB 快照兜底不能伪装成「刚同步」。
    # A successful upstream refresh consumes the old one-time refresh token. If
    # persisting the rotated credential failed, do not let this later balance
    # write throw away the structured failure result (or retry a stale account
    # snapshot while the database is still unhealthy).
    if balance is not None and not client.credential_persist_failed:
        _merge_auth(db, acc, balance=balance,
                    balance_confirmed=client.balance_confirmed)

    result["checkin"] = {"status": checkin_status,
                         "amount": _int(checkin_amount),
                         "reason": checkin_reason}
    result["tickets_available"] = _int(tickets_available)
    result["tickets_used"] = _int(tickets_used)
    result["boxes_available"] = _int(boxes_available)
    result["drawn"] = len([d for d in draw_items if d.get("status") == "ok"])
    result["boxes"] = len([b for b in box_items if b.get("status") == "ok"])
    result["boxes_opened"] = result["boxes"]
    result["prizes"] = (
        [{"action": "draw", "kind": d.get("kind") or "",
          "amount": _int(d.get("amount"))} for d in draw_items]
        + [{"action": "box", "kind": b.get("kind") or "",
            "amount": _int(b.get("amount"))} for b in box_items])
    if client.budget_exceeded:
        result["skipped"] = "budget_exceeded"
    result["errors"] = list(errors)
    result["ok"] = not errors
    result["error"] = "；".join(errors[:3])
    result["summary"] = _summary_line(checkin_status, checkin_amount,
                                      result["drawn"], result["boxes"])

    _save_state(db, account_id, {
        # 兑奖（checkin=False）不能覆盖当天的签到状态：否则一键兑奖后
        # `reward_status` 会把 claimed_today 读成 false，界面变“未签”。
        **({"day": day,
            "checkin_status": checkin_status[:16],
            "checkin_amount": _int(checkin_amount)} if checkin else {}),
        **({"tickets_available": tickets_available,
            "tickets_used": tickets_used}
           if tickets_available is not None and tickets_used is not None else {}),
        **({"boxes_available": boxes_available,
            "boxes_opened": boxes_used}
           if boxes_available is not None and boxes_used is not None else {}),
        "last_run_at": _now_utc(),
        "last_error": ("；".join(errors[:2]))[:300] if errors else "",
    })
    _save_events(db, account_id, day, events)

    logger.info("星驰奖励 account=%s trigger=%s 签到=%s 抽=%s 开=%s 余额=%s",
                account_id, trigger, checkin_status, result["drawn"],
                result["boxes"], balance)
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


def _cached_balance(info: dict, acc: Account) -> float | None:
    """库里的余额快照（`auth_json.balance` 是浮点真值，`balance_remain` 是整数兜底）。"""
    raw = info.get("balance")
    if raw is None:
        raw = getattr(acc, "balance_remain", None)
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 三个动作
# ---------------------------------------------------------------------------
def _do_checkin(db, client: _RewardClient, acc: Account, account_id: int,
                trigger: str, now_site: datetime, result: dict,
                events: list[dict]) -> tuple[str, int, str]:
    """签到：先 GET 状态，未签才 POST。返回 `(状态, 金额, 原因)`。"""
    status, payload = client.call("/api/v1/user/checkin")
    data = (payload.get("data") or {}) if isinstance(payload, dict) else {}
    if client.budget_exceeded:
        events.append({"action": "checkin", "status": "skipped",
                       "reason": "budget_exceeded"})
        return "skipped", 0, "budget_exceeded"
    if status != 200 or payload.get("code") != 0 or not isinstance(data, dict):
        events.append({"action": "checkin", "status": "failed",
                       "reason": client.reason(payload, status)})
        return "failed", 0, client.reason(payload, status)

    site_today = str(data.get("today") or "").strip()
    if site_today and site_today != result["day"]:
        result["day"] = site_today[:10]
    day = result["day"]

    if data.get("enabled") is False:
        events.append({"action": "checkin", "status": "skipped", "reason": "disabled"})
        return "disabled", 0, "disabled"

    if data.get("claimed_today"):
        amount = _today_checkin_amount(db, account_id, day)
        events.append({"action": "checkin", "status": "already", "amount": amount,
                       "reason": "claimed_today"})
        return "already", amount, "claimed_today"

    balance = client.balance
    if balance is None:
        # 窗口外要不要补签取决于余额，这时候才多花一次 /auth/me
        balance = client.read_balance()
        if balance is None:
            balance = _cached_balance(_load_auth(acc), acc)

    if client.budget_exceeded:
        events.append({"action": "checkin", "status": "skipped",
                       "reason": "budget_exceeded"})
        return "skipped", 0, "budget_exceeded"

    allowed, why = _checkin_allowed(db, account_id, day, trigger, balance, now_site)
    if not allowed:
        return "outside_window", 0, "outside_window"

    status2, res2 = client.call("/api/v1/user/checkin", method="POST")
    if client.budget_exceeded:
        events.append({"action": "checkin", "status": "skipped",
                       "reason": "budget_exceeded"})
        return "skipped", 0, "budget_exceeded"
    body = (res2.get("data") or {}) if isinstance(res2, dict) else {}
    if status2 == 200 and res2.get("code") == 0 and isinstance(body, dict):
        amount = _int(body.get("amount") or body.get("today_amount"))
        if amount <= 0:
            # 少数情况只回 status，金额从状态里补
            inner = body.get("status") if isinstance(body.get("status"), dict) else {}
            amount = _int(inner.get("amount"))
        fresh_balance = body.get("new_balance")
        if fresh_balance is None:
            inner = body.get("status") if isinstance(body.get("status"), dict) else {}
            fresh_balance = inner.get("new_balance")
        if fresh_balance is not None:
            try:
                client.balance = float(fresh_balance)
                client.balance_confirmed = True
            except (TypeError, ValueError):
                pass
        if client.balance is None and balance is not None:
            # 本地推算值：可以展示，但不能当成「上游刚同步」。
            client.balance = balance + amount
        events.append({"action": "checkin", "status": "ok", "amount": amount,
                       "reason": why})
        return "ok", amount, why

    reason = client.reason(res2, status2)
    if str(res2.get("reason") or "").upper() == "CHECKIN_ALREADY_CLAIMED" or \
            "ALREADY" in reason.upper():
        amount = _today_checkin_amount(db, account_id, day)
        events.append({"action": "checkin", "status": "already", "amount": amount,
                       "reason": "already_claimed"})
        return "already", amount, "already_claimed"
    events.append({"action": "checkin", "status": "failed", "reason": reason})
    return "failed", 0, reason


def _observed_counts(status: int, payload, available_key: str,
                     used_key: str) -> tuple[int | None, int | None]:
    """只有成功响应里的完整计数组才是快照；缺失/无效不能默认为 0。"""
    data = payload.get("data") if isinstance(payload, dict) else None
    if status == 200 and isinstance(data, dict) and payload.get("code") == 0:
        try:
            return int(data[available_key]), int(data[used_key])
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    return None, None


def _do_draws(client: _RewardClient, account_id: int, max_draws: int,
              result: dict, events: list[dict],
              errors: list[str]) -> tuple[int | None, int | None]:
    """转盘：返回 `(可用, 本周已用)`；未成功观察时两项均为 None。"""
    available = None
    used = None
    if _busy_remaining(account_id) > 0:
        result["skipped"] = "busy_backoff"
        return available, used

    status, payload = client.call("/api/v1/lottery")
    if client.budget_exceeded:
        result["skipped"] = "budget_exceeded"
        events.append({"action": "draw", "status": "skipped",
                       "reason": "budget_exceeded"})
        return available, used
    data = (payload.get("data") or {}) if isinstance(payload, dict) else {}
    available, used = _observed_counts(status, payload, "available_tickets", "used_tickets")
    if available is None:
        reason = client.reason(payload, status)
        errors.append("读取转盘状态失败：%s" % reason)
        events.append({"action": "draw", "status": "failed", "reason": reason})
        return available, used

    daily_limit = _int(data.get("daily_limit"))
    draws_today = _int(data.get("draws_today"))
    budget = available
    if daily_limit > 0:
        remaining_today = data.get("remaining_today")
        if remaining_today is None:
            remaining_today = max(0, daily_limit - draws_today)
        budget = min(budget, _int(remaining_today))
        if budget <= 0:
            events.append({"action": "draw", "status": "daily_limit",
                           "reason": "daily_limit=%d draws_today=%d"
                                     % (daily_limit, draws_today)})
            result["tickets_available"] = available
            return available, used
    budget = _clamp(min(budget, max_draws), 0, MAX_DRAWS_PER_RUN)
    for _ in range(budget):
        status2, res2 = client.call("/api/v1/lottery/draw", method="POST")
        if client.budget_exceeded:
            result["skipped"] = "budget_exceeded"
            events.append({"action": "draw", "status": "skipped",
                           "reason": "budget_exceeded"})
            break
        body = (res2.get("data") or {}) if isinstance(res2, dict) else {}
        if status2 == 200 and res2.get("code") == 0 and isinstance(body, dict):
            kind = str(body.get("prize_kind") or "")
            amount = _int(body.get("prize_amount"))
            index = body.get("prize_index")
            item = {"status": "ok", "kind": kind, "amount": amount,
                    "index": -1 if index is None else _int(index, -1)}
            result["draw_items"].append(item)
            events.append({"action": "draw", "status": "ok", "amount": amount,
                           "prize_kind": kind, "prize_index": item["index"],
                           "reason": ""})
            used += 1
            available = _int(body.get("available_tickets"), available - 1)
            if available <= 0:
                break
            delay = _inter_request_delay()
            if delay:
                getattr(client, "wait_between_requests", time.sleep)(delay)
            continue

        reason = client.reason(res2, status2)
        upper = reason.upper()
        if "BUSY" in upper:
            action = "busy"
            _mark_busy(account_id)
        elif "NO_TICKET" in upper or "NO_TICKETS" in upper:
            action = "no_ticket"
        elif "DAILY_LIMIT" in upper:
            action = "daily_limit"
        else:
            action = "failed"
            errors.append("抽奖失败：%s" % reason)
        events.append({"action": "draw", "status": action, "reason": reason})
        break

    result["tickets_available"] = available
    return available, used


def _do_boxes(client: _RewardClient, account_id: int, max_boxes: int,
              result: dict, events: list[dict],
              errors: list[str]) -> tuple[int | None, int | None]:
    """盲盒：返回 `(可用, 本周已开)`；未成功观察时两项均为 None。"""
    available = None
    used = None
    if _busy_remaining(account_id) > 0:
        result["skipped"] = "busy_backoff"
        return available, used

    status, payload = client.call("/api/v1/lottery/blind-box")
    if client.budget_exceeded:
        result["skipped"] = "budget_exceeded"
        events.append({"action": "box", "status": "skipped",
                       "reason": "budget_exceeded"})
        return available, used
    available, used = _observed_counts(status, payload, "available", "used")
    if available is None:
        reason = client.reason(payload, status)
        errors.append("读取盲盒状态失败：%s" % reason)
        events.append({"action": "box", "status": "failed", "reason": reason})
        return available, used

    opens = _clamp(min(available, max_boxes), 0, MAX_BOXES_PER_RUN)
    if opens <= 0:
        result["boxes_available"] = available
        return available, used

    for _ in range(opens):
        status2, res2 = client.call("/api/v1/lottery/blind-box/open", method="POST")
        if client.budget_exceeded:
            result["skipped"] = "budget_exceeded"
            events.append({"action": "box", "status": "skipped",
                           "reason": "budget_exceeded"})
            break
        body = (res2.get("data") or {}) if isinstance(res2, dict) else {}
        if status2 == 200 and res2.get("code") == 0 and isinstance(body, dict):
            kind = str(body.get("prize_kind") or "")
            amount = _int(body.get("prize_amount"))
            index = body.get("prize_index")
            item = {"status": "ok", "kind": kind, "amount": amount,
                    "index": -1 if index is None else _int(index, -1)}
            result["box_items"].append(item)
            events.append({"action": "box", "status": "ok", "amount": amount,
                           "prize_kind": kind, "prize_index": item["index"],
                           "reason": ""})
            used += 1
            available = _int(body.get("available"), available - 1)
            if available <= 0:
                break
            delay = _inter_request_delay()
            if delay:
                time.sleep(delay)
            continue

        reason = client.reason(res2, status2)
        upper = reason.upper()
        if "BUSY" in upper:
            action = "busy"
            _mark_busy(account_id)
        elif "NO_CHANCE" in upper or "NO_BOX" in upper:
            action = "no_chance"
        else:
            action = "failed"
            errors.append("开盲盒失败：%s" % reason)
        events.append({"action": "box", "status": action, "reason": reason})
        break

    result["boxes_available"] = available
    return available, used


def _short_reason(payload, status: int, *, limit: int | None = 200) -> str:
    """从响应里抽一句可读原因（错误码优先），截断到 200 字。"""
    if isinstance(payload, dict):
        for key in ("reason", "message", "error", "detail"):
            value = payload.get(key)
            if value:
                return str(value)[:limit]
    return "http_%s" % status


# ---------------------------------------------------------------------------
# 全量跑批
# ---------------------------------------------------------------------------
class _TargetIdsError(RuntimeError):
    """账号列表读取失败；不能把未知目标集伪装成成功的空集。"""


def _gate_paused() -> dict | None:
    """站点闸门当前是否生效（限流退避 / 控制面熔断）。返回 `{reason, retry_after}`。

    抽成模块级函数是为了能在测试里 monkeypatch 掉，不必真去打上游。
    """
    from admin.platform.xingchi.services import site_gate
    try:
        return site_gate.paused()
    except Exception:  # noqa: BLE001 - 闸门自身故障不能挡住正常跑批
        return None


def run_all(trigger: str = "schedule", *, account_ids=None, checkin_only: bool = False,
            checkin: bool = True, draw: bool = True, box: bool = True,
            max_draws: int = MAX_DRAWS_PER_RUN, max_boxes: int = MAX_BOXES_PER_RUN,
            budget_seconds: float | None = None, on_item=None,
            cancelled=None, concurrency: int = RUN_CONCURRENCY) -> dict:
    """所有 active 账号跑一轮奖励（并发 2，单轮有时间预算）。

    `on_item(result)` 用于把逐号结果实时推给控制台 job（进度条）。
    预算到点就返回，没启动的账号放进 `deferred`，仍在运行的账号记入
    `in_progress` —— **不追求一轮跑完**，这样单个慢账号不会把整轮拖死。

    ## 闸门命中就整轮退出（2026-12-09）

    之前只有 `_req` 里的逐请求闸门：熔断期间请求确实没发出去，但循环还是
    把 47 个账号挨个走了一遍（每个 2 次尝试 + 0.6s 退避 + 2 条日志），
    日志看起来就是「一直在请求」。现在每取一个账号前先问一次闸门，
    命中就停，剩下的塞进 `deferred` 等下一轮。

    ## `cancelled`：排空时能立刻停手

    服务重启会先把数据面封掉、再等 job 租约归零，然后才换代。启动补跑如果
    不肯中途退出，这 47 个号就会把「排空」拖成两分钟 —— 这两分钟里所有
    `/v1/*` 都是 503（2026-12-09 14:22 那次现场）。传 `cancelled` 进来后，
    每取一个账号前问一次，命中就当场收手，drain 最多多等一个账号。
    """
    started = time.monotonic()
    budget = RUN_BUDGET_SECONDS if budget_seconds is None else max(1.0, float(budget_seconds))
    workers = max(1, min(4, _int(concurrency, RUN_CONCURRENCY) or RUN_CONCURRENCY))

    try:
        ids = _target_ids(account_ids)
    except _TargetIdsError:
        logger.error("星驰奖励账号列表读取失败，跳过本轮 trigger=%s", trigger)
        return {
            "ok": False,
            "total": 0,
            "trigger": trigger,
            "drawn": 0,
            "boxes": 0,
            "checkin_ok": 0,
            "already": 0,
            "need_login": 0,
            "deferred": [],
            "in_progress": [],
            "results": [],
            "error": "account_list_failed",
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    results: list[dict] = []
    deferred: list[int] = []
    in_progress: list[int] = []

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="xingchi-reward")
    pending: dict = {}
    remaining = list(ids)
    timed_out = False
    #: 闸门（限流/熔断）命中时的 `{reason, retry_after}`；非空表示本轮提前收手
    paused: dict | None = None
    #: 排空/取消请求是否把本轮打断了
    aborted = False
    try:
        while remaining or pending:
            while remaining and len(pending) < workers:
                if cancelled is not None and cancelled():
                    aborted = True
                    break
                # 熔断窗口里再提交账号毫无意义：请求会被本地闸门拦下，
                # 只剩下「47 个号挨个走一遍 + 打日志」的副作用。
                gate = _gate_paused()
                if gate:
                    paused = gate
                    break
                if time.monotonic() - started >= budget:
                    timed_out = True
                    break
                aid = remaining.pop(0)
                pending[pool.submit(
                    run_account, aid, trigger, checkin_only=checkin_only,
                    checkin=checkin, draw=draw, box=box,
                    max_draws=max_draws, max_boxes=max_boxes,
                    deadline_monotonic=started + budget)] = aid
            if timed_out or paused or aborted or not pending:
                break
            left = budget - (time.monotonic() - started)
            if left <= 0:
                timed_out = True
                break
            done, _pending = wait(list(pending), timeout=min(left, 5.0),
                                  return_when=FIRST_COMPLETED)
            for future in done:
                aid = pending.pop(future)
                try:
                    item = future.result()
                except Exception as exc:  # noqa: BLE001 - 单号异常不能中断整轮
                    item = {"account_id": aid, "ok": False, "trigger": trigger,
                            "error": "奖励执行异常：%s" % type(exc).__name__}
                results.append(item)
                if on_item is not None:
                    try:
                        on_item(item)
                    except Exception:  # noqa: BLE001 - 进度上报失败不影响奖励
                        logger.debug("星驰奖励进度回调失败", exc_info=True)
        if timed_out or paused or aborted:
            deferred = list(remaining)
            for future, aid in list(pending.items()):
                if future.done():
                    pending.pop(future)
                    try:
                        item = future.result()
                    except Exception as exc:  # noqa: BLE001 - 单号异常不能中断整轮
                        item = {"account_id": aid, "ok": False, "trigger": trigger,
                                "error": "奖励执行异常：%s" % type(exc).__name__}
                    results.append(item)
                    if on_item is not None:
                        try:
                            on_item(item)
                        except Exception:  # noqa: BLE001
                            logger.debug("星驰奖励进度回调失败", exc_info=True)
                elif future.cancel():
                    # 线程池中尚未开始的任务已取消，留给下一轮重新提交。
                    deferred.append(aid)
                else:
                    # 已经开始的 run_account 会在完成后自行释放单号锁。
                    in_progress.append(aid)
    finally:
        try:
            pool.shutdown(wait=not timed_out, cancel_futures=True)
        except TypeError:  # pragma: no cover - Python <3.9 没有 cancel_futures
            pool.shutdown(wait=False)

    summary = {
        "ok": len([r for r in results if r.get("ok")]),
        "total": len(ids),
        "trigger": trigger,
        "drawn": sum(_int(r.get("drawn")) for r in results),
        "boxes": sum(_int(r.get("boxes_opened")) for r in results),
        "checkin_ok": len([r for r in results
                           if (r.get("checkin") or {}).get("status") == "ok"]),
        "already": len([r for r in results
                        if (r.get("checkin") or {}).get("status") == "already"]),
        "need_login": len([r for r in results
                           if (r.get("checkin") or {}).get("status") == "need_login"]),
        "deferred": deferred,
        "in_progress": in_progress,
        "results": results,
        # 本轮是不是被站点闸门提前收手（限流 / 控制面熔断），以及要等多久
        "skipped": (paused or {}).get("reason", ""),
        "retry_after": (paused or {}).get("retry_after"),
        # 排空/取消把本轮打断（重启时用来判断「不用打完成日志」）
        "aborted": aborted,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    if aborted:
        logger.info("星驰奖励本轮被排空打断 trigger=%s 已跑=%d 留到下轮=%d",
                    trigger, len(results), len(deferred))
    elif paused:
        logger.info("星驰奖励本轮被站点闸门收手 trigger=%s 原因=%s 已跑=%d 留到下轮=%d 建议等待=%ss",
                    trigger, paused.get("reason"), len(results), len(deferred),
                    paused.get("retry_after"))
    else:
        logger.info("星驰奖励一轮完成 trigger=%s 账号=%d 成功=%d 抽=%d 开=%d 待登录=%d 进行中=%d 延迟=%d",
                    trigger, summary["total"], summary["ok"], summary["drawn"],
                    summary["boxes"], summary["need_login"], len(in_progress), len(deferred))
    return summary


def _target_ids(account_ids=None) -> list[int]:
    """本轮要跑的账号 id（只跑 active；显式传 ids 时取交集）。"""
    db = None
    try:
        db = SessionLocal()
        accounts = xaccounts.list_accounts(db)
        ids = [acc.id for acc in accounts if str(acc.status or "") == "active"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("星驰奖励账号列表读取失败：%s", type(exc).__name__)
        raise _TargetIdsError("account list read failed") from exc
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
    if account_ids is not None:
        wanted = {_int(aid) for aid in account_ids}
        ids = [aid for aid in ids if aid in wanted]
    return ids


def task_summary(result: dict) -> dict:
    """把一轮结果压成给 `schedules.last_result` 用的摘要（脱敏后）。"""
    checkin_ok = _int(result.get("checkin_ok"))
    already = _int(result.get("already"))
    drawn = _int(result.get("drawn"))
    boxes = _int(result.get("boxes"))
    need_login = _int(result.get("need_login"))
    deferred = result.get("deferred") or []
    in_progress = result.get("in_progress") or []
    error = result.get("error") or ""
    pieces = ["签到成功 %d" % checkin_ok]
    if already:
        pieces.append("已签到 %d" % already)
    pieces.append("转盘 %d 次" % drawn)
    pieces.append("宝箱 %d 个" % boxes)
    if need_login:
        pieces.append("待重新登录 %d" % need_login)
    text = ("奖励账号列表读取失败，本轮未执行" if error == "account_list_failed"
            else " · ".join(pieces))
    skipped = str(result.get("skipped") or "")
    if skipped:
        text += "（站点限流/不可达，本轮提前收手，%d 个号留到下一轮）" % len(deferred)
    elif not error and deferred:
        text += "（本轮超时，%d 个号未启动，留到下一轮）" % len(deferred)
    if not error and in_progress:
        text += "（本轮超时，%d 个号仍在执行）" % len(in_progress)
    rows = []
    for item in (result.get("results") or [])[:50]:
        rows.append({
            "account_id": item.get("account_id"),
            "email": item.get("email") or "",
            "checkin": (item.get("checkin") or {}).get("status") or "",
            "amount": (item.get("checkin") or {}).get("amount") or 0,
            "drawn": _int(item.get("drawn")),
            "boxes": _int(item.get("boxes_opened")),
            "balance": item.get("balance"),
            "error": (item.get("error") or "")[:200],
        })
    return pg.redact({
        "ok": False if error else _int(result.get("ok")),
        "total": _int(result.get("total")),
        "trigger": result.get("trigger") or "",
        "summary": text,
        "results": rows,
        "deferred": len(deferred),
        "in_progress": len(in_progress),
        "error": error,
        # 闸门跳过：控制台据此显示「站点限流，等 N 秒」而不是一片失败
        "skipped": skipped,
        "retry_after": result.get("retry_after"),
    })


# ---------------------------------------------------------------------------
# 注册 / 登录后
# ---------------------------------------------------------------------------
def after_login(account_id, access_token: str = "", refresh_token: str = "",
                trigger: str = "login") -> dict:
    """注册/登录落库后调用：**同步签到**，转盘/盲盒丢后台。

    必须是「尽力而为」：这里抛异常会让登录抓取整个失败、账号不落库 ——
    丢掉凭证比少领一次奖励严重得多。所以全程兜住，只返回摘要。

    Returns:
        `{ok, account_id, trigger, checkin, amount, queued, error}`
    """
    try:
        aid = int(account_id)
    except (TypeError, ValueError):
        return {"ok": False, "account_id": account_id, "trigger": trigger,
                "checkin": "skipped", "amount": 0, "queued": False,
                "error": "account_id 无效"}

    summary = {"ok": False, "account_id": aid, "trigger": trigger,
               "checkin": "skipped", "amount": 0, "queued": False, "error": ""}
    try:
        result = run_account(aid, trigger, access_token=access_token,
                             refresh_token=refresh_token, checkin_only=True)
        checkin = result.get("checkin") or {}
        summary.update({
            "ok": bool(result.get("ok")),
            "checkin": checkin.get("status") or "skipped",
            "amount": _int(checkin.get("amount")),
            "balance": result.get("balance"),
            "error": (result.get("error") or "")[:200],
        })
    except Exception as exc:  # noqa: BLE001 - 奖励失败绝不能影响账号落库
        summary["error"] = "签到检查失败：%s" % type(exc).__name__
        logger.warning("星驰登录后签到检查失败 account=%s：%s", aid,
                       type(exc).__name__)

    # 转盘/盲盒放到后台：它们可能要发十几个请求，不该拖住登录流程。
    # 这里**不传 token**：后台线程起来时库里的凭据可能已经被别的流程又轮换了一次，
    # 用库里的最新值比用登录那一刻的快照更安全。
    try:
        summary["queued"] = _kick_async(
            lambda: run_account(aid, trigger, checkin=False,
                                max_draws=MAX_DRAWS_PER_RUN,
                                max_boxes=MAX_BOXES_PER_RUN))
    except Exception:  # noqa: BLE001
        summary["queued"] = False
    return summary


def _kick_async(fn) -> bool:
    """起一个 daemon 线程跑 `fn`（失败只记日志，不冒泡）。"""
    def _runner():
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            logger.warning("星驰奖励后台任务失败：%s", type(exc).__name__)

    try:
        thread = threading.Thread(target=_runner, name="xingchi-reward-bg",
                                 daemon=True)
        thread.start()
        return True
    except Exception:  # noqa: BLE001 - 线程起不来也不影响主流程
        return False


# ---------------------------------------------------------------------------
# 服务启动补跑
# ---------------------------------------------------------------------------
def stop_startup_catchup(timeout_seconds: float = 1.0) -> bool:
    """Cancel delayed startup work; running work remains visible to lifecycle drain."""
    with _STARTUP_LOCK:
        cancel = _STARTUP_STATE.get("cancel")
        thread = _STARTUP_STATE.get("thread")
        if cancel is not None:
            cancel.set()
        # A later application lifespan may schedule its own catchup immediately.
        _STARTUP_STATE["at"] = 0.0
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=max(0.0, min(5.0, float(timeout_seconds))))
    return thread is None or not thread.is_alive()


def _startup_skip_seconds() -> float:
    """最近一轮跑过之后，多久内不再启动补跑（默认 1800s，可环境变量覆盖）。"""
    raw = (os.environ.get("XINGCHI_STARTUP_SKIP_SECONDS") or "").strip()
    if not raw:
        return 1800.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 1800.0


def _recent_round_within(seconds: float) -> bool:
    """`xingchi_rewards` 这条定时任务上次运行是不是在 `seconds` 秒内（纯读库）。

    ## 为什么要看它

    启动补跑的本意是「服务停了一段时间、签到窗口错过了，补一轮」。可它过去
    是无条件全量扫 47 个号：**重启一次就扫一遍**。2026-12-09 14:22 实测代价
    是补跑占着 job 租约，重启的排空阶段等它，等了两分钟 —— 这两分钟里所有
    `/v1/*` 都是 503。

    上一轮刚跑过（默认 30 分钟内）就没必要再补：签到窗口、转盘次数都不是
    分钟级敏感的东西。
    """
    if seconds <= 0:
        return False
    db = None
    try:
        # import 也放进 try：这个函数的前提是"读不到就按该补处理，别错过签到"。
        # 放在 try 外面时，缺模块（裁剪部署、测试沙箱）会直接 ImportError 抛到
        # 调用方，把整条启动补跑链断掉 —— 那和注释承诺的降级正好相反。
        from admin.db import SessionLocal
        from admin.models import Schedule

        db = SessionLocal()
        row = (db.query(Schedule)
               .filter(Schedule.task == "xingchi_rewards")
               .order_by(Schedule.id.desc()).first())
        if row is None or row.last_run_at is None:
            return False
        age = (datetime.utcnow() - row.last_run_at).total_seconds()
        return 0 <= age < float(seconds)
    except Exception:  # noqa: BLE001 - 读不到就按「该补」处理，别错过签到
        return False
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def start_startup_catchup(delay_seconds: float = STARTUP_DELAY_SECONDS) -> bool:
    """服务启动后后台补跑一轮（daemon，**不挡就绪**）。

    5 分钟内重复调用只跑一次：`_init_after_database_ready()` 在「正常启动」
    与「降级启动后恢复」两条路径上都会被调用，没有去重就会连着跑两轮。
    返回 True 表示本次真的起了线程。

    两条克制（2026-12-09，重启后 47 个号把排空拖成两分钟 503）：

    * 上一轮定时跑了不到 `STARTUP_SKIP_SECONDS`（默认 1800s）就**不补** ——
      重启不该等于「立刻再扫一遍全池」；
    * 补跑接 `cancel`：服务一开始排空就当场收手，不再占着 job 租约。
    """
    from admin.lifecycle import get_lifecycle
    # 平台总闸走**函数内** import：`tests/helpers/startup_runtime.py` 会把本函数
    # 源码编译进一套合成命名空间（只给少量显式名称），模块级名字在那里不存在。
    from admin.platform.xingchi import switch as xswitch

    if xswitch.disabled():
        logger.info("星驰奖励启动补跑跳过：平台已关闭（switch）")
        return False
    if _recent_round_within(_startup_skip_seconds()):
        logger.info("星驰奖励启动补跑跳过：最近 %.0f 秒内已经跑过一轮",
                    _startup_skip_seconds())
        return False

    lifecycle = get_lifecycle()
    instance_id = lifecycle.snapshot()["instance_id"]
    cancel = threading.Event()

    def _runner():
        lease = None
        try:
            delay = max(0.0, min(float(delay_seconds or 0.0), 60.0))
            if cancel.wait(delay):
                return
            # The service schedules catchup while it is still starting. Wait
            # until this exact application generation can admit a tracked job.
            while not cancel.is_set():
                state = lifecycle.snapshot()
                if state["instance_id"] != instance_id:
                    return
                if state["phase"] == "ready":
                    break
                if state["phase"] != "starting" or cancel.wait(.05):
                    return
            if cancel.is_set():
                return
            lease = lifecycle.try_admit("job")
            if lease is None or cancel.is_set():
                return
            # 排空时 `stop_startup_catchup()` 置位 cancel，`run_all` 在下一个
            # 账号之前退出 —— 不这么传，drain 就得等这 47 个号走完。
            result = run_all("startup", cancelled=cancel.is_set)
            if cancel.is_set() or result.get("aborted"):
                logger.info("星驰奖励启动补跑被排空打断，留到下一轮")
            else:
                logger.info("星驰奖励启动补跑完成：%s", task_summary(result).get("summary"))
        except Exception as exc:  # noqa: BLE001 - 启动补跑失败不能影响服务
            logger.warning("星驰奖励启动补跑失败：%s", type(exc).__name__)
        finally:
            lifecycle.finish(lease)

    try:
        with _STARTUP_LOCK:
            current = lifecycle.snapshot()
            if (current["instance_id"] != instance_id
                    or current["phase"] not in ("starting", "ready")):
                return False
            moment = time.monotonic()
            if moment - float(_STARTUP_STATE.get("at") or 0.0) < STARTUP_DEDUPE_SECONDS:
                return False
            previous = _STARTUP_STATE.get("thread")
            if previous is not None and previous.is_alive():
                return False
            thread = threading.Thread(target=_runner, name="xingchi-reward-catchup",
                                      daemon=True)
            _STARTUP_STATE.update(at=moment, cancel=cancel, thread=thread)
            thread.start()
        return True
    except Exception:  # noqa: BLE001
        with _STARTUP_LOCK:
            if _STARTUP_STATE.get("cancel") is cancel:
                _STARTUP_STATE.update(at=0.0, cancel=None, thread=None)
        return False


# ---------------------------------------------------------------------------
# 查询（给控制台）
# ---------------------------------------------------------------------------
def reward_status(db, account_id=None) -> list[dict]:
    """账号奖励现状列表（`GET /api/xingchi/reward-status` 的数据源）。"""
    today = _site_today()
    try:
        states = {}
        query = db.query(XingchiRewardState)
        if account_id:
            query = query.filter(XingchiRewardState.account_id == _int(account_id))
        for row in query.all():
            states[row.account_id] = row
    except Exception as exc:  # noqa: BLE001 - 表还没建/读失败 → 返回空列表而不是 500
        logger.warning("星驰奖励状态读取失败：%s", type(exc).__name__)
        states = {}

    # 旧版本的一键兑奖会把 state.checkin_status 覆盖成 skipped。即使状态行
    # 已经被写坏，只要今天的奖励流水里还有成功签到，界面仍应显示“已签”。
    event_checkin: dict[int, int] = {}
    try:
        for aid, amount in db.query(XingchiRewardEvent.account_id,
                                    XingchiRewardEvent.amount).filter(
                XingchiRewardEvent.day == today,
                XingchiRewardEvent.action == "checkin",
                XingchiRewardEvent.status.in_(_CHECKIN_DONE_STATES)).all():
            key = _int(aid)
            event_checkin[key] = max(event_checkin.get(key, 0), _int(amount))
    except Exception as exc:  # noqa: BLE001 - 读流水失败时退回状态行
        logger.warning("星驰签到流水读取失败：%s", type(exc).__name__)

    items = []
    for acc in xaccounts.list_accounts(db):
        if account_id and acc.id != _int(account_id):
            continue
        row = states.get(acc.id)
        info = _load_auth(acc)
        balance = _cached_balance(info, acc)
        row_claimed = bool(row and row.day == today
                           and (row.checkin_status or "") in _CHECKIN_DONE_STATES)
        event_claimed = acc.id in event_checkin
        claimed = row_claimed or event_claimed
        checkin_status = (row.checkin_status or "") if row else ""
        checkin_amount = _int(row.checkin_amount) if row else 0
        if event_claimed:
            checkin_amount = max(checkin_amount, event_checkin[acc.id])
            if not row_claimed or (checkin_status or "") not in _CHECKIN_DONE_STATES:
                checkin_status = "already"
        items.append({
            "account_id": acc.id,
            "email": acc.uid or "",
            "status": acc.status,
            "balance": balance if balance is not None else 0,
            "day": (row.day or "") if row else "",
            "claimed_today": claimed,
            "checkin_status": checkin_status,
            "checkin_amount": checkin_amount,
            "tickets_available": _int(row.tickets_available) if row and row.tickets_available is not None else None,
            "tickets_used": _int(row.tickets_used) if row and row.tickets_used is not None else None,
            "boxes_available": _int(row.boxes_available) if row and row.boxes_available is not None else None,
            "boxes_opened": _int(row.boxes_opened) if row and row.boxes_opened is not None else None,
            "last_run_at": row.last_run_at if row else None,
            "last_error": (row.last_error or "") if row else "",
        })
    return items


def reward_events(db, account_id=None, limit: int = 50) -> list[dict]:
    """动作流水（`GET /api/xingchi/reward-events` 的数据源，按时间倒序）。"""
    rows = []
    try:
        query = db.query(XingchiRewardEvent)
        if account_id:
            query = query.filter(XingchiRewardEvent.account_id == _int(account_id))
        rows = (query.order_by(XingchiRewardEvent.id.desc())
                .limit(_clamp(limit, 1, 500)).all())
    except Exception as exc:  # noqa: BLE001
        logger.warning("星驰奖励事件读取失败：%s", type(exc).__name__)
        return []
    items = []
    for row in rows:
        items.append({
            "id": row.id,
            "account_id": row.account_id,
            "day": row.day or "",
            "action": row.action or "",
            "status": row.status or "",
            "amount": _int(row.amount),
            "prize_kind": row.prize_kind or "",
            "prize_index": -1 if row.prize_index is None else _int(row.prize_index),
            "reason": row.reason or "",
            "created_at": row.created_at.isoformat() if row.created_at else None,
        })
    return items
