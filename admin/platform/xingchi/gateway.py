"""星驰公益站的 `/v1/*` 转发实现。

## 上游能力边界（实测 2026-12-02）

| 端点 | 上游状态 |
|---|---|
| `POST /v1/responses` | 可用（需 Codex CLI 指纹） |
| `POST /v1/chat/completions` | **已停用**，回 400 `chat_completions_disabled` |
| `GET  /v1/models` | 可用（按 key 所属分组返回；2026-12-13 实测分组 3 只有 `gpt-6.3-astra`） |

所以这里的核心工作是三件：

1. **协议兜底**：客户端用 chat 协议进来时，把 messages 转成 Responses 的
   `input`，再把 Responses 的 SSE 转回 chat 的 SSE（避免客户端必须会
   Responses 协议）。
2. **选号与换号**：已有健康 owner 优先；新会话按余额和动态软水位分配账号；命中限流/
   额度/鉴权类错误就把它短暂冷却，换下一个号重试，对客户端透明。
3. **指纹**：上游要 Codex CLI 的 UA + originator，见 `core/client.py`。

站点的**模型会换**（12-13 就下线了 `gpt-6.1-sol`），所以转发前还有一步
「旧名 → 上游名」的映射，见 `core/model_alias.py`。
"""
from __future__ import annotations

import asyncio
import copy
import contextvars
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import http.client
import inspect
import json
import logging
import math
import os
import re
import socket
import threading
import time
import urllib.error

import anyio

from fastapi.responses import JSONResponse, StreamingResponse

from admin.db import SessionLocal
from admin.platform import shared
from admin.platform.xingchi import compaction
from admin.platform.xingchi import observe
from admin.platform.xingchi import stateful
from admin.platform.xingchi.text_cleanup import TextCleanup, clean_response
from admin.platform.xingchi.response_stream import (
    MAX_EVENT_BYTES as _SSE_MAX_EVENT_BYTES, RESPONSE_TERMINALS as _RESPONSE_TERMINALS,
    SSEDecoder as _SSEDecoder, SSEProtocolError as _SSEProtocolError,
    terminal_status as _terminal_status,
)
from admin.platform.xingchi.core import client
from admin.platform.xingchi.core import model_alias
from admin.platform.xingchi import switch as xswitch
from admin.platform.xingchi.services import accounts as xaccounts

logger = logging.getLogger("admin.platform.xingchi.gateway")

PLATFORM = "xingchi"
MAX_ATTEMPTS = 3
#: 请求体里没有 `model` 时的兜底：站点当前在售的唯一模型（2026-12-13 实测）。
#: 它只影响「客户端没写模型」这种畸形请求，正常请求一律按 `body["model"]` 走。
DEFAULT_MODEL = "gpt-6.3-astra"
_PREOPEN_503_DELAYS = (0.25, 0.75)
_MAX_ERROR_CODE_CHARS = 16_384
#: 命中「会话轮次上限」后，最多再折叠这么多次（预算每次都折半，两轮足够收敛）。
MAX_TIGHTEN = 2
_STATEFUL_OWNER = contextvars.ContextVar("xingchi_stateful_owner", default="")
_PREPARATION_OBSERVER = contextvars.ContextVar("xingchi_preparation_observer", default=None)
_BALANCE_PHRASES = ("insufficient balance", "balance is insufficient",
                    "not enough balance", "insufficient funds",
                    "余额不足", "余额不够")


def _retry_seconds(value, default: float) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return seconds if math.isfinite(seconds) and 0 <= seconds <= 600 else default


def _is_balance_error(value) -> bool:
    if not isinstance(value, dict):
        return False
    nodes = [value]
    nested = value.get("error")
    if isinstance(nested, dict):
        nodes.append(nested)
    codes = {node.get("code", "").strip().casefold()
             for node in nodes if isinstance(node.get("code"), str)}
    if "insufficient_balance" in codes:
        return True
    messages = [node.get(key) for node in nodes for key in ("message", "detail", "error_msg")]
    text = " ".join(value for value in messages if isinstance(value, str)).casefold()
    explicit_balance_text = any(phrase in text for phrase in _BALANCE_PHRASES)
    return "billing_error" in codes or explicit_balance_text


def _http_balance_error(body: str) -> dict | None:
    if not isinstance(body, str) or len(body) > _MAX_ERROR_CODE_CHARS:
        return None
    try:
        payload = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return None
    if not _is_balance_error(payload):
        return None
    return {**_http_upstream_error(body), "code": "INSUFFICIENT_BALANCE"}

#: 静默超时阈值的兜底值（真正的口径在 `core/client.py::stream_idle_seconds`，
#: 那里拥有 socket）。这里只在被存根/替换的客户端上兜底，避免报错路径再炸。
STREAM_IDLE_FALLBACK = 180.0


def _stream_idle_seconds() -> float:
    """取静默阈值；客户端被替换成不带这个函数的桩时退回兜底值。"""
    getter = getattr(client, "stream_idle_seconds", None)
    if callable(getter):
        try:
            return float(getter())
        except Exception:  # noqa: BLE001 - 阈值读不到不能影响报错
            pass
    return STREAM_IDLE_FALLBACK


def _no_account_message(db=None, *, last_error: str | None = None,
                        tried: set[int] | None = None) -> str:
    """Build a bounded, actionable no-account diagnostic."""
    tried = tried or set()
    prefix = (str(last_error).strip() + "；") if last_error else ""
    owned_db = None
    try:
        if db is None:
            owned_db = SessionLocal()
            db = owned_db
        report = xaccounts.pool_report(db)
    except Exception:  # noqa: BLE001 - diagnostics must not hide the 503
        return prefix + "星驰号池无可用账号"
    finally:
        if owned_db is not None:
            try:
                owned_db.close()
            except Exception:
                pass
    reasons: dict[str, int] = {}
    for item in report.get("items") or []:
        reason = item.get("blocked_by") or "未知原因"
        head = str(reason).split("（", 1)[0]
        reasons[head] = reasons.get(head, 0) + 1
    details = "、".join("%s×%d" % pair for pair in reasons.items())
    if "并发槽满" in reasons:
        details += "；可调高每号并发上限或等待在途请求结束"
    if details:
        return prefix + "星驰号池无可用账号：" + details
    return prefix + "星驰号池无可用账号"

PATHS = frozenset({
    "/v1/responses",
    "/v1/chat/completions",
    "/v1/models",
    "/v1/balance",
})

#: 这些上游状态表示「这个号不能用了」，换号重试没有副作用。
_SWITCH_STATUS = frozenset({401, 402, 403})

def _retry_after_from(body: str, header=None) -> int | None:
    if isinstance(header, str) and len(header) <= 128:
        try:
            seconds = float(header)
        except (TypeError, ValueError, OverflowError):
            try:
                retry_at = parsedate_to_datetime(header)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                seconds = None
        if seconds is not None and math.isfinite(seconds) and seconds >= 0:
            return min(120, math.ceil(seconds))
    if not isinstance(body, str) or len(body) > _MAX_ERROR_CODE_CHARS:
        return None
    try:
        payload = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return None
    values = []
    if isinstance(payload, dict):
        values.append(payload.get("retry_after"))
        values.append(payload.get("retryAfter"))
        error = payload.get("error")
        if isinstance(error, dict):
            values.extend((error.get("retry_after"), error.get("retryAfter")))
    for value in values:
        try:
            seconds = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return min(120, math.ceil(seconds))
    return None


def _retryable_preopen_503(exc: client.UpstreamError) -> bool:
    """Only an explicit pre-response 503 without a known balance failure."""
    # Oversized/deep error bodies stay outside the automatic replay boundary.
    if exc.status != 503 or len(exc.body) > _MAX_ERROR_CODE_CHARS:
        return False
    try:
        payload = json.loads(exc.body)
    except (TypeError, ValueError):
        return True
    except RecursionError:
        return False
    return not _is_balance_error(payload)


def _err(status: int, code: str, message: str, *, typ: str = "api_error",
         param: str | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": typ, "code": code,
                           **({"param": param} if param is not None else {})}},
    )


def _upstream_guard(scope: str = "generate"):
    """上游熔断期的快速失败判据（熔断状态由 `services/healthcheck` 维护）。

    2026-12-09 的现场：`/v1/models` 通、`/v1/responses` 全 502，一条请求
    要挂 3 分钟才落 `upstream_error`。熔断期内直接 503 + `Retry-After`，
    客户端可以立刻换平台/退避，而不是陪着等。
    """
    try:
        from admin.platform.xingchi.services import healthcheck
        return healthcheck.guard(scope)
    except Exception:  # noqa: BLE001 - 判据本身不能成为新的故障点
        return None


def _upstream_down(guard: dict, *, path: str = "") -> JSONResponse:
    reason = str(guard.get("reason") or "health_check_failed")
    retry = int(_retry_seconds(guard.get("retry_after"), 30))
    resp = _err(
        503, "upstream_unavailable",
        "星驰上游当前不可用（%s）%s，约 %ds 后重试；"
        "可用 GET /api/xingchi/health 查看分层探测结果"
        % (reason, ("，路径 " + path) if path else "", retry))
    resp.headers["Retry-After"] = str(retry)
    return resp


def _rate_limited(guard: dict, *, path: str = "") -> JSONResponse:
    """站点级限流的快速失败：429 + Retry-After，不打上游、不烧号。

    与 `_upstream_down`（503，探针判定上游坏了）分开：限流时上游是好的，
    只是「现在别来」，所以状态码和语义都得是 429。
    """
    retry = min(120, int(_retry_seconds(guard.get("retry_after"), 15)))
    resp = _err(429, "rate_limit_exceeded",
                "星驰站点正在限流（出口 IP 级，第 %s 级）%s，约 %ds 后重试"
                % (guard.get("level") or 1, ("，路径 " + path) if path else "", retry),
                typ="rate_limit_error")
    resp.headers["Retry-After"] = str(retry)
    return resp


def _site_gate_guard() -> dict | None:
    try:
        from admin.platform.xingchi.services import site_gate
        return site_gate.guard()
    except Exception:  # noqa: BLE001
        return None


#: 退避剩余在这个秒数以内时，改成**服务端等一会儿**再发，而不是直接回 429。
#:
#: 为什么（2026-12-09）：客户端把 429 当「可重试」，但它自己的重试次数有限
#: （Codex 约 3~4 次）。我们一退避就是 15/30/60 秒，客户端几次重试全撞在窗口里，
#: 最后报 `exceeded retry limit, last status: 429` —— 明明只是一次站点抖动，
#: 用户看到的是彻底失败。短窗口挡在网关里等，等价于「同一条请求多等几秒」，
#: 客户端只会觉得这条慢一点，不会失败。
RATE_WAIT_MAX_ENV = "XINGCHI_RATE_WAIT_MAX"
#: 默认 60 秒：覆盖 15/30/60 三档退避。站点限流时「多等一会儿」远好过把
#: 客户端逼成 `exceeded retry limit`；只有 120 秒的封顶档才直接回 429。
RATE_WAIT_MAX = 60.0


def _rate_wait_max() -> float:
    raw = (os.environ.get(RATE_WAIT_MAX_ENV) or "").strip()
    if not raw:
        return RATE_WAIT_MAX
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return RATE_WAIT_MAX
    return value if 0.0 <= value <= 120.0 else RATE_WAIT_MAX


async def _wait_or_rate_limited(path: str = ""):
    """退避窗口很短就等一下再放行；太长才回 429。"""
    guard = _site_gate_guard()
    if guard is None:
        return None
    remaining = _retry_seconds(guard.get("retry_after"), 15)
    limit = _rate_wait_max()
    if 0 < remaining <= limit:
        logger.info("星驰退避中（剩 %.0fs），本轮改为服务端等待后重试", remaining)
        await asyncio.sleep(min(remaining, limit))
        guard = _site_gate_guard()
        if guard is None:
            return None
    return _rate_limited(guard, path=path)


def _note_rate_limit(source: str, retry_after: int | None = None) -> None:
    try:
        from admin.platform.xingchi.services import site_gate
        site_gate.note_rate_limit(source, retry_after=retry_after)
    except Exception:  # noqa: BLE001
        pass


def _note_upstream_error(source: str) -> None:
    """站点过载上抛的终态。单条不触发全局退避，120 秒内够数才退。"""
    try:
        from admin.platform.xingchi.services import site_gate
        site_gate.note_upstream_error(source)
    except Exception:  # noqa: BLE001
        pass


def _http_upstream_error(body: str) -> dict:
    """Project bounded HTTP JSON onto public scalar error fields only."""
    error = {"message": "upstream error", "type": "api_error", "code": "upstream_error"}
    if not isinstance(body, str) or len(body) > _MAX_ERROR_CODE_CHARS:
        return error

    def invalid_constant(value):
        raise ValueError("invalid JSON constant")

    try:
        payload = json.loads(body, parse_constant=invalid_constant)
        pending = [(payload, 0)]
        while pending:
            value, depth = pending.pop()
            if isinstance(value, (dict, list)):
                if depth >= 16:
                    return error
                pending.extend((item, depth + 1) for item in
                               (value.values() if isinstance(value, dict) else value))
    except (TypeError, ValueError, RecursionError):
        return error
    if not isinstance(payload, dict):
        return error
    raw = payload.get("error", payload)
    if not isinstance(raw, dict):
        return error
    for field in ("message", "type", "code", "param"):
        if field not in raw:
            continue
        value = raw[field]
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeError:
                continue
        elif not (field == "code" and type(value) is int or field == "param" and value is None):
            continue
        error[field] = value
    return error


#: 别名命中只记一次：站点换模型是低频事件，请求是高频的。
_ALIAS_SEEN: set = set()


def _note_alias(requested: str, upstream: str) -> None:
    """记一条「旧名 -> 新名」的映射（每个映射只记一次，不刷日志）。"""
    key = (str(requested or "").lower(), str(upstream or "").lower())
    if not key[0] or key[0] == key[1] or key in _ALIAS_SEEN:
        return
    _ALIAS_SEEN.add(key)
    logger.warning("星驰模型别名：%s -> %s（站点已下线旧模型；可用 %s 覆盖映射）",
                   key[0], upstream, model_alias.ALIAS_ENV)


#: 上游「这个模型不归我」的措辞。
#:
#: 命中就当**模型问题**处理：不换号重试（同一个分组的号看到的模型清单一样，
#: 换号只是白跑一趟），也不记成账号故障。
_MODEL_ERROR_MARKERS = (
    "not supported by any configured account",   # 站点换模型后的原文（2026-12-13）
    "model_not_found", "model not found", "model_not_available",
    "unsupported model", "invalid model", "unknown model",
    "模型不存在", "模型未找到", "不支持该模型", "无权访问该模型",
)


def _is_model_error_body(body: str) -> bool:
    low = str(body or "")[:2000].lower()
    return any(marker in low for marker in _MODEL_ERROR_MARKERS)


#: 自动重同步模型的节流（秒）：站点换模型时，第一条 404 就把清单拉一遍，
#: 后面的请求不再重复拉。见 `_schedule_model_resync`。
MODEL_RESYNC_ENV = "XINGCHI_MODEL_RESYNC"
MODEL_RESYNC_GAP = 300.0
_model_resync_at = [0.0]
_model_resync_lock = threading.Lock()


#: 站点自己的中继失败（它转发给 OpenAI 那一段挂了）。
#:
#: 2026-12-13 现场：Codex 的一条 1.7MB 请求两次收到
#:
#:     {"error":{"message":"Upstream request failed","type":"upstream_error",
#:               "code":"upstream_error"}}
#:
#: 同一形状的小请求、大请求、带 tools/apply_patch/reasoning 的请求**单独直打上游
#: 都 200** —— 说明不是我们的 body 有问题，是站点那一路通道当时坏了。
#: 这类失败换一个号（=站点另一条通道/另一个 key）就能过，和 429 一样属于
#: 「换号重试是纯收益」，只是不该把号标死。
_RELAY_FAILURE_MARKERS = (
    "upstream request failed",          # 站点原文
    "upstream service temporarily unavailable",
    "upstream_error",
    "bad gateway", "service unavailable", "gateway timeout",
    "上游请求失败", "上游服务暂时不可用",
)


def _is_relay_failure_body(body: str) -> bool:
    low = str(body or "")[:2000].lower()
    return any(marker in low for marker in _RELAY_FAILURE_MARKERS)



#: 站点中继「请求回环」拒单（2026-12-13 现场，用户截图）：
#:
#:     loop detected: request looped back from upstream ext-channel#26(zoowyoo.xyz)
#:
#: 这是**站点自己的通道路由**把请求又转回同一个入口（A→B→A），既不是账号坏了，
#: 也不是模型或请求体有问题 —— 换一条通道（换一个号）通常立刻就好。
#:
#: 但它原来的下场很重：code 是站点自造的陌生值，既不在 `_RETRYABLE_FIRST_EVENTS`
#: 里、也不含 `upstream_error` 字样，于是 `_first_event_retryable()` 判 False，
#: 首块就被原样转给客户端 —— Codex 直接把整轮任务判死（「用了半天突然断了」）。
#: 更糟的是它偶尔以 HTTP 4xx 的形式回，只会按 `MAX_ATTEMPTS=3` 换 3 个号，
#: 刚好 3 个号都落在坏通道上就照样断。
#:
#: 所以这里把它单列成一类「可换号重试的中继故障」，并给它比别的错误更宽的
#: 重试预算（`LOOP_RETRIES`）：账号、模型、账单都不动。
_LOOP_MARKERS = (
    "loop detected", "looped back", "loop_detected", "upstream loop",
    "request looped", "ext-channel", "回环",
)


def _is_loop_text(*values) -> bool:
    """原文里出现「回环」特征就算。code 是站点自造的，只能看文案。"""
    low = " ".join(str(value or "") for value in values).lower()
    return any(marker in low for marker in _LOOP_MARKERS)


def _schedule_model_resync() -> None:
    """上游说「没这个模型」时，后台把星驰的模型清单重同步一次。

    ## 为什么要自动做（2026-12-13 现场）

    站点在两次定时同步之间换了模型（04:14 还是 `gpt-6.1-sol`，09:54 已经
    只剩 `gpt-6.3-astra`），于是客户端在控制台上看不到新模型、请求全是 404。
    模型清单本来就该跟着上游走，不该等人去点「同步模型」。所以：**第一条
    「模型不存在」的 404 就是信号**，顺手把清单拉一遍。

    只在后台线程里跑，5 分钟最多一次，失败只记一行日志 —— 请求路径上一个
    字节都不等它。
    """
    if (os.environ.get(MODEL_RESYNC_ENV) or "1").strip().lower() in (
            "0", "false", "off", "no"):
        return
    now = time.monotonic()
    with _model_resync_lock:
        if now - _model_resync_at[0] < MODEL_RESYNC_GAP:
            return
        _model_resync_at[0] = now

    def worker():
        try:
            from admin.routers.models import _do_sync_models, _invalidate_routing_cache

            with SessionLocal() as db:
                detail = _do_sync_models(db, None, xaccounts.PLATFORM) or {}
            _invalidate_routing_cache()
            logger.info("星驰模型清单已自动重同步：到货 %s 个，新增 %s 个",
                        detail.get("total_fetched"), detail.get("added"))
        except Exception:  # noqa: BLE001 - 后台同步失败不能影响请求
            logger.warning("星驰模型清单自动重同步失败（不影响正在进行的请求）",
                           exc_info=True)

    threading.Thread(target=worker, name="xingchi-model-resync", daemon=True).start()



def _client_ip(request) -> str:
    try:
        forwarded = request.headers.get("x-forwarded-for") or ""
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else ""
    except Exception:  # noqa: BLE001
        return ""


#: usage 里表示「输入命中前缀缓存」的**嵌套**写法，按可信度排序。
#:
#: 星驰 `/v1/responses` 实测回 `input_tokens_details.cached_tokens`
#: （2026-12-08：输入 29,377 / 命中 3,712 / 输出 2,164），OpenAI 标准的
#: chat 形态则放 `prompt_tokens_details.cached_tokens`。
_CACHE_READ_DETAILS = (
    ("prompt_tokens_details", "cached_tokens"),
    ("input_tokens_details", "cached_tokens"),
)
#: 同一件事的**扁平**写法：部分中转直接给 `cached_tokens`，
#: Anthropic 兼容层给 `cache_read_input_tokens`，DeepSeek 系给 `prompt_cache_hit_tokens`。
_CACHE_READ_KEYS = ("cached_tokens", "cache_read_input_tokens", "prompt_cache_hit_tokens")


def _cache_read_of(raw: dict):
    """取「命中前缀缓存的输入 token 数」；取不到返回 `None`（**绝不伪造 0**）。

    `usage_logs.cached_tokens` 的 NULL 与 0 是两件不同的事：

      · `NULL` —— 上游压根没回缓存统计，控制台渲染成 “—”，
        用户才知道「这个平台不统计」，而不是「缓存失效了」；
      · `0`    —— 上游明确说这一轮没命中，控制台渲染 0.00%。

    伪造 0 会把「上游不统计」掩盖成「缓存全灭」—— 那正是 Trae 命中率
    恒为 0 的旧 bug 形态，这里不再重演。
    """
    for parent, key in _CACHE_READ_DETAILS:
        detail = raw.get(parent)
        if not isinstance(detail, dict):
            continue
        value = detail.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number >= 0:
            return number
    for key in _CACHE_READ_KEYS:
        value = raw.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number >= 0:
            return number
    return None


def _extract_usage(obj) -> dict:
    """从 responses 对象里挑出 usage（上游用 input/output_tokens 命名）。

    ## 为什么必须带上 `cached_tokens`（2026-12-08 实测）

    这张 dict 是**记账侧的唯一数据源**：`_bill` → `shared.record_usage`
    → `usage_logs.cached_tokens`。原来只搬 prompt/completion/total，
    上游明明回了 `input_tokens_details.cached_tokens = 3,712`，
    落库时整段被丢掉 —— 于是控制台「命中率」永远是 “—”，
    而同一请求在客户端（ccswitch 等）里看得见 3,712 命中。

    `prompt_tokens` 保持「输入总量」语义：命中部分**包含在内**
    （29,377 里含 3,712 命中），与控制台命中率 `cached / prompt` 一致。
    """
    if not isinstance(obj, dict):
        return {}
    raw = obj.get("usage")
    if not isinstance(raw, dict):
        return {}

    def count(primary, alias):
        value = raw.get(primary)
        # 合法整数零不是缺失；其余旧值域/回退行为留给原有契约。
        if type(value) is int and value == 0:
            return value
        return value or raw.get(alias) or 0

    usage = {
        "prompt_tokens": count("input_tokens", "prompt_tokens"),
        "completion_tokens": count("output_tokens", "completion_tokens"),
        "total_tokens": raw.get("total_tokens")
        or ((raw.get("input_tokens") or 0) + (raw.get("output_tokens") or 0)),
    }
    cached = _cache_read_of(raw)
    if cached is not None:
        # 只在**真的取到**时才写这个键：缺键 = 库里 NULL = 控制台 “—”。
        usage["cached_tokens"] = cached
    return usage


def _bill(request, acc, model: str, usage: dict, *, started: float | None = None,
          error: str = "", ttfb_ms: int | None = None, latency_ms: int | None = None) -> None:
    """落一条 usage_logs。**绝不抛** —— 记账失败不能影响转发。

    这一行是控制台「请求日志 / 用量统计 / 账号用量」的唯一数据源：
    `request_audits` 只记到了「有这次请求」，token 数、账号归属、耗时都在这里。
    """
    try:
        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        latency = latency_ms or elapsed
        ttfb = ttfb_ms or latency
        if ttfb and latency and ttfb > latency:
            ttfb, latency = latency, ttfb
        with SessionLocal() as db:
            key = shared.key_row(db, request)
            shared.record_usage(
                db,
                key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(acc, "id", 0) or 0),
                model=model,
                usage=usage if isinstance(usage, dict) else {},
                public_platform=PLATFORM,
                storage=xaccounts.PLATFORM,
                error_kind=error,
                client_ip=_client_ip(request),
                use_case="xingchi-chat", seq=1,
                ttfb_ms=ttfb, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of_request(request),
                # 站点自己按 key 结算额度，本地账号余额只是展示；再扣一次会
                # 和站点侧的真实余额越差越多。Key 侧预算仍然要累计。
                deduct=False, charge_key=True,
            )
    except Exception:  # noqa: BLE001
        logger.exception("星驰记账失败")


