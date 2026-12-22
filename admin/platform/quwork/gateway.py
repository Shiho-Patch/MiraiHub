"""QuWork /v1/* 转发实现（供 dispatch.py 调用）。

## 上游本身就是三套标准协议，所以这里**不做字段翻译**

实测（2026-11-30，真号跑通）：

    POST https://llm.quwork.cn/v1/chat/completions   OpenAI，SSE 真流
    POST https://llm.quwork.cn/v1/messages           原生 Anthropic（含 thinking）
    POST https://llm.quwork.cn/v1/responses          原生 Responses（含 reasoning 摘要）

所以和其它平台最大的不同是：**没有 protocol_bridge**。翻译一次丢一次信息
（工具调用、思考块、缓存字段都会走样），而这块上游已经翻译好了。
`/v1/chat/completions`、`/v1/messages`、`/v1/responses` 各自原样透传，
只有 `count_tokens` 是本地估算（上游没有这个接口）。

## 鉴权 / 选号 / 记账

统一走 `admin.platform.shared`：`authenticate()` 校验 Key+配额，
`select_account()` 过滤健康/归属/冷却/在途，`record_usage()` 写带 platform
的账。**不要自己写一份** —— 否则「用量日志里看不到这个平台」「并发不限号」
这类问题会原样复现。

## 流式必须真流

`stream:true` 时上游逐帧吐，网关必须**边收边发**。攒完再发（伪流式）会让
TTFT 从 1 秒变成整段生成时间，客户端会以为卡住。收尾时：
`usage` 抄给记账 → 释放租约 → 成功/失败计数 → 写账。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from starlette.responses import JSONResponse, StreamingResponse

from admin import http_shared
from admin.platform import protocol_bridge as bridge
from admin.platform import shared
from admin.platform.quwork.core import client
from admin.platform.quwork.services import accounts as qa
from admin.platform.quwork.services import scan

logger = logging.getLogger("admin.platform.quwork.gateway")

PATHS = (
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/models",
    "/v1/balance",
)

PUBLIC = qa.PLATFORM
MAX_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# 请求解析
# ---------------------------------------------------------------------------
async def _body_of(request) -> dict:
    """读 body：优先用 dispatch 预读的那份（写请求一律预读过，见 §12 铁律 1）。"""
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
        logger.warning("QuWork 上游失败 kind=%s status=%s msg=%s detail=%s",
                       exc.kind, exc.status, str(exc.message)[:200],
                       str(exc.detail)[:600])
    except Exception:  # noqa: BLE001
        pass
    return shared.upstream_error_response(exc, platform=PUBLIC)


# ---------------------------------------------------------------------------
# 选号 + 调用
# ---------------------------------------------------------------------------
def _pick(db, request, key, model: str, realm: str, exclude: set[int]):
    return shared.select_account(
        db, storage=PUBLIC, realm=realm, key=key, model=model,
        exclude_ids=exclude,
        # 0 余额的号调用必被上游打回，别浪费一次尝试；NULL 仍然放行
        min_balance=0)


def _cool_seconds(kind: str) -> int:
    if kind in ("auth", "quota_exceeded"):
        return 900
    if kind == "rate_limit":
        return 60
    return 0


def _attempt(db, request, key, body: dict, realm: str, kind: str):
    """非流式：选号 → 调用 → 记账。返回 `(payload, account, elapsed)`。"""
    model = str(body.get("model") or "")
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    for _ in range(MAX_ATTEMPTS):
        account = _pick(db, request, key, model, realm, exclude)
        if account is None:
            break
        if not shared.lease(account):
            exclude.add(int(account.id or 0))
            continue
        started = time.perf_counter()
        try:
            data = qa.ensure_token(db, account)
            token = qa.token_of(data)
            if kind == "messages":
                payload = client.messages(token, body,
                                          account_id=int(account.id or 0))
            elif kind == "responses":
                payload = client.responses(token, body,
                                           account_id=int(account.id or 0))
            else:
                payload = client.chat_completions(
                    token, body, account_id=int(account.id or 0))
            shared.note_success(account)
            return payload, account, started
        except client.UpstreamError as exc:
            shared.release(account)
            shared.note_failure(
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model, public_platform=PUBLIC,
                cool_seconds=_cool_seconds(exc.kind))
            last_error = exc
            if not exc.retryable():
                break
            exclude.add(int(account.id or 0))
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("QuWork 调用失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(int(account.id or 0))
    if last_error is not None:
        raise last_error
    raise shared.PlatformRejected(
        503, "QuWork 没有可用账号（请先在控制台导入并确认状态为启用）",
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
        with SessionLocal() as db:
            shared.record_usage(
                db, key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0),
                model=model, usage=usage or {},
                public_platform=PUBLIC, storage=PUBLIC,
                error_kind=error, client_ip=_client_ip(request),
                use_case="quwork-chat", seq=1,
                ttfb_ms=ttfb or None, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of(body or {}))
    except Exception:  # noqa: BLE001
        logger.exception("QuWork 记账失败")


# ---------------------------------------------------------------------------
# 非流式 + 流式入口
# ---------------------------------------------------------------------------
async def _forward(body: dict, request, kind: str) -> JSONResponse:
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=_public(request))
        try:
            payload, account, started = await asyncio.to_thread(
                _attempt, db, request, key, body, realm, kind)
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
            request=request, started=started, body=body)
        if isinstance(payload, dict):
            echoed = _echo_model(request, body)
            if echoed and isinstance(payload.get("model"), str):
                payload["model"] = echoed
        return JSONResponse(payload)
    finally:
        db.close()


async def _forward_stream(body: dict, request, kind: str):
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
        if not shared.lease(account):
            exclude.add(int(account.id or 0))
            await asyncio.sleep(0.2)
            continue
        try:
            data = await asyncio.to_thread(qa.ensure_token, db, account)
            token = qa.token_of(data)
            chunks = client.open_stream(
                kind, token, body, account_id=int(account.id or 0),
                requested_model=echoed, stats=stats, usage_out=usage)
            break
        except client.UpstreamError as exc:
            shared.release(account)
            await asyncio.to_thread(shared.note_failure,
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model, public_platform=PUBLIC,
                cool_seconds=_cool_seconds(exc.kind))
            last_error = exc
            exclude.add(int(account.id or 0))
            if not exc.retryable():
                break
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("QuWork 流式建连失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(int(account.id or 0))

    if chunks is None:
        db.close()
        if last_error is not None:
            return _fail(last_error)
        raise shared.PlatformRejected(
            503, "QuWork 没有可用账号（请先在控制台导入并确认状态为启用）",
            kind="server_error", code="no_available_account",
            headers={"Retry-After": "3"})

    holder: dict = {"error": ""}

    def generator():
        try:
            yield from chunks
        except client.UpstreamError as exc:
            holder["error"] = exc.kind or "upstream_error"
            logger.warning("QuWork 流内失败 kind=%s msg=%s",
                           exc.kind, str(exc.message)[:200])
            # 补终止帧：只发一个 error 帧就断流，严格客户端会报
            # 「Stream ended without finish_reason」并按退避反复重试
            yield b"data: [DONE]\n\n" if kind == "chat" else b""
        except Exception:  # noqa: BLE001 - 客户端断开等
            holder["error"] = holder["error"] or "stream_aborted"
            logger.debug("QuWork 流出错", exc_info=True)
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

    ping = bridge.ANTHROPIC_PING if kind == "messages" else bridge.CHAT_PING
    safe = http_shared.async_stream(generator(), ping=ping)
    response = StreamingResponse(
        safe, media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return bridge.guard_unstarted(response, _release_unstarted)


# ---------------------------------------------------------------------------
# 三个协议入口
# ---------------------------------------------------------------------------
async def chat_completions(request):
    body = await _body_of(request)
    if not body.get("stream"):
        return await _forward(body, request, "chat")
    return await _forward_stream(body, request, "chat")


async def messages(request):
    """Anthropic 协议：上游原生支持，**不翻译**。"""
    body = await _body_of(request)
    if not body.get("stream"):
        return await _forward(body, request, "messages")
    return await _forward_stream(body, request, "messages")


async def responses(request):
    """OpenAI Responses 协议：上游原生支持，**不翻译**。"""
    body = await _body_of(request)
    if not body.get("stream"):
        return await _forward(body, request, "responses")
    return await _forward_stream(body, request, "responses")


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
    """/v1/models —— 只返回能调的模型；无号时回落数据库目录。"""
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
                "note": "号池没有可用 QuWork 账号，仅返回配置目录"})
        try:
            data = await asyncio.to_thread(qa.ensure_token, db, account)
            models = await asyncio.to_thread(
                client.fetch_models, qa.token_of(data),
                account_id=int(account.id or 0),
                capability=scan.capability_for_any())
        except client.UpstreamError as exc:
            return _fail(exc)
    return JSONResponse({"object": "list", "data": models})


async def balance(request):
    """/v1/balance —— 上游账单口径的真实余额（美元）。"""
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
            data = await asyncio.to_thread(qa.ensure_token, db, account)
            billing = await asyncio.to_thread(
                client.fetch_billing, qa.token_of(data),
                account_id=int(account.id or 0))
        except client.UpstreamError as exc:
            return _fail(exc)
    return JSONResponse({
        "platform": PUBLIC,
        "realm": realm,
        "reachable": True,
        # 金额单位是美元；同时给「分」的整数，避免前端反复浮点乘除
        "balance": billing.get("remain_usd") or 0,
        "available": billing.get("remain_usd") or 0,
        "total": billing.get("total_usd") or 0,
        "used": billing.get("used_usd") or 0,
        "unit": "usd",
        "balance_cents": int(round(float(billing.get("remain_usd") or 0) * 100)),
        "total_cents": int(round(float(billing.get("total_usd") or 0) * 100)),
        "points": qa.account_points(account),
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
            {"error": {"message": "QuWork 不支持 %s" % path,
                       "type": "invalid_request_error"}},
            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
