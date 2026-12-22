"""Qoder `/v1/*` 转发实现（供 `dispatch.py` 调用）。

## 协议

上游是 OpenAI 兼容（模型目录里 10 个 chat 模型的 `format` 全是 `openai`），
所以 `chat_completions` 近乎直通；`messages`（Anthropic）与 `responses`
需要事件名映射 —— 都已在本文件实现。

## 鉴权 / 选号 / 记账（本次修复）

改造前这里**没有 Key 校验、没有账号绑定、不写用量日志、不占在途租约**：
任何人拿任意 Key（甚至不带 Key）都能打 Qoder，用量日志里一条都看不到，
并发时所有请求只砸第一个账号。现在统一走 `admin.platform.shared`：

    authenticate()      鉴权 + 配额 + 哨兵暂停
    select_account()    平台 + 区域 + Key 归属 + 冷却 + 在途
    record_usage()      写带 platform 的 usage_logs
    note_failure()      账号状态回写 + 哨兵

## 区域怎么定

`dispatch` 把请求路由到本模块时，区域来自 `PlatformSpec.realm`
（`qoder` → cn，`qoder-intl` → intl）。本模块从 `request.state` 再确认一次，
防止跨区串号（国际版 token 打到国内网关会 403 Login expired）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time

from starlette.responses import JSONResponse, StreamingResponse

from admin.platform import shared
from admin.platform import protocol_bridge as bridge
from admin.platform.qoder.core import client
from admin.platform.qoder.services import accounts as qoder_accounts
from admin.platform.qoder.services import chat as qoder_chat

logger = logging.getLogger("admin.platform.qoder.gateway")

#: 拦截的路径（`dispatch` 据此判断要不要转交）
PATHS = (
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/models",
    "/v1/balance",
)

#: 对外平台 id（落库值见 `qoder_accounts.PLATFORM`）
PUBLIC = {"cn": "qoder", "intl": "qoder-intl"}

#: 单次请求最多换几个号
MAX_ATTEMPTS = 3

#: 模型目录缓存（上游目录接口 0.4~30s 不等，每次请求都拉会拖慢首字）
_CATALOG_TTL = 180
_catalog_cache: dict[tuple[str, int], tuple[float, dict]] = {}


def _realm(request) -> str:
    storage, realm, _spec = shared.locate(request, "qoder")
    return realm or "cn"


def _public(request) -> str:
    storage, realm, spec = shared.locate(request, "qoder")
    return shared.public_platform_of(request, PUBLIC.get(realm or "cn", "qoder"))


def _auth(db, request):
    return shared.authenticate(db, request, platform=_public(request))


def _json_body(body: dict, status: int = 400, kind: str = "bad_request") -> tuple:
    return body, status, kind


def _catalog_for(db, account, data: dict, realm: str):
    """取模型目录：优先缓存，失败回落数据库。

    上游目录接口偶发几十秒不返回；没有缓存时每个请求都要等它，
    表现就是「Qoder 有时候要等很久 / 超时」。这里缓存 3 分钟，
    并在失败时用 `model_configs` 兜底（至少客户端能选到模型）。
    """
    cache_key = (realm, int(getattr(account, "id", 0) or 0))
    cached = _catalog_cache.get(cache_key)
    now = time.time()
    if cached and now - cached[0] < _CATALOG_TTL:
        return cached[1]
    try:
        catalog = client.fetch_model_catalog(
            qoder_accounts.token_of(data), realm,
            uid=str(data.get("uid") or ""),
            name=str(data.get("name") or ""),
            email=str(data.get("email") or ""),
            machine_id=qoder_accounts.machine_id_of(data))
        _catalog_cache[cache_key] = (now, catalog)
        if len(_catalog_cache) > 32:
            oldest = min(_catalog_cache, key=lambda k: _catalog_cache[k][0])
            _catalog_cache.pop(oldest, None)
        return catalog
    except Exception as exc:  # noqa: BLE001
        logger.info("Qoder 模型目录拉取失败 realm=%s：%s", realm, exc)
        if cached:
            return cached[1]
        return {"chat": _db_catalog(db), "_fallback": True}


def _db_catalog(db) -> list[dict]:
    """数据库兜底目录（形状按 qoder_chat.pick_model 的期望）。"""
    rows = shared.catalog_from_db(db, qoder_accounts.PLATFORM)
    return [{
        "key": row["id"], "display_name": row["name"], "format": "openai",
        "enable": True, "is_reasoning": False, "is_vl": False,
    } for row in rows]


def _no_account_response(realm: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"type": "no_account", "code": "no_available_account",
                   "message": "Qoder %s 没有可用账号"
                              % ("国际版" if realm == "intl" else "中国版")}},
        status_code=503)


def _fail(exc: client.UpstreamError) -> JSONResponse:
    return shared.upstream_error_response(exc, platform=qoder_accounts.PLATFORM)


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
    # `queued`（上游 10605 排队）**不要冷却**：号没坏，只是上游此刻在排队。
    # 冷却会让这个号在池子里消失几分钟，而排队本来就是几秒级的事。
    return {"auth": 600, "quota_exceeded": 1800,
            "signature_invalid": 300, "upstream_business": 120}.get(kind, 0)


def _attempt(db, request, key, body: dict, *, realm: str, model_hint: str = ""):
    """选号 + 租约 + 目录 + 组包。返回 `(plan, account)`。"""
    exclude: set[int] = set()
    realm = realm or "cn"
    last_error = None
    for attempt_idx in range(MAX_ATTEMPTS):
        account = shared.select_account(
            db, storage=qoder_accounts.PLATFORM, realm=realm,
            key=key, model=model_hint, exclude_ids=exclude,
            # **不要用 `None` 冒充「没有号」**（用户反馈「qoder 老是报错，
            # 是不是要排队」）。不传这个参数时 `POOL.available()` 会把
            # 「在途已满」的号直接滤掉，`select_account` 于是返回 None，
            # 上层报「没有可用账号」—— 号明明在，只是此刻都在跑。
            # 置 True 先拿最闲的那个，由下面的 lease 失败分支去排队/退避。
            ignore_capacity=True)
        if account is None:
            break
        if not shared.lease(account):
            # 租约失败 = 这一瞬间并发满了。**不是坏号**，不能加入 exclude
            # （那会把它从整轮里抹掉，随后又报「没有号」）。
            # 短暂退避后重选，让排队的请求自然消化。
            exclude.discard(account.id)
            time.sleep(0.15)
            continue
        try:
            data = qoder_accounts.ensure_token(db, account)
            catalog = _catalog_for(db, account, data, realm)
            plan = qoder_chat.prepare(db, account, body, catalog=catalog)
            return plan, account
        except client.UpstreamError as exc:
            shared.release(account)
            # **排队不是故障**：10605 是上游容量状态，号本身没问题。
            # 计错误 / 冷却 / 换号三件事都不该做 —— 换号换到别的号也是同一个
            # 排队队列，只会把 N 个号一起打上「失败」标记。
            queued = exc.kind == "queued" or exc.code == "10605"
            shared.note_failure(
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model_hint, public_platform=_public(request),
                cool_seconds=_cool_seconds(exc.kind),
                count_error=not queued)
            last_error = exc
            if queued:
                # 短暂退避后**同一个号**重试一次；仍排队就直接把错误抛给客户端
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
            logger.exception("Qoder 准备请求失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(account.id)
            continue
    if last_error is not None:
        raise last_error
    # 503 文案带上区域：不带区的报错没法区分「真没号」和「区串了」，
    # 排障时只能靠猜（2026-11-07 的国际版误报就是这么耗掉的）。
    raise shared.PlatformRejected(
        503, "Qoder %s没有可用账号（请先在控制台导入并确认状态为启用）"
             % ("国际版" if realm == "intl" else "中国版"),
        kind="server_error", code="no_available_account",
        headers={"Retry-After": "3"})


def _elapsed_ms(started) -> int:
    """从 perf_counter 起点算到现在的毫秒数。"""
    import time as _t

    try:
        return int((_t.perf_counter() - started) * 1000)
    except Exception:  # noqa: BLE001
        return 0


def _bill(key, account, model, usage, *, request, ttfb_ms=0, latency_ms=0,
          started=None, seq=1, error=""):
    """独立会话记账，绝不影响已经返回的响应。"""
    try:
        from admin.db import SessionLocal

        with SessionLocal() as db:
            # latency 必须单独传：之前 `latency_ms=ttfb_ms` 把总耗时写成了
            # 首包时间，于是面板上「P50 总耗时 == TTFT」，TPS 永远算不出来
            # （生成耗时 = latency - ttfb = 0）。没给 latency 时退回 ttfb，
            # 至少不要是 0。
            shared.record_usage(
                db,
                key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0),
                model=model, usage=usage, public_platform=_public(request),
                storage=qoder_accounts.PLATFORM, error_kind=error,
                client_ip=_client_ip(request),
                use_case="qoder-" + (request.url.path.rsplit("/", 1)[-1] or "chat"),
                seq=seq, ttfb_ms=ttfb_ms,
                latency_ms=latency_ms or _elapsed_ms(started) or ttfb_ms,
                reasoning_effort=shared.reasoning_effort_of_request(request))
    except Exception:  # noqa: BLE001
        logger.exception("Qoder 记账失败")


# ---------------------------------------------------------------------------
# /v1/models
# ---------------------------------------------------------------------------
async def list_models(request) -> JSONResponse:
    from admin.db import SessionLocal

    with SessionLocal() as db:
        _auth(db, request)
        realm = _realm(request)
        scene = "chat"
        account = None
        try:
            account = shared.select_account(
                db, storage=qoder_accounts.PLATFORM, realm=realm,
                key=shared.key_row(db, request))
        except Exception:  # noqa: BLE001
            account = None
        if account is None:
            # 没有号也返回目录：客户端至少能选模型，调用时再报「无可用账号」。
            entries = [{
                "id": row["id"], "object": "model", "created": 0,
                "owned_by": "qoder", "name": row["name"],
            } for row in _db_catalog(db)]
            return JSONResponse({"object": "list", "data": entries,
                                 "note": "号池没有可用 Qoder 账号，仅返回配置目录"})
        try:
            data = qoder_accounts.ensure_token(db, account)
            catalog = _catalog_for(db, account, data, realm)
        except client.UpstreamError as exc:
            return _fail(exc)

    return JSONResponse({"object": "list",
                         "data": qoder_chat.model_list(catalog, scene)})


# ---------------------------------------------------------------------------
# /v1/balance
# ---------------------------------------------------------------------------
async def balance(request):
    from admin.db import SessionLocal

    with SessionLocal() as db:
        key = _auth(db, request)
        realm = _realm(request)
        account = shared.select_account(
            db, storage=qoder_accounts.PLATFORM, realm=realm,
            key=shared.key_row(db, request))
        if account is None:
            return _no_account_response(realm)
        try:
            data = qoder_accounts.ensure_token(db, account)
            usage = client.fetch_usage(qoder_accounts.token_of(data), realm)
        except client.UpstreamError as exc:
            return _fail(exc)

    user_quota = usage.get("userQuota") or {}
    addon_quota = usage.get("addOnQuota") or {}
    return JSONResponse({
        "platform": "qoder",
        "realm": realm,
        "account": account.name,
        "plan": usage.get("userType"),
        "unit": "credits",
        "user_quota": user_quota,
        "addon_quota": addon_quota,
        "total": float(user_quota.get("total") or 0) + float(addon_quota.get("total") or 0),
        "remaining": float(user_quota.get("remaining") or 0) + float(
            addon_quota.get("remaining") or 0),
        "expires_at": usage.get("expiresAt"),
        "key_credit_used": float(getattr(key, "credit_used", 0) or 0),
    })


# ---------------------------------------------------------------------------
# 流式：断开即停（G7 / perf 线建议）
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

    原来是 `bridge.with_pings(generator())`：同步迭代器由 starlette 线程池驱动，
    客户端断开后生产线程不知道，会把上游整段读完才释放账号、记账。
    现在走 `http_shared.async_stream`：消费端一走就置 stop，生产线程在下一片
    到来时停止读上游并 close 生成器（→ finally 立即释放账号 + 记账）。
    `ADMIN_STREAM_OFFLOAD=0` 时 async_stream 返回旧的同步心跳包装，原样交回。

    `state["iterated"]` 记录 body 是否被迭代过：从未迭代（响应头没发出去客户端
    就走了）时生成器的 finally 不会执行，由 `_OwnedStream` 兜底清理。
    """
    from admin import http_shared

    src = http_shared.async_stream(source, ping=bridge.CHAT_PING)
    if not hasattr(src, "__aiter__"):
        state["iterated"] = True    # 旧写法：清理语义与改动前一致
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
                # r3 第 2 项：客户端走了而上游还没出字时，生产线程阻塞在 recv 上，
                # 只置 stop 要等下一片数据（或 600 秒读超时）才退出。这里**同步**
                # （任何 await 之前——取消状态下 await 会立刻再抛 CancelledError）
                # shutdown 上游 socket，读线程立即返回 → 生成器 finally 释放账号、记账。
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
        logger.debug("qoder 打断上游读失败", exc_info=True)