async def _body_of(request) -> dict:
    raw = await request.body()
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return {}


def _session_key_of(request, body: dict) -> str:
    """算会话粘性键。

    优先级：明确的 `X-Session-Id` / `X-Conversation-Id` / `session_id`，
    然后是稳定的 `prompt_cache_key`，最后才从请求体构造有界指纹。
    `Idempotency-Key` 通常每个请求变化，不作为会话 ID，以免覆盖稳定的会话标识。
    """
    import hashlib

    try:
        headers = getattr(request, "headers", {}) or {}
        for name in ("x-session-id", "x-conversation-id", "session_id"):
            v = (headers.get(name) or "").strip() if hasattr(headers, "get") else ""
            if v:
                return "sid:" + v[:200]
    except Exception:  # noqa: BLE001
        pass

    parts: list[str] = []
    # Responses 请求可使用已有稳定 prompt_cache_key；缺少显式会话标识时，
    # 再用有界 input 构造内部指纹。
    cache_key = body.get("prompt_cache_key")
    if isinstance(cache_key, str) and cache_key.strip():
        return "pck:" + cache_key.strip()[:200]
    instr = body.get("instructions")
    if isinstance(instr, str) and instr:
        parts.append(instr[:400])

    def bounded(value, depth=0):
        """Keep the fallback signature small before JSON encoding large inputs."""
        if isinstance(value, str):
            return value[:128]
        if isinstance(value, dict):
            if depth >= 3:
                return {"_type": "object"}
            rows = []
            for key, item in value.items():
                rows.append((key, item))
                if len(rows) >= 8:
                    break
            rows.sort(key=lambda pair: str(pair[0]))
            return {str(key)[:64]: bounded(item, depth + 1) for key, item in rows}
        if isinstance(value, (list, tuple)):
            if depth >= 3:
                return {"_type": "array", "length": len(value)}
            return [bounded(item, depth + 1) for item in value[:3]]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return {"_type": type(value).__name__}

    items = body.get("input")
    if isinstance(items, list):
        for it in items[:2]:
            parts.append(json.dumps(bounded(it), ensure_ascii=False, sort_keys=True)[:400])
    msgs = body.get("messages") or []
    for m in msgs[:2]:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c[:400])
        else:
            parts.append(json.dumps(bounded(c), ensure_ascii=False, sort_keys=True)[:400])
    if not parts:
        return ""
    return "h:" + hashlib.sha1("\u0000".join(parts).encode("utf-8")).hexdigest()[:16]


def _has_context(body: dict, *, mode: str = "responses") -> bool:
    """Recognize continuity from the original history, before any folding.

    A client session header or prompt-cache key alone is only an identity. A
    single user prompt with system/developer instructions is a fresh allocation.
    Stateful references retain the existing explicit unsupported-history guard.
    """
    if any(body.get(name) for name in ("previous_response_id", "conversation", "conversation_id")):
        return True
    items = body.get("messages") if mode == "chat" else body.get("input")
    if not isinstance(items, list):
        return not isinstance(items, (str, type(None)))
    def ordinary_part(part):
        if not isinstance(part, dict):
            return False
        fields = {
            "text": {"type", "text"},
            "input_text": {"type", "text"},
            "input_image": {"type", "image_url", "detail", "file_id"},
            "image_url": {"type", "image_url"},
            "input_file": {"type", "file_data", "file_url", "filename", "file_id"},
            "file": {"type", "file"},
        }
        kind = part.get("type")
        if not isinstance(kind, str) or kind not in fields or not set(part) <= fields[kind]:
            return False
        if kind in ("text", "input_text"):
            return isinstance(part.get("text"), str)
        if kind == "image_url":
            image = part.get("image_url")
            if isinstance(image, str):
                return bool(image)
            return (isinstance(image, dict) and set(image) <= {"url", "detail"}
                    and isinstance(image.get("url"), str) and bool(image["url"])
                    and ("detail" not in image or isinstance(image["detail"], str)))
        media = part.get("file") if kind == "file" else part
        allowed = {"file_data", "file_url", "filename", "file_id"}
        if not isinstance(media, dict) or (kind == "file" and not set(media) <= allowed):
            return False
        sources = ("image_url", "file_id") if kind == "input_image" else ("file_data", "file_url", "file_id")
        return (all(isinstance(value, str) for key, value in media.items() if key != "type")
                and sum(bool(media.get(key)) for key in sources) == 1)
    user_turns = 0
    for item in items:
        if not isinstance(item, dict):
            return True
        role = item.get("role")
        kind = item.get("type")
        if kind not in (None, "message"):
            if role is None and ordinary_part(item):
                continue
            return True
        if role not in ("system", "developer", "user") or not set(item) <= {"type", "role", "content"}:
            return True
        content = item.get("content")
        if not isinstance(content, str) and (not isinstance(content, list) or not all(ordinary_part(part) for part in content)):
            return True
        if role == "user":
            user_turns += 1
            if user_turns > 1:
                return True
    return False


# ---------------------------------------------------------------------------
# chat/completions → responses 的请求体转换
# ---------------------------------------------------------------------------
def _chat_response_format_to_text(value):
    """Translate Chat JSON/text formatting to the Responses `text.format` shape."""
    if not isinstance(value, dict):
        raise _ChatConversionError("response_format", "expected a format object")
    kind = str(value.get("type") or "").strip().lower()
    if kind == "text":
        _chat_fields(value, {"type"}, "response_format")
        return {"type": "text"}
    if kind == "json_schema":
        _chat_fields(value, {"type", "json_schema"}, "response_format")
        source = value.get("json_schema")
        _chat_fields(source, {"name", "description", "schema", "strict"}, "response_format.json_schema")
        result = {"type": "json_schema"}
        for key in ("name", "description", "schema", "strict"):
            if key in source:
                result[key] = source[key]
        return result
    if kind == "json_object":
        _chat_fields(value, {"type"}, "response_format")
        # Responses-compatible permissive object schema for Chat's JSON mode.
        return {"type": "json_schema", "name": "json_object",
                "schema": {"type": "object", "additionalProperties": True},
                "strict": False}
    raise _ChatConversionError("response_format.type", "format has no verified equivalent")


class _ChatConversionError(ValueError):
    """A visible capability boundary, never a partially converted request."""

    def __init__(self, param: str, reason: str):
        self.param = param
        super().__init__(
            f"Cannot safely convert {param}: {reason}. "
            "Request was not forwarded; the original payload was not modified. "
            "Native /v1/responses input requires provider support for that form.")


def _chat_fields(value, allowed, path):
    if not isinstance(value, dict):
        raise _ChatConversionError(path, "expected an object")
    for key in value:
        if key not in allowed and value[key] is not None:
            raise _ChatConversionError(path + "." + key, "no equivalent Responses field")


def _chat_string(value, path, *, nonempty=False):
    if not isinstance(value, str) or (nonempty and not value):
        raise _ChatConversionError(path, "expected a nonempty string" if nonempty else "expected a string")
    return value


def _chat_parts(content, role, path):
    """Translate native media, retaining blocks, order, and image detail.

    Easy input messages retain assistant image history in its original role.
    This is a wire representation, not a claim that a provider/model accepts it.
    Audio/video/opaque extensions have no verified equivalent here: fail closed
    rather than dropping them or pretending their JSON is visible media.
    """
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        raise _ChatConversionError(path, "expected text or a content-block array")
    parts = []
    for index, part in enumerate(content):
        at = f"{path}[{index}]"
        if not isinstance(part, dict):
            raise _ChatConversionError(at, "expected a content-block object")
        kind = part.get("type")
        if kind in ("text", "input_text", "output_text"):
            _chat_fields(part, {"type", "text", "annotations"}, at)
            text = _chat_string(part.get("text"), at + ".text")
            parts.append({**part, "type": "output_text" if role == "assistant" else "input_text", "text": text})
        elif kind == "image_url":
            _chat_fields(part, {"type", "image_url"}, at)
            image = part.get("image_url")
            if isinstance(image, str):
                image = {"url": image}
            _chat_fields(image, {"url", "detail"}, at + ".image_url")
            image_part = {"type": "input_image", "image_url": _chat_string(
                image.get("url"), at + ".image_url.url", nonempty=True)}
            if "detail" in image:
                image_part["detail"] = image["detail"]
            parts.append(image_part)
        elif kind in ("file", "input_file", "input_image"):
            if kind == "file":
                _chat_fields(part, {"type", "file"}, at)
                media, target = part.get("file"), "input_file"
            else:
                media, target = part, kind
            keys = ({"type", "file_id", "file_data", "file_url", "filename"}
                    if target == "input_file" else {"type", "image_url", "file_id", "detail"})
            _chat_fields(media, keys, at)
            sources = ("file_id", "file_data", "file_url") if target == "input_file" else ("image_url", "file_id")
            if sum(isinstance(media.get(k), str) and bool(media[k]) for k in sources) != 1:
                raise _ChatConversionError(at, "media requires exactly one nonempty source")
            parts.append({**media, "type": target})
        elif kind == "refusal" and role == "assistant":
            _chat_fields(part, {"type", "refusal"}, at)
            parts.append({"type": "refusal", "refusal": _chat_string(part.get("refusal"), at + ".refusal")})
        else:
            raise _ChatConversionError(at + ".type", "unverified or unsupported content modality; it cannot be discarded or flattened")
    if role == "assistant" and any(p["type"] in ("input_image", "input_file") for p in parts):
        if any(p["type"] == "refusal" or "annotations" in p for p in parts):
            raise _ChatConversionError(path, "mixed assistant input media and output-only fields have no equivalent message shape")
        parts = [{**p, "type": "input_text"} if p["type"] == "output_text" else p for p in parts]
    return parts


def _chat_tool(value, path, *, choice=False):
    if not isinstance(value, dict) or value.get("type") not in ("function", "custom"):
        raise _ChatConversionError(path, "only function/custom tools have an equivalent Chat mapping")
    kind = value["type"]
    if kind in value:
        _chat_fields(value, {"type", kind}, path)
        definition = value[kind]
    else:
        definition = {k: v for k, v in value.items() if k != "type"}
    keys = {"name"} if choice else ({"name", "description", "parameters", "strict"}
                                        if kind == "function" else {"name", "description", "format"})
    _chat_fields(definition, keys, path + "." + kind)
    _chat_string(definition.get("name"), path + "." + kind + ".name", nonempty=True)
    return {"type": kind, **definition}


def _chat_tool_choice(value, path):
    if isinstance(value, str) and value in ("none", "auto", "required"):
        return value
    if isinstance(value, dict) and value.get("type") == "allowed_tools":
        nested = value.get("allowed_tools", value)
        _chat_fields(value, {"type", "allowed_tools"} if "allowed_tools" in value else {"type", "mode", "tools"}, path)
        _chat_fields(nested, {"type", "mode", "tools"}, path + ".allowed_tools")
        if nested.get("type") not in (None, "allowed_tools"):
            raise _ChatConversionError(path + ".allowed_tools.type", "invalid allowed_tools type")
        if nested.get("mode") not in ("auto", "required") or not isinstance(nested.get("tools"), list):
            raise _ChatConversionError(path, "invalid allowed_tools selection")
        return {"type": "allowed_tools", "mode": nested["mode"], "tools": [
            _chat_tool(t, f"{path}.tools[{i}]", choice=True) for i, t in enumerate(nested["tools"])]}
    return _chat_tool(value, path, choice=True)


def chat_to_responses(body: dict) -> dict:
    """Lossless supported Chat conversion; never silently drop unknown content.

    Preserve instruction roles in place, native image/file blocks, tool identity
    and schemas. Unsupported forms fail before account selection/network IO.
    Successful conversion alone does not establish upstream/model capability.
    """
    passthrough = {"model", "temperature", "top_p", "presence_penalty", "frequency_penalty",
                   "seed", "parallel_tool_calls", "user", "metadata", "reasoning", "text",
                   "instructions", "include", "truncation", "service_tier", "safety_identifier",
                   "prompt_cache_key", "prompt_cache_retention"}
    mapped = {"messages", "store", "stream", "max_tokens", "max_completion_tokens", "max_output_tokens",
              "tools", "tool_choice", "functions", "function_call", "response_format", "reasoning_effort",
              "n", "modalities", "logprobs", "top_logprobs", "stream_options", "verbosity"}
    _chat_fields(body, passthrough | mapped, "body")
    if body.get("stream") is not None and not isinstance(body["stream"], bool):
        raise _ChatConversionError("stream", "expected a boolean")
    for key, default in (("n", 1), ("modalities", ["text"]), ("logprobs", False), ("top_logprobs", 0)):
        if body.get(key) is not None and body[key] != default:
            raise _ChatConversionError(key, "requested output feature has no equivalent Chat response conversion")
    if body.get("stream_options") is not None:
        _chat_fields(body["stream_options"], {"include_usage"}, "stream_options")
        if body["stream_options"].get("include_usage") is not None and not isinstance(body["stream_options"]["include_usage"], bool):
            raise _ChatConversionError("stream_options.include_usage", "expected a boolean")
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        raise _ChatConversionError("messages", "expected a nonempty message array")
    # Detach retained nested schema/media/metadata from the caller as well.
    body = copy.deepcopy(body)
    msgs = body["messages"]
    out = {key: body[key] for key in passthrough if key in body and body[key] is not None}
    items, calls, completed, legacy = [], {}, set(), {}
    explicit_ids = {tc.get("id") for m in msgs if isinstance(m, dict) and isinstance(m.get("tool_calls"), list)
                    for tc in m["tool_calls"] if isinstance(tc, dict) and isinstance(tc.get("id"), str)}
    for index, m in enumerate(msgs):
        at = f"messages[{index}]"
        if not isinstance(m, dict):
            raise _ChatConversionError(at, "expected a message object")
        role = m.get("role")
        if role not in ("system", "developer", "user", "assistant", "tool", "function"):
            raise _ChatConversionError(at + ".role", "unknown role cannot be reassigned")
        allowed = {"role", "content", "id"}
        if role == "assistant":
            allowed |= {"tool_calls", "function_call", "refusal"}
        elif role == "tool":
            allowed |= {"tool_call_id", "name"}
        elif role == "function":
            allowed |= {"name"}
        _chat_fields(m, allowed, at)
        content = m.get("content")
        if role in ("tool", "function"):
            cid = m.get("tool_call_id")
            if role == "function":
                name = _chat_string(m.get("name"), at + ".name", nonempty=True)
                pending = [c for c in legacy.get(name, []) if c not in completed]
                if len(pending) != 1:
                    raise _ChatConversionError(at, "legacy function result has no unique preceding call")
                cid = pending[0]
            _chat_string(cid, at + ".tool_call_id", nonempty=True)
            if cid not in calls or cid in completed:
                raise _ChatConversionError(at + ".tool_call_id", "result requires one matching preceding, unanswered call")
            kind, name = calls[cid]
            if m.get("name") is not None and m["name"] != name:
                raise _ChatConversionError(at + ".name", "tool result name conflicts with the referenced call")
            item = {"type": kind + "_call_output" if kind == "function" else "custom_tool_call_output",
                    "call_id": cid, "output": content if isinstance(content, str) else _chat_parts(content, "tool", at + ".content")}
            completed.add(cid)
            if "id" in m:
                item["id"] = m["id"]
            items.append(item)
            continue
        parts = _chat_parts(content, role, at + ".content") if content is not None else []
        if m.get("refusal") is not None:
            parts += _chat_parts([{"type": "refusal", "refusal": m["refusal"]}], role, at + ".refusal")
            # Revalidate the complete assistant message, including output-only refusal.
            if any(p["type"] in ("input_image", "input_file") for p in parts):
                raise _ChatConversionError(at, "assistant media and refusal cannot share an equivalent message shape")
        tool_calls = m.get("tool_calls")
        if tool_calls is not None and not isinstance(tool_calls, list):
            raise _ChatConversionError(at + ".tool_calls", "expected an array")
        if parts or content is not None or "id" in m:
            items.append({"type": "message", "role": role, "content": parts,
                          **({"id": m["id"]} if "id" in m else {})})
        elif role != "assistant" or not (tool_calls or m.get("function_call")):
            raise _ChatConversionError(at + ".content", "missing message content")
        if m.get("function_call") is not None:
            if tool_calls:
                raise _ChatConversionError(at, "legacy and modern tool calls cannot be combined in one message")
            _chat_fields(m["function_call"], {"name", "arguments"}, at + ".function_call")
            legacy_name = _chat_string(m["function_call"].get("name"), at + ".function_call.name", nonempty=True)
            cid = f"chat_function_call_{index}"
            while cid in explicit_ids:
                cid += "_"
            tool_calls = [{"id": cid, "type": "function", "function": m["function_call"]}]
            legacy.setdefault(legacy_name, []).append(cid)
        for slot, tc in enumerate(tool_calls or []):
            where = f"{at}.tool_calls[{slot}]"
            _chat_fields(tc, {"id", "type", "function", "custom"}, where)
            kind = tc.get("type", "function" if "function" in tc else None)
            if kind not in ("function", "custom"):
                raise _ChatConversionError(where + ".type", "tool-call type has no equivalent mapping")
            if ("custom" if kind == "function" else "function") in tc:
                raise _ChatConversionError(where, "conflicting tool-call payloads")
            call = tc.get(kind)
            value_key = "arguments" if kind == "function" else "input"
            _chat_fields(call, {"name", value_key}, where + "." + kind)
            cid = _chat_string(tc.get("id"), where + ".id", nonempty=True)
            if cid in calls:
                raise _ChatConversionError(where + ".id", "duplicate call identity")
            name = _chat_string(call.get("name"), where + "." + kind + ".name", nonempty=True)
            value = _chat_string(call.get(value_key), where + "." + kind + "." + value_key)
            calls[cid] = (kind, name)
            items.append({"type": "function_call" if kind == "function" else "custom_tool_call",
                          "call_id": cid, "name": name, value_key: value})
    out.update(input=items, store=False, stream=bool(body.get("stream")))
    limits = [body[k] for k in ("max_completion_tokens", "max_tokens", "max_output_tokens") if body.get(k) is not None]
    if limits:
        if any(v != limits[0] for v in limits):
            raise _ChatConversionError("max_completion_tokens", "conflicting output-token limits")
        out["max_output_tokens"] = limits[0]
    if body.get("tools") is not None and body.get("functions") is not None:
        raise _ChatConversionError("tools", "legacy and modern tool definitions conflict")
    tools = body.get("tools")
    if body.get("functions") is not None:
        if not isinstance(body["functions"], list):
            raise _ChatConversionError("functions", "expected an array")
        tools = [{"type": "function", "function": fn} for fn in body["functions"]]
    if tools is not None:
        if not isinstance(tools, list):
            raise _ChatConversionError("tools", "expected an array")
        out["tools"] = [_chat_tool(t, f"tools[{i}]") for i, t in enumerate(tools)]
    if body.get("response_format") is not None:
        converted = _chat_response_format_to_text(body["response_format"])
        text = out.setdefault("text", {})
        if not isinstance(text, dict) or ("format" in text and text["format"] != converted):
            raise _ChatConversionError("response_format", "conflicting text format constraints")
        text["format"] = converted
    if body.get("verbosity") is not None:
        text = out.setdefault("text", {})
        if not isinstance(text, dict) or ("verbosity" in text and text["verbosity"] != body["verbosity"]):
            raise _ChatConversionError("verbosity", "conflicting text verbosity constraints")
        text["verbosity"] = body["verbosity"]
    if body.get("reasoning_effort") is not None:
        effort = _chat_string(body["reasoning_effort"], "reasoning_effort", nonempty=True).strip().lower()
        if not effort:
            raise _ChatConversionError("reasoning_effort", "expected a nonempty effort")
        reasoning = out.setdefault("reasoning", {})
        if not isinstance(reasoning, dict) or ("effort" in reasoning and reasoning["effort"] != effort):
            raise _ChatConversionError("reasoning_effort", "conflicting reasoning constraints")
        reasoning["effort"] = effort
    choice = body.get("tool_choice")
    if body.get("function_call") is not None:
        if choice is not None:
            raise _ChatConversionError("tool_choice", "legacy and modern tool selections conflict")
        choice = body["function_call"]
        if isinstance(choice, dict):
            choice = {"type": "function", "function": choice}
    if choice is not None:
        out["tool_choice"] = _chat_tool_choice(choice, "tool_choice")
    return out


# ---------------------------------------------------------------------------
# Responses SSE → chat/completions SSE 的响应转换
# ---------------------------------------------------------------------------
def _sse(obj) -> bytes:
    if isinstance(obj, (dict, list)):
        return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")
    return ("data: " + str(obj) + "\n\n").encode("utf-8")


def _upstream_error(raw=None, *, code="upstream_error", message="upstream failed") -> dict:
    raw = raw if isinstance(raw, dict) else {}
    error = {k: raw[k] for k in ("message", "type", "code", "param") if k in raw}
    error["message"] = error.get("message") or message
    error["type"] = error.get("type") or "api_error"
    error["code"] = error.get("code") or code
    return error


def _mark_response_error(state: dict, error: dict, *, status="error") -> None:
    if not state.get("terminal_received"):
        state["status"] = status
    state.setdefault("terminal_received", False)
    state["error"] = error
    state["error_kind"] = error["code"]


def _capture_response_event(event: dict, usage_sink, state: dict) -> None:
    """Certify one semantic terminal, shared by relay, aggregation and billing."""
    if state.get("terminal_received"):
        return
    try:
        status = _terminal_status(event)
    except _SSEProtocolError as exc:
        _mark_response_error(state, _upstream_error(code="upstream_protocol_error", message=str(exc)))
        return
    if status is None:
        return
    response = event.get("response") or {}
    if not isinstance(response, dict):
        response = {}
    if usage_sink is not None:
        usage_sink.update(_extract_usage(response))
    state.update(status=status, terminal_received=True, error_kind="",
                 response_has_error=bool(response.get("error")))
    # 记下「这个 response id 之后的历史」，供下一轮的 `previous_response_id` 还原。
    # 上游的 id 原样透传给客户端，客户端回传的就是它，所以键必须是 `response.id`。
    if status in {"completed", "incomplete"} and not response.get("error"):
        seed = state.get("stateful_seed")
        response_id = response.get("id")
        if seed is not None and isinstance(response_id, str):
            stateful.remember(response_id, seed, response.get("output"),
                              owner=state.get("stateful_owner", ""))
    if status in {"failed", "cancelled", "error"}:
        raw = response.get("error") if status != "error" else event.get("error")
        if not isinstance(raw, dict) and status == "error":
            raw = {k: event[k] for k in ("code", "message", "param") if k in event}
        _mark_response_error(state, _upstream_error(raw,
            code="upstream_cancelled" if status == "cancelled" else "upstream_error"))
        # **上游为什么失败，必须落到日志里**。
        #
        # 原来只把它塞进响应体转发给客户端，网关侧一个字都不记：用户报
        # 「5 分钟、0 token」，这边只剩一个 error_kind（有时还是上游自己
        # 的 code，比如 `stream_timeout`），查不到任何原因。这里记 code 与
        # 截断后的 message —— 只记上游给的那两段，不落请求体、不落密钥。
        detail = state.get("error")
        detail = detail if isinstance(detail, dict) else {}
        logger.warning("星驰上游终态异常 status=%s code=%s message=%s",
                       status, detail.get("code", ""),
                       str(detail.get("message", ""))[:300])
        if str(detail.get("code") or "") in ("rate_limit_exceeded", "rate_limited"):
            # 流式跑到一半被限流同样是「出口被限」的信号，一样要退避
            _note_rate_limit("terminal_rate_limit")
        elif str(detail.get("code") or "") in ("upstream_error", "upstream_transport_error"):
            # 「Upstream service temporarily unavailable」是站点自己在过载时回的终态。
            # 单条不改全局策略，但连出几条就说明站点跪了 —— 让后面的请求先退避，
            # 别一路撞上去（客户端看到的会是 429 + Retry-After，比随机失败好懂）。
            _note_upstream_error("terminal_upstream_error")
    elif status == "incomplete":
        details = response.get("incomplete_details") or {}
        state["incomplete_reason"] = details.get("reason") if isinstance(details, dict) else None


