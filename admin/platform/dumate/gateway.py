"""DuMate `/v1/*` 转发实现（供 `dispatch.py` 调用）。

## 上游就是标准 OpenAI，所以 `chat_completions` 近乎直通

请求体、响应体、SSE 全是 OpenAI 形状，**没有私有信封**。本文件只做：
换 token → 补成套头 → 三处 wire-fix（在 `core/protocol`）→ 透传。
`messages` / `responses` 走 `admin.platform.protocol_bridge` 转换，
不在这里手写事件名映射（手写过一次，工具调用从第二轮起就断）。

## 鉴权 / 选号 / 租约 / 记账走 `admin.platform.shared`

    authenticate()    鉴权 + 配额 + 哨兵暂停
    select_account()  平台 + Key 归属 + 冷却 + 在途
    lease/release()   在途租约（并发不会全砸第一个号）
    record_usage()    写带 platform 的 usage_logs（storage="dumate"）
    note_failure()    账号状态回写 + 哨兵

**不要自己写一份** —— 否则「用量日志里看不到这个平台」「并发不限号」会原样复现。

## 故障分类处置（recon §7.3）

| 类别 | 触发 | 处置 |
|---|---|---|
| `auth` | 401 / 凭证文案 | 刷 token 重试 1 次；连续 3 次才禁用（计数在 `note_failure`） |
| `quota_exceeded` | 402 / 余额文案 | **冻结到次日 04:00**（用尽即停，签到窗口自动解冻） |
| `model_access_denied` | 403 + 模型文案 | (账号, 模型) 负缓存，**不罚账号** |
| `rate_limited` | 429 | 读 `guard-retry-after-ms`（毫秒）**封顶 2h** |
| `bad_request` / `model_unknown` | 400 / 404 | **不换号**（换号也一样失败） |
| 5xx / 网络 | — | 熔断计数 + 指数退避 |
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
from admin.platform.dumate.core import catalog, client
from admin.platform.dumate.services import accounts as dm_accounts
from admin.platform.dumate.services import chat as dm_chat

logger = logging.getLogger("admin.platform.dumate.gateway")

#: 拦截的路径（`dispatch` 据此判断要不要转交）
PATHS = (
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/models",
    "/v1/balance",
)

#: 对外/落库平台 id（本平台单区，两者相同）
PUBLIC = dm_accounts.PLATFORM
STORAGE = dm_accounts.PLATFORM

#: 单次请求最多换几个号
MAX_ATTEMPTS = 3

#: 上游模型目录缓存（按账号），秒。目录变化很慢，每次请求都拉没意义。
_CATALOG_TTL = 300
_catalog_cache: dict[int, tuple[float, dict]] = {}

#: 一个「配额用尽」的号冻结到次日这个钟点（本地时区 04:00）
QUOTA_RESET_HOUR = 4


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _public(request) -> str:
    return shared.public_platform_of(request, PUBLIC)


def _realm(request) -> str:
    """本平台单区；`locate()` 只为与共享层同签名，返回值恒为空串。"""
    _storage, realm, _spec = shared.locate(request, PUBLIC)
    return realm or ""


def _client_ip(request) -> str:
    try:
        from admin.client_ip import request_ip

        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


async def _body_of(request) -> dict:
    """读 JSON body（`GET /v1/models` 没有 body，直接 `request.json()` 会卡）。"""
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
    except Exception:  # noqa: BLE001 - 空 body / 非 JSON 都当空字典
        return {}
    return data if isinstance(data, dict) else {}


def _fail(exc: client.UpstreamError) -> JSONResponse:
    """上游错误 → OpenAI 风格错误体（保留上游原始 code/message/detail）。"""
    try:
        logger.warning("DuMate 上游失败 kind=%s status=%s msg=%s",
                       exc.kind, exc.status, str(exc.message)[:200])
    except Exception:  # noqa: BLE001
        pass
    return shared.upstream_error_response(exc, platform=STORAGE)


def _seconds_until_quota_reset() -> int:
    """距次日 04:00 的秒数（402 的冻结时长）。

    「用尽即停」而不是「冷却 30 分钟就再试」：积分不会在半小时里长出来，
    每半小时白撞一次 402 只会把日志刷满、让面板整天报错。
    """
    from datetime import datetime, timedelta

    now = datetime.now()
    target = now.replace(hour=QUOTA_RESET_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max(60, int((target - now).total_seconds()))


def _cool_seconds(kind: str, exc: client.UpstreamError | None = None) -> int:
    if kind == "quota_exceeded":
        return _seconds_until_quota_reset()
    if kind == "auth":
        return 600
    if kind == "rate_limited":
        # 上游 `guard-retry-after-ms` 的值已在 client 侧封顶 2h
        return int(getattr(exc, "retry_after", 0) or 0) or 300
    if kind == "signature_invalid":
        return 300
    if kind == "upstream_business":
        return 120
    # `model_access_denied` / `bad_request` / `model_unknown` / 5xx：不冷却账号
    # （前三个是「这个号对这个模型没权限」或「请求本身有问题」，5xx 交给熔断）
    return 0


def _model_cooldown(db, account, model: str, seconds: int = 6 * 3600) -> None:
    """(账号, 模型) 级负缓存：号是健康的，换个模型就能用，不能整号摘掉。"""
    if account is None or not str(model or "").strip():
        return
    try:
        from datetime import datetime, timedelta

        from admin.models import AccountModelCooldown

        now = datetime.utcnow()
        until = now + timedelta(seconds=max(600, int(seconds)))
        row = (db.query(AccountModelCooldown)
               .filter(AccountModelCooldown.account_id == account.id,
                       AccountModelCooldown.model == model)
               .first())
        if row is None:
            db.add(AccountModelCooldown(
                account_id=int(account.id or 0), model=model, until=until,
                kind="model_access_denied",
                reason="上游 403 model_access_denied（该账号无此模型权限）",
                reset_source="dumate"))
        else:
            row.until = until
            row.kind = "model_access_denied"
            row.hits = int(row.hits or 0) + 1
        db.commit()
    except Exception:  # noqa: BLE001 - 冷却写失败不能影响响应
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def _note_model_learned(exc: client.UpstreamError, model: str) -> None:
    """400 预算越界是**唯一的**上限真值来源，顺手自学（7 天 TTL）。"""
    if exc.status != 400 or not exc.detail:
        return
    cap = catalog.learn_from_error(model, exc.detail)
    if cap:
        logger.info("DuMate 自学模型 %s 的输出上限=%s", model, cap)


# ---------------------------------------------------------------------------
# 选号 + 组包
# ---------------------------------------------------------------------------
def _attempt(db, request, key, body: dict, *, model_hint: str = ""
             ) -> tuple[dict, object]:
    """选号 + 租约 + 组包。返回 `(plan, account)`。"""
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    for attempt_idx in range(MAX_ATTEMPTS):
        account = shared.select_account(
            db, storage=STORAGE, realm="", key=key,
            model=catalog.resolve_model(model_hint),
            exclude_ids=exclude,
            # 不要用 `None` 冒充「号用完了」：`POOL.available()` 会把**在途已满**
            # 的号滤掉，调用方于是报「没有可用账号」——号明明在，只是此刻都在跑。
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
            plan = dm_chat.prepare(db, account, body)
            return plan, account
        except client.UpstreamError as exc:
            shared.release(account)
            kind = exc.kind
            if kind == "model_access_denied":
                _model_cooldown(db, account, catalog.resolve_model(model_hint))
            _note_model_learned(exc, catalog.resolve_model(model_hint))
            shared.note_failure(
                db, account, kind=kind, detail=exc.detail or exc.message,
                status=exc.status, model=model_hint,
                public_platform=_public(request),
                cool_seconds=_cool_seconds(kind, exc),
                code=exc.code)
            last_error = exc
            exclude.add(account.id)
            if not exc.retryable():
                break
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("DuMate 准备请求失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(account.id)
            continue
    if last_error is not None:
        raise last_error
    raise shared.PlatformRejected(
        503, "DuMate 没有可用账号（请先在控制台粘贴 cookie 导入，并确认状态为启用）",
        kind="server_error", code="no_available_account",
        headers={"Retry-After": "3"})


def _on_failure(db, request, account, exc: client.UpstreamError,
                model: str) -> None:
    """失败的统一收尾（换号分支与非流式分支共用）。"""
    kind = exc.kind
    if kind == "model_access_denied":
        _model_cooldown(db, account, catalog.resolve_model(model))
    _note_model_learned(exc, catalog.resolve_model(model))
    shared.note_failure(
        db, account, kind=kind, detail=exc.detail or exc.message,
        status=exc.status, model=model, public_platform=_public(request),
        cool_seconds=_cool_seconds(kind, exc), code=exc.code)


# ---------------------------------------------------------------------------
# 记账
# ---------------------------------------------------------------------------
def _bill(key, account, model: str, usage: dict | None, *, request,
          started=None, stats: dict | None = None, error: str = "") -> None:
    """独立会话记账，绝不影响已经返回的响应。"""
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
                db,
                key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0),
                model=model, usage=usage or {},
                public_platform=PUBLIC, storage=STORAGE,
                error_kind=error, client_ip=_client_ip(request),
                use_case="dumate-chat", seq=1,
                ttfb_ms=ttfb or None, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of_request(request))
    except Exception:  # noqa: BLE001
        logger.exception("DuMate 记账失败")


# ---------------------------------------------------------------------------
# 非流式
# ---------------------------------------------------------------------------
async def _forward(body: dict, request, *, model_hint: str,
                   converted: bool = False) -> JSONResponse:
    """非流式转发。`converted=True` 时把 OpenAI 结果转回 Anthropic/Responses。"""
    from admin.db import SessionLocal

    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=_public(request))
        try:
            plan, account = await asyncio.to_thread(
                _attempt, db, request, key, body, model_hint=model_hint)
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)

        started = time.perf_counter()
        try:
            # 非流式要把整段响应读干，也是同步阻塞 —— 同样离开事件循环
            result = await asyncio.to_thread(dm_chat.collect_openai, plan)
        except client.UpstreamError as exc:
            shared.release(account)
            await asyncio.to_thread(_on_failure, db, request, account, exc,
                                    model_hint)
            await asyncio.to_thread(_bill, key, account,
                                    plan.get("model_name", ""), {},
                                    request=request, started=started,
                                    error=exc.kind)
            return _fail(exc)
        shared.release(account)
        shared.note_success(account)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        await asyncio.to_thread(
            _bill, key, account, result.get("model") or plan.get("model_name", ""),
            result.get("usage") or {}, request=request, started=started)
        if converted:
            model_name = str(plan.get("model_name") or "")
            if body.get("_dumate_anthropic"):
                return JSONResponse(
                    bridge.openai_to_anthropic(result, model_name))
            return JSONResponse(bridge.openai_to_responses(result, model_name))
        return JSONResponse(result)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 流式
# ---------------------------------------------------------------------------
def _owned_stream(plan: dict, *, key, account, request, started: float,
                  want_usage: bool):
    """返回 `(body, holder, finish)`：释放账号 + 记账只做一次。"""
    holder: dict = {"error": ""}
    done: list[int] = []

    def finish():
        if done:
            return
        done.append(1)
        try:
            shared.release(account)
        except Exception:  # noqa: BLE001
            pass
        _bill(key, account, plan.get("model_name", ""),
              holder.get("usage") or {}, request=request, started=started,
              stats=holder, error=str(holder.get("error") or ""))

    def generator():
        try:
            yield from dm_chat.stream_openai(plan, want_usage=want_usage,
                                             holder=holder)
        except client.UpstreamError as exc:
            holder["error"] = exc.kind or "upstream_error"
            # 补一个错误帧再收尾：只断流会让严格客户端报
            # 「Stream ended without finish_reason」并按退避反复重试
            yield ("data: %s\n\n" % json.dumps(
                {"error": {"message": exc.message, "type": exc.kind,
                           "code": exc.code}}, ensure_ascii=False)).encode()
            yield b"data: [DONE]\n\n"
        except GeneratorExit:
            holder["error"] = holder.get("error") or "client_disconnected"
            raise
        except Exception:  # noqa: BLE001
            holder["error"] = holder.get("error") or "stream_interrupted"
            logger.debug("DuMate 流出错", exc_info=True)
            raise
        finally:
            finish()

    return generator(), holder, finish


async def _forward_stream(body: dict, request, *, model_hint: str,
                          converted: bool = False):
    """真流式：逐帧转发上游 SSE，收尾时释放租约 + 记账。"""
    from admin.db import SessionLocal

    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=_public(request))
        try:
            plan, account = await asyncio.to_thread(
                _attempt, db, request, key, body, model_hint=model_hint)
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)
    finally:
        db.close()

    options = body.get("stream_options")
    want_usage = (options.get("include_usage", True)
                  if isinstance(options, dict) else True) is not False
    started = time.perf_counter()
    chunks, holder, finish = _owned_stream(
        plan, key=key, account=account, request=request, started=started,
        want_usage=want_usage)

    def release_unstarted():
        holder.setdefault("error", "client_disconnected")
        try:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()
        finally:
            finish()

    # 客户端断开即停读上游（`async_stream` 会置 stop 并 close 生成器 →
    # finally 立刻释放账号并记账，不用等整段读完）
    ping = bridge.ANTHROPIC_PING if converted and body.get(
        "_dumate_anthropic") else bridge.CHAT_PING
    safe = http_shared.async_stream(chunks, ping=ping)
    inner = StreamingResponse(
        safe, media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    guarded = bridge.guard_unstarted(inner, release_unstarted)
    if not converted:
        return guarded
    model_name = str(plan.get("model_name") or "")
    if body.get("_dumate_anthropic"):
        return bridge.anthropic_stream_relay(guarded, model_name,
                                             prefix="dumate")
    return bridge.responses_stream_relay(guarded, model_name, prefix="dumate")


# ---------------------------------------------------------------------------
# 三个协议入口
# ---------------------------------------------------------------------------
async def chat_completions(request):
    """OpenAI Chat Completions（上游原生）。"""
    body = await _body_of(request)
    hint = str(body.get("model") or "")
    if not body.get("stream"):
        return await _forward(body, request, model_hint=hint)
    return await _forward_stream(body, request, model_hint=hint)


async def messages(request):
    """Anthropic Messages：请求经 `bridge.anthropic_to_openai` 全量映射。

    旧式写法（把 Anthropic body 原样塞给上游）会让 `tools` / `tool_use` /
    `tool_result` 全部失效，工具循环从第二轮起就断。

    ## 思考档位要单独补一手

    `anthropic_to_openai` 默认 **不** 把 `thinking` 翻成 `reasoning_effort`
    （`keep_thinking=False`，因为那个开关还会把历史里的 `thinking` 块拼成
    `reasoning_content` —— 上游没声明接受这个字段，有 400 风险）。

    但 DuMate 的思考本来就走**顶层三字段**（`reasoning_effort` +
    `thinking` + `enable_thinking`），所以这里只补顶层档位、不动历史，
    让 Anthropic 客户端开的 thinking 在白名单模型上真的生效。
    """
    body = await _body_of(request)
    hint = str(body.get("model") or "")
    normalized = bridge.anthropic_to_openai(body)
    if not normalized.get("reasoning_effort"):
        effort = bridge.anthropic_thinking_effort(body.get("thinking"))
        if effort:
            normalized["reasoning_effort"] = effort
    normalized["_dumate_anthropic"] = True
    if not body.get("stream"):
        return await _forward(normalized, request, model_hint=hint,
                              converted=True)
    return await _forward_stream(normalized, request, model_hint=hint,
                                 converted=True)


async def responses(request):
    """OpenAI Responses：请求经 `bridge.responses_to_openai` 映射。"""
    body = await _body_of(request)
    hint = str(body.get("model") or "")
    normalized = bridge.responses_to_openai(body)
    if not body.get("stream"):
        return await _forward(normalized, request, model_hint=hint,
                              converted=True)
    return await _forward_stream(normalized, request, model_hint=hint,
                                 converted=True)


async def count_tokens(request):
    """`/v1/messages/count_tokens` —— 本地估算（上游没有这个接口）。

    口径：CJK 1 token / 其它 4 字符 1 token。客户端只拿它做上下文预算，
    不参与计费。
    """
    body = await _body_of(request)
    parts: list[str] = []
    system = body.get("system")
    if isinstance(system, str):
        parts.append(system)
    elif isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.append(" ".join(str(block.get("text") or "")
                                  for block in content
                                  if isinstance(block, dict)))
    text = "\n".join(parts)
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return JSONResponse(
        {"input_tokens": cjk + max(1, (len(text) - cjk) // 4)})


# ---------------------------------------------------------------------------
# 目录 / 余额
# ---------------------------------------------------------------------------
#: 上游清单少于这个条数时，补问 `/models/all`。
#:
#: ⚠️ 2026-12-23 真机结论：`/models/all` **不存在**（裸请求 401 是网关的统一鉴权
#: 拦截，带真 token 后回 `404 model not found`）。所以这条兜底默认关闭，
#: 只留开关给「上游哪天把它放回来」用；真正保证一条都不少的是**内置目录合并**。
_SMALL_CATALOG = 8
_MODELS_ALL_ENABLED = False


def _raw_catalogs(db, account) -> dict:
    """把上游两条模型清单都问一遍，返回**未归一化**的原始响应。

    管理端 `/api/dumate/models?raw=1` 直接用它，好让用户自己看
    「上游到底给了几条」——归一化之后条数会变（过滤非对话入口），
    排查「为什么只看到 3 个」时看原始响应才说得清。
    """
    data = dm_accounts.ensure_token(db, account)
    token = dm_accounts.token_of(data)
    out: dict = {"models": None, "models_all": None, "errors": {}}
    try:
        out["models"] = client.fetch_models(token)
    except Exception as exc:  # noqa: BLE001 - 诊断接口不抛
        out["errors"]["models"] = _short(exc)
    try:
        out["models_all"] = client.fetch_models_all(token)
    except Exception as exc:  # noqa: BLE001
        out["errors"]["models_all"] = _short(exc)
    return out


def _short(exc) -> str:
    """异常 → 一行可读文本（诊断接口里用，别把堆栈甩给前端）。"""
    message = getattr(exc, "message", "") or str(exc)
    return "%s: %s" % (type(exc).__name__, message[:180])


def _upstream_catalog(db, account, *, force: bool = False) -> list[dict]:
    """上游模型清单 → 目录条目（带 TTL 缓存；失败回落内置目录）。

    `/models` 拿到少于 `_SMALL_CATALOG` 条时补问 `/models/all`，按 id 取并集
    —— 窄号（只给 3 个档位）也能拿到全量名字。
    """
    account_pk = int(getattr(account, "id", 0) or 0)
    now = time.time()
    cached = _catalog_cache.get(account_pk)
    if cached and not force and now - cached[0] < _CATALOG_TTL:
        return cached[1]
    try:
        data = dm_accounts.ensure_token(db, account)
        token = dm_accounts.token_of(data)
        rows = catalog.upstream_models_payload(client.fetch_models(token))
        if _MODELS_ALL_ENABLED and len(rows) < _SMALL_CATALOG:
            try:
                extra = catalog.upstream_models_payload(
                    client.fetch_models_all(token))
            except Exception as exc:  # noqa: BLE001 - 全量接口失败不影响窄清单
                logger.info("DuMate /models/all 拉取失败：%s", _short(exc))
                extra = []
            seen = {str(item.get("id") or "") for item in rows}
            for item in extra:
                if str(item.get("id") or "") in seen:
                    continue
                rows.append(item)
                seen.add(str(item.get("id") or ""))
        if rows:
            # 把真清单登记进目录层：`resolve_model()` 遇到这些名字必须原样透传
            # （别名表是按通用套餐写的，会把本账号的 `glm-5` 改写成 `glm-53`）。
            catalog.register_live([str(row.get("id") or "") for row in rows])
            logger.info("DuMate 上游模型清单：%d 条（账号 %s）",
                        len(rows), account_pk)
            _catalog_cache[account_pk] = (now, rows)
            if len(_catalog_cache) > 64:
                oldest = min(_catalog_cache,
                             key=lambda k: _catalog_cache[k][0])
                _catalog_cache.pop(oldest, None)
            return rows
    except client.UpstreamError as exc:
        logger.info("DuMate 上游模型目录拉取失败：%s", exc.message[:160])
        if cached:
            return cached[1]
    except Exception:  # noqa: BLE001
        logger.debug("DuMate 模型目录异常", exc_info=True)
    return []


async def list_models(request) -> JSONResponse:
    """`/v1/models` —— 上游真清单 **+ 内置目录补齐**。

    只回上游是有过的坑（2026-12-23）：窄号上游只给 3 条，客户端就只看到
    3 个档位，`deepseek-*` / `glm-*` 全消失。现在上游条目在前、内置按 id
    补齐在后，每条带 `x_dumate.source`，客户端至少能选到名字。

    ⚠️ 管理端「同步模型」**不能**走这条（会把内置候选写成平台的真实模型，
    于是界面里冒出 `gpt-6-2-astra` 这种上游根本没有的名字）。那条路走
    `platform_gateway.list_models` → `upstream_models()`，只给上游真清单。
    """
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        account = None
        try:
            account = await asyncio.to_thread(
                shared.select_account, db, storage=STORAGE, realm="",
                key=shared.key_row(db, request))
        except Exception:  # noqa: BLE001
            account = None
        rows = []
        if account is not None:
            rows = await asyncio.to_thread(_upstream_catalog, db, account)
    merged = catalog.merge_payload(rows)
    counts = catalog.payload_counts(merged)
    # 探针判死的（404 / invalid_model）才从列表里摘掉：`denied` 换号可能可用、
    # `required_headers` 是我们的头问题 —— 那两档都不能隐藏（recon §9 同口径）。
    from admin.platform.dumate.core import probe

    dead = probe.dead_models()
    hidden = 0
    if dead:
        before = len(merged)
        merged = [row for row in merged
                  if str(row.get("id") or "") not in dead]
        hidden = before - len(merged)
    if not rows:
        note = ("号池没有可用 DuMate 账号（或上游清单拉取失败），"
                "仅返回内置目录 %d 个" % counts["total"])
    else:
        note = ("上游 %d 条 + 内置补齐 %d 条"
                % (counts["upstream"], counts["builtin"]))
    payload = {"object": "list", "data": merged,
               "counts": counts, "note": note}
    if hidden:
        payload["hidden_dead"] = hidden
        payload["hidden_note"] = "有 %d 个模型被探针判定为不存在（404）" % hidden
    return JSONResponse(payload)


async def upstream_models(request) -> JSONResponse:
    """**只给上游真清单**（管理端同步/展示用，不含内置候选）。"""
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        try:
            account = await asyncio.to_thread(
                shared.select_account, db, storage=STORAGE, realm="",
                key=shared.key_row(db, request))
        except Exception:  # noqa: BLE001
            account = None
        rows = []
        if account is not None:
            rows = await asyncio.to_thread(_upstream_catalog, db, account)
    return JSONResponse({
        "object": "list", "data": rows,
        "counts": {"upstream": len(rows), "builtin": 0, "total": len(rows)},
        "note": ("上游真清单 %d 条（无号或拉取失败时为空，不写内置候选）"
                 % len(rows)),
    })


async def balance(request):
    """`/v1/balance` —— 上游积分口径（余额 = `totalPoints - usedPoints`）。"""
    from admin.db import SessionLocal

    with SessionLocal() as db:
        key = shared.authenticate(db, request, platform=PUBLIC)
        account = await asyncio.to_thread(
            shared.select_account, db, storage=STORAGE, realm="",
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({"platform": PUBLIC, "unit": "points",
                                 "reachable": False, "balance": 0,
                                 "note": "号池没有可用 DuMate 账号"},
                                status_code=503)
        try:
            data = await asyncio.to_thread(dm_accounts.ensure_token, db, account)
            quota = await asyncio.to_thread(
                client.fetch_quota, dm_accounts.cookie_header(data),
                csrf=dm_accounts.csrf_of(data),
                device_id=dm_accounts.device_of(data))
        except client.UpstreamError as exc:
            return _fail(exc)
    remain = quota.get("remain")
    total = quota.get("total")
    return JSONResponse({
        "platform": PUBLIC,
        "realm": "",
        "account": account.name,
        "plan": "subscribed" if quota.get("is_subscribed") else "free",
        "unit": "points",
        # 积分是整数；字段缺失给 null 而不是 0（0 会被读成「额度用完」）
        "balance": remain,
        "remaining": remain,
        "total": total,
        "used": quota.get("used"),
        "is_subscribed": quota.get("is_subscribed"),
        "throttled": quota.get("throttled"),
        "subscription": quota.get("subscription") or [],
        "key_credit_used": float(getattr(key, "credit_used", 0) or 0),
        # **读接口不写库**：写回 `balance_remain` / `credits_snapshot` 走
        # `accounts.sync_quota`（`AccountOps.refresh` 与定时任务），
        # 否则「刷新额度」按钮的语义会变得不可预测。
    })


# ---------------------------------------------------------------------------
# dispatch 协议：单一入口
# ---------------------------------------------------------------------------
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
            {"error": {"message": "DuMate 不支持的路径：%s" % path,
                       "type": "invalid_request_error"}},
            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
