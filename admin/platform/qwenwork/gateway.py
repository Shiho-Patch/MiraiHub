"""千问办公 `/v1/*` 转发实现（供 `dispatch.py` 调用）。

## 协议

上游本身是 OpenAI 形态（`model_config.format = "openai"`），`chat_completions`
近乎直通；`messages`（Anthropic）与 `responses` 走 `protocol_bridge` 做事件映射。

## 鉴权 / 选号 / 记账一律走 `admin.platform.shared`

    authenticate()      鉴权 + 配额 + 哨兵暂停
    select_account()    Key 归属 + 冷却 + 在途 + (账号,模型) 负缓存
    record_usage()      写带 platform 的 usage_logs
    note_failure()      账号状态回写 + 哨兵

## 单区平台

千问办公只有一套主机、一套凭证，`PlatformSpec.realm` 恒为空串 ——
没有 Qoder 那种「国际版 token 打到国内网关」的串号问题。所以这里不做区域
分流，`storage` / `public_platform` 都取 `qwenwork`。

## 错误对外怎么回（recon §9.3 / §10）

    402 积分耗尽 / 403 模型不可用 / 403+10605 排队 → **统一 429 + Retry-After**
      客户端对 402/403 按硬失败处理、不退避；回 429 才会重试。
    400 / 401 / 403 签名错 → 原样回（换号无用，属请求或实现问题）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time

from starlette.responses import JSONResponse, StreamingResponse

from admin.platform import protocol_bridge as bridge
from admin.platform import shared
from admin.platform.qwenwork.core import client, protocol
from admin.platform.qwenwork.services import accounts as qwen_accounts
from admin.platform.qwenwork.services import chat as qwen_chat

logger = logging.getLogger("admin.platform.qwenwork.gateway")

#: 拦截的路径（`dispatch` 据此判断要不要转交）
PATHS = (
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/models",
    "/v1/balance",
)

#: 对外平台 id（= 落库值，单区平台）
PUBLIC = "qwenwork"

#: 单次请求最多换几个号
MAX_ATTEMPTS = 3

#: 模型目录缓存（上游目录接口 0.4~30s 不等，每请求都拉会拖慢首字）
_CATALOG_TTL = 180
_catalog_cache: dict[int, tuple[float, dict]] = {}


def _public(request) -> str:
    return shared.public_platform_of(request, PUBLIC)


def _auth(db, request):
    return shared.authenticate(db, request, platform=_public(request))


def _catalog_for(account, data: dict) -> dict:
    """模型目录：先缓存，失败回落数据库兜底。

    上游目录接口偶发几十秒不返回；没有缓存时每个请求都要等它，表现就是
    「有时候首字很慢」。缓存 3 分钟，并在失败时用 `model_configs` / 静态档位
    兜底（至少客户端能选到模型）。
    """
    account_id = int(getattr(account, "id", 0) or 0)
    cached = _catalog_cache.get(account_id)
    now = time.time()
    if cached and now - cached[0] < _CATALOG_TTL:
        return cached[1]
    try:
        catalog = client.fetch_model_catalog(
            qwen_accounts.token_of(data), uid=qwen_accounts.uid_of(data),
            machine_id=qwen_accounts.machine_id_of(data), account_id=account_id)
        if catalog.get("models"):
            _catalog_cache[account_id] = (now, catalog)
            if len(_catalog_cache) > 32:
                oldest = min(_catalog_cache, key=lambda key: _catalog_cache[key][0])
                _catalog_cache.pop(oldest, None)
            return catalog
        logger.info("千问办公模型目录为空 acc=%s，用静态兜底", account_id)
    except Exception as exc:  # noqa: BLE001 - 目录失败不该打死整个请求
        logger.info("千问办公模型目录拉取失败 acc=%s：%s", account_id, exc)
    if cached:
        return cached[1]
    return _fallback_catalog()


def _fallback_catalog() -> dict:
    """静态兜底目录：目录接口挂了也要能选到档位（键本身就是合法请求名）。"""
    models = []
    for key in protocol.FALLBACK_MODELS:
        models.append({
            "key": key, "display_name": key, "rate": 0.0,
            "context_window": protocol.MAX_INPUT_TOKENS, "multimodal": False,
            "enabled": True, "reasoning": True, "tool_call": None,
            "is_free": key == protocol.FREE_MODEL_KEY,
        })
    return {"models": models, "_fallback": True}


def _db_catalog(db) -> list[dict]:
    """数据库兜底（`model_configs`）→ 内部模型形状。"""
    rows = shared.catalog_from_db(db, qwen_accounts.PLATFORM)
    return [{"key": row["id"], "display_name": row["name"], "rate": 0.0,
             "context_window": 0, "multimodal": False, "enabled": True,
             "reasoning": False, "tool_call": None, "is_free": False}
            for row in rows]


def _no_account_response() -> JSONResponse:
    return JSONResponse(
        {"error": {"type": "no_account", "code": "no_available_account",
                   "message": "千问办公没有可用账号（请先走设备授权导入并确认状态为启用）"}},
        status_code=503)


def _fail(exc: client.UpstreamError) -> JSONResponse:
    """上游错误 → 下游响应。

    ## 为什么额度/模型权限类要改写成 429

    recon §10 / §12：客户端对 `402` / `403` 是按**硬失败**处理的（不退避、不
    重试），而这两种错误在本平台上都是「换号 / 等额度窗口就好」的可恢复状态。
    回 402/403 等于让客户端把一个可重试的状态当终态。所以这里统一改写成
    429 + `Retry-After`：

        额度耗尽    → 等到本地 00:00（月度池刷新点）
        模型不可用  → 60 秒（上游是间歇性的，几分钟自愈）

    上游证据（`detail` / `upstream`）保持原样，排障不受影响。
    """
    response = shared.upstream_error_response(exc, platform=qwen_accounts.PLATFORM)
    if exc.kind in ("quota_exceeded", "model_unavailable") \
            and response.status_code in (402, 403, 429):
        response.status_code = 429
        response.headers["Retry-After"] = str(_retry_after_for(exc.kind))
    return response


def _retry_after_for(kind: str) -> int:
    """可恢复状态的建议等待秒数（用于 `Retry-After`）。"""
    if kind == "quota_exceeded":
        return _seconds_to_midnight()
    return 60


def _seconds_to_midnight() -> int:
    """距**本地**下一个 00:00 的秒数。

    月度池按本地 00:00 刷新（recon §8.3），所以这里刻意用本地时间而不是仓库
    统一的 `utcnow()` —— 这是给客户端的建议值，跟着用户的时区才对。
    """
    from datetime import datetime, timedelta

    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return max(60, int((tomorrow - now).total_seconds()))


async def _body_of(request) -> dict:
    """读 JSON 请求体。

    `GET /v1/models` **没有 body**：直接 `request.json()` 会等一个永远不会
    到来的 body（实测卡 60s）。所以无 body 的方法直接返回空字典。
    """
    if request.scope.get("method", "GET").upper() in ("GET", "HEAD", "OPTIONS"):
        return {}
    body = request.scope.get("_wb_body")
    if isinstance(body, bytes) and body:
        try:
            data = json.loads(body)
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001 - 空 body / 非 JSON 都当空字典
        return {}
    return data if isinstance(data, dict) else {}


def _client_ip(request) -> str:
    try:
        from admin.client_ip import request_ip

        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


def _cool_seconds(kind: str) -> int:
    """按错误种类给账号冷却时长。

    `queued`（403 + 10605 排队）**不给冷却**：号没坏，只是上游此刻在排队。
    冷却会让这个号在池子里消失几分钟，而排队本来就是几秒级的事
    （recon §9.4：RESOURCE_LIMIT 固定 5 秒，照 30 秒记账会让下一次请求
    1~2ms 被本地拒掉，用户看到「秒失败」）。
    """
    return {"auth": 600, "quota_exceeded": 1800, "signature_invalid": 300,
            "upstream_business": 120, "model_unavailable": 120}.get(kind, 0)


def _attempt(db, request, key, body: dict, *, model_hint: str = ""):
    """选号 + 租约 + 目录 + 组包。返回 `(plan, account)`。"""
    exclude: set[int] = set()
    last_error = None
    for attempt_idx in range(MAX_ATTEMPTS):
        account = shared.select_account(
            db, storage=qwen_accounts.PLATFORM, realm="",
            key=key, model=model_hint, exclude_ids=exclude,
            # **不要用 `None` 冒充「没有号」**：不传这个参数时
            # `POOL.available()` 会把「在途已满」的号滤掉，`select_account`
            # 于是返回 None，上层报「没有可用账号」—— 号明明在，只是此刻都在跑。
            ignore_capacity=True)
        if account is None:
            break
        if not shared.lease(account):
            # 租约失败 = 这一瞬间并发满了。**不是坏号**，不能加入 exclude
            # （那会把它从整轮里抹掉，随后又报「没有号」）。
            exclude.discard(account.id)
            time.sleep(0.15)
            continue
        try:
            data = qwen_accounts.ensure_token(db, account)
            if not qwen_accounts.uid_of(data):
                raise client.UpstreamError(
                    "凭证缺少 uid（COSY 身份字段必需），请重新授权该账号",
                    status=401, kind="auth")
            catalog = _catalog_for(account, data)
            plan = qwen_chat.prepare(db, account, body, catalog=catalog)
            return plan, account
        except client.UpstreamError as exc:
            shared.release(account)
            # **排队不是故障**：10605 是上游容量状态，号本身没问题。
            # 计错误 / 冷却 / 换号三件事都不该做 —— 换号换到别的号也是同一个
            # 排队队列，只会把 N 个号一起打上「失败」标记。
            queued = exc.kind == "queued" or exc.code == "10605"
            shared.note_failure(
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model_hint,
                public_platform=_public(request),
                cool_seconds=_cool_seconds(exc.kind),
                count_error=not queued,
                # 额度耗尽要把余额落成 0（否则冷却到期又排回队首，每 10 分钟白撞）
                zero_balance=exc.kind == "quota_exceeded")
            last_error = exc
            if queued:
                # 短暂退避后**同一个号**重试一次；仍排队就把错误抛给客户端
                # （前端看到「上游排队中」比看到「所有账号都失败」有用得多）。
                if attempt_idx > 0:
                    break
                time.sleep(1.0)
                continue
            exclude.add(account.id)
            if not exc.retryable():
                break
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("千问办公准备请求失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(account.id)
            continue
    if last_error is not None:
        raise last_error
    raise shared.PlatformRejected(
        503, "千问办公没有可用账号（请先在控制台完成设备授权导入并确认状态为启用）",
        kind="server_error", code="no_available_account",
        headers={"Retry-After": "3"})


def _elapsed_ms(started) -> int:
    try:
        return int((time.perf_counter() - started) * 1000)
    except Exception:  # noqa: BLE001
        return 0


def _credits_of(db, model: str, usage: dict) -> float | None:
    """按上游倍率算积分，**缓存命中的 prompt 不计费**。

    2026-12-23 用户对账：`deepseek-flash` 十几次请求（每次 8~12 万 token）总共
    只扣了十几分。而按 `total_tokens × rate / 1000` 算，单次就该 12 分 ——
    差了十几倍。原因在 `cached_tokens`：这些请求缓存命中 95%+，

        prompt=119803 cached=115136 completion=7042
        → 未缓存 (119803-115136) + 7042 = 11709 token
        × rate 0.1 / 1000 = 1.17 分        ← 与用户实测的「每次约 1 分」吻合

    所以口径是 **`(prompt - cached) + completion`**，不是 `total_tokens`。

    ## 单价系数 7000 是**实测校准**的，不是拍的

    | 请求 | 计费 token | rate | ×rate/1000 | ×rate/7000 | 钱包实测 |
    |---|---|---|---|---|---|
    | `auto`→glm-5.2 | 19 | 1.0 | 0.0190 | 0.0027 | **0.0027** |
    | `deepseek-flash` | 29387 | 0.1 | 2.9387 | 0.4198 | **0.4133** |

    两组都是「÷7000」才落在实测上（误差 ≤1.5%）。也就是说 `rate` 不能直接当
    积分单价用；**真实值以 `credits_meter` 的钱包差为准**，这个公式只当兜底。
    """
    try:
        from admin.platform.qwenwork.core import protocol
        from admin.platform.qwenwork.services import pricing

        # 客户端发的可能是别名（`auto` / `qwenwork-standard`），配置里存的是上游
        # 档位键（`pro` / `flash`）—— 先解析别名，再查倍率。
        resolved = str(protocol.MODEL_ALIASES.get(model, model) or model)
        multiplier = pricing.multiplier_of(db, resolved)
        if multiplier <= 0 and resolved != model:
            multiplier = pricing.multiplier_of(db, model)
        if multiplier <= 0:
            return 0.0
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        details = usage.get("prompt_tokens_details")
        cached = int((details or {}).get("cached_tokens") or 0) \
            if isinstance(details, dict) else 0
        billable = max(0, prompt - cached) + completion
        if not billable:
            return 0.0
        return round(billable * multiplier / 7000.0, 4)
    except Exception:  # noqa: BLE001
        logger.debug("计算积分失败", exc_info=True)
        return None


def _bill(key, account, model, usage, *, request, ttfb_ms=0, latency_ms=0,
          started=None, seq=1, error=""):
    """独立会话记账，绝不影响已经返回的响应。

    `public_platform` 用常量 `PUBLIC` 而不是从 request 推断：这是单区平台，
    对外只有一个 id，记账口径必须唯一（`storage` 与 `public_platform` 都是
    `qwenwork`，`use_case` 固定 `qwenwork-chat`）。
    """
    try:
        from admin.db import SessionLocal

        with SessionLocal() as db:
            # 先按「未缓存 token × 上游倍率」写一个积分（口径见 `_credits_of`），
            # `record_usage` 会优先采用 `usage["credits"]`，不再用整 total 估。
            if isinstance(usage, dict) and usage:
                credits = _credits_of(db, model, usage)
                if credits is not None:
                    usage = dict(usage)
                    usage["credits"] = credits
            return shared.record_usage(
                db,
                key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0),
                model=model, usage=usage, public_platform=PUBLIC,
                storage=qwen_accounts.PLATFORM, error_kind=error,
                client_ip=_client_ip(request),
                use_case="qwenwork-chat",
                seq=seq, ttfb_ms=ttfb_ms,
                latency_ms=latency_ms or _elapsed_ms(started) or ttfb_ms,
                reasoning_effort=shared.reasoning_effort_of_request(request))
    except Exception:  # noqa: BLE001
        logger.exception("千问办公记账失败")
        return None


# ---------------------------------------------------------------------------
# /v1/models
# ---------------------------------------------------------------------------
async def list_models(request) -> JSONResponse:
    from admin.db import SessionLocal

    with SessionLocal() as db:
        _auth(db, request)
        account = None
        try:
            account = shared.select_account(
                db, storage=qwen_accounts.PLATFORM, realm="",
                key=shared.key_row(db, request))
        except Exception:  # noqa: BLE001
            account = None
        if account is None:
            # 没有号也返回目录：客户端至少能选模型，调用时再报「无可用账号」
            rows = _db_catalog(db) or _fallback_catalog()["models"]
            entries = [{
                "id": row["key"], "object": "model", "created": 0,
                "owned_by": PUBLIC, "name": row["display_name"],
            } for row in rows]
            return JSONResponse({"object": "list", "data": entries,
                                 "note": "号池没有可用千问办公账号，仅返回静态档位"})
        try:
            data = qwen_accounts.ensure_token(db, account)
            catalog = _catalog_for(account, data)
        except client.UpstreamError as exc:
            return _fail(exc)

    return JSONResponse({"object": "list",
                         "data": qwen_chat.model_list(catalog)})


# ---------------------------------------------------------------------------
# /v1/balance
# ---------------------------------------------------------------------------
async def balance(request):
    from admin.db import SessionLocal

    with SessionLocal() as db:
        key = _auth(db, request)
        account = shared.select_account(
            db, storage=qwen_accounts.PLATFORM, realm="",
            key=shared.key_row(db, request))
        if account is None:
            return _no_account_response()
        try:
            qwen_accounts.ensure_token(db, account)
            # 钱包接口是同步 HTTP（含坏读时的 400ms 重试），离开事件循环
            credits = await asyncio.to_thread(qwen_accounts.credits_of, account)
        except client.UpstreamError as exc:
            return _fail(exc)
        account_name = account.name

    return JSONResponse({
        "platform": PUBLIC,
        "account": account_name,
        "unit": "credits",
        "remaining": credits.get("remaining"),
        "total": credits.get("total"),
        "paid": credits.get("paid"),
        "pools": {"daily": credits.get("daily"),
                  "monthly": credits.get("monthly"),
                  "longterm": credits.get("longterm")},
        "misread": bool(credits.get("misread")),
        "source": credits.get("source"),
        "reset_at": credits.get("reset_at"),
        "expiring_soon": credits.get("expiring_soon"),
        "key_credit_used": float(getattr(key, "credit_used", 0) or 0),
    })


# ---------------------------------------------------------------------------
# 流式：断开即停
# ---------------------------------------------------------------------------
async def _aclose_quietly(iterator) -> None:
    close = getattr(iterator, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception:  # noqa: BLE001 - 清理异常不能覆盖响应结果
        pass


def _stream_body(source, state: dict):
    """同步 SSE 生成器 → StreamingResponse 的 body。

    走 `http_shared.async_stream`：消费端一走就置 stop，生产线程在下一片到来时
    停止读上游并 close 生成器（→ finally 立即释放账号 + 记账）。
    `ADMIN_STREAM_OFFLOAD=0` 时它返回旧的同步心跳包装，原样交回。

    `state["iterated"]` 记录 body 是否被迭代过：从未迭代（响应头没发出去客户端
    就走了）时生成器的 finally 不会执行，由 `_OwnedStream` 兜底清理。
    """
    from admin import http_shared

    src = http_shared.async_stream(source, ping=bridge.CHAT_PING)
    if not hasattr(src, "__aiter__"):
        state["iterated"] = True
        return src

    async def body():
        state["iterated"] = True
        completed = False
        try:
            async for piece in src:
                yield piece
            completed = True
        finally:
            if not completed:
                # 客户端走了而上游还没出字时，生产线程阻塞在 recv 上，只置 stop
                # 要等下一片数据（或 600 秒读超时）才退出。这里**同步**
                # （任何 await 之前——取消状态下 await 会立刻再抛 CancelledError）
                # shutdown 上游 socket，读线程立即返回 → 生成器 finally 释放账号。
                _abort_upstream(state)
            await _aclose_quietly(src)

    return body()


def _abort_upstream(state: dict) -> None:
    abort = state.get("abort")
    if abort is None:
        return
    try:
        abort()
    except Exception:  # noqa: BLE001 - 兜底清理不能覆盖响应结果
        logger.debug("千问办公打断上游读失败", exc_info=True)


class _OwnedStream(StreamingResponse):
    """响应结束（含客户端断开）时 aclose body；body 从未被迭代时调 `on_unstarted`。"""

    def __init__(self, content, *, state: dict, on_unstarted=None, **kwargs):
        super().__init__(content, **kwargs)
        self._state = state
        self._on_unstarted = on_unstarted

    def release_if_unstarted(self) -> bool:
        """`protocol_bridge.UNSTARTED_HOOK`：被中继包住时内层 `__call__` 不会执行，
        中继结束时调这个钩子；body 从未被迭代才收尾。"""
        if self._state.get("iterated") or self._on_unstarted is None:
            return False
        self._on_unstarted()
        return True

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await _aclose_quietly(self.body_iterator)
            if not self._state.get("iterated") and self._on_unstarted is not None:
                try:
                    self._on_unstarted()
                except Exception:  # noqa: BLE001
                    logger.exception("千问办公流式兜底清理失败")


def _once(fn):
    """只执行一次（生成器 finally 与兜底清理二选一）。

    生成器 finally 在生产线程、兜底清理在事件循环线程，所以加锁判重。
    """
    done = []
    lock = threading.Lock()

    def run():
        with lock:
            if done:
                return
            done.append(1)
        fn()

    return run


def _owned_sse(plan, *, account, key, request, started, want_usage: bool = True):
    """返回 `(body, state, finish)`：释放账号 + 记账只做一次，断开即停读上游。"""
    usage_holder: dict = {}

    @_once
    def finish():
        shared.release(account)
        # **上游真实用量要落日志**：这几个数字不是估算，是上游统计帧自报的
        # （`usage` / `raw_usage.data`，含 provider_model 与上游 ttft）。
        # 之前只写进 usage_logs，`grep 日志` 看不到，排障只能翻数据库。
        usage = usage_holder.get("usage") or {}
        if usage:
            logger.info(
                "千问办公用量 | account=%s model=%s provider_model=%s "
                "prompt=%s completion=%s total=%s cached=%s reasoning=%s "
                "upstream_ttft_ms=%s discount=%s",
                getattr(account, "id", 0), plan.get("model_name", ""),
                usage.get("provider_model") or usage.get("model") or "",
                usage.get("prompt_tokens"), usage.get("completion_tokens"),
                usage.get("total_tokens"),
                (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                if isinstance(usage.get("prompt_tokens_details"), dict) else None,
                (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
                if isinstance(usage.get("completion_tokens_details"), dict) else None,
                usage.get("ttft"), usage.get("account_discount"))
        log_id = _bill(key, account, plan.get("model_name", ""),
                       usage_holder.get("usage") or {}, request=request,
                       started=started,
                       ttfb_ms=int(usage_holder.get("ttfb_ms") or 0),
                       latency_ms=int(usage_holder.get("total_ms") or 0),
                       error=str(usage_holder.get("error") or ""))
        # 上游结束帧**没有积分字段**（只有 token），所以真实扣减只能靠钱包差测：
        # 后台线程拉一次 /user/wallets，把差值回写进这条 usage_logs。
        try:
            from admin.platform.qwenwork.services import credits_meter

            credits_meter.spawn(int(getattr(account, "id", 0) or 0), int(log_id or 0))
        except Exception:  # noqa: BLE001 - 计量失败不影响记账
            logger.debug("实测积分排队失败", exc_info=True)

    def generator():
        try:
            yield from qwen_chat.stream_openai(plan, want_usage=want_usage,
                                               holder=usage_holder)
        except client.UpstreamError as exc:
            usage_holder["error"] = exc.kind or "upstream_error"
            yield _sse_error(exc)
        except GeneratorExit:
            usage_holder.setdefault("error", "client_disconnected")
            raise
        except Exception:
            usage_holder.setdefault("error", "stream_interrupted")
            raise
        finally:
            finish()

    state: dict = {}
    # 上游响应登记到这个句柄，客户端断开时 `_stream_body` 用它打断阻塞读
    from admin import http_keepalive

    handle = http_keepalive.AbortHandle()
    plan["abort"] = handle

    def abort():
        usage_holder.setdefault("error", "client_disconnected")
        handle.abort()
        # 兜底：Windows 上 shutdown 打不断另一线程里阻塞的 recv（Linux 可以），
        # 读线程要等读超时才退出。宽限期后由定时线程直接收尾（`finish` 只执行一次）。
        timer = threading.Timer(ABORT_RELEASE_GRACE_S, finish)
        timer.daemon = True
        timer.start()

    state["abort"] = abort
    return _stream_body(generator(), state), state, finish


#: 客户端断开后，读线程多久没收尾就由定时线程直接释放账号 + 记账（秒）。
ABORT_RELEASE_GRACE_S = 2.0

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def _sse_error(exc: client.UpstreamError) -> bytes:
    return ("data: %s\n\n" % json.dumps(
        {"error": {"message": exc.message, "type": exc.kind,
                   "code": exc.code}}, ensure_ascii=False)).encode()


# ---------------------------------------------------------------------------
# /v1/chat/completions
# ---------------------------------------------------------------------------
async def chat_completions(request):
    from admin.db import SessionLocal

    body = await _body_of(request)
    stream = bool(body.get("stream"))
    # **默认就要 usage**：不取 usage 的话记账拿不到 token 数，
    # 用量日志和积分统计都会是空的。客户端没显式关掉就一律要。
    options = body.get("stream_options")
    options = options if isinstance(options, dict) else {}
    want_usage = options.get("include_usage", True) is not False

    db = SessionLocal()
    try:
        key = _auth(db, request)
        try:
            plan, account = await asyncio.to_thread(
                _attempt, db, request, key, body,
                model_hint=str(body.get("model") or ""))
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)

        if not stream:
            started = time.perf_counter()
            try:
                result = await asyncio.to_thread(qwen_chat.collect_openai, plan)
            except client.UpstreamError as exc:
                shared.release(account)
                shared.note_failure(
                    db, account, kind=exc.kind, detail=exc.detail or exc.message,
                    status=exc.status, model=plan.get("model_name", ""),
                    public_platform=_public(request),
                    cool_seconds=_cool_seconds(exc.kind))
                _bill(key, account, plan.get("model_name", ""), {},
                      request=request, error=exc.kind)
                return _fail(exc)
            shared.release(account)
            shared.note_success(account)
            try:
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
            _bill(key, account, result.get("model") or plan.get("model_name", ""),
                  result.get("usage") or {}, request=request,
                  ttfb_ms=int((time.perf_counter() - started) * 1000),
                  started=started)
            return JSONResponse(result)

        # 流式分支也要计时起点：生成器 finally 里的记账要用（否则 NameError）
        started = time.perf_counter()
        body_iter, state, finish = _owned_sse(
            plan, account=account, key=key, request=request,
            started=started, want_usage=want_usage)
        return _OwnedStream(body_iter, state=state, on_unstarted=finish,
                            media_type="text/event-stream",
                            headers=dict(_SSE_HEADERS))
    finally:
        db.close()


# ---------------------------------------------------------------------------
# /v1/messages（Anthropic）
# ---------------------------------------------------------------------------
async def messages(request):
    """Anthropic 协议（转换收敛到 `protocol_bridge`）。

    请求经 `bridge.anthropic_to_openai` 全量映射，流式经
    `bridge.anthropic_stream_relay`（tool_use 块 + thinking 块 + 空闲心跳）。
    """
    started = time.perf_counter()
    from admin.db import SessionLocal

    body = await _body_of(request)
    normalized = bridge.anthropic_to_openai(body)

    db = SessionLocal()
    try:
        key = _auth(db, request)
        try:
            # 选号 + 拉目录 + 组包都是**同步阻塞**（DB + 上游 HTTP），
            # 留在事件循环上就是「一次上游卡顿，全站停摆」。
            plan, account = await asyncio.to_thread(
                _attempt, db, request, key, normalized,
                model_hint=str(body.get("model") or ""))
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)

        model_name = str(plan.get("model_name") or body.get("model") or "")

        if not body.get("stream"):
            try:
                result = await asyncio.to_thread(qwen_chat.collect_openai, plan)
            except client.UpstreamError as exc:
                shared.release(account)
                shared.note_failure(
                    db, account, kind=exc.kind, detail=exc.detail or exc.message,
                    status=exc.status, model=plan.get("model_name", ""),
                    public_platform=_public(request),
                    cool_seconds=_cool_seconds(exc.kind))
                return _fail(exc)
            shared.release(account)
            shared.note_success(account)
            try:
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
            _bill(key, account, result.get("model") or plan.get("model_name", ""),
                  result.get("usage") or {}, request=request, started=started)
            return JSONResponse(bridge.openai_to_anthropic(result, model_name))

        body_iter, state, finish = _owned_sse(
            plan, account=account, key=key, request=request,
            started=started, want_usage=True)
        # 中继会在客户端断开时 aclose inner.body_iterator（→ 停读上游、释放账号）
        inner = _OwnedStream(body_iter, state=state, on_unstarted=finish,
                             media_type="text/event-stream",
                             headers=dict(_SSE_HEADERS))
        return bridge.anthropic_stream_relay(inner, model_name, prefix="qwenwork")
    finally:
        db.close()


async def responses(request):
    """OpenAI Responses 协议（转换收敛到 `protocol_bridge`）。"""
    started = time.perf_counter()
    body = await _body_of(request)
    normalized = bridge.responses_to_openai(body)

    from admin.db import SessionLocal

    db = SessionLocal()
    try:
        key = _auth(db, request)
        try:
            plan, account = await asyncio.to_thread(
                _attempt, db, request, key, normalized,
                model_hint=str(body.get("model") or ""))
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)

        model_name = str(plan.get("model_name") or body.get("model") or "")

        if not body.get("stream"):
            try:
                result = await asyncio.to_thread(qwen_chat.collect_openai, plan)
            except client.UpstreamError as exc:
                shared.release(account)
                shared.note_failure(
                    db, account, kind=exc.kind, detail=exc.detail or exc.message,
                    status=exc.status, model=plan.get("model_name", ""),
                    public_platform=_public(request),
                    cool_seconds=_cool_seconds(exc.kind))
                return _fail(exc)
            shared.release(account)
            shared.note_success(account)
            try:
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
            _bill(key, account, result.get("model") or plan.get("model_name", ""),
                  result.get("usage") or {}, request=request, started=started)
            return JSONResponse(bridge.openai_to_responses(result, model_name))

        body_iter, state, finish = _owned_sse(
            plan, account=account, key=key, request=request,
            started=started, want_usage=True)
        inner = _OwnedStream(body_iter, state=state, on_unstarted=finish,
                             media_type="text/event-stream",
                             headers=dict(_SSE_HEADERS))
        return bridge.responses_stream_relay(inner, model_name, prefix="qwenwork")
    finally:
        db.close()


async def count_tokens(request):
    """`/v1/messages/count_tokens` —— 本地估算（上游没有这个接口）。"""
    body = await _body_of(request)
    text_parts: list[str] = []
    system = body.get("system")
    if isinstance(system, str):
        text_parts.append(system)
    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            text_parts.append(" ".join(
                str(block.get("text") or "") for block in content
                if isinstance(block, dict)))
        else:
            text_parts.append(str(content or ""))
    text = "\n".join(text_parts)
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = max(0, len(text) - cjk)
    return JSONResponse({"input_tokens": cjk + max(1, other // 4)})


# ---------------------------------------------------------------------------
# dispatch 协议：单一入口
# ---------------------------------------------------------------------------
async def dispatch(request, path: str):
    """`PlatformDispatchMiddleware` 的唯一入口（**必须 async**）。"""
    handler = _HANDLERS.get(path)
    if handler is None:
        return JSONResponse({"error": {"message": "千问办公不支持的路径：%s" % path,
                                       "type": "invalid_request_error"}},
                            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()


_HANDLERS = {
    "/v1/chat/completions": chat_completions,
    "/v1/messages": messages,
    "/v1/messages/count_tokens": count_tokens,
    "/v1/responses": responses,
    "/v1/models": list_models,
    "/v1/balance": balance,
}