def _chat_usage(usage: dict) -> dict:
    result = {k: usage.get(k, 0) for k in ("prompt_tokens", "completion_tokens", "total_tokens")}
    if "cached_tokens" in usage:
        result["prompt_tokens_details"] = {"cached_tokens": usage["cached_tokens"]}
    return result


class _ChatStreamShim:
    """把 Responses 事件翻译成 Chat；工具参数必须按显式身份关联。"""

    def __init__(self, model: str, *, want_reasoning: bool = True, response_state=None,
                 include_usage: bool = False):
        self.model = model
        self.want_reasoning = want_reasoning
        self.started = False
        self.tool_index = -1
        self.finish = None
        self.usage: dict = {}
        self.error = None
        self.done = False
        self.state = response_state if response_state is not None else {}
        self.include_usage = include_usage is True
        self._tool_ids: dict[tuple, int] = {}
        self._tools: list[dict] = []
        self._text_parts: list[str] = []
        self._content_length = 0
        self._content_has_astral = False
        self._refusal_parts: list[str] = []
        self._reasoning_summary_parts: list[str] = []
        self._reasoning_text_parts: list[str] = []
        self._text_slots: list[dict] = []
        self._text_ids: dict[tuple, int] = {}
        self._output_items: list[dict] = []
        self._output_ids: dict[tuple, int] = {}

    def _chunk(self, delta: dict, finish=None) -> dict:
        obj = {
            "id": "chatcmpl-xingchi", "object": "chat.completion.chunk",
            "created": int(time.time()), "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        if self.include_usage:
            obj["usage"] = None
        return obj

    def _ending(self) -> list[bytes]:
        out = []
        if self.include_usage and self.usage:
            obj = self._chunk({})
            obj.update(choices=[], usage=_chat_usage(self.usage))
            out.append(_sse(obj))
        return out + [b"data: [DONE]\n\n"]

    def fail(self, error: dict) -> list[bytes]:
        if self.done:
            return []
        self.done, self.error = True, error
        if error.get("code") == "upstream_protocol_error":
            # A syntactic completed event cannot certify an invalid tool call.
            self.state.update(status="error", terminal_received=False)
        _mark_response_error(self.state, error)
        return [_sse({"error": error})] + self._ending()

    def end(self) -> list[bytes]:
        return self.fail(_upstream_error(code="upstream_incomplete_stream",
                                        message="upstream stream ended without a terminal response"))

    @staticmethod
    def _identities(event, item=None) -> dict:
        pairs = [(k, event[k]) for k in ("item_id", "output_index", "call_id") if k in event]
        if item is not None:
            pairs += [("item_id", item["id"])] if "id" in item else []
            pairs += [("call_id", item["call_id"])] if "call_id" in item else []
        ids = {}
        for key, value in pairs:
            valid = (isinstance(value, int) and not isinstance(value, bool) and value >= 0
                     if key == "output_index" else isinstance(value, str) and bool(value.strip()))
            if not valid or (key in ids and ids[key] != value):
                raise _SSEProtocolError("invalid or conflicting function-call identity")
            ids[key] = value
        if not ids:
            raise _SSEProtocolError("function-call identity is missing")
        return ids

    def _tool(self, event, item=None):
        ids = self._identities(event, item)
        known = {self._tool_ids[(k, v)] for k, v in ids.items() if (k, v) in self._tool_ids}
        if len(known) > 1 or (item is None and (not known or any(
                (k, v) not in self._tool_ids for k, v in ids.items()))):
            raise _SSEProtocolError("unknown or conflicting function-call identity")
        new = not known
        if new:
            if len(self._tools) >= 4096:
                raise _SSEProtocolError("too many function calls in one response")
            index = len(self._tools)
            slot = {"ids": {}, "payload": "", "name": "", "kind": ""}
            self._tools.append(slot)
            self.tool_index = index
        else:
            index = next(iter(known))
            slot = self._tools[index]
        if any(k in slot["ids"] and slot["ids"][k] != v for k, v in ids.items()):
            raise _SSEProtocolError("conflicting function-call identity")
        slot["ids"].update(ids)
        for key, value in ids.items():
            self._tool_ids[(key, value)] = index
        return index, slot, new

    def _remember_output(self, event, item, *, final=False):
        if not isinstance(item.get("type"), str):
            raise _SSEProtocolError("upstream output item type must be a string")
        fields = {
            "message": {"role", "content"},
            "reasoning": {"summary", "content"},
            "function_call": {"call_id", "name", "arguments"},
            "custom_tool_call": {"call_id", "name", "input"},
        }.get(item["type"])
        metadata = set()
        if item["type"] == "reasoning":
            metadata.add("encrypted_content")
            if item.get("encrypted_content") not in (None, ""):
                raise _SSEProtocolError("encrypted reasoning cannot be represented as Chat text")
        if item["type"] in {"function_call", "custom_tool_call"}:
            metadata.update({"caller", "async", "namespace"})
            if (item.get("caller") not in (None, {"type": "direct"})
                    or item.get("async") is not None and item.get("async") is not False
                    or item.get("namespace") not in (None, "")):
                raise _SSEProtocolError("unsupported upstream tool execution metadata for Chat")
        if fields is None or set(item) - fields - metadata - {"type", "id", "status"}:
            raise _SSEProtocolError("unsupported upstream output item fields for Chat")
        ids = self._identities(event, item)
        known = {self._output_ids[(key, value)] for key, value in ids.items() if (key, value) in self._output_ids}
        if len(known) > 1:
            raise _SSEProtocolError("conflicting output item identity")
        if known:
            index = next(iter(known))
            slot = self._output_items[index]
            if slot["kind"] != item.get("type") or any(
                    key in slot["ids"] and slot["ids"][key] != value for key, value in ids.items()):
                raise _SSEProtocolError("conflicting output item kind or identity")
        else:
            if len(self._output_items) >= 4096:
                raise _SSEProtocolError("too many output items in one response")
            index = len(self._output_items)
            slot = {"ids": {}, "kind": item.get("type"), "status": None}
            self._output_items.append(slot)
        if "status" in item:
            status = item["status"]
            if not isinstance(status, str) or status not in {"in_progress", "completed", "incomplete", "failed", "cancelled"}:
                raise _SSEProtocolError("invalid output item status")
            slot["status"] = status
        elif final and slot["status"] == "in_progress":
            slot["status"] = None
        slot["ids"].update(ids)
        for key, value in ids.items():
            self._output_ids[(key, value)] = index

    @staticmethod
    def _validate_arguments(arguments):
        # Only Responses function_call -> Chat function arguments are JSON
        # objects. Native custom_tool_call input remains opaque and untouched.
        try:
            def invalid_constant(_value):
                raise ValueError("non-JSON number")
            value = json.loads(arguments, parse_constant=invalid_constant)
        except (ValueError, TypeError) as exc:
            raise _SSEProtocolError("completed function-call arguments are not valid JSON") from exc
        if not isinstance(value, dict):
            raise _SSEProtocolError("completed function-call arguments must be a JSON object")

    def _tool_payload(self, index, slot, value, out, *, final=False):
        if not isinstance(value, str):
            raise _SSEProtocolError("tool-call payload must be a string")
        if final:
            if not value.startswith(slot["payload"]):
                raise _SSEProtocolError("tool-call final payload conflicts with emitted payload")
            value = value[len(slot["payload"]):]
        if value:
            slot["payload"] += value
            field = "arguments" if slot["kind"] == "function" else "input"
            out.append(_sse(self._chunk({"tool_calls": [{
                "index": index, slot["kind"]: {field: value},
            }]})))

    def _tool_item(self, event, item, out, *, final=False):
        index, slot, new = self._tool(event, item)
        kind = {"function_call": "function", "custom_tool_call": "custom"}.get(item.get("type"))
        if kind is None or (slot["kind"] and slot["kind"] != kind):
            raise _SSEProtocolError("unsupported or conflicting tool-call kind")
        slot["kind"] = kind
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or not call_id.strip():
            raise _SSEProtocolError("tool-call call_id is missing")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise _SSEProtocolError("tool-call name is missing")
        if slot["name"] and slot["name"] != name:
            raise _SSEProtocolError("tool-call name conflicts with emitted name")
        slot["name"] = name
        field = "arguments" if kind == "function" else "input"
        value = item.get(field)
        if not isinstance(value, str):
            raise _SSEProtocolError("tool-call payload must be a string")
        if new:
            out.append(_sse(self._chunk({"tool_calls": [{
                "index": index, "id": call_id,
                "type": kind, kind: {"name": name, field: ""},
            }]})))
        if final:
            self._tool_payload(index, slot, value, out, final=True)
        elif new:
            self._tool_payload(index, slot, value, out)
        elif value and value != slot["payload"]:
            raise _SSEProtocolError("duplicate tool-call item has conflicting payload")

    @staticmethod
    def _part_text(part, *, summary=False, reasoning=False):
        if not isinstance(part, dict):
            raise _SSEProtocolError("upstream content part must be an object")
        typ = part.get("type")
        if not isinstance(typ, str):
            raise _SSEProtocolError("upstream content part type must be a string")
        fields = ({"summary_text": "text"} if summary else {"reasoning_text": "text"}
                  if reasoning else {"output_text": "text", "refusal": "refusal"})
        field = fields.get(typ)
        if field is None:
            raise _SSEProtocolError("unsupported upstream content part for Chat")
        if set(part) - {"type", field, "annotations", "logprobs"}:
            raise _SSEProtocolError("unsupported upstream content part fields for Chat")
        _ChatStreamShim._text_metadata(part)
        if typ != "output_text" and any(part.get(k) for k in ("annotations", "logprobs")):
            raise _SSEProtocolError("unsupported metadata on upstream non-content text")
        value = part.get(field)
        if not isinstance(value, str):
            raise _SSEProtocolError("upstream text content must be a string")
        return value

    @staticmethod
    def _text_metadata(value):
        for key in ("annotations", "logprobs"):
            if key in value and value[key] is not None and not isinstance(value[key], list):
                raise _SSEProtocolError("upstream text metadata must be an array")

    @staticmethod
    def _annotation(value):
        fields = {"type", "start_index", "end_index", "title", "url"}
        if not isinstance(value, dict) or set(value) != fields or value["type"] != "url_citation":
            raise _SSEProtocolError("unsupported upstream annotation for Chat")
        start, end = value["start_index"], value["end_index"]
        if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in (start, end)) or end < start:
            raise _SSEProtocolError("invalid upstream citation offsets")
        if not all(isinstance(value[k], str) for k in ("title", "url")):
            raise _SSEProtocolError("invalid upstream citation text")
        return {"type": "url_citation", "url_citation": {k: value[k] for k in ("start_index", "end_index", "title", "url")}}

    @staticmethod
    def _logprob(value, *, top=False):
        fields = {"token", "logprob", "bytes"} | (set() if top else {"top_logprobs"})
        if not isinstance(value, dict) or set(value) - fields or not isinstance(value.get("token"), str):
            raise _SSEProtocolError("unsupported upstream token logprob for Chat")
        number = value.get("logprob")
        if not isinstance(number, (int, float)) or isinstance(number, bool) or not (-float("inf") < number < float("inf")):
            raise _SSEProtocolError("invalid upstream token logprob")
        raw = value.get("bytes")
        if raw is not None and (not isinstance(raw, list) or any(
                not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 255 for v in raw)):
            raise _SSEProtocolError("invalid upstream token bytes")
        result = dict(value)
        if not top:
            alternatives = value.get("top_logprobs", [])
            if not isinstance(alternatives, list):
                raise _SSEProtocolError("invalid upstream top logprobs")
            result["top_logprobs"] = [_ChatStreamShim._logprob(v, top=True) for v in alternatives]
        return result

    def _metadata(self, event, slot, out, *, final=False, annotation_index=None):
        self._text_metadata(event)
        for key, convert in (("annotations", self._annotation), ("logprobs", self._logprob)):
            if key not in event or event[key] is None:
                continue
            values = [convert(v) for v in event[key]]
            emitted = slot.setdefault(key, [])
            if key == "annotations" and annotation_index is not None:
                if not isinstance(annotation_index, int) or isinstance(annotation_index, bool) or annotation_index < 0:
                    raise _SSEProtocolError("invalid upstream annotation index")
                if annotation_index > len(emitted) or len(values) != 1:
                    raise _SSEProtocolError("unknown upstream annotation index")
                if annotation_index < len(emitted):
                    if emitted[annotation_index] != values[0]:
                        raise _SSEProtocolError("conflicting upstream annotation")
                    continue
            elif final or key == "annotations":
                if values[:len(emitted)] != emitted:
                    raise _SSEProtocolError("completed text metadata conflicts with emitted metadata")
                values = values[len(emitted):]
            if values:
                emitted.extend(values)
            if values and key == "logprobs":
                obj = self._chunk({})
                obj["choices"][0]["logprobs"] = {"content": values}
                out.append(_sse(obj))
        self._flush_annotations(slot, out, final=final)

    def _flush_annotations(self, slot, out, *, final=False):
        annotations = slot.get("annotations", [])
        if not annotations:
            return
        if slot.get("multiple_text_parts"):
            raise _SSEProtocolError("citation offsets across multiple text parts are ambiguous")
        if slot.get("content_contiguous") is False:
            raise _SSEProtocolError("upstream citation text is not contiguous in Chat content")
        # The official schemas say index "in the message" but do not fix
        # code-point versus UTF-16 units. Never guess a non-BMP prefix shift.
        if slot.get("base_units_ambiguous"):
            raise _SSEProtocolError("citation offset units after a non-BMP prefix are ambiguous")
        length = slot.get("final_text_limit", sum(2 if ord(c) > 0xffff else 1 for c in slot["payload"]))
        if final and any(a["url_citation"]["end_index"] > length for a in annotations):
            raise _SSEProtocolError("upstream citation exceeds its text part")
        if "content_base" not in slot:
            if final:
                raise _SSEProtocolError("upstream citation has no verified text position")
            return
        count = slot.get("annotation_count", 0)
        values = []
        for annotation in annotations[count:]:
            citation = annotation["url_citation"]
            if citation["end_index"] > length:
                break
            values.append({"type": "url_citation", "url_citation": {**citation,
                "start_index": citation["start_index"] + slot["content_base"],
                "end_index": citation["end_index"] + slot["content_base"]}})
        if values:
            slot["annotation_count"] = count + len(values)
            out.append(_sse(self._chunk({"annotations": values})))

    def _text_slot(self, event, channel):
        content_index = event.get("content_index", event.get("summary_index", 0))
        if not isinstance(content_index, int) or isinstance(content_index, bool) or content_index < 0:
            raise _SSEProtocolError("invalid text content identity")
        ids = {key: event[key] for key in ("item_id", "output_index") if key in event}
        for key, ident in ids.items():
            valid = (isinstance(ident, int) and not isinstance(ident, bool) and ident >= 0
                     if key == "output_index" else isinstance(ident, str) and bool(ident.strip()))
            if not valid:
                raise _SSEProtocolError("invalid text output identity")
        if ids:
            self._remember_output(ids, {"type": "reasoning" if channel.startswith("reasoning_") else "message"})
        aliases = [(channel, content_index, key, ident) for key, ident in ids.items()]
        fallback = (channel, content_index, "unidentified", 0)
        known = {self._text_ids[key] for key in aliases if key in self._text_ids}
        if not known and fallback in self._text_ids:
            candidate = self._text_ids[fallback]
            if not ids or not self._text_slots[candidate]["ids"]:
                known = {candidate}
        if len(known) > 1:
            raise _SSEProtocolError("conflicting text output identity")
        if known:
            index = next(iter(known))
            slot = self._text_slots[index]
        else:
            if len(self._text_slots) >= 4096:
                raise _SSEProtocolError("too many text parts in one response")
            index = len(self._text_slots)
            slot = {"ids": {}, "payload": ""}
            self._text_slots.append(slot)
        if any(key in slot["ids"] and slot["ids"][key] != ident for key, ident in ids.items()):
            raise _SSEProtocolError("conflicting text output identity")
        slot["ids"].update(ids)
        for key in aliases or [fallback]:
            self._text_ids[key] = index
        return slot

    def _text_value(self, event, value, out, field, *, final=False, summary=False):
        if not isinstance(value, str):
            raise _SSEProtocolError("upstream text must be a string")
        if field == "reasoning_content" and not self.want_reasoning:
            return
        channel = ("reasoning_summary" if summary else "reasoning_text") if field == "reasoning_content" else field
        slot = self._text_slot(event, channel)
        if event.get("_multiple_text_parts"):
            slot["multiple_text_parts"] = True
        if field != "content" and any(event.get(k) for k in ("annotations", "logprobs")):
            raise _SSEProtocolError("unsupported metadata on upstream non-content text")
        if final:
            if not value.startswith(slot["payload"]):
                raise _SSEProtocolError("completed text conflicts with emitted text")
            value = value[len(slot["payload"]):]
        if value:
            if field == "content":
                slot.setdefault("content_base", self._content_length)
                slot.setdefault("base_units_ambiguous", self._content_has_astral)
                if slot["content_base"] + len(slot["payload"]) != self._content_length:
                    slot["content_contiguous"] = False
                self._content_length += len(value)
                self._content_has_astral |= any(ord(c) > 0xffff for c in value)
            slot["payload"] += value
            parts = (self._text_parts if field == "content" else self._refusal_parts if field == "refusal"
                     else self._reasoning_summary_parts if summary else self._reasoning_text_parts)
            parts.append(value)
            out.append(_sse(self._chunk({field: value})))
        if field == "content":
            if event.get("content_index", 0) != 0 and (event.get("annotations") or slot.get("annotations")):
                raise _SSEProtocolError("citation offsets across multiple text parts are ambiguous")
            if final:
                slot.setdefault("content_base", self._content_length - len(slot["payload"]))
                slot.setdefault("base_units_ambiguous", self._content_has_astral and not slot["payload"])
            self._metadata(event, slot, out, final=final)

    def _message_item(self, event, item, out):
        if item.get("role") != "assistant" or not isinstance(item.get("content"), list):
            raise _SSEProtocolError("upstream message must contain assistant content parts")
        for index, part in enumerate(item["content"]):
            value = self._part_text(part)
            identity = {**event, "content_index": index, "_multiple_text_parts": len(item["content"]) > 1}
            if "id" in item:
                identity["item_id"] = item["id"]
            self._text_value({**identity, **{k: part[k] for k in ("annotations", "logprobs") if k in part}},
                             value, out, "refusal" if part["type"] == "refusal" else "content", final=True)

    def _reasoning_item(self, event, item, out):
        for key in ("summary", "content"):
            parts = item.get(key, [])
            if not isinstance(parts, list):
                raise _SSEProtocolError("unsupported upstream reasoning content for Chat")
            for index, part in enumerate(parts):
                summary = key == "summary"
                identity = {**event, "summary_index" if summary else "content_index": index}
                if "id" in item:
                    identity["item_id"] = item["id"]
                self._text_value(identity, self._part_text(part, summary=summary, reasoning=not summary),
                                 out, "reasoning_content", final=True, summary=summary)

    def _reconcile_text(self, values, emitted, out, field):
        text, prefix = "".join(values), "".join(emitted)
        if not text.startswith(prefix):
            raise _SSEProtocolError("terminal output text conflicts with emitted text")
        suffix = text[len(prefix):]
        if suffix:
            emitted.append(suffix)
            if field == "content":
                self._content_length += len(suffix)
                self._content_has_astral |= any(ord(c) > 0xffff for c in suffix)
            out.append(_sse(self._chunk({field: suffix})))

    def _terminal_output(self, response, out):
        output = response.get("output")
        if output is None:
            return
        if not isinstance(output, list):
            raise _SSEProtocolError("terminal output must be an array")
        def checked_slot(item, output_index, part_index, value, channel):
            identity = {"output_index": output_index,
                        "summary_index" if channel == "reasoning_summary" else "content_index": part_index}
            if "id" in item:
                identity["item_id"] = item["id"]
            slot = self._text_slot(identity, channel)
            if not value.startswith(slot["payload"]):
                raise _SSEProtocolError("terminal text conflicts with emitted text in the same part")
            return slot

        final_text, refusal, summary, reasoning = [], [], [], []
        has_text = has_refusal = has_summary = has_reasoning = False
        content_offset = 0
        prefix_has_astral = False
        for output_index, item in enumerate(output):
            if not isinstance(item, dict):
                raise _SSEProtocolError("upstream output item must be an object")
            self._remember_output({"output_index": output_index}, item, final=True)
            typ = item.get("type")
            if typ in {"function_call", "custom_tool_call"}:
                self._tool_item({"output_index": output_index}, item, out, final=True)
            elif typ == "message":
                if item.get("role") != "assistant" or not isinstance(item.get("content"), list):
                    raise _SSEProtocolError("upstream message must contain assistant content parts")
                for content_index, part in enumerate(item["content"]):
                    value = self._part_text(part)
                    slot = checked_slot(item, output_index, content_index, value,
                                        "refusal" if part["type"] == "refusal" else "content")
                    if part["type"] == "refusal":
                        has_refusal = True
                        refusal.append(value)
                    else:
                        has_text = True
                        final_text.append(value)
                        slot["multiple_text_parts"] = len(item["content"]) > 1
                        if slot["multiple_text_parts"] and (part.get("annotations") or slot.get("annotations")):
                            raise _SSEProtocolError("citation offsets across multiple text parts are ambiguous")
                        if "content_base" in slot and slot["content_base"] != content_offset:
                            raise _SSEProtocolError("terminal text position conflicts with emitted text")
                        slot.update(content_base=content_offset, base_units_ambiguous=prefix_has_astral,
                                    final_text_limit=sum(2 if ord(c) > 0xffff else 1 for c in value))
                        self._metadata(part, slot, out, final=True)
                        content_offset += len(value)
                        prefix_has_astral |= any(ord(c) > 0xffff for c in value)
            elif typ == "reasoning":
                parts = item.get("summary", [])
                content = item.get("content", [])
                if not isinstance(parts, list) or not isinstance(content, list):
                    raise _SSEProtocolError("unsupported upstream reasoning content for Chat")
                for index, part in enumerate(parts):
                    has_summary = True
                    value = self._part_text(part, summary=True)
                    checked_slot(item, output_index, index, value, "reasoning_summary")
                    summary.append(value)
                for index, part in enumerate(content):
                    has_reasoning = True
                    value = self._part_text(part, reasoning=True)
                    checked_slot(item, output_index, index, value, "reasoning_text")
                    reasoning.append(value)
            else:
                raise _SSEProtocolError("unsupported upstream output item for Chat")
        if has_text:
            self._reconcile_text(final_text, self._text_parts, out, "content")
        if has_refusal:
            self._reconcile_text(refusal, self._refusal_parts, out, "refusal")
        if has_summary and self.want_reasoning:
            self._reconcile_text(summary, self._reasoning_summary_parts, out, "reasoning_content")
        if has_reasoning and self.want_reasoning:
            self._reconcile_text(reasoning, self._reasoning_text_parts, out, "reasoning_content")

    def feed(self, event: dict) -> list[bytes]:
        if self.done:
            return []
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            return self.fail(_upstream_error(code="upstream_protocol_error",
                message="upstream event must have a string type"))
        out: list[bytes] = []
        etype = event.get("type") or ""
        if not self.started:
            self.started = True
            out.append(_sse(self._chunk({"role": "assistant"})))
        if not self.state.get("terminal_received"):
            _capture_response_event(event, None, self.state)
        if etype in _RESPONSE_TERMINALS | {"error"} and self.state.get("terminal_received"):
            # drain may already have certified this same terminal and sink.
            # Derive local wire usage without recertifying or accounting again.
            self.usage.update(_extract_usage(event.get("response")))
        if self.state.get("error_kind"):
            return out + self.fail(self.state["error"])
        try:
            self._text_metadata(event)
            if etype in ("response.output_text.delta", "response.refusal.delta"):
                self._text_value(event, event.get("delta"), out,
                                 "refusal" if etype == "response.refusal.delta" else "content")
            elif etype in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
                self._text_value(event, event.get("delta"), out, "reasoning_content",
                                 summary=etype.startswith("response.reasoning_summary"))
            elif etype in {"response.output_item.added", "response.output_item.done"}:
                item = event.get("item")
                if not isinstance(item, dict):
                    raise _SSEProtocolError("upstream output item must be an object")
                self._remember_output(event, item, final=etype.endswith(".done"))
                if item.get("type") in {"function_call", "custom_tool_call"}:
                    self._tool_item(event, item, out, final=etype.endswith(".done"))
                elif item.get("type") == "message":
                    self._message_item(event, item, out)
                elif item.get("type") == "reasoning":
                    self._reasoning_item(event, item, out)
                elif item.get("type") not in {"message", "reasoning"}:
                    raise _SSEProtocolError("unsupported upstream output item for Chat")
            elif etype in {"response.function_call_arguments.delta", "response.function_call_arguments.done",
                           "response.custom_tool_call_input.delta", "response.custom_tool_call_input.done"}:
                index, slot, _ = self._tool(event)
                kind = "custom" if etype.startswith("response.custom_tool_call_input.") else "function"
                if slot["kind"] != kind:
                    raise _SSEProtocolError("tool-call payload event conflicts with tool kind")
                field = "input" if kind == "custom" else "arguments"
                value = event.get("delta" if etype.endswith(".delta") else field)
                self._tool_payload(index, slot, value, out, final=etype.endswith(".done"))
            elif etype in _RESPONSE_TERMINALS | {"error"}:
                if self.state.get("error"):
                    return out + self.fail(self.state["error"])
                self._terminal_output(event.get("response") or {}, out)
                for slot in self._text_slots:
                    self._flush_annotations(slot, out, final=True)
                if self.state["status"] == "incomplete":
                    reason = self.state["incomplete_reason"]
                    if not isinstance(reason, str):
                        raise _SSEProtocolError("upstream incomplete reason must be a string")
                    self.finish = {"max_output_tokens": "length", "max_messages": "length",
                                   "content_filter": "content_filter"}.get(reason)
                    if self.finish is None:
                        return out + self.fail(_upstream_error(code="upstream_incomplete_response",
                            message="upstream incomplete reason cannot be represented as a Chat finish reason"))
                else:
                    if any(item["status"] not in {None, "completed"} for item in self._output_items):
                        raise _SSEProtocolError("completed response contains an unfinished output item")
                    for slot in self._tools:
                        if slot["kind"] == "function":
                            self._validate_arguments(slot["payload"])
                    self.finish = "tool_calls" if self.tool_index >= 0 else "stop"
                self.done = True
                out.append(_sse(self._chunk({}, self.finish)))
                out.extend(self._ending())
            elif etype in {"response.content_part.added", "response.content_part.done"}:
                part = event.get("part")
                value = self._part_text(part)
                self._text_value({**event, **{k: part[k] for k in ("annotations", "logprobs") if k in part}},
                                 value, out, "refusal" if part["type"] == "refusal" else "content", final=True)
            elif etype == "response.output_text.annotation.added":
                if "annotation_index" not in event:
                    raise _SSEProtocolError("upstream annotation index is missing")
                if event.get("content_index", 0) != 0:
                    raise _SSEProtocolError("citation offsets across multiple text parts are ambiguous")
                self._metadata({"annotations": [event.get("annotation")]},
                               self._text_slot(event, "content"), out, annotation_index=event["annotation_index"])
            elif etype in {"response.reasoning_summary_part.added", "response.reasoning_summary_part.done"}:
                self._text_value(event, self._part_text(event.get("part"), summary=True), out,
                                 "reasoning_content", final=True, summary=True)
            elif etype in {"response.output_text.done", "response.refusal.done",
                           "response.reasoning_summary_text.done", "response.reasoning_text.done"}:
                field = "refusal" if etype == "response.refusal.done" else "text"
                target = ("refusal" if etype == "response.refusal.done" else "reasoning_content"
                          if etype.startswith("response.reasoning") else "content")
                self._text_value(event, event.get(field), out, target, final=True,
                                 summary=etype.startswith("response.reasoning_summary"))
            elif etype not in {"response.created", "response.in_progress", "response.queued"}:
                raise _SSEProtocolError("unsupported upstream event for Chat")
        except _SSEProtocolError as exc:
            out.extend(self.fail(_upstream_error(code="upstream_protocol_error", message=str(exc))))
        return out