class _OwnedStream(StreamingResponse):
    """响应结束（含客户端断开）时 aclose body；body 从未被迭代时调 `on_unstarted`。"""

    def __init__(self, content, *, state: dict, on_unstarted=None, **kwargs):
        super().__init__(content, **kwargs)
        self._state = state
        self._on_unstarted = on_unstarted

    def release_if_unstarted(self) -> bool:
        """`protocol_bridge.UNSTARTED_HOOK`：被中继包住时内层 `__call__` 不会执行，
        中继结束时调这个钩子；body 从未被迭代才收尾（`finish` 本身只执行一次）。"""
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
                    logger.exception("qoder 流式兜底清理失败")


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
    """返回 `(body, state, finish)`：账号释放 + 记账只做一次，客户端断开即停读上游。"""
    usage_holder: dict = {}

    @_once
    def finish():
        shared.release(account)
        _bill(key, account, plan.get("model_name", ""),
              usage_holder.get("usage") or {}, request=request,
              started=started,
              # 真实首字/末字时刻（stream_openai 写回 holder）。
              # 不传就会退回「整段耗时」，TPS 永远算不出来。
              ttfb_ms=int(usage_holder.get("ttfb_ms") or 0),
              latency_ms=int(usage_holder.get("total_ms") or 0),
              error=str(usage_holder.get("error") or ""))

    def generator():
        try:
            yield from qoder_chat.stream_openai(plan, want_usage=want_usage,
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
    # r3 第 2 项：上游响应登记到这个句柄，客户端断开时 `_stream_body` 用它打断阻塞读
    from admin import http_keepalive

    handle = http_keepalive.AbortHandle()
    plan["abort"] = handle

    def abort():
        usage_holder.setdefault("error", "client_disconnected")
        handle.abort()
        # 兜底：Windows 上 shutdown 打不断另一线程里阻塞的 recv（Linux 可以），
        # 读线程要等读超时才退出。宽限期后由定时线程直接收尾（`finish` 只执行一次，
        # 读线程先到则这里是空操作）；不在事件循环上做 DB 记账。
        timer = threading.Timer(ABORT_RELEASE_GRACE_S, finish)
        timer.daemon = True
        timer.start()

    state["abort"] = abort
    return _stream_body(generator(), state), state, finish


#: 客户端断开后，读线程多久没收尾就由定时线程直接释放账号 + 记账（秒）。
ABORT_RELEASE_GRACE_S = 2.0


_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


# ---------------------------------------------------------------------------
# /v1/chat/completions
# ---------------------------------------------------------------------------
async def chat_completions(request):
    from admin.db import SessionLocal

    body = await _body_of(request)
    realm = _realm(request)
    stream = bool(body.get("stream"))
    # **默认就要 usage**：不取 usage 的话 `_bill` 拿不到 token 数，
    # 用量日志和积分统计都会是空的。
    # 客户端没显式关掉就一律要 —— 多一个尾部帧，不改变正文流。
    _so = body.get("stream_options") if isinstance(body.get("stream_options"), dict) else {}
    want_usage = _so.get("include_usage", True) is not False

    db = SessionLocal()
    try:
        key = _auth(db, request)
        try:
            # 非流式要把整个响应读干，也是同步阻塞 —— 同样离开事件循环。
            plan, account = await asyncio.to_thread(
                _attempt, db, request, key, body, realm=realm,
                model_hint=str(body.get("model") or ""))
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)

        if not stream:
            started = time.perf_counter()
            try:
                result = await asyncio.to_thread(qoder_chat.collect_openai, plan)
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

        # 流式分支也要计时起点：`generator()` 的 finally 里 `_bill` 要用。
        # 之前只在 `if not stream` 分支定义，流式请求走到闭包里就抛
        # `NameError: free variable 'started' referenced before assignment`
        # （客户端看到 400「请求失败」，日志里连请求都没记上）。
        started = time.perf_counter()
        body_iter, state, finish = _owned_sse(plan, account=account, key=key, request=request,
                                              started=started, want_usage=want_usage)
        return _OwnedStream(body_iter, state=state, on_unstarted=finish,
                            media_type="text/event-stream", headers=dict(_SSE_HEADERS))
    finally:
        db.close()


