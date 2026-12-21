"""LobsterAI /v1/* 转发实现（供 dispatch.py 调用）。

## 三条协议，但上游只有一条

实测（2026-12-14，真号）：

    POST /api/proxy/v1/chat/completions   → OpenAI 格式，**恒定 SSE**
    /api/proxy/v1/messages                 → 404（没有 Anthropic 入口）
    /api/proxy/v1/responses                → 404（没有 Responses 入口）

所以 `/v1/messages` 与 `/v1/responses` 必须走 `protocol_bridge` 在网关侧翻译：

| 入口 | 请求 | 非流式响应 | 流式响应 |
|---|---|---|---|
| chat | 原样 | 本地聚合 SSE | 逐行透传 |
| messages | `anthropic_to_openai` | `openai_to_anthropic` | `anthropic_stream_relay` |
| responses | `responses_to_openai` | `openai_to_responses` | `responses_stream_relay` |

## 「非流式」为什么要聚合

上游收到 `stream:false` 也回 `text/event-stream`（见 `core/client.py`）。
直接把 SSE 透给客户端，OpenAI SDK 会因为 `content-type` 不对而解析失败；
只取首帧又会拿到空内容。所以非流式路径在网关侧把 SSE 拼回一个
`chat.completion`（`client.aggregate_sse`）。

## 鉴权 / 选号 / 记账

统一走 `admin.platform.shared`：`authenticate()` 校验 Key+配额，
`select_account()` 过滤健康/归属/冷却/在途，`record_usage()` 写带 platform
的账。**不要自己写一份** —— 否则「用量日志里看不到这个平台」这类问题原样复现。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone

from starlette.responses import JSONResponse, StreamingResponse

from admin import http_shared
from admin.platform import protocol_bridge as bridge
from admin.platform import shared
from admin.platform.lobsterai.core import client, endpoints, pricing
from admin.platform.lobsterai.services import accounts as la
from admin.platform.lobsterai.services import limits
from admin.platform.lobsterai.services import scan as lb_scan

logger = logging.getLogger("admin.platform.lobsterai.gateway")

PATHS = (
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/models",
    "/v1/balance",
)

PUBLIC = la.PLATFORM
MAX_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# 请求解析
# ---------------------------------------------------------------------------
async def _body_of(request) -> dict:
    """读 body：优先用 dispatch 预读的那份（写请求一律预读过）。"""
    if request.scope.get("method", "GET").upper() in ("GET", "HEAD", "OPTIONS"):
        return {}
    cached = request.scope.get("_wb_body")
    if isinstance(cached, bytes) and cached:
        try:
            data = json.loads(cached)
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _public(request) -> str:
    return shared.public_platform_of(request, PUBLIC)


def _realm(request) -> str:
    _storage, realm, _spec = shared.locate(request, PUBLIC)
    return realm or ""


def _client_ip(request) -> str:
    try:
        from admin.client_ip import request_ip

        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


def _echo_model(request, body: dict) -> str:
    """响应里回显的模型名：优先用户请求的那个（带平台后缀的原始写法）。"""
    return str(request.scope.get("_wb_requested_model")
               or body.get("model") or "")


def _fail(exc: client.UpstreamError) -> JSONResponse:
    """上游错误 → OpenAI 风格。日志留原文，只回一句「失败」等于没说。"""
    try:
        logger.warning("LobsterAI 上游失败 kind=%s status=%s msg=%s detail=%s",
                       exc.kind, exc.status, str(exc.message)[:200],
                       str(exc.detail)[:600])
    except Exception:  # noqa: BLE001
        pass
    status = exc.status or 502
    if status < 400 or status > 599:
        status = 502
    return JSONResponse(
        {"error": {"type": exc.kind, "code": exc.code or "upstream_error",
                   "message": exc.message}},
        status_code=status)


# ---------------------------------------------------------------------------
# 选号 + 调用
# ---------------------------------------------------------------------------
def _pick(db, request, key, model: str, realm: str, exclude: set[int]):
    return shared.select_account(
        db, storage=PUBLIC, realm=realm, key=key, model=model,
        exclude_ids=exclude,
        # 0 积分的号调用必被上游打回，别浪费一次尝试；NULL 仍然放行
        min_balance=0)


def _seconds_until(stamp: str) -> int:
    """`restrictedUntil`（UTC ISO，带 Z / 带小数）→ 剩余秒数。"""
    text = str(stamp or "").strip()
    if not text:
        return 0
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    delta = (value - datetime.now(timezone.utc)).total_seconds()
    return max(0, int(delta))


def _cool_seconds(kind: str, access_until: str = "") -> int:
    """冷却秒数。`disabled` 不靠冷却 —— 它走 `_mark_disabled()` 直接停用。"""
    if kind == "disabled":
        return 0
    if kind == "restricted":
        # 贴着上游给的解禁时刻冷却，别用固定值：固定 1 小时会在 24 小时里
        # 白撞 24 次，每次都是新的可疑请求。
        return _seconds_until(access_until) or 3600
    if kind in ("auth", "quota_exceeded"):
        return 900
    if kind == "rate_limit":
        return 60
    return 0


def _mark_disabled(db, account, reason: str) -> None:
    """`DISABLED` = 上游永久停用。落库停用，别让它再被选号。

    2026-12-18 实测：解禁后再次过量，上游直接给
    `{"accountAccess":{"state":"DISABLED"}}`（没有 `restrictedUntil`）。
    这种号**冷却没有意义**：到期只会再撞一次，把「重复违规」这条也坐实。
    """
    try:
        account.status = "disabled"
        account.ban_kind = "disabled"
        account.ban_at = datetime.utcnow()
        account.ban_reason = (reason or "")[:255]
        account.cool_until = None
        account.degrade_until = None
        db.commit()
        logger.warning("LobsterAI 账号永久停用 acc=%s reason=%s",
                       getattr(account, "id", 0), (reason or "")[:200])
    except Exception:  # noqa: BLE001 - 状态写回失败不能挡住回错
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def _probe_account_state(db, account) -> str:
    """对话面 403 不带 body 时，用账号面反查真实状态。

    实测 2026-12-18：`/api/proxy/v1/chat/completions` 对被停用的号只回
    `403` 空体，封禁原因（`accountAccess`）只挂在 `/api/user/profile-summary`。
    不反查的话，上层只能看到 `auth`，于是号被「冷却 15 分钟 → 再撞 → 再冷却」
    无限循环，而风控那边每一次都是新的可疑请求。
    """
    try:
        data = la.credentials_of(account)
        payload = client.fetch_balance(
            la.identity_of(data), account_id=int(getattr(account, "id", 0) or 0))
        return str(payload.get("account_access") or "")
    except client.UpstreamError as exc:
        # 停用状态下余额接口本身也回 403 —— 状态就在错误体里，别当反查失败。
        access = client.parse_account_access(exc.detail)
        return str(access.get("state") or "")
    except Exception:  # noqa: BLE001 - 反查失败就按原判定走
        logger.debug("LobsterAI 账号状态反查失败 acc=%s",
                     getattr(account, "id", 0), exc_info=True)
        return ""


def _attempt(db, request, key, body: dict, realm: str):
    """非流式：选号 → 聚合 → 记账。返回 `(payload, account, started, stats)`。

    `stats` 里带着「本次产出了什么」（正文/思考链/工具调用/结束原因），
    记账时写进 diagnostic —— 上游空回（只有思考链）时日志里能直接看出来。
    """
    model = str(body.get("model") or "")
    echoed = _echo_model(request, body)
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    for _ in range(MAX_ATTEMPTS):
        account = _pick(db, request, key, model, realm, exclude)
        if account is None:
            break
        if not limits.allow(db, account):
            exclude.add(int(account.id or 0))
            continue
        if not shared.lease(account):
            exclude.add(int(account.id or 0))
            continue
        started = time.perf_counter()
        try:
            data = la.ensure_token(db, account)
            usage: dict = {}
            stats: dict = {}
            payload = client.aggregate_sse(
                la.token_of(data), la.identity_of(data),
                dict(body, model=model or body.get("model") or ""),
                account_id=int(account.id or 0),
                requested_model=echoed or model, usage_out=usage,
                stats=stats)
            if isinstance(payload, dict) and echoed:
                payload["model"] = echoed
            shared.note_success(account)
            return payload, account, started, stats
        except client.UpstreamError as exc:
            shared.release(account)
            shared.note_failure(
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model, public_platform=PUBLIC,
                cool_seconds=_cool_seconds(exc.kind, exc.access_until))
            if exc.kind == "disabled":
                _mark_disabled(db, account, exc.message)
            elif exc.kind == "auth" and exc.status in (0, 401, 403):
                if _probe_account_state(db, account) == "DISABLED":
                    _mark_disabled(db, account, exc.message or "上游返回 DISABLED")
            last_error = exc
            if not exc.retryable():
                break
            exclude.add(int(account.id or 0))
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("LobsterAI 调用失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(int(account.id or 0))
    if last_error is not None:
        raise last_error
    raise shared.PlatformRejected(
        503, "LobsterAI 没有可用账号（请先在控制台导入并确认状态为启用）",
        kind="server_error", code="no_available_account",
        headers={"Retry-After": "3"})


def _bill(key, account, model: str, usage: dict | None, *, request,
          started=None, error: str = "", stats: dict | None = None,
          body: dict | None = None) -> None:
    try:
        from admin.db import SessionLocal

        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        ttfb = int((stats or {}).get("ttfb_ms") or 0)
        total = int((stats or {}).get("total_ms") or 0)
        latency = total or elapsed
        if latency and not ttfb:
            ttfb = latency
        if ttfb and latency and ttfb > latency:
            ttfb = latency
        # **积分按上游分项单价算，不用「总 token × 倍率」。**
        #
        # 上游 `pricing-catalog` 给的是三类单价（分 / 百万 token）：
        # 未缓存输入 100、输出 400、缓存命中输入 2 —— 缓存比输出便宜 200 倍。
        # 压成一个「总 token × 倍率」在缓存命中 99% 的场景下会算高一个数量级
        # （实测 4.62 vs 0.25，用户一眼就能看出不对）。
        #
        # 算出来的值塞进 `usage["credits"]`，`record_usage` 会优先用它
        # （那条路本来就是给「上游自带计费」准备的）。
        priced = None
        usage = dict(usage or {})
        try:
            data = la.credentials_of(account)
            priced = pricing.estimate(
                la.identity_of(data), model, usage,
                account_id=int(getattr(account, "id", 0) or 0))
            if priced:
                usage["credits"] = priced["credits"]
        except Exception:  # noqa: BLE001 - 定价失败退回框架默认估算
            logger.info("LobsterAI 分项定价失败，退回默认估算", exc_info=True)
        diagnostic = _diagnostic_of(usage, stats, error)
        if priced:
            diagnostic["pricing"] = {
                "list": priced["list"],
                "charged": priced["charged"],
                "multiplier": priced["multiplier"],
                "uncached_input": priced["uncached_input"],
                "cache_read": priced["cache_read"],
                "output": priced["output"],
                "basis": "上游 pricing-catalog 分项单价",
            }
        with SessionLocal() as db:
            shared.record_usage(
                db, key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0),
                model=model, usage=usage,
                public_platform=PUBLIC, storage=PUBLIC,
                error_kind=error, client_ip=_client_ip(request),
                use_case="lobsterai-chat", seq=1,
                ttfb_ms=ttfb or None, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of(body or {}),
                diagnostic=diagnostic)
        # 量级闸的计数：成功一次记一次，闸门按天比对上限
        limits.record(int(getattr(account, "id", 0) or 0),
                      int(usage.get("total_tokens") or 0))
    except Exception:  # noqa: BLE001
        logger.exception("LobsterAI 记账失败")


def _diagnostic_of(usage: dict | None, stats: dict | None,
                   error: str = "") -> dict:
    """这条账的「响应形态」：有没有正文、是不是只有思考链、结束原因。

    ## 解决什么问题

    上游（`lobsterai-server`）偶发「思考完就 `finish_reason: stop`、零正文」。
    客户端 `empty-stop-guard` 判成 `EMPTY_RESPONSE` 自动重试，于是同一轮对话
    在日志里出现两条：一条 `completion=50`、`cached=0`，一条正常。
    两条都真实计费 —— 用户看到的就是「怎么又扣了一次、这次还 0 缓存命中」。

    只靠 `prompt/completion` 无法区分「上游空回」和「正常短回复」，
    所以把下面这几项写进 `usage_logs.diagnostic_json`
    （`/api/logs/{id}` 的 `diagnostic` 字段会原样返回）：

      * `reasoning_only=true` —— 只有思考链、零正文零工具调用（上游空回）
      * `text_chars` / `reasoning_chars` / `tool_calls` —— 本次到底产出了什么
      * `finish_reason` —— `stop` / `length` / `tool_calls`
      * `cache_miss` —— 本次 prompt 完全没命中缓存（每轮第一个请求的正常形态）
    """
    payload = stats or {}
    text_chars = int(payload.get("text_chars") or 0)
    reasoning_chars = int(payload.get("reasoning_chars") or 0)
    tool_calls = int(payload.get("tool_calls") or 0)
    finish = str(payload.get("finish_reason") or "")
    prompt = 0
    cached = 0
    if isinstance(usage, dict):
        try:
            prompt = int(usage.get("prompt_tokens") or 0)
            cached = int(usage.get("prompt_cache_hit_tokens")
                         or usage.get("cached_tokens") or 0)
        except (TypeError, ValueError):
            prompt = cached = 0
    out = {
        "finish_reason": finish,
        "text_chars": text_chars,
        "reasoning_chars": reasoning_chars,
        "tool_calls": tool_calls,
        "stream": bool(stats),
        # 只有思考、没有任何可用输出 —— 客户端会把它当空响应重发
        "reasoning_only": bool(
            finish == "stop" and not text_chars and not tool_calls
            and reasoning_chars),
        # 本次 prompt 一个 token 都没命中缓存（新一轮第一请求的常规形态）
        "cache_miss": bool(prompt and not cached),
    }
    if error:
        out["error"] = str(error)[:120]
    return out


# ---------------------------------------------------------------------------
# 非流式 + 流式入口
# ---------------------------------------------------------------------------
async def _forward(body: dict, request) -> JSONResponse:
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=_public(request))
        try:
            payload, account, started, stats = await asyncio.to_thread(
                _attempt, db, request, key, body, realm)
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)
        shared.release(account)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        usage = payload.get("usage") if isinstance(payload, dict) else None
        await asyncio.to_thread(
            _bill, key, account, str(body.get("model") or ""), usage,
            request=request, started=started, stats=stats, body=body)
        return JSONResponse(payload)
    finally:
        db.close()


async def _forward_stream(body: dict, request):
    """真流式：逐行转发上游 SSE，收尾时记账。"""
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    key = shared.authenticate(db, request, platform=_public(request))
    model = str(body.get("model") or "")
    stats: dict = {}
    usage: dict = {}
    exclude: set[int] = set()
    account = None
    chunks = None
    last_error: client.UpstreamError | None = None
    started = time.perf_counter()
    echoed = _echo_model(request, body)

    for _ in range(MAX_ATTEMPTS):
        account = await asyncio.to_thread(
            _pick, db, request, key, model, realm, exclude)
        if account is None:
            break
        if not await asyncio.to_thread(limits.allow, db, account):
            exclude.add(int(account.id or 0))
            continue
        if not shared.lease(account):
            exclude.add(int(account.id or 0))
            await asyncio.sleep(0.2)
            continue
        try:
            data = await asyncio.to_thread(la.ensure_token, db, account)
            chunks = client.open_stream(
                la.token_of(data), la.identity_of(data), body,
                account_id=int(account.id or 0),
                requested_model=echoed, stats=stats, usage_out=usage)
            break
        except client.UpstreamError as exc:
            shared.release(account)
            await asyncio.to_thread(shared.note_failure,
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model, public_platform=PUBLIC,
                cool_seconds=_cool_seconds(exc.kind, exc.access_until))
            if exc.kind == "disabled":
                await asyncio.to_thread(_mark_disabled, db, account, exc.message)
            elif exc.kind == "auth" and exc.status in (0, 401, 403):
                state = await asyncio.to_thread(_probe_account_state, db, account)
                if state == "DISABLED":
                    await asyncio.to_thread(
                        _mark_disabled, db, account,
                        exc.message or "上游返回 DISABLED")
            last_error = exc
            exclude.add(int(account.id or 0))
            if not exc.retryable():
                break
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("LobsterAI 流式建连失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(int(account.id or 0))

    if chunks is None:
        db.close()
        if last_error is not None:
            return _fail(last_error)
        raise shared.PlatformRejected(
            503, "LobsterAI 没有可用账号（请先在控制台导入并确认状态为启用）",
            kind="server_error", code="no_available_account",
            headers={"Retry-After": "3"})

    holder: dict = {"error": ""}

    def generator():
        try:
            yield from chunks
        except client.UpstreamError as exc:
            holder["error"] = exc.kind or "upstream_error"
            logger.warning("LobsterAI 流内失败 kind=%s msg=%s",
                           exc.kind, str(exc.message)[:200])
            # 补终止帧：只发一个 error 帧就断流，严格客户端会报
            # 「Stream ended without finish_reason」并按退避反复重试
            yield b"data: [DONE]\n\n"
        except Exception:  # noqa: BLE001 - 客户端断开等
            holder["error"] = holder["error"] or "stream_aborted"
            logger.debug("LobsterAI 流出错", exc_info=True)
        finally:
            _finish()

    def _finish():
        try:
            shared.release(account)
            if not holder.get("error"):
                shared.note_success(account)
            db.commit()
        except Exception:  # noqa: BLE001
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        _bill(key, account, model, usage or holder.get("usage"),
              request=request, started=started, stats=stats, body=body,
              error=str(holder.get("error") or ""))
        db.close()

    def _release_unstarted():
        holder.setdefault("error", "client_disconnected")
        try:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()
        finally:
            _finish()

    safe = http_shared.async_stream(generator(), ping=bridge.CHAT_PING)
    response = StreamingResponse(
        safe, media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return bridge.guard_unstarted(response, _release_unstarted)


# ---------------------------------------------------------------------------
# 三个协议入口
# ---------------------------------------------------------------------------
async def chat_completions(request):
    """OpenAI 入口：流式透传，非流式本地聚合。"""
    body = await _body_of(request)
    if not body.get("stream"):
        return await _forward(body, request)
    return await _forward_stream(body, request)


async def messages(request):
    """Anthropic 协议：请求/响应过协议桥（上游没有原生入口）。"""
    body = await _body_of(request)
    normalized = bridge.anthropic_to_openai(body)
    model = str(body.get("model") or "")
    if not body.get("stream"):
        normalized["stream"] = False
        response = await _forward(normalized, request)
        if getattr(response, "status_code", 200) >= 400:
            return response
        try:
            payload = json.loads(response.body)
        except Exception:  # noqa: BLE001
            return response
        return JSONResponse(bridge.openai_to_anthropic(payload, model))
    inner = await _forward_stream(normalized, request)
    if getattr(inner, "status_code", 200) >= 400:
        return inner
    return bridge.anthropic_stream_relay(inner, model, prefix="lobsterai")


async def responses(request):
    """OpenAI Responses 协议：请求/响应过协议桥。"""
    body = await _body_of(request)
    normalized = bridge.responses_to_openai(body)
    model = str(body.get("model") or "")
    if not body.get("stream"):
        normalized["stream"] = False
        response = await _forward(normalized, request)
        if getattr(response, "status_code", 200) >= 400:
            return response
        try:
            payload = json.loads(response.body)
        except Exception:  # noqa: BLE001
            return response
        return JSONResponse(bridge.openai_to_responses(payload, model))
    inner = await _forward_stream(normalized, request)
    if getattr(inner, "status_code", 200) >= 400:
        return inner
    return bridge.responses_stream_relay(inner, model, prefix="lobsterai")


async def count_tokens(request):
    """本地估算（上游没有 count_tokens 接口）。

    口径：CJK 1 token / 其它 4 字符 1 token。保守近似，客户端只拿它做
    上下文预算，不参与计费。
    """
    body = await _body_of(request)
    parts = []
    if isinstance(body.get("system"), str):
        parts.append(body["system"])
    elif isinstance(body.get("system"), list):
        for block in body["system"]:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
    for message in body.get("messages") or []:
        if isinstance(message, dict):
            content = message.get("content")
            parts.append(content if isinstance(content, str)
                         else str(content or ""))
    text = "\n".join(parts)
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return JSONResponse({"input_tokens": cjk + max(1, (len(text) - cjk) // 4)})


# ---------------------------------------------------------------------------
# 模型 / 余额
# ---------------------------------------------------------------------------
async def list_models(request):
    """/v1/models —— 只返回该号真能调的模型；无号时回落数据库目录。"""
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        realm = _realm(request)
        account = await asyncio.to_thread(
            shared.select_account, db, storage=PUBLIC, realm=realm,
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({
                "object": "list",
                "data": shared.catalog_from_db(db, PUBLIC),
                "note": "号池没有可用 LobsterAI 账号，仅返回配置目录"})
        try:
            data = await asyncio.to_thread(la.ensure_token, db, account)
            models = await asyncio.to_thread(
                client.fetch_models, la.identity_of(data),
                account_id=int(account.id or 0))
        except client.UpstreamError as exc:
            return _fail(exc)
    return JSONResponse({"object": "list", "data": models})


async def balance(request):
    """/v1/balance —— 上游积分口径的真实余额。"""
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        realm = _realm(request)
        account = await asyncio.to_thread(
            shared.select_account, db, storage=PUBLIC, realm=realm,
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({"platform": PUBLIC, "realm": realm,
                                 "reachable": False, "balance": 0,
                                 "note": "号池没有可用账号"}, status_code=503)
        try:
            data = await asyncio.to_thread(la.ensure_token, db, account)
            billing = await asyncio.to_thread(
                client.fetch_balance, la.identity_of(data),
                account_id=int(account.id or 0))
        except client.UpstreamError as exc:
            return _fail(exc)
    credits = float(billing.get("credits") or 0)
    yuan = round(credits / float(endpoints.CREDITS_PER_YUAN), 4)
    return JSONResponse({
        "platform": PUBLIC,
        "realm": realm,
        "reachable": True,
        # 双单位：credit 整数 + 元浮点，前端不用反复换算
        "balance": yuan,
        "available": yuan,
        "total": yuan,
        "used": 0,
        "unit": "cny",
        "credits": int(round(credits)),
        "credits_remaining": credits,
        "credits_per_yuan": endpoints.CREDITS_PER_YUAN,
        "balance_cents": int(round(yuan * 100)),
        "items": billing.get("items") or [],
        "account_access": billing.get("account_access") or "",
        "points": la.account_points(account),
    })


_HANDLERS = {
    "/v1/chat/completions": chat_completions,
    "/v1/messages": messages,
    "/v1/messages/count_tokens": count_tokens,
    "/v1/responses": responses,
    "/v1/models": list_models,
    "/v1/balance": balance,
}


async def dispatch(request, path: str):
    """`PlatformDispatchMiddleware` 的唯一入口（**必须 async**）。"""
    handler = _HANDLERS.get(path)
    if handler is None:
        return JSONResponse(
            {"error": {"message": "LobsterAI 不支持 %s" % path,
                       "type": "invalid_request_error"}},
            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