def _read_upstream_chunk(resp) -> bytes:
    # read1 returns available bytes without waiting for LF or a full buffer.
    read1 = getattr(resp, "read1", None)
    if callable(read1):
        return read1(64 * 1024)
    readline = getattr(resp, "readline", None)
    return readline() if callable(readline) else resp.read(64 * 1024)


def _drain(resp, *, response_state=None, usage_sink=None, observation=None, close_source=True) -> bytes:
    """Read JSON/SSE off-loop, retaining partial bytes and stopping at a terminal."""
    state = response_state if response_state is not None else {}
    raw, decoder, is_sse = bytearray(), _SSEDecoder(max_event_bytes=_SSE_MAX_EVENT_BYTES), None
    try:
        while True:
            fault = None
            try:
                chunk = _read_upstream_chunk(resp)
            except (OSError, TimeoutError, urllib.error.URLError, http.client.HTTPException) as exc:
                fault = exc
                observe.safe(observation, "transport_error", exc, stage="drain")
                partial = getattr(exc, "partial", b"")
                chunk = bytes(partial) if isinstance(partial, (bytes, bytearray)) else b""
            raw.extend(chunk)
            final = fault is not None or not chunk
            if is_sse is None:
                start = raw.lstrip()
                if not start and not final:
                    continue
                is_sse = not start.startswith(b"{")
                chunk = bytes(raw)
            try:
                if is_sse:
                    for event, end_offset in decoder.feed_with_offsets(chunk, final=final):
                        _capture_response_event(event, usage_sink, state)
                        if state.get("error_kind") == "upstream_protocol_error":
                            del raw[end_offset:]
                            return bytes(raw)
                        if state.get("terminal_received"):
                            del raw[end_offset:]
                            return bytes(raw)
                elif final:
                    obj = json.loads(bytes(raw).decode("utf-8"))
                    if not isinstance(obj, dict):
                        raise _SSEProtocolError("upstream response must be an object")
                    status = obj.get("status")
                    if isinstance(status, str) and status in {"completed", "incomplete", "failed", "cancelled"}:
                        _capture_response_event({"type": "response." + obj["status"], "response": obj}, usage_sink, state)
                    elif isinstance(obj.get("error"), dict):
                        _capture_response_event({"type": "error", "error": obj["error"]}, usage_sink, state)
                    if state.get("terminal_received"):
                        return bytes(raw)
            except (ValueError, UnicodeError) as exc:
                message = str(exc) if isinstance(exc, _SSEProtocolError) else "upstream contains invalid JSON/UTF-8"
                _mark_response_error(state, _upstream_error(code="upstream_protocol_error", message=message))
                if is_sse:
                    del raw[decoder.consumed_bytes:]
                return bytes(raw)
            if final:
                if not state.get("terminal_received") and not state.get("error_kind"):
                    code = "upstream_transport_error" if fault is not None else "upstream_incomplete_stream"
                    _mark_response_error(state, _upstream_error(code=code,
                        message="upstream transport failed while reading the response" if fault is not None
                        else "upstream stream ended without a terminal response"))
                return bytes(raw)
    finally:
        if close_source:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass


def _aggregate(raw: bytes, body: dict, mode: str, model: str,
               usage_sink: dict | None = None, response_state: dict | None = None) -> JSONResponse:
    """Aggregate only a certified response; HTTP200 and EOF cannot invent success."""
    state = response_state if response_state is not None else {}

    def failed(error):
        _mark_response_error(state, error)
        return JSONResponse(status_code=502, content={"error": error})

    if state.get("error_kind") and not state.get("terminal_received"):
        return failed(state["error"])
    if raw.lstrip().startswith(b"{"):
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            return failed(_upstream_error(code="upstream_protocol_error", message="upstream contains invalid JSON/UTF-8"))
        if mode == "responses" and isinstance(obj, dict):
            status = obj.get("status")
            if isinstance(status, str) and status in {"completed", "incomplete", "failed", "cancelled"}:
                _capture_response_event({"type": "response." + status, "response": obj}, usage_sink, state)
                if state.get("error_kind") != "upstream_protocol_error":
                    return JSONResponse(content=clean_response(obj))
                return failed(state["error"])
        if isinstance(obj, dict) and isinstance(obj.get("error"), dict):
            _capture_response_event({"type": "error", "error": obj["error"]}, usage_sink, state)
            return failed(state["error"])
        return failed(_upstream_error(code="upstream_incomplete_stream",
            message="upstream stream ended without a terminal response"))
    if mode == "responses":
        try:
            for event in _SSEDecoder(max_event_bytes=_SSE_MAX_EVENT_BYTES).feed(raw, final=True):
                _capture_response_event(event, usage_sink, state)
                if state.get("error_kind") == "upstream_protocol_error":
                    return failed(state["error"])
                if event.get("type") in _RESPONSE_TERMINALS:
                    # Keep original native fields and explicit semantic status,
                    # including a native failed or incomplete response object.
                    return JSONResponse(content=clean_response(event["response"]))
                if event.get("type") == "error":
                    return failed(state["error"])
        except _SSEProtocolError as exc:
            return failed(_upstream_error(code="upstream_protocol_error", message=str(exc)))
        return failed(_upstream_error(code="upstream_incomplete_stream",
            message="upstream stream ended without a terminal response"))

    # Chat aggregates the same lossless supported deltas as the streaming path.

    shim = _ChatStreamShim(model, response_state=state)
    content_parts: list[str] = []
    refusal_parts: list[str] = []
    reasoning_parts: list[str] = []
    annotations: list[dict] = []
    logprobs: list[dict] = []
    tool_by_index: dict[int, dict] = {}

    def translated():
        cleanup = TextCleanup()
        try:
            for event in _SSEDecoder(max_event_bytes=_SSE_MAX_EVENT_BYTES).feed(raw, final=True):
                for cleaned in cleanup.feed(event):
                    yield from shim.feed(cleaned)
                if shim.done:
                    break
        except _SSEProtocolError as exc:
            yield from shim.fail(_upstream_error(code="upstream_protocol_error", message=str(exc)))
        for cleaned in cleanup.finish():
            yield from shim.feed(cleaned)
        yield from shim.end()

    for chunk in translated():
        try:
            obj = json.loads(chunk.decode("utf-8")[5:].strip())
        except (ValueError, UnicodeError):
            continue
        for ch in obj.get("choices") or []:
            d = ch.get("delta") or {}
            annotations.extend(d.get("annotations") or [])
            logprobs.extend((ch.get("logprobs") or {}).get("content") or [])
            if d.get("content"):
                content_parts.append(d["content"])
            if d.get("refusal"):
                refusal_parts.append(d["refusal"])
            if d.get("reasoning_content"):
                reasoning_parts.append(d["reasoning_content"])
            for tc in d.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = tool_by_index.get(idx)
                if slot is None:
                    kind = tc["type"]
                    field = "arguments" if kind == "function" else "input"
                    slot = {"id": tc["id"], "type": kind, kind: {"name": "", field: ""}}
                    tool_by_index[idx] = slot
                kind = slot["type"]
                field = "arguments" if kind == "function" else "input"
                details = tc.get(kind) or {}
                if details.get("name"):
                    slot[kind]["name"] = details["name"]
                if details.get(field):
                    slot[kind][field] += details[field]
    if usage_sink is not None and shim.usage and usage_sink != shim.usage:
        usage_sink.update(shim.usage)
    if shim.error is not None:
        return JSONResponse(status_code=502, content={"error": shim.error})
    msg = {"role": "assistant", "content": "".join(content_parts)}
    if refusal_parts:
        msg["refusal"] = "".join(refusal_parts)
    if reasoning_parts:
        msg["reasoning_content"] = "".join(reasoning_parts)
    if annotations:
        msg["annotations"] = annotations
    if tool_by_index:
        msg["tool_calls"] = [tool_by_index[k] for k in sorted(tool_by_index)]
    return JSONResponse(content={
        "id": "chatcmpl-xingchi",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": shim.finish,
                     **({"logprobs": {"content": logprobs}} if logprobs else {})}],
        **({"usage": _chat_usage(shim.usage)} if shim.usage else {}),
    })


def _mark_first_byte(state: dict) -> None:
    """记下「第一个字节写给客户端」的时刻。

    原来 `ttfb_ms` 从来没被赋值，`_bill` 里 `ttfb = ttfb_ms or latency` 就把它
    兜成了总耗时 —— 于是控制台上「首字」永远等于「耗时」。流式请求的首字是
    真实存在的（客户端确实先收到数据），必须单独量。
    """
    if state.get("first_byte_at") is None:
        state["first_byte_at"] = time.perf_counter()


def _first_byte_ms(state: dict, started) -> int | None:
    first = state.get("first_byte_at")
    if not first or not started:
        return None
    try:
        return max(0, int((first - started) * 1000))
    except (TypeError, ValueError):
        return None


async def _relay(resp, *, mode: str, model: str, on_close=None, usage_sink=None, observation=None, response_state=None, close_source=None, chat_include_usage=False, prefetch: bytes = b"", on_fault=None):
    """Clean display text off-loop; preserve unaffected native event bytes."""
    from http.client import HTTPException
    state = response_state if response_state is not None else {}
    shim = _ChatStreamShim(model, response_state=state, include_usage=chat_include_usage) if mode == 'chat' else None
    decoder = _SSEDecoder(max_event_bytes=_SSE_MAX_EVENT_BYTES)
    text_cleanup = TextCleanup()
    pending_wire = bytearray()
    wire_start = 0
    accepted_wire_end = 0
    observation_buffer = bytearray()
    reason = 'eof'

    def accept(event):
        if shim is not None:
            return shim.feed(event)
        _capture_response_event(event, usage_sink, state)
        if state.get('error_kind') == 'upstream_protocol_error':
            raise _SSEProtocolError(state['error']['message'])
        return ()

    def decode(raw=b'', *, final=False):
        nonlocal decoder, accepted_wire_end, wire_start
        chunks = []
        if shim is None:
            pending_wire.extend(raw)
        terminal_offset = None
        if decoder is not None:
            offset_base = decoder.received_bytes
            rejected_event_start = None
            try:
                for event, end_offset in decoder.feed_with_offsets(raw, final=final):
                    rejected_event_start = accepted_wire_end
                    had_pending = text_cleanup.pending
                    cleaned_events = text_cleanup.feed(event)
                    for cleaned in cleaned_events:
                        chunks.extend(accept(cleaned))
                    if state.get('error_kind') == 'upstream_protocol_error' and (not state.get('terminal_received')):
                        terminal_offset = max(0, rejected_event_start - offset_base)
                        break
                    if shim is None:
                        length = end_offset - wire_start
                        if cleaned_events or not text_cleanup.pending:
                            original = bytes(pending_wire[:length])
                            del pending_wire[:length]
                            if (cleaned_events and not had_pending
                                    and len(cleaned_events) == 1
                                    and cleaned_events[0] == event):
                                chunks.append(original)
                            else:
                                chunks.extend(_sse(cleaned) for cleaned in cleaned_events)
                            wire_start = end_offset
                    accepted_wire_end = end_offset
                    rejected_event_start = None
                    if state.get('terminal_received') or (shim is not None and shim.done):
                        terminal_offset = end_offset - offset_base
                        break
                # Forward complete comment/heartbeat frames even without data.
                # Keep only the unfinished event buffered for text cleanup.
                if (shim is None and terminal_offset is None
                        and not text_cleanup.pending
                        and not decoder.data and not decoder.event_bytes):
                    length = decoder.consumed_bytes - wire_start
                    if length > 0:
                        chunks.append(bytes(pending_wire[:length]))
                        del pending_wire[:length]
                        wire_start = decoder.consumed_bytes
                if final and text_cleanup.pending:
                    flushed = text_cleanup.finish()
                    if shim is None:
                        length = decoder.consumed_bytes - wire_start
                        if length > 0:
                            del pending_wire[:length]
                        chunks.extend(_sse(cleaned) for cleaned in flushed)
                        wire_start = decoder.consumed_bytes
                    else:
                        for cleaned in flushed:
                            chunks.extend(accept(cleaned))
            except _SSEProtocolError as exc:
                error = _upstream_error(code='upstream_protocol_error', message=str(exc))
                if shim is not None:
                    chunks.extend(shim.fail(error))
                elif not state.get('terminal_received'):
                    _mark_response_error(state, error)
                terminal_offset = max(0, (rejected_event_start if rejected_event_start is not None else decoder.consumed_bytes) - offset_base)
                decoder = None
        return (chunks, terminal_offset)

    def observe_bytes(raw, *, final=False):
        """Feed complete SSE lines while accepting LF, CRLF, and bare CR."""
        if observation is None:
            return
        observation_buffer.extend(raw)
        while observation_buffer:
            lf = observation_buffer.find(b'\n')
            cr = observation_buffer.find(b'\r')
            ends = [i for i in (lf, cr) if i >= 0]
            if not ends:
                break
            end = min(ends)
            if observation_buffer[end] == 13 and end + 1 == len(observation_buffer) and (not final):
                break
            width = 2 if observation_buffer[end:end + 2] == b'\r\n' else 1
            line = bytes(observation_buffer[:end + width])
            del observation_buffer[:end + width]
            observe.safe(observation, 'feed_line', line)
        if final and observation_buffer:
            observe.safe(observation, 'feed_line', bytes(observation_buffer))
            observation_buffer.clear()

    # 首字节闸已经读过的那一块：先喂给它，后续仍然从 socket 读。
    buffered: list = [prefetch] if prefetch else []

    def read_decode():
        nonlocal buffered
        if buffered:
            raw = buffered.pop(0)
        else:
            read1 = getattr(resp, 'read1', None)
            if callable(read1):
                raw = read1(64 * 1024)
            else:
                readline = getattr(resp, 'readline', None)
                raw = readline() if callable(readline) else resp.read(64 * 1024)
        if not raw:
            return (b'', [], False)
        chunks, terminal_offset = decode(raw)
        terminal_seen = terminal_offset is not None
        if terminal_seen:
            raw = raw[:max(0, min(len(raw), terminal_offset))]
        observe_bytes(raw, final=bool(terminal_seen))
        return (raw, chunks, bool(terminal_seen))
    def finish_abandoned_read(_result):
        if on_close is not None:
            return _await_cleanup(on_close())
    try:
        terminal_seen = False
        while True:
            line, chunks, terminal_seen = await _thread_result(read_decode, on_abandoned=finish_abandoned_read)
            if not line and (not chunks) and (not terminal_seen):
                break
            for chunk in chunks:
                _mark_first_byte(state)
                yield chunk
            if terminal_seen:
                if shim is not None and shim.error is not None:
                    reason = 'error'
                break
        if not terminal_seen:
            final_chunks, _ = await _thread_result(decode, final=True)
            observe_bytes(b'', final=True)
            for chunk in final_chunks:
                _mark_first_byte(state)
                yield chunk
            if shim is None and state.get('terminal_received'):
                # The final data object may be complete without a blank line.
                _mark_first_byte(state)
                yield b'\n\n'
        if shim is not None:
            if not state.get('terminal_received'):
                for chunk in await _thread_result(shim.end):
                    _mark_first_byte(state)
                    yield chunk
        elif not state.get('terminal_received'):
            error = state.get('error')
            if not isinstance(error, dict):
                error = _upstream_error(code='upstream_incomplete_stream', message='upstream stream ended without a terminal response')
            _mark_response_error(state, error, status='eof')
            yield (b'\n\n' + _sse({'type': 'response.failed', 'response': {'status': 'failed', 'error': error}}))
    except (asyncio.CancelledError, GeneratorExit):
        reason = 'cancelled'
        raise
    except (OSError, TimeoutError, urllib.error.URLError, HTTPException) as exc:
        reason = 'error'
        # socket 读超时 = 上游**静默**太久（不是总量超时）。区分出来，才能让
        # 用户在日志里看到「上游不说话」，而不是笼统的「传输失败」。
        stalled = isinstance(exc, TimeoutError) or isinstance(
            getattr(exc, 'reason', None), TimeoutError)
        observe.safe(observation, 'transport_error', exc, stage='read')
        partial = getattr(exc, 'partial', b'')
        partial = bytes(partial) if isinstance(partial, (bytes, bytearray)) else b''
        final_chunks, terminal_offset = await _thread_result(decode, partial, final=True)
        if terminal_offset is not None:
            partial = partial[:max(0, min(len(partial), terminal_offset))]
        observe_bytes(partial, final=True)
        for chunk in final_chunks:
            yield chunk
        if state.get('terminal_received'):
            reason = 'eof'
            if shim is None:
                yield b'\n\n'
        else:
            error = state.get('error')
            if not isinstance(error, dict):
                if stalled:
                    error = _upstream_error(
                        code='timeout',
                        message='upstream sent no data for %.0fs' % _stream_idle_seconds())
                else:
                    error = _upstream_error(code='upstream_transport_error', message='upstream transport failed while reading the response')
            _mark_response_error(state, error)
            if stalled:
                logger.warning("星驰上游静默超时（%.0fs 无数据）：%s",
                               _stream_idle_seconds(), str(error.get('message'))[:200])
            # 读失败/静默超时是**这条链路**的问题：给这个号一个短冷却，别让下一条
            # 请求立刻又落到同一个号上（2026-12-10：同号连续 4 次 0 token 读失败）。
            # 只有「还没收到终态」才算链路的错 —— 已经收完终态再报错属于关闭噪音。
            if on_fault is not None:
                try:
                    await on_fault(str(error.get('code') or 'upstream_transport_error'))
                except Exception:  # noqa: BLE001 - 冷却失败不能影响收尾
                    pass
            if shim is not None:
                for chunk in shim.fail(error):
                    yield chunk
            else:
                yield (b'\n\n' + _sse({'type': 'response.failed', 'response': {'status': 'failed', 'error': error}}))
    except BaseException:
        reason = 'error'
        if not state.get('terminal_received'):
            _mark_response_error(state, _upstream_error(code='gateway_internal_error', message='gateway stream processing failed'))
        raise
    finally:
        if shim is not None and usage_sink is not None and getattr(shim, 'usage', None):
            usage_sink.update(shim.usage)
        if not state.get('status'):
            if reason == 'cancelled':
                # 客户端中途断开 = **这一轮没交货**，库里必须留痕。
                #
                # 原来这里写 `error_kind=''`，于是「客户端卡 5 分钟自己放弃」的
                # 请求落库后 error_kind 是空、token 全 0 —— 控制台「结果」列
                # 显示成功，用户看到一条「5 分钟完成、上下行 0 token」的假账
                # （2026-12-08 实测）。空 error_kind 的语义是「正常完成」，
                # 这里用 `client_disconnected`，前端已有对应文案「客户端断开」。
                state.update(status='client_closed', error_kind='client_disconnected',
                             client_closed=True)
            else:
                code = {'error': 'upstream_transport_error'}.get(reason, 'upstream_incomplete_stream')
                _mark_response_error(state, _upstream_error(code=code, message='upstream stream ended without a terminal response'), status=reason)
        cleanup = None
        if on_close is not None:
            try:
                cleanup = on_close()
            except BaseException:
                pass
        observe.safe(observation, 'finish', 'client_closed' if state.get('client_closed') else reason, http_status=200, error_kind=state.get('error_kind', ''))
        try:
            await _await_cleanup(cleanup)
        finally:
            if close_source is not None:
                await close_source()
            else:
                await _close_source(resp)


# ---------------------------------------------------------------------------
# Lossless history defaults to fold; all modes have final-send guards.
# ---------------------------------------------------------------------------
COMPACT_TURNS_ENV = "XINGCHI_COMPACT_TURNS"
COMPACTION_HEADER = "X-Xingchi-Compaction"


class CompactionBlocked(RuntimeError):
    """Cannot safely send this history; nothing is truncated or sent upstream."""