def _sse_error(exc: client.UpstreamError) -> bytes:
    return ("data: %s\n\n" % json.dumps(
        {"error": {"message": exc.message, "type": exc.kind,
                   "code": exc.code}}, ensure_ascii=False)).encode()


# ---------------------------------------------------------------------------
# /v1/messages（Anthropic）
# ---------------------------------------------------------------------------
async def messages(request):
    """Anthropic 协议（**转换收敛到 protocol_bridge，修复工具调用丢失**）。

    ## 历史坑（本次修复）

    旧实现 `normalized = dict(body)` 把 **Anthropic body 原样**塞给上游
    （上游是 OpenAI 形态）：`tools`/`tool_use`/`tool_result` 全部无效，
    工具循环从第二轮起就断；响应方向也只翻 text，没有 tool_use 块。

    现在请求经 `bridge.anthropic_to_openai` 全量映射，流式经
    `bridge.anthropic_stream_relay`（tool_use 块 + thinking 块 +
    空闲心跳 + 上游错误显式 error 事件）。
    """
    started = time.perf_counter()
    from admin.db import SessionLocal

    body = await _body_of(request)
    realm = _realm(request)
    normalized = bridge.anthropic_to_openai(body)

    db = SessionLocal()
    try:
        key = _auth(db, request)
        try:
            # 选号 + 拉目录 + 组包都是**同步阻塞**（DB + 上游 HTTP）。
            # 留在事件循环上就是 2026-11-16 那种「一次上游卡顿，全站停摆」，
            # 必须丢进工作线程（见 marvis/gateway.py 的同一处修复）。
            plan, account = await asyncio.to_thread(
                _attempt, db, request, key, normalized, realm=realm,
                model_hint=str(body.get("model") or ""))
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)

        model_name = str(plan.get("model_name") or body.get("model") or "")

        if not body.get("stream"):
            try:
                result = await asyncio.to_thread(qoder_chat.collect_openai, plan)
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

        body_iter, state, finish = _owned_sse(plan, account=account, key=key, request=request,
                                              started=started, want_usage=True)
        # 中继会在客户端断开时 aclose inner.body_iterator（→ 停读上游、释放账号）
        inner = _OwnedStream(body_iter, state=state, on_unstarted=finish,
                             media_type="text/event-stream", headers=dict(_SSE_HEADERS))
        return bridge.anthropic_stream_relay(inner, model_name, prefix="qoder")
    finally:
        db.close()


