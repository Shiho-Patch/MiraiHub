"""移动云 MobileClaw /v1/* 转发实现（供 dispatch.py 调用）。

## 上游就是 OpenAI 协议

`POST /desktop/v1/chat/completions` 的请求体与响应体与 OpenAI 完全一致
（连 `usage.completion_tokens_details.reasoning_tokens` 都有），`stream: true`
是真 SSE。非流式也支持（`stream: false` 直接回完整 JSON，**带 usage**）。

所以这里**不做字段翻译**：

    OpenAI              ──原样──▶  MobileClaw
    Anthropic / Responses ──protocol_bridge 转一次──▶ MobileClaw

真正的工作量在三处：

1. **`pkg-types` 必须挑对**（见 `core.client.pkg_candidates`）：
   挑错不是 403 也不是 429，是 `400 model_not_found`，看起来像「模型不存在」。
2. **余额是 token 不是积分**：`credits/v2/exp-credit` 的 `remainTokens`。
3. **凭证 1 小时过期**：每个请求都要 `ensure_token`（内部带续期 + 客户端写回）。

## 与 codearts 的差别

CodeArts 的上游按「账号会话数」限流，要额外做会话窗口；MobileClaw 没有
这个限制（实测同一账号 6 路并发流式全部 200），所以这里只用在途租约
（`shared.lease`）与通用冷却，不再引入会话窗口。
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
from admin.platform.mobileclaw.core import client, endpoints
from admin.platform.mobileclaw.services import accounts as acc

logger = logging.getLogger("admin.platform.mobileclaw.gateway")

PUBLIC = endpoints.PLATFORM
MAX_ATTEMPTS = 3

PATHS = (
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/models",
    "/v1/balance",
)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
async def _body_of(request) -> dict:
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
    return realm or "cn"


def _client_ip(request) -> str:
    try:
        from admin.client_ip import request_ip

        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


def _fail(exc: client.UpstreamError) -> JSONResponse:
    """把上游错误翻成 OpenAI 风格（日志里留上游原文）。"""
    try:
        logger.warning("MobileClaw 上游失败 kind=%s status=%s code=%s msg=%s detail=%s",
                       exc.kind, exc.status, exc.code, str(exc.message)[:200],
                       str(exc.detail)[:600])
    except Exception:  # noqa: BLE001
        pass
    return shared.upstream_error_response(exc, platform=PUBLIC)


# ---------------------------------------------------------------------------
# 选号 + 调用
# ---------------------------------------------------------------------------
def _catalog(db, realm: str) -> dict:
    try:
        return acc.model_catalog_of(db, realm)
    except Exception:  # noqa: BLE001 - 目录拿不到就用兜底顺序
        return {}


def _attempt(db, request, key, body: dict, realm: str):
    """选号 → 选档位 → 非流式调用。返回 `(result, account, started)`。"""
    model = str(body.get("model") or "")
    catalog = _catalog(db, realm)
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    for _ in range(MAX_ATTEMPTS):
        account = shared.select_account(
            db, storage=PUBLIC, realm=realm, key=key, model=model,
            exclude_ids=exclude, min_balance=0)
        if account is None:
            break
        if not shared.lease(account):
            exclude.add(account.id)
            continue
        started = time.perf_counter()
        try:
            credential = acc.ensure_token(db, account)
            token = acc.token_of(credential)
            pkgs = client.pkg_candidates(model, catalog, default=acc.pkg_of(credential))
            failure: client.UpstreamError | None = None
            for pkg in pkgs:
                try:
                    result = client.chat_completions(
                        token, body, pkg=pkg, realm=realm,
                        account_id=int(account.id or 0))
                    return result, account, started
                except client.UpstreamError as exc:
                    # 档位不对（model_not_found）属「同号换档位再试」，
                    # 不要因此换号 —— 换号解决不了「这个号没订这个包」。
                    if exc.kind != "model_not_found":
                        raise
                    failure = exc
                    logger.info("MobileClaw 档位 %s 不可用于 %s，换下一个档位",
                                pkg, model)
            if failure is not None:
                raise failure
        except client.UpstreamError as exc:
            shared.release(account)
            shared.note_failure(
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model, public_platform=PUBLIC,
                cool_seconds=(1800 if exc.kind in ("auth", "quota_exceeded") else 0))
            last_error = exc
            if not exc.retryable():
                break
            exclude.add(account.id)
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("MobileClaw 调用失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(account.id)
        continue
    if last_error is not None:
        raise last_error
    raise shared.PlatformRejected(
        503, "MobileClaw 没有可用账号（请先在控制台「扫描本机」导入并确认状态为启用）",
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
                use_case="mobileclaw-chat", seq=1,
                ttfb_ms=ttfb or None, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of(body or {}))
    except Exception:  # noqa: BLE001
        logger.exception("MobileClaw 记账失败")


async def _forward(body: dict, request) -> JSONResponse:
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=_public(request))
        try:
            # 选号 + 建连 + 读完整响应全程同步：留在事件循环上就是
            # 「一次上游卡顿全站停摆」，必须进工作线程。
            result, account, started = await asyncio.to_thread(
                _attempt, db, request, key, body, realm)
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)
        shared.release(account)
        shared.note_success(account)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        await asyncio.to_thread(_bill, key, account, str(body.get("model") or ""),
                                (result or {}).get("usage"), request=request,
                                started=started, body=body)
        return JSONResponse(result)
    finally:
        db.close()


async def chat_completions(request):
    body = await _body_of(request)
    if not body.get("stream"):
        return await _forward(body, request)
    return await _forward_stream(body, request)


async def _forward_stream(body: dict, request):
    """真流式：上游 SSE 逐帧转发。

    与非流式的差别只有一处：**流内错误不能只发一帧 error 就断流**。
    严格客户端会报「Stream ended without finish_reason」并按退避反复重试，
    所以错误帧后面必须补上 `finish_reason` + `[DONE]`（见 `_terminal_frame`）。
    """
    from admin.db import SessionLocal

    options = body.get("stream_options")
    if not isinstance(options, dict) or not options.get("include_usage"):
        # 不带 include_usage 上游不发 usage 尾帧 → 账本只能记 0 token
        body = {**body, "stream_options": {"include_usage": True}}

    realm = _realm(request)
    db = SessionLocal()
    key = shared.authenticate(db, request, platform=_public(request))
    model = str(body.get("model") or "")
    catalog = _catalog(db, realm)
    stats: dict = {}
    exclude: set[int] = set()
    account = None
    chunks = None
    last_error: client.UpstreamError | None = None
    started = time.perf_counter()

    for _ in range(MAX_ATTEMPTS):
        account = await asyncio.to_thread(
            shared.select_account, db, storage=PUBLIC, realm=realm, key=key,
            model=model, exclude_ids=exclude, min_balance=0)
        if account is None:
            break
        if not shared.lease(account):
            exclude.add(account.id)
            continue
        try:
            credential = await asyncio.to_thread(acc.ensure_token, db, account)
            token = acc.token_of(credential)
            pkgs = client.pkg_candidates(model, catalog, default=acc.pkg_of(credential))
            failure: client.UpstreamError | None = None
            for pkg in pkgs:
                try:
                    chunks = await asyncio.to_thread(
                        client.chat_stream, token, body, pkg=pkg, realm=realm,
                        account_id=int(account.id or 0), stats=stats)
                    break
                except client.UpstreamError as exc:
                    if exc.kind != "model_not_found":
                        raise
                    failure = exc
            if chunks is None and failure is not None:
                raise failure
            break
        except client.UpstreamError as exc:
            shared.release(account)
            await asyncio.to_thread(shared.note_failure,
                                    db, account, kind=exc.kind,
                                    detail=exc.detail or exc.message,
                                    status=exc.status, model=model,
                                    public_platform=PUBLIC,
                                    cool_seconds=(1800 if exc.kind in
                                                  ("auth", "quota_exceeded") else 0))
            last_error = exc
            exclude.add(account.id)
            if not exc.retryable():
                break
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("MobileClaw 流式调用失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(account.id)

    if chunks is None:
        db.close()
        if last_error is not None:
            return _fail(last_error)
        raise shared.PlatformRejected(
            503, "MobileClaw 没有可用账号（请先在控制台「扫描本机」导入并确认状态为启用）",
            kind="server_error", code="no_available_account",
            headers={"Retry-After": "3"})

    holder: dict = {}

    def generator():
        try:
            for chunk in chunks:
                usage = chunk.get("usage")
                if isinstance(usage, dict) and usage:
                    holder["usage"] = usage
                if not chunk.get("model") and model:
                    chunk["model"] = model
                yield ("data: %s\n\n" % json.dumps(chunk, ensure_ascii=False)).encode(
                    "utf-8")
            # 必须以 `[DONE]` 收尾：严格客户端（OpenAI SDK / Claude Code 等）
            # 等这一帧才认为流正常结束，否则报「流提前中止」并按退避重试。
            yield b"data: [DONE]\n\n"
        except client.UpstreamError as exc:
            holder["error"] = exc.kind or "upstream_error"
            yield ("data: %s\n\n" % json.dumps(
                {"error": {"message": exc.message, "type": exc.kind,
                           "code": exc.code}},
                ensure_ascii=False)).encode("utf-8")
            # 必须补终止帧：只发 error 帧就断流，严格客户端会反复重试
            yield _terminal_frame(model)
        finally:
            _finish()

    def _finish():
        try:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()
        except Exception:  # noqa: BLE001
            logger.debug("关闭上游流失败", exc_info=True)
        try:
            shared.release(account)
            # 流内错误不是「调用成功」：别记绿勾，也别奖励账号
            if not holder.get("error"):
                shared.note_success(account)
            db.commit()
        except Exception:  # noqa: BLE001
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        _bill(key, account, model, holder.get("usage"), request=request,
              started=started, stats=stats, body=body,
              error=str(holder.get("error") or ""))
        db.close()

    def _release_unstarted():
        # 客户端在首帧之前走掉：generator() 从未启动，它的 finally 不会执行
        holder.setdefault("error", "client_disconnected")
        try:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()
        finally:
            _finish()

    # 上游慢思考时整条流可能几十秒无字节；8 秒一帧注释让「链路活着」可见
    safe = http_shared.async_stream(generator(), ping=bridge.CHAT_PING)
    response = StreamingResponse(
        safe, media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return bridge.guard_unstarted(response, _release_unstarted)


def _terminal_frame(model: str) -> bytes:
    """流内错误时补齐 OpenAI 终止序列（finish_reason + [DONE]）。"""
    chunk = {
        "id": "chatcmpl-mobileclaw-error",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model or "",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    return ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
            "data: [DONE]\n\n").encode("utf-8")


# ---------------------------------------------------------------------------
# 其它协议
# ---------------------------------------------------------------------------
async def messages(request):
    """Anthropic 协议：工具调用经协议桥全量映射。"""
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
    return bridge.anthropic_stream_relay(inner, model, prefix="mobileclaw")


async def responses(request):
    """OpenAI Responses 协议：工具调用经协议桥全量映射。"""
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
    return bridge.responses_stream_relay(inner, model, prefix="mobileclaw")


async def count_tokens(request):
    """本地估算（上游没有 count_tokens 接口）。"""
    body = await _body_of(request)
    parts = []
    if isinstance(body.get("system"), str):
        parts.append(body["system"])
    for message in body.get("messages") or []:
        if isinstance(message, dict):
            content = message.get("content")
            parts.append(content if isinstance(content, str) else str(content or ""))
    text = "\n".join(parts)
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return JSONResponse({"input_tokens": cjk + max(1, (len(text) - cjk) // 4)})


# ---------------------------------------------------------------------------
# 模型 / 余额
# ---------------------------------------------------------------------------
def _catalog_entries(rows: list[dict], pkg: str) -> list[dict]:
    """上游目录 -> `/v1/models` 条目，**只留能调的**。

    上游会把「没订这个套餐」的模型也列出来，直接透传会让客户端选到
    必然 `404 model_not_found` 的模型。过滤口径：

      * `pkg == FREE`：按实测白名单 `endpoints.FREE_MODELS`
        （`pkgTypes` 里有 FREE 的只有 3 个，但实测 FREE 档能调 10 个 ——
        照 `pkgTypes` 过滤会漏掉一半能用的模型）；
      * 其它档位：按 `pkgTypes` 里是否含该档位过滤。
    """
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get("modelName") or "")
        if not model_id:
            continue
        pkgs = [str(item) for item in (row.get("pkgTypes") or []) if item]
        if pkg == endpoints.DEFAULT_PKG:
            if model_id not in endpoints.FREE_MODELS:
                continue
        elif pkgs and pkg not in pkgs:
            continue
        context = row.get("contextLength")
        output = row.get("maxOutputLength")
        context_window = int(float(context) * 1000) if context else 0
        max_tokens = int(float(output) * 1000) if output else 0
        types = [str(item) for item in (row.get("modelTypes") or []) if item]
        intro = str(row.get("introduction") or "")
        out.append({
            "id": model_id,
            "object": "model",
            "created": 0,
            "owned_by": PUBLIC,
            "name": str(row.get("aliasName") or model_id),
            "display_name": str(row.get("aliasName") or model_id),
            "description": intro,
            "context_window": context_window,
            "max_tokens": max_tokens,
            "capabilities": {
                "text": True,
                "vision": any("图片理解" in item or "视觉" in item for item in types),
            },
            # 上游目录没有 reasoning 字段，用简介里的「推演」二字判断 ——
            # 这是它自己的文案（「长文本理解｜专业领域推演｜大容量上下文」），
            # 比按模型名猜准，也不会因为改名失效。
            "reasoning": "推演" in intro,
            "packages": pkgs,
            "multiplier": str(row.get("rate") or ""),
            "enabled": True,
        })
    out.sort(key=lambda item: item["id"])
    return out


async def list_models(request):
    """/v1/models —— 只返回能调的模型；无号 / 目录不可达时回落快照。"""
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
                "data": endpoints.default_models(),
                "note": "号池没有可用 MobileClaw 账号，仅返回内置快照"})
        try:
            credential = await asyncio.to_thread(acc.ensure_token, db, account)
            rows = await asyncio.to_thread(
                client.fetch_model_list, acc.token_of(credential), realm=realm,
                account_id=int(account.id or 0))
        except client.UpstreamError as exc:
            logger.warning("MobileClaw 目录拉取失败，回落快照：%s", exc.message)
            return JSONResponse({"object": "list",
                                 "data": endpoints.default_models(),
                                 "note": "上游目录不可达，返回内置快照"})
        pkg = acc.pkg_of(credential)
        data = _catalog_entries(rows, pkg)
        if not data:
            data = endpoints.default_models()
    return JSONResponse({"object": "list", "data": data})


async def balance(request):
    """/v1/balance —— 真实 token 余额（活动发放的池子）。"""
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
            credential = await asyncio.to_thread(acc.ensure_token, db, account)
            quota = await asyncio.to_thread(
                client.fetch_credits, acc.token_of(credential), realm=realm,
                account_id=int(account.id or 0))
        except client.UpstreamError as exc:
            return _fail(exc)
    return JSONResponse({
        "platform": PUBLIC, "realm": realm, "reachable": True,
        "balance": quota.get("remain") or 0,
        "available": quota.get("remain") or 0,
        "total": quota.get("total") or 0,
        "used": quota.get("used") or 0,
        "unit": "token",
        "expire_time": quota.get("expire_time") or "",
        "account": account.name,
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
            {"error": {"message": "MobileClaw 不支持 %s" % path,
                       "type": "invalid_request_error"}},
            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