class ContextBudgetExceeded(RuntimeError):
    """请求体积超过上游上下文窗口，且发送前裁剪也放不下。

    2026-12-09：5.7 MB / 183 条的 Codex 请求直连上游同样被
    `context_length_exceeded` 打回 —— 也就是说这不是网关的转发问题，而是
    「这条请求本来就装不下」。区别在于：上游要等 20~30 秒才回，这里**发送前
    就地拒绝**，并把「多少 token、预算多少」直接写给客户端。
    """


def compact_turns_limit() -> int:
    """Legacy positive target; explicit nonpositive/invalid values disable by default."""
    raw = (os.environ.get(COMPACT_TURNS_ENV) or "").strip()
    try:
        value = int(raw) if raw else 0
    except (TypeError, ValueError):
        logger.warning("%s is not an integer; optional folding remains off", COMPACT_TURNS_ENV)
        value = 0
    return min(value, compaction.GATEWAY_CALL_LIMIT) if value > 0 else 0


def _compaction_policy() -> tuple[str, int]:
    """Explicit MODE/file wins; absent/blank legacy TURNS defaults to fold.

    Explicit nonpositive/invalid legacy TURNS retains the disabled fallback.
    Disabled means no budget folding, never legacy history.pack. Structural
    normalization and the native/reference/hard-budget send guard remain active.
    """
    raw = (os.environ.get(COMPACT_TURNS_ENV) or "").strip()
    default = "fold" if not raw or compact_turns_limit() > 0 else "off"
    mode = compaction.env_mode(default=default)
    return mode, compaction.env_turns() if mode in {"fold", "flatten_all"} else 0


def _count_model_turns(upstream_body: dict) -> int:
    """Conservative budget: native user + agent_message + native tool calls."""
    items = upstream_body.get("input")
    if isinstance(items, str):
        return 1  # Canonical string input is one native user message.
    if isinstance(items, list):
        return compaction.count_model_turns(items, mode="turns")
    msgs = upstream_body.get("messages")
    if isinstance(msgs, list):
        return compaction.count_model_turns(msgs, mode="turns")
    return 0


def _model_runs_of(upstream_body: dict) -> int:
    """Diagnostic normalized segments; not a substitute for the request budget."""
    items = upstream_body.get("input")
    if isinstance(items, list):
        return compaction.count_model_runs(items)
    msgs = upstream_body.get("messages")
    if isinstance(msgs, list):
        return compaction.count_model_runs(msgs)
    return 0


def _fold_noop_stats(upstream_body: dict) -> dict:
    """Report the actual unchanged request dimensions when folding is skipped."""
    items = upstream_body.get("input")
    item_count = len(items) if isinstance(items, (list, str)) else 0
    values = items if isinstance(items, list) else []
    budget = _count_model_turns(upstream_body)
    runs = _model_runs_of(upstream_body)
    tools = compaction.count_tool_calls(values)
    return {"before": budget, "after": budget,
            "model_runs_before": runs, "model_runs_after": runs,
            "items_before": item_count, "items_after": item_count,
            "tool_calls_before": tools, "tool_calls_after": tools, "folded": 0}


def _fold_body(upstream_body: dict, max_turns: int, *,
               aggressive: bool = False, compact_mode: str | None = None,
               hard_limit: int | None = None, force_tail: int | None = None) -> tuple[dict, dict]:
    """把超限的历史折叠成「pinned + 历史转录 + 尾部 K 回合」。

    不透明载荷、引用或预算不允许安全转换时返回 blocked_reason。
    禁止通过裁掉正文或缩小字符预算来伪装成折叠成功。

    `hard_limit` 默认 100（上游/网关硬限）；上游 400 收窄重试时传更小的
    new_target，避免“≤100 就放行”的回退把重试又变成原样发送。
    """
    items = upstream_body.get("input")
    item_count = len(items) if isinstance(items, (list, str)) else 0
    if not isinstance(items, list) or not items:
        return upstream_body, _fold_noop_stats(upstream_body)
    normalized, normalization = compaction.normalize_native_history(items)
    if normalization.get("blocked_reason"):
        return upstream_body, {**_fold_noop_stats(upstream_body), **normalization,
                               "items_before": item_count, "items_after": item_count}
    if normalized is not items:
        clean = dict(upstream_body)
        clean["input"] = normalized
        out, stats = _fold_body(clean, max_turns, aggressive=aggressive,
            compact_mode=compact_mode, hard_limit=hard_limit, force_tail=force_tail)
        stats = {**stats, **normalization,
            "before": _count_model_turns(upstream_body), "after": _count_model_turns(out),
            "folded": stats.get("folded", 0) + normalization["normalized"],
            "preserved_incomplete": stats.get("preserved_incomplete", 0)
                                      + normalization["preserved_incomplete"],
            "model_runs_before": _model_runs_of(upstream_body),
            "model_runs_after": _model_runs_of(out),
            "items_before": item_count,
            "items_after": len(out.get("input") or []),
            "tool_calls_before": compaction.count_tool_calls(items),
            "tool_calls_after": compaction.count_tool_calls(out.get("input") or [])}
        return out, stats
    if max_turns <= 0:
        return upstream_body, _fold_noop_stats(upstream_body)
    try:
        limit = int(hard_limit) if hard_limit is not None else compaction.GATEWAY_CALL_LIMIT
    except (TypeError, ValueError):
        limit = compaction.GATEWAY_CALL_LIMIT
    limit = max(1, min(limit, compaction.GATEWAY_CALL_LIMIT))
    if compaction.is_compaction_request(items):
        logger.info("星驰收到 compaction_trigger：原样透传，不做折叠")
        runs = compaction.count_model_runs(items)
        stats = {"skipped": "compaction_trigger", "model_runs_before": runs,
                 "model_runs_after": runs, "before": _count_model_turns(upstream_body),
                 "after": _count_model_turns(upstream_body),
                 "items_before": item_count, "items_after": item_count,
                 "tool_calls_before": compaction.count_tool_calls(items),
                 "tool_calls_after": compaction.count_tool_calls(items)}
        return upstream_body, stats

    base_digest = compaction.env_digest_chars()
    block = compaction.env_block_calls()
    step_turns = compaction.env_step_turns()
    tail = compaction.env_tail_calls() if force_tail is None else force_tail
    flatten_all = (compact_mode or compaction.env_mode()) == "flatten_all"
    step_enabled = (not flatten_all and not aggressive and step_turns > 0
                    and step_turns < max_turns and limit == compaction.GATEWAY_CALL_LIMIT)
    if step_enabled:
        # The raw-turn staircase has its own unit. Keep the configured recent
        # call tail fixed instead of clamping it again to a dynamic target.
        resolved_tail, resolved_block = max(0, tail), max(1, block)
    else:
        # A softer target/retry limit cannot revoke the configured native-call
        # tail. Only coordinate the block unit; refuse if protection prevents
        # a safe result rather than silently exposing recent tool receipts as text.
        _, resolved_block = compaction.fold_settings(max_turns, tail, block)
        resolved_tail = max(0, tail)
    if (tail, block) != (resolved_tail, resolved_block):
        logger.warning("星驰折叠配置已协调：turns=%d tail=%d->%d block=%d->%d",
                       max_turns, tail, resolved_tail, block, resolved_block)
    new_items, stats = compaction.fold_items(
        items, max_calls=max_turns, tail_calls=resolved_tail,
        block_calls=resolved_block, digest_chars=base_digest,
        line_chars=compaction.env_line_chars(),
        aggressive=aggressive, flatten_all=flatten_all, count_mode="turns",
        step_turns=step_turns,
        hard_limit=limit,
    )
    runs_before = compaction.count_model_runs(items)
    runs_after = compaction.count_model_runs(new_items)
    budget_before = _count_model_turns(upstream_body)
    budget_after = compaction.count_model_turns(new_items, mode="turns")
    stats.update(before=budget_before, after=budget_after,
                 model_runs_before=runs_before, model_runs_after=runs_after,
                 items_before=item_count, items_after=len(new_items),
                 tool_calls_before=compaction.count_tool_calls(items),
                 tool_calls_after=compaction.count_tool_calls(new_items))
    if (stats.get("blocked_reason") and budget_before > compaction.GATEWAY_CALL_LIMIT
            and (compact_mode or compaction.env_mode()) == "fold"
            and not any(upstream_body.get(key) for key in (
                "previous_response_id", "conversation", "conversation_id"))
            and not compaction.validate(items)):
        # Ordinary selection (including bounded rejection recovery) always runs
        # first. A rich fallback has a separate native-user cost and never calls
        # fold_items recursively. It uses the original complete valid history,
        # targets the hard limit, and protects at least 65 native call receipts.
        rich_items, rich_stats = compaction.fold_rich_items(
            items, hard_limit=limit, tail_calls=max(65, resolved_tail),
            digest_chars=base_digest, line_chars=compaction.env_line_chars())
        if not rich_stats.get("blocked_reason") and rich_stats.get("folded"):
            prior_reason = stats["blocked_reason"]
            stats = {**stats, **rich_stats}
            stats.pop("blocked_reason", None)
            stats.pop("quota_unavailable", None)
            stats.pop("quota_unavailable_reason", None)
            new_items = rich_items
            budget_after = compaction.count_model_turns(new_items, mode="turns")
            runs_after = compaction.count_model_runs(new_items)
            stats.update(after=budget_after, model_runs_after=runs_after,
                         items_after=len(new_items),
                         tool_calls_after=compaction.count_tool_calls(new_items),
                         target=min(max_turns, limit),
                         target_unmet=budget_after > min(max_turns, limit),
                         fallback_target=limit, fallback_reason=prior_reason)
            if stats.get("step_turns"):
                stats["step_fallback"] = True
        else:
            stats.update(rich_fallback_attempted=True,
                         rich_fallback_reason=rich_stats.get("blocked_reason"))
    if stats.get("blocked_reason"):
        # Archive caps constrain generated transcripts, not a valid unchanged
        # request already within the hard limit. A soft target must not turn
        # an optional archive into a permanent rejection (also with step=0).
        if (budget_before <= limit and stats.get("blocked_reason") in (
                "line_budget_exceeded", "digest_budget_exceeded")
                and not compaction.validate(items)):
            stats = {**stats, "forwarded_unfolded": True}
            stats.pop("blocked_reason", None)
            return upstream_body, stats
        # 目标 90 是软目标；硬限是 100。请求本身 <=limit 时，
        # “折不到 90”不应变成 422（图片/富工具输出会话会被永久拒绝）。
        if budget_before <= limit and stats.get("blocked_reason") in (
                "protected_turns_exceed_target", "native_validation_failed"):
            stats = {**stats, "forwarded_unfolded": True}
            stats.pop("blocked_reason", None)
            return upstream_body, stats
        # 折叠彻底失败，原样发出 = 上游会按它自己的轮数/长度上限把请求打回。
        #
        # 这一条以前**一句日志都没有**（2026-12-11 现场）：用户只看到上游那句
        # 「达到上限，请 /compact」，完全不知道是本地折叠没救回来、更不知道是
        # 哪个原因。把判据一次打全，下次照着调参数即可。
        logger.warning(
            "星驰折叠失败，原样发出（原因 %s）：轮数 %s → %s（硬上限 %s），"
            "受保护用户轮 %s、原生工具尾 %s。可调小 XINGCHI_COMPACT_TAIL_USERS / "
            "XINGCHI_COMPACT_TAIL_CALLS，或把 XINGCHI_COMPACT_STEP_TURNS 设 0 "
            "（关闭固定步长折叠），让折叠更容易成功",
            stats.get("blocked_reason"), budget_before, budget_after, limit,
            stats.get("protected_users"), stats.get("tail_calls"))
        return upstream_body, stats
    if stats.get("quota_unavailable") and budget_before <= limit:
        # A stepped fold is all-or-nothing. Inside the upstream hard limit,
        # preserve the caller payload byte-for-byte when a full safe step
        # cannot be formed; do not rebuild an equivalent body object below.
        stats["forwarded_unfolded"] = True
        return upstream_body, stats
    if budget_after > limit:
        # The folder must exhaust safe candidates before declaring protection.
        if budget_before <= limit:
            return upstream_body, {**stats, "after": budget_before, "folded": 0,
                                   "items_after": item_count,
                                   "model_runs_after": runs_before,
                                   "tool_calls_after": compaction.count_tool_calls(items),
                                   "forwarded_unfolded": True}
        return upstream_body, {"before": budget_before, "after": budget_before, "folded": 0,
            "model_runs_before": runs_before, "model_runs_after": runs_before,
            "items_before": item_count, "items_after": item_count,
            "tool_calls_before": compaction.count_tool_calls(items),
            "tool_calls_after": compaction.count_tool_calls(items),
            "blocked_reason": "protected_turns_exceed_limit"}
    if budget_after > min(max_turns, limit):
        if budget_after <= limit:
            # 原始请求 >100 时，软目标 90 达不到但已压到硬限内：允许发送。
            out = dict(upstream_body)
            out["input"] = new_items
            return out, stats
        if budget_before <= limit:
            return upstream_body, {**stats, "after": budget_before, "folded": 0,
                                   "items_after": item_count,
                                   "model_runs_after": runs_before,
                                   "tool_calls_after": compaction.count_tool_calls(items),
                                   "forwarded_unfolded": True}
        return upstream_body, {"before": budget_before, "after": budget_before, "folded": 0,
            "model_runs_before": runs_before, "model_runs_after": runs_before,
            "items_before": item_count, "items_after": item_count,
            "tool_calls_before": compaction.count_tool_calls(items),
            "tool_calls_after": compaction.count_tool_calls(items),
            "blocked_reason": "protected_turns_exceed_target"}
    if not stats.get("folded"):
        return upstream_body, stats
    if compaction.validate(new_items):
        if budget_before <= limit:
            return upstream_body, {**stats, "after": budget_before, "folded": 0,
                                   "items_after": item_count,
                                   "model_runs_after": runs_before,
                                   "tool_calls_after": compaction.count_tool_calls(items),
                                   "forwarded_unfolded": True}
        return upstream_body, {**_fold_noop_stats(upstream_body),
                               "blocked_reason": "native_validation_failed"}
    out = dict(upstream_body)
    out["input"] = new_items
    return out, stats


def _send_guard(upstream_body: dict, stats: dict, *, hard_limit: int | None = None) -> dict:
    """Check the actual outgoing history independently of archival mode.

    The exact primary compact control bypasses ordinary turn budgets; it still
    must pass native structure, dependency, and reference validation.
    Successful requests retain the same history and statistics objects.
    """
    if stats.get("blocked_reason"):
        return stats
    items = upstream_body.get("input")
    try:
        limit = int(hard_limit) if hard_limit is not None else compaction.GATEWAY_CALL_LIMIT
    except (TypeError, ValueError):
        limit = compaction.GATEWAY_CALL_LIMIT
    limit = max(1, min(limit, compaction.GATEWAY_CALL_LIMIT))
    if (_count_model_turns(upstream_body) > limit
            and not compaction.is_compaction_request(items)):
        return {**stats, "blocked_reason": "request_turn_limit_exceeded"}
    if (not isinstance(items, list) or not items
            or any(not isinstance(item, dict) for item in items)
            or compaction.validate(items)):
        return {**stats, "blocked_reason": "native_validation_failed"}
    # Native item references must resolve to one real native object. Neither
    # a call_id, an archived JSON string, nor str(non-string-id) is a referent.
    native_ids, references = {}, []
    for item in items:
        typ = str(item.get("type") or "").strip().lower()
        value = item.get("id")
        if typ == "item_reference":
            references.append(value)
        elif isinstance(value, str) and value.strip():
            native_ids[value] = native_ids.get(value, 0) + 1
    if any(not isinstance(value, str) or not value.strip()
           or native_ids.get(value, 0) != 1 for value in references):
        return {**stats, "blocked_reason": "unresolved_item_reference"}
    return stats


_LEARNED_TURN_LIMITS: dict[str, tuple[int, float]] = {}
_ARCHIVE_ELIGIBLE_BLOCKED = {
    "request_turn_limit_exceeded", "protected_turns_exceed_limit",
    "protected_turns_exceed_target", "protected_calls_exceed_limit",
    "step_quota_unavailable",
}


def _limit_cache_key(key: str, model: str) -> str:
    import hashlib
    return hashlib.sha256((str(key) + "|" + str(model)).encode()).hexdigest()


def _remember_turn_limit(key: str, model: str, limit: int) -> None:
    try:
        if limit and int(limit) > 0:
            _LEARNED_TURN_LIMITS[_limit_cache_key(key, model)] = (int(limit), time.time() + 3600)
    except Exception:  # noqa: BLE001
        pass


def _learned_turn_limit(key: str, model: str) -> int:
    ck = _limit_cache_key(key, model)
    ent = _LEARNED_TURN_LIMITS.get(ck)
    if not ent:
        return 0
    limit, exp = ent
    if time.time() > exp:
        _LEARNED_TURN_LIMITS.pop(ck, None)
        return 0
    return int(limit)


def _archive_fallback(sent: dict, stats: dict, hard_limit: int | None) -> tuple[dict, dict]:
    """折叠被阻断或无法达到预算时，用归档折叠兜底（保留控制项与近期原生轮次）。

    参考 magpie-plugin-xingchi：把最老的历史轮次原样归档成 JSON 文本，而不是
    丢弃或拒绝；additional_tools / developer / system 永远保留原生。
    """
    if stats.get("blocked_reason") not in _ARCHIVE_ELIGIBLE_BLOCKED:
        return sent, stats
    items = sent.get("input")
    if not isinstance(items, list) or not items:
        return sent, stats
    try:
        limit = int(hard_limit) if hard_limit is not None else compaction.GATEWAY_CALL_LIMIT
    except (TypeError, ValueError):
        limit = compaction.GATEWAY_CALL_LIMIT
    limit = max(1, min(limit, compaction.GATEWAY_CALL_LIMIT))
    new_items, archived = compaction.archive_oldest_segments(
        items, limit, metric=compaction.conservative_turn_load)
    if archived <= 0:
        return sent, stats
    rebuilt = dict(sent)
    rebuilt["input"] = new_items
    recheck = _send_guard(rebuilt, {}, hard_limit=limit)
    if recheck.get("blocked_reason") or compaction.validate(new_items):
        return sent, stats
    merged = {**stats, **recheck, "archive_fallback": True, "archived_segments": archived}
    merged.pop("blocked_reason", None)
    merged.pop("quota_unavailable", None)
    merged.pop("quota_unavailable_reason", None)
    return rebuilt, merged


def _apply_run_pressure(body: dict, candidate: dict, stats: dict, *,
                        force: bool = False) -> tuple[dict, dict]:
    """Search bounded, reversible alternatives; certify each actual candidate."""
    runs = _model_runs_of(body)
    if (runs <= 99 and not force) or compaction.is_compaction_request(body.get("input") or []):
        return candidate, stats
    if (not force and _model_runs_of(candidate) <= 99
            and not _send_guard(candidate, stats).get("blocked_reason")):
        return candidate, stats
    for target, tail in ((90, 48), (90, 32), (70, 32), (70, 16),
                         (50, 16), (50, 0), (30, 0)):
        # The codec's early exit is budget based. A run-pressure search must
        # ask for an actual reduction even when already below its soft target.
        target = min(target, max(1, _count_model_turns(body) - 1))
        retry, fresh = _fold_body(body, target, aggressive=True,
                                 compact_mode="fold", force_tail=tail)
        if (retry == body or _model_runs_of(retry) >= runs
                or _model_runs_of(retry) > 99 or _send_guard(retry, fresh).get("blocked_reason")):
            continue
        # Only the validated candidate may replace the old rejection.
        merged = {**stats, **fresh, "run_pressure": True,
                  "tail_forced": tail, "budget_target_forced": target}
        merged.pop("blocked_reason", None)
        merged.pop("quota_unavailable", None)
        merged.pop("quota_unavailable_reason", None)
        return retry, _send_guard(retry, merged)
    return candidate, stats


def _compact_fold(body: dict, limit: int, *, hard_limit: int | None = None,
                  compact_mode: str = "fold", aggressive: bool = False) -> tuple[dict, dict]:
    """Prepare the actual native history, then guard it in every mode."""
    prepared = body
    if isinstance(body.get("input"), str):
        prepared = dict(body)
        prepared["input"] = [{"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": body["input"]}]}]
    target = limit if compact_mode in {"fold", "flatten_all"} else 0
    sent, stats = _fold_body(prepared, target, hard_limit=hard_limit,
                             compact_mode=compact_mode, aggressive=aggressive)
    if compact_mode == "fold" and hard_limit is None:
        sent, stats = _apply_run_pressure(prepared, sent, stats)
    stats = _send_guard(sent, stats, hard_limit=hard_limit)
    if stats.get("blocked_reason") and compact_mode in {"fold", "flatten_all"}:
        sent, stats = _archive_fallback(sent, stats, hard_limit)
    return sent, stats


def _compaction_response_header(original: dict, sent: dict) -> dict[str, str]:
    """Retain the turn-count receipt for default or explicitly enabled folding."""
    mode, _target = _compaction_policy()
    if compact_turns_limit() <= 0 and mode not in {"fold", "flatten_all"}:
        return {}
    return {COMPACTION_HEADER: "%d/%d" % (_count_model_turns(sent), _count_model_turns(original))}


async def _open_upstream_compaction(key: str, body: dict, turn_limit: int, *,
                                    compact_mode: str = "fold", proxy: str = ""):
    """Keep bounded same-account retries, with safety and progress before each send."""
    packed, stats = _compact_fold(body, turn_limit, compact_mode=compact_mode)
    if stats.get("blocked_reason"):
        observe.safe(_PREPARATION_OBSERVER.get(), "preparation", stats)
        raise CompactionBlocked(stats["blocked_reason"])
    send_limit = compaction.GATEWAY_CALL_LIMIT
    # 已学到的真实上限：提前归档，避免每轮先吃一次 400。
    _learned = _learned_turn_limit(key, str(body.get("model") or ""))
    if _learned:
        _keep = max(1, _learned - 5)
        _items = packed.get("input") if isinstance(packed.get("input"), list) else []
        if compaction.conservative_turn_load(_items) > _keep:
            _new_items, _archived = compaction.archive_oldest_segments(
                _items, _keep, metric=compaction.conservative_turn_load)
            if _archived > 0:
                _cand = dict(packed)
                _cand["input"] = _new_items
                _recheck = _send_guard(_cand, {}, hard_limit=_keep)
                if not _recheck.get("blocked_reason") and not compaction.validate(_new_items):
                    logger.info("星驰按已学上限提前归档 | limit=%d 轮数=%d", _learned, _archived)
                    packed = _cand
                    stats = {**stats, **_recheck, "preemptive_archive": _archived}
                    send_limit = _keep
    for attempt in range(MAX_TIGHTEN + 1):
        stats = _send_guard(packed, stats, hard_limit=send_limit)
        observe.safe(_PREPARATION_OBSERVER.get(), "preparation", stats)
        if stats.get("blocked_reason"):
            raise CompactionBlocked(stats["blocked_reason"])
        # Archival envelopes can expand the wire representation after fit().
        from admin.platform.xingchi.services import fit_context
        if (fit_context.enabled() and fit_context.max_bytes()
                and fit_context.body_bytes(packed) > fit_context.max_bytes()):
            raise ContextBudgetExceeded(fit_context.guard_message({"byte_limit_exceeded": True}))
        try:
            open_kwargs = {"on_abandoned": _close_source}
            if proxy:
                # 只有真的配了出口才带这个关键字：没配时保持原来的调用形状，
                # 老测试和「直连」语义都不受影响。
                open_kwargs["proxy"] = proxy
            resp = await _thread_result(client.open_stream, "/v1/responses", packed, key,
                                        **open_kwargs)
            return resp, packed
        except client.UpstreamError as exc:
            code = _http_upstream_error(exc.body).get("code")
            if exc.status == 400 and code == "session_turn_limit_exceeded":
                if attempt or compact_mode != "fold":
                    raise
                tighter, fresh = _apply_run_pressure(packed, packed, {}, force=True)
                if tighter == packed or fresh.get("blocked_reason"):
                    _keep = max(1, compaction.GATEWAY_CALL_LIMIT - 5)
                    _items = packed.get("input") if isinstance(packed.get("input"), list) else []
                    _new_items, _archived = compaction.archive_oldest_segments(
                        _items, _keep, metric=compaction.conservative_turn_load)
                    if _archived > 0:
                        _cand = dict(packed)
                        _cand["input"] = _new_items
                        _recheck = _send_guard(_cand, {}, hard_limit=_keep)
                        if not _recheck.get("blocked_reason") and not compaction.validate(_new_items):
                            tighter, fresh = _cand, {**_recheck, "archive_fallback": True,
                                                     "archived_segments": _archived}
                if tighter == packed or fresh.get("blocked_reason"):
                    observe.safe(_PREPARATION_OBSERVER.get(), "preparation", {
                        **_fold_noop_stats(packed), **fresh,
                        "blocked_reason": fresh.get("blocked_reason")
                        or "session_turn_limit_no_progress"})
                    raise
                packed, stats = tighter, fresh
                continue
            reported = compaction.parse_upstream_reported_turns(exc.body) or 0
            if (compact_mode not in {"fold", "flatten_all"} or turn_limit <= 0
                    or exc.status != 400 or attempt >= MAX_TIGHTEN or reported <= 0):
                raise
            _remember_turn_limit(key, str(body.get("model") or ""), reported)
            # 上游报的 N 是上限：保留 5 轮余量，不再腰斩；同时保证本轮一定比上次小。
            _before_load = compaction.conservative_turn_load(packed.get("input") or [])
            budget = max(1, min(reported - 5, _before_load - 1))
            tighter, tighter_stats = _compact_fold(body, budget, hard_limit=budget,
                compact_mode=compact_mode, aggressive=True)
            _after_load = compaction.conservative_turn_load(tighter.get("input") or [])
            if tighter_stats.get("blocked_reason") or _after_load >= _before_load:
                _items = packed.get("input") if isinstance(packed.get("input"), list) else []
                _new_items, _archived = compaction.archive_oldest_segments(
                    _items, budget, metric=compaction.conservative_turn_load)
                if _archived > 0:
                    _cand = dict(packed)
                    _cand["input"] = _new_items
                    _recheck = _send_guard(_cand, {}, hard_limit=budget)
                    if not _recheck.get("blocked_reason") and not compaction.validate(_new_items):
                        tighter = _cand
                        tighter_stats = {**_recheck, "archive_fallback": True,
                                         "archived_segments": _archived}
                        _after_load = compaction.conservative_turn_load(_new_items)
            if tighter_stats.get("blocked_reason") or _after_load >= _before_load:
                raise
            packed, stats, send_limit = tighter, tighter_stats, budget
    raise RuntimeError("unreachable")