async def responses(request):
    """OpenAI Responses 协议（**转换收敛到 protocol_bridge**）。

    旧实现不发 function_call 输出项、流式没有
    `response.function_call_arguments.delta`、输入不认
    `function_call` / `function_call_output` 项。桥里全部修正。
    """
    started = time.perf_counter()
    body = await _body_of(request)
    realm = _realm(request)
    normalized = bridge.responses_to_openai(body)

    from admin.db import SessionLocal

    db = SessionLocal()
    try:
        key = _auth(db, request)
        try:
            # 选号 + 拉目录 + 组包都是**同步阻塞**（DB + 上游 HTTP）。
            # 留在事件循环上就是 2026-11-16 那种「一次上游卡顿，全站停摆」，
            # 必须丢进工作线程（见 marvis/gateway.py 的同一处修复）。
            plan, account = await asyncio.to_thread(
                _attempt, db, request, key, normalized, realm=realm,
                model_hint=str(body.get("model") or ""))
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)

        model_name = str(plan.get("model_name") or body.get("model") or "")

        if not body.get("stream"):
            try:
                result = await asyncio.to_thread(qoder_chat.collect_openai, plan)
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

        body_iter, state, finish = _owned_sse(plan, account=account, key=key, request=request,
                                              started=started, want_usage=True)
        # 中继会在客户端断开时 aclose inner.body_iterator（→ 停读上游、释放账号）
        inner = _OwnedStream(body_iter, state=state, on_unstarted=finish,
                             media_type="text/event-stream", headers=dict(_SSE_HEADERS))
        return bridge.responses_stream_relay(inner, model_name, prefix="qoder")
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
        if isinstance(message, dict):
            content = message.get("content")
            text_parts.append(str(content or "")
                              if not isinstance(content, list)
                              else " ".join(str(b.get("text") or "")
                                            for b in content
                                            if isinstance(b, dict)))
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
        return JSONResponse({"error": {"message": "Qoder 不支持的路径：%s" % path,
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