def _stateful_id_of(body: dict) -> tuple[str, str]:
    """取「客户端认为服务端记着的那段历史」的键：(id, 来源)。

    星驰上游根本没有服务端会话，客户端却会自己切到有状态模式（只发本轮新增
    的一条 + `previous_response_id`）。这里把三种写法归一：`previous_response_id`、
    `conversation`（字符串或 `{"id": ...}`）、`conversation_id`。
    """
    raw = body.get("previous_response_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip(), "previous_response_id"
    conversation = body.get("conversation")
    if isinstance(conversation, str) and conversation.strip():
        return conversation.strip(), "conversation"
    if isinstance(conversation, dict):
        inner = conversation.get("id")
        if isinstance(inner, str) and inner.strip():
            return inner.strip(), "conversation"
    raw = body.get("conversation_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip(), "conversation_id"
    return "", ""


def _delta_items(raw):
    """把这一轮新增的 input 归一成条目数组（`input` 允许是裸字符串）。"""
    if isinstance(raw, str):
        return [{"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": raw}]}] if raw else []
    if isinstance(raw, list):
        return list(raw)
    return []


def _resolve_stateful(body: dict) -> dict:
    """把有状态请求还原成「全量历史」的无状态请求。

    ## 为什么必须还原而不是丢掉

    客户端只发一条新增消息时，丢掉 `previous_response_id` 等于把整段对话交给
    上游的空白上下文 —— 模型会在完全不记得前文的情况下接着干活，输出看起来
    正常、实际全是错的。比报错难查得多，所以**取不到就明确报错**，让客户端
    重发全量历史。

    还原成功后 `input` = 记下的历史 + 本轮新增；本轮新增若已经是历史的尾巴
    （有些客户端会重复发送）就不重复追加。
    """
    key, source = _stateful_id_of(body)
    if not key:
        return body
    base = stateful.recall(key, owner=_STATEFUL_OWNER.get())
    if base is None:
        logger.warning("星驰有状态请求无法还原：%s=%s（未命中本地历史）", source, key[:64])
        raise CompactionBlocked("stateful_history_unknown")
    delta = _delta_items(body.get("input"))
    merged = list(base)
    if delta:
        tail = merged[-len(delta):]
        if len(tail) != len(delta) or tail != delta:
            merged.extend(delta)
    resolved = {k: v for k, v in body.items()
                if k not in ("previous_response_id", "conversation", "conversation_id")}
    resolved["input"] = merged
    logger.info("星驰有状态请求已还原：%s=%s 历史 %d + 新增 %d → %d 条",
                source, key[:40], len(base), len(delta), len(merged))
    return resolved




#: 历史里的 reasoning 条目是否保留；独立于请求档位透传。
DROP_REASONING_ENV = "XINGCHI_KEEP_HISTORY_REASONING"


def _strip_history_reasoning(body: dict) -> tuple[dict, int]:
    """剥掉历史 input 里的 `reasoning` 条目。返回 (新 body, 剥掉几条)。

    只在**无状态全量重放**下这么做：`previous_response_id` 的会话由上游自己
    保管推理链，动它没有意义（那种请求在 `_resolve_stateful` 里已经还原成
    全量历史，所以这里同样安全）。
    """
    if (os.environ.get(DROP_REASONING_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}:
        return body, 0
    items = body.get("input")
    if not isinstance(items, list) or len(items) < 2:
        return body, 0
    kept = [item for item in items
            if not (isinstance(item, dict) and item.get("type") == "reasoning")]
    dropped = len(items) - len(kept)
    if not dropped:
        return body, 0
    # 全剥光了就退回原样：没有任何上下文的「请求」比带推理的更难答。
    if not any(isinstance(item, dict) and item.get("type") == "message" for item in kept):
        return body, 0
    slim = dict(body)
    slim["input"] = kept
    logger.info("星驰历史推理条目已剥离 %d 条（%d → %d）", dropped, len(items), len(kept))
    return slim, dropped


#: 每个号的出口绑定（只用于日志：出口变了要看得见，不然「为什么这个号突然被限」查不出来）
_EGRESS_SEEN: dict[int, str] = {}
_EGRESS_LOCK = threading.Lock()


def _resolve_egress(acc) -> tuple[str, int]:
    """给这个号的这次请求挑出口：账号绑定 > 全局出口（`admin.proxy_egress`）。

    站点按**出口 IP** 限流，48 个号挤在一个本机出口上时轮号没用
    （2026-12-09 归因）。这里接上已有的代理池：配了节点并打开全局出口，
    星驰的推理请求就按节点分摊出去；没配就返回空串，保持原来的直连行为。
    """
    try:
        from admin import proxy_egress
        from admin.db import SessionLocal

        with SessionLocal() as db:
            url, endpoint_id = proxy_egress.resolve(db, acc)
    except Exception:  # noqa: BLE001 - 出口解析失败不能把请求打挂
        logger.warning("星驰出口解析失败，按直连发送", exc_info=True)
        return "", 0
    url = url or ""
    aid = int(getattr(acc, "id", 0) or 0)
    with _EGRESS_LOCK:
        previous = _EGRESS_SEEN.get(aid, "")
        if url != previous:
            _EGRESS_SEEN[aid] = url
            logger.info("星驰出口 account=%s %s", aid,
                        (url.split("@")[-1] if "@" in url else url) or "direct(直连)")
    return url, endpoint_id


def _egress_note(endpoint_id: int, *, ok: bool, status: int = 0, text: str = "") -> None:
    """把这次出口的成败记到代理池（节点挂了会被静默，轮换自动跳过它）。"""
    if not endpoint_id:
        return
    try:
        from admin import proxy_egress

        if ok:
            proxy_egress.note_ok(endpoint_id)
        else:
            proxy_egress.note_error(endpoint_id, status, text)
    except Exception:  # noqa: BLE001
        pass


async def _open_upstream(key: str, body: dict, *, proxy: str = ""):
    """Single guarded history boundary; default fold preserves complete history.

    Explicit MODE/MODE_FILE and legacy TURNS retain precedence. Off/shadow keep
    valid history native and reject unsafe/over-budget history before any send.
    SSE and Chat conversion remain outside this history-only change.
    """
    body = _resolve_stateful(body)
    body, _dropped = _strip_history_reasoning(body)
    # Codex 会把子代理的纯文本写进 encrypted_content；上游当密文解就整条失败。
    # 这一步只把「假密文」还原成 input_text，真 Fernet 密文原样保留。
    body, _repair_stats = _repair_encrypted_history(body)
    observe.safe(_PREPARATION_OBSERVER.get(), "preparation", {
        "sanitized_encrypted": _repair_stats.get("sanitized", 0),
        "converted_encrypted": _repair_stats.get("items", 0) + _repair_stats.get("parts", 0),
        "dropped_encrypted": _repair_stats.get("dropped", 0)})
    # 体积预算（token）与轮次预算（条数）是两件事：compaction 只管后者。
    # 这条闸在 compaction 之前，因为超了就根本不该发出去。
    body, fit_stats = _fit_context(body)
    if fit_stats.get("action") == "over":
        from admin.platform.xingchi.services import fit_context as _fit
        if _fit.should_send_anyway(fit_stats):
            # 估算偏差范围内：放行，让上游用自己的 token 计数器判定。
            # 我们的估算是保守值（3 字符/token），拿它当硬闸会误杀本来能过的请求。
            logger.warning("星驰请求超出估算预算但仍照发：%s token / 预算 %s（差距在 %.1f 倍内）",
                           fit_stats.get("before_tokens"), fit_stats.get("budget"),
                           _fit.force_send_ratio())
        else:
            raise ContextBudgetExceeded(_fit.guard_message(fit_stats))
    mode, target = _compaction_policy()
    return await _open_upstream_compaction(key, body, target, compact_mode=mode,
                                           proxy=proxy)


def _fit_context(body: dict) -> tuple[dict, dict]:
    """按 token 预算裁剪请求体（见 `services/fit_context.py`）。"""
    try:
        from admin.platform.xingchi.services import fit_context
        if not fit_context.enabled():
            return body, {"action": "kept", "disabled": True}
        fitted, stats = fit_context.fit(body)
    except Exception:  # noqa: BLE001 - 裁剪失败退回原样，别把请求搞坏
        logger.warning("星驰上下文裁剪异常，按原样发送", exc_info=True)
        return body, {"action": "kept", "error": True}
    action = stats.get("action")
    if action == "trimmed":
        logger.warning("星驰请求超上下文预算：裁剪历史 %d 条（%s → %s token，预算 %s）",
                       stats.get("dropped_items"), stats.get("before_tokens"),
                       stats.get("after_tokens"), stats.get("budget"))
    return fitted, stats


def _repair_encrypted_history(body: dict) -> tuple[dict, dict]:
    """把 Codex 写坏的 `encrypted_content`（纯文本）还原成 `input_text`。

    见 `services/history_repair.py`：上游把该字段当 Fernet 密文解，
    解不开就 `invalid_encrypted_content`，**整条请求失败**。
    """
    try:
        from admin.platform.xingchi.services import history_repair
        return history_repair.repair(body)
    except Exception:  # noqa: BLE001 - 修不了就原样发，保持旧行为
        logger.warning("星驰历史修复异常，按原样发送", exc_info=True)
        return body, {"items": 0, "parts": 0}


# True requires a callable; False requires an exported value. Tests prove that
# this explicit contract covers every compaction reference in this module.
_COMPACTION_API_CONTRACT = {
    "GATEWAY_CALL_LIMIT": False,
    "count_model_turns": True,
    "count_model_runs": True,
    "count_tool_calls": True,
    "env_mode": True,
    "env_turns": True,
    "env_digest_chars": True,
    "env_block_calls": True,
    "env_step_turns": True,
    "env_tail_calls": True,
    "env_line_chars": True,
    "normalize_native_history": True,
    "is_compaction_request": True,
    "fold_settings": True,
    "fold_items": True,
    "fold_rich_items": True,
    "parse_upstream_reported_turns": True,
    "validate": True,
    "archive_oldest_segments": True,
    "conservative_turn_load": True,
}


def validate_compaction_api() -> tuple[str, ...]:
    """Check required exports and turn semantics without reading source files."""
    invalid = sorted(name for name, must_call in _COMPACTION_API_CONTRACT.items()
                     if not hasattr(compaction, name)
                     or must_call and not callable(getattr(compaction, name)))
    if invalid:
        raise RuntimeError("xingchi compaction API missing/noncallable: " + ", ".join(invalid))
    probes = [({"role": "user"}, 1), ({"type": "agent_message"}, 1),
              ({"type": "function_call"}, 1), ({"type": "custom_tool_call"}, 1),
              ({"role": "developer"}, 0), ({"role": "assistant"}, 0),
              ({"type": "reasoning"}, 0), ({"type": "function_call_output"}, 0)]
    if any(compaction.count_model_turns([item], mode="turns") != expected for item, expected in probes):
        raise RuntimeError("xingchi compaction.count_model_turns turns contract is incomplete")
    return tuple(sorted(_COMPACTION_API_CONTRACT))


_ACCOUNT_PICK_LOCK = threading.Lock()
_CLEANUP_TASKS: set = set()


def _retain_cleanup(task):
    _CLEANUP_TASKS.add(task)
    def done(future):
        _CLEANUP_TASKS.discard(future)
        try:
            future.result()
        except BaseException:
            pass
    task.add_done_callback(done)
    return task

async def _thread_result(fn, *args, on_abandoned=None, **kwargs):
    """Own late thread results so cancellation cannot orphan a lease or HTTP source."""
    task = _retain_cleanup(asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs)))
    try:
        return await asyncio.shield(task)
    except BaseException:
        if on_abandoned is not None:
            def abandoned(future):
                try:
                    value = future.result()
                    result = on_abandoned(value)
                    if inspect.isawaitable(result):
                        _retain_cleanup(asyncio.create_task(result))
                except BaseException:
                    pass
            task.add_done_callback(abandoned)
        raise

def _shutdown_and_close_source(resp):
    # BufferedReader.close() can otherwise wait for a concurrent readline lock.
    # Interrupt the owned socket first, then close the response in this thread.
    transport = None
    try:
        raw = getattr(getattr(resp, "fp", None), "raw", None)
        transport = getattr(raw, "_sock", None)
    except Exception:
        pass
    if transport is not None:
        try:
            transport.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            transport.close()
        except Exception:
            pass
        # On Windows a timeout-socket read can remain in select after shutdown.
        # urllib's makefile also defers socket.close while its buffered reader
        # owns an IO reference. This connection belongs solely to this response
        # (the client has no shared pool), so abort the descriptor as well.
        try:
            real_close = getattr(transport, "_real_close", None)
            if callable(real_close):
                real_close()
        except Exception:
            pass
    resp.close()

async def _close_source(resp):
    if resp is None:
        return
    try:
        with anyio.move_on_after(3, shield=True):
            await _thread_result(_shutdown_and_close_source, resp)
    except BaseException:
        pass


#: 首字节闸：上游接上之后多久还不吐第一个字节就换号。
#:
#: 为什么要有（2026-12-09 20:38 现场）：一条请求挂了 10 分 50 秒才拿到首字，
#: 最后 `upstream_stream_read_error`、0 token。上游「接了但排队」时网关只能干等，
#: 客户端看到的就是彻底堵死。这里改成：等不到首字节就关掉、换下一个号重试，
#: 客户端全程无感（还没给它写过任何字节）。
FIRST_BYTE_ENV = "XINGCHI_FIRST_BYTE_SECONDS"
FIRST_BYTE_DEFAULT = 75.0
#: 首字节超时最多连续换几个号（再多就说明站点整体排队，不是号的错）
FIRST_BYTE_RETRIES = 2


def first_byte_seconds() -> float:
    raw = (os.environ.get(FIRST_BYTE_ENV) or "").strip()
    if not raw:
        return FIRST_BYTE_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return FIRST_BYTE_DEFAULT
    if value <= 0:
        return 0.0        # 显式 0 = 关闭闸门（测试与排障都用这个）
    return value if 5.0 <= value <= 600.0 else FIRST_BYTE_DEFAULT


def _read_some(resp) -> bytes:
    read1 = getattr(resp, "read1", None)
    if callable(read1):
        return read1(64 * 1024) or b""
    readline = getattr(resp, "readline", None)
    if callable(readline):
        return readline() or b""
    return resp.read(64 * 1024) or b""


#: 首块里就是失败事件、而且**换号可能成功**的 code。
#:
#: `upstream_stream_read_error` / `stream_timeout` 是站点自己的中继读上游失败
#: （2026-12-10 现场：gpt-6.1-sol 长上下文请求在 69~222 秒时收到它，0 token）。
#: 这类失败在**客户端还没收到任何字节**的时候完全可以透明换号重试。
_RETRYABLE_FIRST_EVENTS = frozenset({
    "upstream_stream_read_error", "upstream_error", "upstream_transport_error",
    "upstream_incomplete_stream", "stream_timeout", "rate_limit_exceeded",
    "server_error", "overloaded", "internal_error",
    # 站点通道路由回环（`_LOOP_MARKERS`）。换号 = 换通道，通常立刻就好。
    "upstream_loop",
})

#: 首输出前 prelude 预读的字节上限（借鉴 magpie-plugin-xingchi 的 MAX_PREFIX_BYTES）。
#: 上限之内足以覆盖 created / 空壳 item / 空壳 part；超预算立即把已读字节交给
#: _relay 原样转发，绝不在 content_gate 窗口内无限累积心跳/元数据字节。
_MAX_PRELUDE_BYTES = 64 * 1024

#: 失败判词：永久原因优先于 code=upstream_error / 5xx，避免把「模型不存在、额度耗尽、
#: 轮次超限」这类换号也治不好的错误拿去冷却好号（语义借鉴 magpie recovery.mjs PERMANENT）。
_FIRST_EVENT_PERMANENT_RE = re.compile(
    r"session[_ ]?turn|turn[_ ]?limit|context[_ ]?length|maximum context|"
    r"invalid[_ ]?(?:request|parameter|argument|model|api[_ ]?key)|authentication|"
    r"permission|unauthori[sz]ed|not assigned to any group|"
    r"insufficient[_ ]+(?:dedicated[_ ]+)?(?:quota|balance)|quota[_ ]?(?:exceeded|exhausted)|"
    r"model[_ ]?(?:not[_ ]?found|unavailable|not[_ ]?available|does[_ ]?not[_ ]?exist)|"
    r"billing|content[_ ]?filter|safety|refusal|not[_ ]?supported|client_not_allowed|"
    r"group[_ ]?(?:deleted|key_unavailable)", re.I)
_FIRST_EVENT_MODEL_UNAVAILABLE_RE = re.compile(
    r"model(?:[_ ]+is)?[_ ]*(?:not[_ ]?found|unavailable|not[_ ]?available|does[_ ]?not[_ ]?exist)|"
    r"model\s+[^:\n]{1,120}\s+(?:is|was\s+)?(?:not\s+available|unavailable|not\s+found|"
    r"not\s+supported|does\s+not\s+exist)", re.I)
_FIRST_EVENT_TRANSIENT_RE = re.compile(
    r"upstream(?:[_ ](?:error|unavailable|timeout))|upstream access forbidden|"
    r"unable to forward upstream|temporar(?:y|ily)|service unavailable|overloaded|"
    r"bad gateway|gateway timeout", re.I)
_FIRST_EVENT_PART_EVENTS = frozenset({
    "response.content_part.added", "response.reasoning_summary_part.added",
    "response.reasoning_part.added",
})
_FIRST_EVENT_PART_TYPES = frozenset({"output_text", "summary_text", "reasoning_text"})


def _empty_prelude_event(event: dict) -> bool:
    """上游开了空壳 item / part（尚无正文、工具参数）时仍是 prelude，可安全换号重试。

    语义借鉴 magpie-plugin-xingchi 的 emptyPrelude：空 message 的 content=[]、
    空文本 part 的 text="" 都不算「已经开始输出」。任何非空内容或工具调用都不算。
    """
    if not isinstance(event, dict):
        return False
    kind = str(event.get("type") or "")
    if kind == "response.output_item.added":
        item = event.get("item")
        return (isinstance(item, dict) and item.get("type") == "message"
                and isinstance(item.get("content"), list) and not item["content"])
    if kind in _FIRST_EVENT_PART_EVENTS:
        part = event.get("part")
        return (isinstance(part, dict)
                and part.get("type") in _FIRST_EVENT_PART_TYPES
                and part.get("text") == "")
    return False


def _first_event_recovery_kind(chunk: bytes) -> tuple[str, str]:
    """首块里的失败属于 "loop" / "transient" 还是不可恢复 ""。

    只看真正排在任何真实输出之前的失败帧（复用 _first_event_failure 的
    顺序约束），再按 magpie recoveryKind 的优先级判定：永久错误 > 状态码 > 回环 > 瞬时。
    返回 (kind, code)。
    """
    first_code = _first_event_failure(chunk)
    if not first_code:
        return "", ""
    if first_code == "upstream_loop":
        return "loop", "upstream_loop"
    for line in chunk.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(event, dict) or str(event.get("type") or "") not in _FAILURE_EVENT_TYPES:
            continue
        error = event.get("error")
        response = event.get("response") if isinstance(event.get("response"), dict) else {}
        if not isinstance(error, dict):
            error = response.get("error") if isinstance(response.get("error"), dict) else {}
        code = str(error.get("code") or error.get("type") or "")
        etype = str(error.get("type") or "")
        message = str(error.get("message") or "")
        text = " ".join(part for part in (code, etype, message) if part)
        if _FIRST_EVENT_PERMANENT_RE.search(text) or _FIRST_EVENT_MODEL_UNAVAILABLE_RE.search(text):
            return "", ""
        status = response.get("status_code") if isinstance(response.get("status_code"), int) else None
        if status is None and isinstance(error.get("status_code"), int):
            status = error.get("status_code")
        if status in (401, 402, 403, 404, 422):
            if not (status == 403 and "upstream access forbidden" in text.lower()):
                return "", ""
        if (_FIRST_EVENT_TRANSIENT_RE.search(text)
                or code.lower() in _RETRYABLE_FIRST_EVENTS
                or status in (408, 429, 500, 502, 503, 504)):
            return "transient", code or "upstream_error"
        return "", ""
    return "", ""


def _first_event_recovery_plan(state: dict, retry_after=None) -> float | None:
    """临时失败换号重试的退避秒数（语义对齐 magpie recoveryPlan）：
    最多补 2 次（2s、5s），尊重 Retry-After，累计退避不超过 15 秒；超限交还错误。"""
    attempts = int(state.get("attempts") or 0)
    if attempts >= 2:
        return None
    delay = (2.0, 5.0)[attempts]
    if retry_after is not None and str(retry_after).strip():
        secs = _retry_after_from("", str(retry_after).strip())
        if secs is not None:
            delay = max(delay, float(secs))
    waited = float(state.get("waited") or 0.0)
    if not math.isfinite(delay) or waited + delay > 15.0:
        return None
    return delay


def _first_event_retry_after(resp):
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    try:
        return headers.get("Retry-After") or headers.get("retry-after")
    except Exception:  # noqa: BLE001
        return None


def _recovery_request_allowed(body: dict) -> bool:
    """有服务端副作用的请求不做首输出前重放：background 任务、内置服务端工具
    （web_search / code_interpreter / image_generation / MCP 等）即使没吐正文也可能
    已经执行过。客户端本地工具（function / custom，如 Codex exec / apply_patch）允许重试。"""
    if not isinstance(body, dict) or body.get("background"):
        return False
    tools = body.get("tools")
    if tools is None:
        return True
    if not isinstance(tools, list):
        return False
    for tool in tools:
        if not isinstance(tool, dict) or str(tool.get("type") or "") not in ("function", "custom"):
            return False
    return True


def _is_preheader_connection_error(exc: BaseException) -> bool:
    """响应头到达之前的连接级中断（RST / EPIPE / 拒连 / 远端未发头即断开）。

    超时（TimeoutError / 读超时）一律不算：上游可能已在生成，重放会重复计费
    （对齐 magpie recoveryTransportFailure 排除 TimeoutError 的规则）。"""
    from http.client import RemoteDisconnected
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return False
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
                        ConnectionRefusedError, RemoteDisconnected)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, ConnectionRefusedError)):
            return True
    low = str(exc or "").lower()
    return any(marker in low for marker in (
        "connection reset by peer", "connection closed by peer", "connection closed unexpectedly"))


#: 回环失败额外允许的换号次数（在 `MAX_ATTEMPTS` 之上再加）。
#:
#: 站点一个分组里可能同时挂着几条坏通道，`MAX_ATTEMPTS=3` 很容易刚好全撞上。
#: 回环对账号零伤害，多试几个号是纯收益；给到 5 次额外预算，客户端那边就是
#: 「卡一下接着跑」而不是「任务直接死」。
LOOP_RETRIES = 5


def _first_event_failure(chunk: bytes) -> str:
    """首块里如果已经是一条失败事件，返回它的 code；没有/没成形就返回空串。

    只解析**完整的** `data: {...}` 行：半截 JSON 一律当作「还没成形」，
    宁可让 `_relay` 继续走正常路径，也不能因为误判把好请求搅乱。
    """
    if not chunk:
        return ""
    for line in chunk.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type") or "")
        # 同一块缓冲里若真实正文/工具事件排在失败之前，说明首块已经在出内容，
        # 失败属于「输出后失败」，绝不能重放（magpie !scanner.started 规则）。
        if kind in _CONTENT_EVENT_TYPES and not _empty_prelude_event(event):
            return ""
        if kind not in ("error", "response.failed"):
            continue
        error = event.get("error")
        if not isinstance(error, dict):
            response = event.get("response")
            error = response.get("error") if isinstance(response, dict) else None
        if not isinstance(error, dict):
            error = {}
        code = str(error.get("code") or error.get("type") or kind)
        if _is_loop_text(code, error.get("message"), payload):
            # 回环的 code 是站点自造的陌生值（也可能是 `upstream_error`），
            # 只有原文能认出来。归一成固定 code，让重试预算能按类识别。
            return "upstream_loop"
        return code
    return ""


def _first_event_retryable(code: str) -> bool:
    """首块失败是不是「换个号可能就好了」。"""
    return str(code or "").strip().lower() in _RETRYABLE_FIRST_EVENTS


def _first_event_detail(chunk: bytes, limit: int = 160) -> str:
    """把首块里失败事件的 `message` 抠出来，用在日志与最终报错文案里。"""
    if not chunk:
        return ""
    for line in chunk.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        error = event.get("error")
        if not isinstance(error, dict):
            response = event.get("response")
            error = response.get("error") if isinstance(response, dict) else None
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])[:limit]
    return ""


def _has_complete_data_line(chunk: bytes) -> bool:
    """缓冲里有没有一条**完整**的 `data:` 行（以换行结尾）。

    只认完整行：读边界上半截 JSON 不算「上游已经开始出内容」。
    """
    if not chunk:
        return False
    text = chunk.decode("utf-8", "replace")
    for line in text.splitlines(keepends=True):
        if not line.endswith(("\n", "\r")):
            continue
        if line.strip().startswith("data:"):
            return True
    return False


#: 「上游接上之后一直吐心跳、却始终不出内容」的等待上限（秒）。
#:
#: 2026-12-10 现场：`gpt-6.1-sol` 的四条请求 ttfb 32~35 秒、只收到 45~51 字节，
#: 接下来 5 分钟一个事件都没有（`observe` 里 `events=0`），最后客户端 299 秒
#: 自己断开。那 51 字节是站点发的 SSE 注释心跳 —— 它让**socket 永不空闲**，
#: 所以 `XINGCHI_STREAM_IDLE_SECONDS` 管不到这种情况。
#:
#: 这个闸门换一个口径：只等「真正的 data 事件」。等不到就换号重试 ——
#: 此刻客户端只见过注释（SSE 语义上是空字节），换号对它完全透明。
CONTENT_GATE_ENV = "XINGCHI_CONTENT_GATE_SECONDS"
#: 默认 60 秒：实测这类长上下文请求的首个事件在 10~35 秒之间到，60 秒给了
#: 约两倍余量；再长就等于让客户端替网关判死。最坏情况 3 个号 × 60 秒 = 180 秒，
#: 仍在客户端 5 分钟耐心之内。
CONTENT_GATE_DEFAULT = 60.0
CONTENT_GATE_MAX = 300.0


def content_gate_seconds() -> float:
    """内容闸门秒数；0 = 关闭（只看首字节）。坏值一律回默认。"""
    raw = (os.environ.get(CONTENT_GATE_ENV) or "").strip()
    if not raw:
        return CONTENT_GATE_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return CONTENT_GATE_DEFAULT
    if value <= 0:
        return 0.0
    return value if 5.0 <= value <= CONTENT_GATE_MAX else CONTENT_GATE_DEFAULT


_CONTENT_EVENT_TYPES = frozenset({
    "response.output_item.added", "response.content_part.added",
    "response.output_text.delta", "response.refusal.delta",
    "response.reasoning_summary_text.delta", "response.reasoning_text.delta",
    "response.function_call_arguments.delta", "response.output_item.done",
    "response.completed", "response.incomplete",
})
_FAILURE_EVENT_TYPES = frozenset({"error", "response.failed"})


def _stream_prefix_state(buffered: bytes) -> str:
    """首块缓冲「成形到哪一步」：`""` / `"content"` / `"failure"`。

    只认完整的 `data:` 行；半截 JSON 一律当还没成形。
    """
    if not buffered:
        return ""
    state = ""
    for line in buffered.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type") or "")
        if kind in _FAILURE_EVENT_TYPES:
            return "failure"
        if kind in _CONTENT_EVENT_TYPES and not _empty_prelude_event(event):
            state = "content"
    return state


#: 首块只有 `response.created` / `in_progress` 时，再多等这么一小会儿。
#:
#: 站点把失败事件紧跟在 created 后面发（两个 TCP 段各一条）时，按「首条 data 行」
#: 收手就只拿到 created，失败会留给 `_relay` 原样转给客户端 —— 客户端那边就是
#: 「任务被打断」。多等一小段能把这条失败一起收进 prefetch，换号重试对客户端透明。
#: 上限只有 2 秒：等不到内容就照常返回，绝不为了它拖慢正常请求。
FIRST_EVENT_GUARD_ENV = "XINGCHI_FIRST_EVENT_GUARD_SECONDS"
FIRST_EVENT_GUARD_DEFAULT = 2.0


def first_event_guard_seconds() -> float:
    raw = (os.environ.get(FIRST_EVENT_GUARD_ENV) or "").strip()
    if not raw:
        return FIRST_EVENT_GUARD_DEFAULT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return FIRST_EVENT_GUARD_DEFAULT
    if value <= 0:
        return 0.0            # 显式 0 = 关闭（老行为）
    return min(value, 10.0)


async def _peek_first_content(resp, *, observation=None):
    """读到**第一条完整 data 事件**为止，最多等 `content_gate_seconds()` 秒。

    返回值与 `_peek_first_byte` 一致：`b""` = 闸门关闭；`None` = 等不到内容
    （调用方换号）；bytes = 累积的原始字节（原样交给 `_relay(prefetch=...)`）。
    """
    limit = content_gate_seconds()
    if limit <= 0:
        return b""
    deadline = time.monotonic() + limit
    buffered = b""
    grace_deadline = 0.0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if grace_deadline:
                # 已经拿到响应头（created/in_progress），只是没等到内容：
                # 按正常路径交给 `_relay`，不要判失败。
                return buffered
            observe.safe(observation, "content_gate_timeout", limit, len(buffered))
            return None
        try:
            chunk = await asyncio.wait_for(asyncio.to_thread(_read_some, resp),
                                           timeout=remaining)
        except asyncio.TimeoutError:
            if grace_deadline:
                return buffered
            observe.safe(observation, "content_gate_timeout", limit, len(buffered))
            return None
        except Exception:  # noqa: BLE001 - 读失败等同于没拿到内容
            observe.safe(observation, "content_gate_read_error", len(buffered))
            return None
        if not chunk:
            # 上游 EOF：已经收到什么就交给 `_relay` 走正常收尾路径。
            return buffered
        if len(buffered) + len(chunk) > _MAX_PRELUDE_BYTES:
            # 预算不是截断线：`chunk` 已经从 `resp` 读走，砍掉尾巴等于把一条
            # SSE 事件断在半截（`prefetch` 会原样写进客户端，后续字节接不上，
            # 客户端看到的是坏 JSON）。超预算就把这次读到的字节整块带上并停止
            # 预读——单块上限 64 KiB，所以累计最多再多一块，仍然有界。
            buffered += chunk
            return buffered
        buffered += chunk
        if not _has_complete_data_line(buffered):
            continue
        state = _stream_prefix_state(buffered)
        if state:
            # 已经在出内容，或已经是失败终态：prefetch 到此为止。
            return buffered
        grace = first_event_guard_seconds()
        if grace <= 0:
            return buffered
        # 只有 created / in_progress：多等一小段，把紧跟其后的失败事件收进来。
        grace_deadline = time.monotonic() + grace
        deadline = min(deadline, grace_deadline)


async def _peek_first_byte(resp, *, observation=None):
    """在上游吐第一个字节之前最多等 `first_byte_seconds()` 秒。

    返回 `b""` 表示闸门关闭（不等）；返回 `None` 表示超时/读取失败，调用方应当
    关掉这条连接换号重试；返回 bytes 表示拿到了首块，交给 `_relay(prefetch=...)`。
    """
    limit = first_byte_seconds()
    if limit <= 0:
        return b""
    try:
        return await asyncio.wait_for(asyncio.to_thread(_read_some, resp), timeout=limit)
    except asyncio.TimeoutError:
        observe.safe(observation, "first_byte_timeout", limit)
        return None
    except Exception:  # noqa: BLE001 - 读失败等同于没拿到首字节
        return None

async def _await_cleanup(value):
    if inspect.isawaitable(value):
        try:
            with anyio.move_on_after(5, shield=True):
                await value
        except BaseException:
            pass

class _AccountLease:
    """One held slot, released synchronously and at most once before slow cleanup."""
    def __init__(self, account_id, observation, *, affinity_key=""):
        self.account_id, self.observation = account_id, observation
        self._lock, self._released = threading.Lock(), False
        self._affinity_key, self._affinity_pinned = affinity_key, False
        before = xaccounts.inflight_of(account_id)
        acquire = getattr(xaccounts, "hold_with_token", None)
        module_name = getattr(xaccounts, "__name__", None)
        native_hold = getattr(xaccounts, "hold", None)
        native_release = getattr(xaccounts, "release", None)
        self._tokenized = (callable(acquire) and module_name
                           and getattr(native_hold, "__module__", None) == module_name
                           and getattr(native_release, "__module__", None) == module_name)
        if self._tokenized:
            _count, self._lease_token = acquire(account_id)
        else:  # compatibility for isolated legacy adapters
            xaccounts.hold(account_id)
            self._lease_token = None
        try:
            self._affinity_pinned = bool(affinity_key and xaccounts.sticky_pin(affinity_key, account_id))
            observe.safe(observation, "lease_started", before, xaccounts.inflight_of(account_id), account_id)
        except BaseException:
            self.release()
            raise

    def release(self):
        with self._lock:
            if self._released:
                return
            self._released = True
        try:
            if self._tokenized:
                xaccounts.release(self.account_id, self._lease_token)
            else:
                xaccounts.release(self.account_id)
        finally:
            if self._affinity_pinned:
                xaccounts.sticky_unpin(self._affinity_key, self.account_id)
        observe.safe(self.observation, "lease_finished", xaccounts.inflight_of(self.account_id), self.account_id)

def _session_call(fn, *args, **kwargs):
    db = SessionLocal()
    try:
        return fn(db, *args, **kwargs)
    finally:
        db.close()


#: 流式读失败后给该号的冷却分钟数。
#:
#: 为什么是「分钟」而不是直接摘号：站点那边这类失败（`upstream_stream_read_error`
#: / `stream_timeout`）大多是它自己的中继问题，号本身还是好的；2 分钟足够让
#: 轮转把下一条请求分到别的号上，又不会真的减少可用容量。
STREAM_FAULT_COOLDOWN_MINUTES = 2


def _stream_fault_hook(acc):
    """构造 `_relay(on_fault=...)` 用的回调：流读失败时给该号一个短冷却。

    2026-12-10 现场：gpt-6.1-sol 的长上下文请求连续 4 次在 69~222 秒时收到
    `upstream_stream_read_error`，全是 0 token，而且**全落在同一个号上**。
    链路坏了却还在接单，下一条请求接着踩同一个坑 —— 加一个短冷却让轮转绕开它。
    """
    account_id = int(getattr(acc, "id", 0) or 0)

    async def note(kind: str) -> None:
        if not account_id:
            return

        def action(db):
            from admin.models import Account

            row = db.get(Account, account_id)
            if row is not None:
                xaccounts.cooldown(db, row, STREAM_FAULT_COOLDOWN_MINUTES,
                                   ("stream:%s" % (kind or "read_error"))[:120])

        await _thread_result(_session_call, action)

    return note

def _select_held_account(exclude, session_key, observation, key=None, *, reuse_owner=True):
    # Keep selection and hold atomic relative to other gateway selections.
    with _ACCOUNT_PICK_LOCK:
        held = None
        def select(db):
            nonlocal held
            selection_state = {}
            rejected = set(exclude)
            def report_selection():
                # Keep the trace before lease_started and expose only bounded
                # public fields, never the binding token or scoped identity.
                observe.safe(observation, "selection", {name: selection_state.get(name) for name in (
                    "selection_reason", "owner_account_id", "selected_account_id")})
            while True:
                selection_state.clear()
                acc = xaccounts.pick(db, exclude=rejected, session_key=session_key, key=key,
                                     selection_state=selection_state, reuse_owner=reuse_owner)
                if acc is None:
                    report_selection()
                    return None, {}, None
                # Balance maintenance commits and invalidates under this same
                # short lock. No network call occurs while the lock is held.
                with xaccounts.account_lock(acc.id):
                    fresh = xaccounts.revalidate_selection(db, acc)
                    if fresh is None:
                        rejected.add(acc.id)
                        continue
                    if xaccounts.inflight_of(fresh.id) >= xaccounts.hard_cap(fresh):
                        # The refreshed cap now participates in the next pick,
                        # preserving a busy owner's temporary-borrow semantics.
                        continue
                    acc = fresh
                    info = xaccounts.export_record(acc)
                    info["affinity_selection_identity"] = xaccounts.account_identity_of(acc.id)
                    token = selection_state.get("binding_token")
                    owner_key = (session_key if token is not None and token[0] == acc.id
                                 and not selection_state.get("borrowed") else "")
                    report_selection()
                    held = _AccountLease(acc.id, observation, affinity_key=owner_key) if info.get("key") else None
                break
            info["affinity_borrowed"] = bool(selection_state.get("borrowed"))
            info["affinity_token"] = selection_state.get("binding_token")
            if "selection_generation" in selection_state:
                info["affinity_selection_generation"] = selection_state["selection_generation"]
            return acc, info, held
        try:
            return _session_call(select)
        except BaseException:
            # A session-close failure must not discard an already-owned slot.
            if held is not None:
                held.release()
            raise

def _account_action(fn, acc, *args):
    def action(db):
        if hasattr(db, "add"):
            db.add(acc)
        return fn(db, acc, *args)
    return _session_call(action)

def _affinity_key_of(session_key: str, api_key=None) -> str:
    """Scope only the local account binding to its authenticated API Key.

    The original session key still correlates observations/turn counts, and
    prompt_cache_key is forwarded unchanged. Candidate ownership is checked
    independently by pick(); this namespace prevents shared-pool Keys with
    the same client session ID from overwriting each other's account binding.
    """
    if not session_key:
        return ""
    original = getattr(api_key, "_key", api_key)
    key_id = int(getattr(original, "id", 0) or 0)
    return "key:%d|%s" % (key_id, session_key)

def _commit_affinity(affinity_key: str, account_id: int, state: dict, *, borrowed=False, expected=None,
                     observation=None, selection_generation=None) -> None:
    """Only a successful response may replace/renew a conversation binding.

    HTTP 200/open_stream is not success: an error, a truncated stream or a
    client cancellation must leave an existing owner intact. A completed
    response ends one request, so it renews affinity rather than deleting it.
    A temporary borrow from a busy owner never changes or renews that owner.
    """
    if borrowed:
        result = "skipped_borrowed"
    elif (state.get("terminal_received")
            and state.get("status") in {"completed", "incomplete"}
            and not state.get("error_kind") and not state.get("response_has_error")
            and not state.get("client_closed")):
        # Older adapters/mocks have only the original three positional args.
        # A real selection supplies its generation so a later account drop
        # also wins over cold/fallback selections whose expected token is None.
        commit_options = ({"selection_generation": selection_generation}
                          if selection_generation is not None else {})
        result = ("committed" if xaccounts.sticky_commit(affinity_key, account_id, expected, **commit_options)
                  else "rejected")
    else:
        result = "skipped_unsuccessful"
    observe.safe(observation, "affinity_commit", result)


def _invalidate_balance_failure(account_id: int, state: dict, *, expected_identity: int | None) -> bool:
    """Gate one explicit failure immediately; settle its writer off-loop."""
    error = state.get("error")
    if (not state.get("terminal_received") or state.get("balance_invalidated")
            or not _is_balance_error(error)):
        return False
    if type(expected_identity) is not int or expected_identity < 0:
        return False
    token = xaccounts.begin_balance_unavailable(account_id, expected_identity=expected_identity)
    if token is None:
        return False
    state["balance_pending_token"] = token
    state["balance_invalidated"] = True
    return True


def _clear_balance_failure_strikes_on_success(account_id: int, state: dict, *,
                                              expected_identity: int | None) -> bool:
    """A valid model terminal breaks a consecutive balance-error sequence."""
    if (type(expected_identity) is not int or expected_identity < 0
            or not state.get("terminal_received")
            or state.get("status") not in {"completed", "incomplete"}
            or state.get("error_kind") or state.get("response_has_error")
            or state.get("client_closed")):
        return False
    clear = getattr(xaccounts, "clear_balance_failure_strikes", None)
    return bool(clear and clear(account_id, expected_identity=expected_identity))


def _queue_balance_refresh(account_id: int) -> None:
    # This neutral hook only enqueues work; the worker owns all upstream I/O.
    from admin.platform.xingchi.services.balance import queue_refresh
    queue_refresh(account_id)


def _get_balance_refresh_hint():
    # Resolve imports before entering the identity/metadata-only critical section.
    from admin.platform.xingchi.services.balance import queue_refresh
    return queue_refresh


def _schedule_balance_refresh(account_id: int) -> None:
    try:
        _queue_balance_refresh(account_id)
    except Exception as exc:  # the certified client terminal must remain intact
        logger.warning("星驰余额刷新排队失败：%s", type(exc).__name__)


def _submit_balance_cleanup(account_id: int, pending_token: int, *, expected_identity: int, bill=None):
    """Own the submitted writer through cancellation, after slot release."""
    def settle():
        try:
            with xaccounts.account_lock(account_id):
                accepted = False
                try:
                    accepted = xaccounts.note_balance_unavailable(account_id, pending_token=pending_token,
                        expected_identity=expected_identity)
                except Exception as exc:
                    # Failed settlement keeps this identity closed to admission.
                    logger.warning("星驰余额失效处理失败：%s", type(exc).__name__)
                    accepted = xaccounts.account_identity_of(account_id) == expected_identity
                strike_count = getattr(xaccounts, "balance_failure_strikes", None)
                threshold = getattr(xaccounts, "BALANCE_DEEP_CONFIRMATION_STRIKES", 2)
                if (accepted and strike_count and strike_count(
                        account_id, expected_identity=expected_identity) >= threshold):
                    _schedule_balance_refresh(account_id)
        finally:
            if bill is not None:
                bill()
    try:
        future = asyncio.get_running_loop().run_in_executor(None, settle)
    except Exception as exc:
        # There is no submitted Future to own. Keep pending fail-closed,
        # preserve the certified terminal, and do not recreate a held slot.
        logger.warning("星驰余额清理提交失败：%s", type(exc).__name__)
        try:
            queue_hint = _get_balance_refresh_hint()
            xaccounts.queue_balance_hint_if_current(account_id, expected_identity, queue_hint,
                minimum_failure_strikes=getattr(
                    xaccounts, "BALANCE_DEEP_CONFIRMATION_STRIKES", 2))
        except Exception as queue_exc:
            logger.warning("星驰余额刷新排队失败：%s", type(queue_exc).__name__)
        return None
    _retain_cleanup(future)
    return asyncio.shield(future)

class _OwnedStreamingResponse(StreamingResponse):
    """Also clean up a response cancelled before its async iterator ever starts."""
    def __init__(self, *args, finish_owned, close_owned, observation, **kwargs):
        super().__init__(*args, **kwargs)
        self._finish_owned, self._close_owned = finish_owned, close_owned
        self._observation = observation

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                value = self._finish_owned()  # synchronous release before the first await
                observe.safe(self._observation, "finish", "client_closed", http_status=200,
                             error_kind="client_closed")
                await _await_cleanup(value)
                try:
                    with anyio.move_on_after(3, shield=True):
                        await self.body_iterator.aclose()
                except BaseException:
                    pass
            finally:
                await self._close_owned()

async def _models_response(api_key=None):
    guard = _upstream_guard("models")
    if guard is not None:
        return _upstream_down(guard, path="/v1/models")
    limited = await _wait_or_rate_limited("/v1/models")
    if limited is not None:
        return limited
    acc, info, model_lease = await _thread_result(
        _select_held_account, set(), "", None, api_key,
        on_abandoned=lambda result: result[2].release() if result[2] is not None else None)
    if acc is None or not info.get("key"):
        return _err(503, "no_account", _no_account_message(last_error="模型列表选号失败"))

    def list_models_owned():
        try:
            if proxy_url:
                return client.list_models(info["key"], proxy=proxy_url)
            return client.list_models(info["key"])
        finally:
            if model_lease is not None:
                model_lease.release()

    proxy_url, _egress_id = await _thread_result(_resolve_egress, acc)
    try:
        models = await _thread_result(list_models_owned)
    except client.UpstreamError as exc:
        return JSONResponse(status_code=exc.status if exc.status >= 400 else 502,
                            content={"error": _http_upstream_error(exc.body)})
    return JSONResponse(content={"object": "list", "data": models})


async def _forward(request, path: str, body: dict, *, mode: str, api_key=None) -> object:
    tried, last_error = set(), None
    first_byte_failures = 0
    recovery_state = {"attempts": 0, "waited": 0.0}
    transport_retried = False
    prefetch = b""
    started = time.perf_counter()
    guard = _upstream_guard()
    if guard is not None:
        return _upstream_down(guard, path=path)
    limited = await _wait_or_rate_limited(path)
    if limited is not None:
        return limited
    if mode == "chat":
        try:
            prepared_chat = chat_to_responses(body)
        except _ChatConversionError as exc:
            return _err(422, "chat_conversion_unsupported", str(exc),
                        typ="invalid_request_error", param=exc.param)
    session_key = _session_key_of(request, body)
    affinity_key = _affinity_key_of(session_key, api_key)
    reuse_owner = _has_context(body, mode=mode)
    observation = observe.start(session_key, mode=mode, stream=bool(body.get("stream")))
    observation_deferred = False
    stateful_owner = _affinity_key_of("stateful", api_key) if api_key is not None else ""
    owner_token = _STATEFUL_OWNER.set(stateful_owner)
    observer_token = _PREPARATION_OBSERVER.set(observation)
    lease, resp, source_closed = None, None, False
    # 客户端要的名字 vs 真正发给上游的名字。
    #
    # 站点换模型（2026-12-13 下线 `gpt-6.1-sol`）后，老客户端仍会发旧名，
    # 上游直接 404。这里先映射一次：上游用新名，回包与记账仍用客户端的名字
    # （回包换名字会让 Codex 认为「模型变了」，记账换名字会让历史统计分裂）。
    requested_model = str(body.get("model") or "").strip() or DEFAULT_MODEL
    upstream_model, alias_from = model_alias.resolve(requested_model)
    if alias_from:
        _note_alias(alias_from, upstream_model)
    observe.safe(observation, "request", {
        "model": requested_model, "upstream_model": upstream_model,
        "stream": bool(body.get("stream")),
        "tools": len(body.get("tools") or []),
        "body": observe.body_stats(body.get("input") if isinstance(body.get("input"), list)
                                   else body.get("messages") or []),
    })

    def release():
        if lease is not None:
            lease.release()

    async def close_owned():
        nonlocal source_closed
        if resp is not None and not source_closed:
            source_closed = True
            await _close_source(resp)

    def failed(status, code, message, *, typ="api_error", param=None, error=None):
        release()
        observe.safe(observation, "finish", "http_error", http_status=status, error_kind=code)
        if error is not None:
            return JSONResponse(status_code=status, content={"error": error})
        return _err(status, code, message, typ=typ, param=param)

    try:
        # `attempt` 在循环体里是 **1-based**：`attempt_cap` 直接读作「最多试到第几个号」。
        # 默认上限 MAX_ATTEMPTS；只有 `upstream_loop` 会把上限往上抬（见 LOOP_RETRIES），
        # 因为回环坏的是站点通道、不是账号，多换几个号是纯收益。
        attempt = 0
        attempt_cap = MAX_ATTEMPTS
        while attempt < attempt_cap:
            attempt += 1
            resp, source_closed = None, False
            prefetch = b""
            acc, info, lease = await _thread_result(
                _select_held_account, tried, affinity_key, observation, api_key,
                reuse_owner=reuse_owner,
                on_abandoned=lambda result: result[2].release() if result[2] is not None else None)
            if acc is None:
                return failed(503, "no_account", _no_account_message(
                    last_error=last_error, tried=tried))
            tried.add(acc.id)
            key = info.get("key")
            if not key:
                release()
                continue
            upstream_body = dict(body)
            upstream_body["model"] = upstream_model
            if mode == "chat":
                upstream_body = copy.deepcopy(prepared_chat)
                upstream_body["model"] = upstream_model
                upstream_body["stream"] = True
            request_body = upstream_body
            _egress_id = 0
            try:
                generation = info.get("affinity_selection_generation")
                identity = info.get("affinity_selection_identity")
                if (type(identity) is not int or identity < 0
                        or xaccounts.account_identity_of(acc.id) != identity
                        or generation is not None and (xaccounts.balance_unavailable(acc.id)
                            or xaccounts.account_generation_of(acc.id) > generation)):
                    # A confirmed invalidation between hold and upstream handoff
                    # wins while no response has started. The old slot is owned.
                    release()
                    continue
                observe.safe(observation, "attempt")
                proxy_url, _egress_id = await _thread_result(_resolve_egress, acc)
                if proxy_url:
                    resp, upstream_body = await _open_upstream(key, upstream_body,
                                                               proxy=proxy_url)
                else:
                    # 没配出口就保持原来的调用形状（直连语义不变，老测试也不用改）
                    resp, upstream_body = await _open_upstream(key, upstream_body)
                if _egress_id:
                    await _thread_result(_egress_note, _egress_id, ok=True)
                # ---- 首字节闸 / 内容闸（2026-12-10 接线）-------------------
                #
                # 以前这里是空的 `prefetch = b""`，注释写着「合成测试源对读取
                # 次数有严格约定」。代价是上游「接了但不吐字」时网关只能干等：
                # 实测有请求挂 10 分 50 秒才拿到首字，最后 0 token 失败。
                #
                # 现在分两层：
                #   · 内容闸（默认 90s）：只等**真正的 data 事件**。站点会发 SSE
                #     注释心跳，那玩意儿让 socket 永不空闲，`STREAM_IDLE` 管不到；
                #     只吐心跳不出内容，一样是坏的，直接换号。
                #   · 首字节闸（默认 75s）：内容闸关掉时的回退口径。
                # 两条都在「客户端还没收到任何字节」时触发，换号对它完全透明。
                # 测试统一用 `XINGCHI_FIRST_BYTE_SECONDS=0` 关掉闸门
                # （见 tests/conftest.py 与 tests/helpers/native_sandbox.py）。
                # `XINGCHI_FIRST_BYTE_SECONDS=0` 是「两条闸门都关」的总开关：
                # 合成测试源不希望被提前读走任何字节。
                if first_byte_seconds() <= 0:
                    prefetch = b""
                elif content_gate_seconds() > 0:
                    prefetch = await _peek_first_content(resp, observation=observation)
                else:
                    prefetch = await _peek_first_byte(resp, observation=observation)
                if prefetch is None:
                    first_byte_failures += 1
                    waited = content_gate_seconds() or first_byte_seconds()
                    last_error = "上游 %.0fs 没有给出任何内容事件" % waited
                    observe.safe(observation, "content_gate", first_byte_failures, waited)
                    # 号本身不一定坏（多为站点排队/该号被限流），只给很短的冷却，
                    # 让本轮换号、也避免同一号被连着重试。
                    await _thread_result(_account_action, xaccounts.cooldown, acc, 2,
                                         "content_gate_timeout")
                    release()
                    await close_owned()
                    logger.warning("星驰上游 %.0fs 只发心跳不出内容，换号重试第 %d 次 account=%s",
                                   waited, first_byte_failures, acc.id)
                    if first_byte_failures > FIRST_BYTE_RETRIES:
                        return failed(504, "upstream_content_timeout",
                                      "上游接下请求后 %.0fs 没有返回任何内容事件"
                                      "（站点排队 / 该号被限流）" % waited)
                    continue
                # ---- 首块就是失败事件时，同样换号 --------------------------
                #
                # 站点自己的中继会在**首块**直接回 `response.failed`
                # （code=`upstream_stream_read_error` / `stream_timeout`），
                # 2026-12-10 的 0-token 失败大多属于这一类。此刻客户端还没
                # 收到任何字节，换号重试是纯收益；等 `_relay` 跑起来就只能
                # 把失败原样转给客户端了。
                first_fault = _first_event_failure(prefetch)
                rec_kind, rec_code = _first_event_recovery_kind(prefetch) if first_fault else ("", "")
                if rec_kind == "loop":
                    first_fault = "upstream_loop"
                if first_fault == "upstream_loop":
                    first_byte_failures += 1
                    last_error = first_fault
                    observe.safe(observation, "first_event_failed", first_fault,
                                 first_byte_failures)
                    # 回环不是「这个号坏了」而是「这条通道坏了」：冷却只给 1 分钟，
                    # 把预算留给「换号再试」，别让一次通道抖动把整轮任务判死。
                    await _thread_result(
                        _account_action, xaccounts.cooldown, acc, 1, first_fault)
                    release()
                    await close_owned()
                    logger.warning("星驰首块即失败 %s，换号重试第 %d 次 account=%s",
                                   first_fault, first_byte_failures, acc.id)
                    attempt_cap = max(attempt_cap, min(
                        MAX_ATTEMPTS + LOOP_RETRIES, attempt + LOOP_RETRIES))
                    if attempt < attempt_cap:
                        await asyncio.sleep(0.2)
                        continue
                    return failed(502, "upstream_loop",
                                  "站点通道路由回环（%s），已连续换 %d 个号重试仍未恢复："
                                  "这是上游通道问题，账号没有被封，稍后重发即可。"
                                  % (_first_event_detail(prefetch) or "loop detected",
                                     len(tried)))
                if rec_kind == "transient" and _recovery_request_allowed(body):
                    delay = _first_event_recovery_plan(
                        recovery_state, retry_after=_first_event_retry_after(resp))
                    if delay is not None:
                        recovery_state["attempts"] += 1
                        recovery_state["waited"] += delay
                        last_error = rec_code
                        observe.safe(observation, "first_event_failed", rec_code,
                                     recovery_state["attempts"])
                        await _thread_result(
                            _account_action, xaccounts.cooldown, acc, 2, rec_code)
                        release()
                        await close_owned()
                        logger.warning("星驰首输出前临时失败 %s，%.1fs 后换号重试第 %d 次 account=%s",
                                       rec_code, delay, recovery_state["attempts"], acc.id)
                        await asyncio.sleep(delay)
                        continue
            except client.UpstreamError as exc:
                observe.safe(observation, "upstream_error", exc.status)
                last_error = f"{exc.status} {exc.body[:120]}"
                # 上游每次失败都留一行。原来只有 429 会留痕，其余静默透传 ——
                # 客户端只说一句 `Upstream request failed` 时，日志里什么都没有，
                # 只能靠猜（2026-12-13 就是卡在这里）。
                logger.info("星驰上游错误 status=%s account=%s body=%s",
                            exc.status, acc.id, str(exc.body)[:300])
                if _egress_id:
                    await _thread_result(_egress_note, _egress_id, ok=False,
                                         status=exc.status, text=exc.body)
                if exc.status == 429:
                    # 站点级限流：轮号没用（出口 IP 才是被限的对象），退避才是解
                    _note_rate_limit("http_429", _retry_after_from(
                        exc.body, getattr(exc, "retry_after", None)))
                    release()
                    observe.safe(observation, "finish", "http_error",
                                 http_status=429, error_kind="rate_limit_exceeded")
                    return _rate_limited(
                        _site_gate_guard() or {"retry_after": 15, "level": 1}, path=path)
                balance_error = _http_balance_error(exc.body)
                if balance_error is not None:
                    failure = {"terminal_received": True, "error": balance_error}
                    if _invalidate_balance_failure(acc.id, failure, expected_identity=identity):
                        release()
                        await _await_cleanup(_submit_balance_cleanup(acc.id,
                            failure["balance_pending_token"], expected_identity=identity))
                    release()
                    continue
                if exc.status in _SWITCH_STATUS:
                    await _thread_result(_account_action, xaccounts.cooldown, acc, 10, last_error)
                    release()
                    continue
                if exc.status in (400, 404) and _is_model_error_body(exc.body):
                    # 站点换了模型（下线旧 id / 改分组）：换号没用，同一个分组的
                    # 号看到的模型清单是一样的。直接把「真实原因 + 怎么办」交出去，
                    # 别让客户端只看到一个 `upstream error` 去瞎猜。
                    release()
                    detail = _http_upstream_error(exc.body)
                    message = (
                        "上游不提供模型 %s（站点已下线，或该 API Key 所属分组不含它）。"
                        "请到控制台「模型配置」同步一次列表，或改用站点当前在售的 id；"
                        "旧名字可以用环境变量 %s 映射到新 id。"
                        % (upstream_model, model_alias.ALIAS_ENV))
                    detail.update({"message": message, "type": "invalid_request_error",
                                   "code": "model_not_available"})
                    logger.warning("星驰上游不认模型 %s（请求名 %s）：%s",
                                   upstream_model, requested_model,
                                   str(exc.body)[:200])
                    # 顺手把模型清单重同步一次：下次请求就能在控制台上看到新模型。
                    _schedule_model_resync()
                    return failed(404, "model_not_available", message, error=detail)
                if _is_loop_text(exc.body):
                    # 站点通道路由回环：坏的是「那条通道」，不是这个号。
                    # 换成另一个号（=另一条通道）通常立刻就好，所以给很短的冷却 +
                    # 更宽的重试预算，让客户端表现为「卡一下接着跑」而不是「任务直接死」。
                    logger.warning("星驰上游回环 status=%s account=%s，换号重试：%s",
                                   exc.status, acc.id, str(exc.body)[:200])
                    await _thread_result(_account_action, xaccounts.cooldown, acc, 1,
                                         "upstream_loop")
                    release()
                    attempt_cap = max(attempt_cap, min(MAX_ATTEMPTS + LOOP_RETRIES,
                                                       attempt + LOOP_RETRIES))
                    if attempt < attempt_cap:
                        await asyncio.sleep(0.2)
                        continue
                    return failed(502, "upstream_loop",
                                  "站点通道路由回环（%s），已换 %d 个号重试仍未恢复："
                                  "这是上游通道问题，账号没有被封，稍后重发即可。"
                                  % (str(_http_upstream_error(exc.body).get("message")
                                         or "")[:120], len(tried)))
                if exc.status < 500 and _is_relay_failure_body(exc.body):
                    # 站点自己的中继坏了（它 → OpenAI 那一段），不是我们的请求
                    # 有问题，也不是这个号废了：换一个号（另一条通道）通常是纯收益。
                    logger.warning("星驰上游中继失败 status=%s account=%s，换号重试：%s",
                                   exc.status, acc.id, str(exc.body)[:200])
                    await _thread_result(_account_action, xaccounts.cooldown, acc, 10,
                                         "upstream_relay_failed")
                    release()
                    if attempt < attempt_cap:
                        continue
                    detail = _http_upstream_error(exc.body)
                    detail["code"] = "upstream_relay_failed"
                    return failed(502, "upstream_relay_failed",
                                  "站点中继失败（已换 %d 个号重试）：%s"
                                  % (len(tried), str(detail.get("message") or "")[:120]),
                                  error=detail)
                release()
                if _retryable_preopen_503(exc) and attempt < attempt_cap:
                    # A temporary 503 does not invalidate the account. Release
                    # before waiting, then recheck the same trusted candidate
                    # pool and hard caps through normal atomic selection.
                    tried.discard(acc.id)
                    await asyncio.sleep(_PREOPEN_503_DELAYS[
                        min(attempt - 1, len(_PREOPEN_503_DELAYS) - 1)])
                    continue
                if exc.status in (400, 403) and "client_not_allowed" in exc.body:
                    # 站点 2026-12-13 起把这条从 400 改成 403，并且只认最新版
                    # 官方客户端的 UA。它不是「这个号坏了」——换号、冷却、删号
                    # 全都没用，只有把指纹版本调上去。所以这里既不重试也不冷却，
                    # 直接把「改哪个环境变量」告诉调用方。
                    logger.error(
                        "星驰上游拒绝客户端指纹（client_not_allowed）：UA 版本落后于站点要求。"
                        "调 XINGCHI_CODEX_CLIENT_VERSION（当前 %s）后重启；"
                        "上游原文：%s",
                        client.CODEX_CLIENT_VERSION, str(exc.body)[:160])
                    return failed(
                        403, "client_not_allowed",
                        "上游要求最新版官方客户端指纹（当前 UA 版本 %s 已被判定为旧版/伪装版）。"
                        "调大 XINGCHI_CODEX_CLIENT_VERSION 并重启服务即可，不需要删号重建。"
                        % client.CODEX_CLIENT_VERSION)
                return failed(exc.status if exc.status >= 400 else 502,
                              "upstream_error", "upstream error", error=_http_upstream_error(exc.body))
            except CompactionBlocked as exc:
                return failed(422, "compaction_unsupported", "无法安全折叠此请求（" + str(exc)
                              + "）；原始历史未发送、未裁剪，请先生成可核验的检查点。")
            except ContextBudgetExceeded as exc:
                # 发送前就地拒绝：不冷却账号、不重试（换哪个号都装不下）
                return failed(413, "context_length_exceeded", str(exc),
                              typ="invalid_request_error")
            except Exception as exc:
                observe.safe(observation, "transport_error", exc, stage="connect")
                last_error = str(exc)[:160]
                # 借鉴 magpie 的预头连接恢复：响应头还没到就 RST/断开时，上游通常还没
                # 开始生成。给一次 1.2s 后的补试（不罚号 3 分钟冷却、不占换号预算）；
                # 只补一次，避免连续坏链路把请求拖成死循环。超时错误不重放。
                if (not transport_retried and _is_preheader_connection_error(exc)
                        and _recovery_request_allowed(body) and path.endswith("/responses")):
                    transport_retried = True
                    tried.discard(acc.id)
                    release()
                    await close_owned()
                    logger.warning("星驰响应头前连接中断，1.2s 后补试一次：%s", last_error)
                    await asyncio.sleep(1.2)
                    attempt -= 1
                    continue
                if _egress_id:
                    await _thread_result(_egress_note, _egress_id, ok=False,
                                         status=0, text=str(exc))
                await _thread_result(_account_action, xaccounts.cooldown, acc, 3, last_error)
                release()
                continue

            await _thread_result(_account_action, xaccounts.mark_used, acc)
            fold_headers = _compaction_response_header(request_body, upstream_body)
            usage_sink, response_state = {}, {}
            # 这一轮真正发出去的 input（折叠后的那种）：终态到达时连同上游的
            # `output` 一起记进状态垫片，下一轮 `previous_response_id` 才有得还原。
            response_state["stateful_seed"] = upstream_body.get("input")
            response_state["stateful_owner"] = stateful_owner
            if not body.get("stream"):
                def finish_balance_owned():
                    if response_state.get("balance_cleanup_submitted"):
                        return None
                    if (not response_state.get("balance_invalidated")
                            and not _invalidate_balance_failure(acc.id, response_state, expected_identity=identity)):
                        return None
                    response_state["balance_cleanup_submitted"] = True
                    release()
                    return _submit_balance_cleanup(acc.id, response_state["balance_pending_token"],
                        expected_identity=identity)
                try:
                    raw = await _thread_result(_drain, resp, response_state=response_state,
                                               usage_sink=usage_sink, observation=observation, close_source=False,
                                               on_abandoned=lambda _raw: _await_cleanup(finish_balance_owned()))
                    observe.safe(observation, "feed_response", raw)
                    out = await _thread_result(_aggregate, raw, body, mode, requested_model,
                                               usage_sink, response_state)
                    balance_invalidated = _invalidate_balance_failure(acc.id, response_state, expected_identity=identity)
                    _clear_balance_failure_strikes_on_success(
                        acc.id, response_state, expected_identity=identity)
                    _commit_affinity(affinity_key, acc.id, response_state,
                        borrowed=info.get("affinity_borrowed", False), expected=info.get("affinity_token"),
                        observation=observation, selection_generation=info.get("affinity_selection_generation"))
                    out.headers["X-Xingchi-Account"] = str(acc.id)
                    out.headers["X-Xingchi-Upstream-Model"] = upstream_model
                    out.headers["X-Xingchi-Round"] = str(xaccounts.export_record(acc).get("round_used") or 0)
                    out.headers["X-Xingchi-Inflight"] = str(xaccounts.inflight_of(acc.id))
                    out.headers.update(fold_headers)
                    release()
                    if balance_invalidated:
                        await _await_cleanup(finish_balance_owned())
                    # 记账用**上游真实模型**：站点下线旧模型后，历史里继续记旧名
                    # 会让「谁在跑」失真。客户端请求名保留在别名日志与响应头里。
                    await _await_cleanup(_thread_result(_bill, request, acc, upstream_model, usage_sink,
                        started=started, error=response_state.get("error_kind", ""),
                        ttfb_ms=_first_byte_ms(response_state, started)))
                    observe.safe(observation, "finish", "http_error" if out.status_code >= 400 else "eof",
                                 http_status=out.status_code, error_kind=response_state.get("error_kind", ""))
                    return out
                except (OSError, TimeoutError, http.client.HTTPException) as exc:
                    observe.safe(observation, "transport_error", exc, stage="drain")
                    raise
                finally:
                    release()
                    await _await_cleanup(finish_balance_owned())

            finished = False
            def finish_owned(_lease=lease, _acc=acc, _usage=usage_sink,
                             _borrowed=info.get("affinity_borrowed", False),
                             _expected=info.get("affinity_token"),
                             _generation=info.get("affinity_selection_generation"),
                             _identity=identity):
                nonlocal finished
                if finished:
                    if _invalidate_balance_failure(_acc.id, response_state, expected_identity=_identity):
                        return _submit_balance_cleanup(_acc.id, response_state["balance_pending_token"],
                            expected_identity=_identity)
                    return None
                finished = True
                balance_invalidated = False
                try:
                    if not response_state.get("status") and not response_state.get("terminal_received"):
                        # 与 `_relay` 的收尾口径一致：客户端断开要落成失败，
                        # 不能是「0 token 的成功」。见 `_relay` 里的长注释。
                        response_state.update(status="client_closed",
                                              error_kind="client_disconnected",
                                              client_closed=True)
                    balance_invalidated = _invalidate_balance_failure(_acc.id, response_state, expected_identity=_identity)
                    _clear_balance_failure_strikes_on_success(
                        _acc.id, response_state, expected_identity=_identity)
                    _commit_affinity(affinity_key, _acc.id, response_state, borrowed=_borrowed,
                        expected=_expected, observation=observation, selection_generation=_generation)
                finally:
                    _lease.release()
                if balance_invalidated:
                    return _submit_balance_cleanup(_acc.id, response_state["balance_pending_token"],
                        expected_identity=_identity,
                        bill=lambda: _bill(request, _acc, upstream_model, _usage, started=started,
                            error=response_state.get("error_kind", ""),
                            ttfb_ms=_first_byte_ms(response_state, started),
                            latency_ms=int((time.perf_counter() - started) * 1000)))
                return _thread_result(_bill, request, _acc, upstream_model, _usage, started=started,
                    error=response_state.get("error_kind", ""),
                    ttfb_ms=_first_byte_ms(response_state, started),
                    latency_ms=int((time.perf_counter() - started) * 1000))

            out = _OwnedStreamingResponse(
                _relay(resp, mode=mode, model=requested_model, usage_sink=usage_sink, on_close=finish_owned,
                       prefetch=prefetch,
                       observation=observation, response_state=response_state, close_source=close_owned,
                       on_fault=_stream_fault_hook(acc),
                       chat_include_usage=mode == "chat" and (body.get("stream_options") or {}).get("include_usage") is True),
                media_type="text/event-stream", headers={"Cache-Control": "no-store",
                    "X-Xingchi-Account": str(acc.id),
                    "X-Xingchi-Upstream-Model": upstream_model,
                    "X-Xingchi-Inflight": str(xaccounts.inflight_of(acc.id)), **fold_headers},
                finish_owned=finish_owned, close_owned=close_owned, observation=observation)
            observation_deferred = True
            return out
        return failed(503, "no_account", _no_account_message(
            last_error=last_error or "重试次数已达上限", tried=tried))
    except asyncio.CancelledError:
        observe.safe(observation, "finish", "cancelled")
        raise
    except BaseException:
        observe.safe(observation, "finish", "error")
        raise
    finally:
        _STATEFUL_OWNER.reset(owner_token)
        _PREPARATION_OBSERVER.reset(observer_token)
        if not observation_deferred:
            release()
            await close_owned()
            observe.safe(observation, "finish", "eof")


async def dispatch(request, path: str):
    """Use the existing authentication interface before entering account selection."""
    if xswitch.disabled():
        # 平台总闸（见 switch.py）：不鉴权、不选号、不打上游，立刻给客户端
        # 一个可退避的答复 —— 而不是让它陪着等 45 秒的 TLS 握手超时。
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "600"},
            content={"error": {
                "message": "星驰平台已关闭，请改用其它平台",
                "type": "platform_disabled",
                "code": "PLATFORM_DISABLED",
            }},
        )
    try:
        key = await _thread_result(_session_call, shared.authenticate, request, platform=PLATFORM)
    except shared.PlatformRejected as exc:
        return exc.openai()
    if path == "/v1/models":
        return await _models_response(key)

    if path == "/v1/balance":
        def balance_rows(db):
            rows = []
            for acc in xaccounts.list_accounts(db, key=key):
                rec = xaccounts.export_record(acc)
                rows.append({"account": rec["email"], "balance": rec.get("balance"),
                             "round_used": rec.get("round_used"), "status": rec.get("status")})
            return rows
        rows = await _thread_result(_session_call, balance_rows)
        return JSONResponse(content={"object": "balance", "accounts": rows})

    body = await _body_of(request)
    if not body.get("input") and not body.get("messages"):
        return _err(400, "invalid_request", "empty input", typ="invalid_request_error")

    if path == "/v1/responses":
        return await _forward(request, path, body, mode="responses", api_key=key)
    if path == "/v1/chat/completions":
        return await _forward(request, path, body, mode="chat", api_key=key)
    return _err(404, "not_found", f"unsupported path {path}")


validate_compaction_api()
