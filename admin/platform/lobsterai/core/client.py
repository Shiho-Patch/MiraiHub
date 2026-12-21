"""LobsterAI HTTP 客户端（单主机、两条路径段）。

## 这个上游最反直觉的一点：**它永远是流**

    POST /api/proxy/v1/chat/completions  {"stream": false}
      → 200  text/event-stream        ← 明明要非流式，回的还是 SSE

实测（2026-12-14，真号）：`stream:false` 照样回 `text/event-stream`，最后是
`data:{"choices":[{"finish_reason":"stop","usage":{…}}]}` + `data:[DONE]`。
所以：

* **网关的流式入口**：逐行透传，一行都不重排（见 `open_stream`）；
* **网关的非流式入口**：把 SSE 在本地聚合回一个 `chat.completion`
  （见 `aggregate_sse`）——不聚合的话，客户端拿到的 `content-type` 是
  `text/event-stream`，OpenAI SDK 会直接解析失败。

## 三协议不都原生

只有 `/chat/completions` 是原生 OpenAI。Anthropic 与 Responses 由
`gateway.py` 用 `protocol_bridge` 翻译，所以本文件只认 OpenAI 一种输入输出。
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from . import endpoints, transport

logger = logging.getLogger("admin.platform.lobsterai.client")

#: 非流式对话上限（长思考模型一次能跑几分钟；实测单请求 ~150s）
CHAT_TIMEOUT = 900.0
#: 管理类接口（列模型 / 查余额 / 续期）
ADMIN_TIMEOUT = 30.0

#: 哪些 kind 要上报风控哨兵（账号问题才上报，实现问题不上报）
SENTINEL_KINDS = frozenset({"auth", "quota_exceeded", "network", "rate_limit",
                            "restricted"})


class UpstreamError(Exception):
    """上游失败。`kind` 决定上层是冷却、换号还是直接回错。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "",
                 kind: str = "http_error", detail: str = "",
                 access_until: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.kind = kind
        self.detail = detail
        #: 账号受限的解禁时刻（`restrictedUntil`，UTC ISO）；永久停用时为空串
        self.access_until = access_until

    def retryable(self) -> bool:
        """换号重试有意义吗？

        `auth` / `quota_exceeded` 是**这个号**的问题 → 换号有意义；
        `bad_request` 是请求体的问题 → 换号只会把同一个 400 复现 N 次。
        """
        if self.kind in ("auth", "quota_exceeded", "rate_limit", "restricted"):
            return True
        return self.status in (408, 429) or self.status >= 500

    def to_dict(self) -> dict:
        return {"message": self.message, "status": self.status,
                "code": self.code, "kind": self.kind,
                "detail": str(self.detail)[:300]}


# ---------------------------------------------------------------------------
# 基础传输
# ---------------------------------------------------------------------------
_OPENER = None


def _opener():
    """进程内复用 opener：禁系统代理（与其它平台一致），共享 TLS 上下文。"""
    global _OPENER
    if _OPENER is None:
        try:
            from admin.upstream_http import build_opener

            _OPENER = build_opener(False)
        except Exception:  # noqa: BLE001 - 独立脚本里没有 admin 包
            _OPENER = urllib.request.build_opener(
                urllib.request.ProxyHandler({}))
    return _OPENER


def note_sentinel(account_id: int, kind: str, *, code: str = "",
                  status: int = 0, detail: str = "") -> None:
    """上报哨兵。**绝不抛异常**（哨兵坏了不能挡住转发）。"""
    if kind not in SENTINEL_KINDS:
        return
    try:
        from admin import sentinel

        sentinel.note_failure("lobsterai", int(account_id or 0), kind,
                              code=str(code or ""), status=int(status or 0),
                              detail=str(detail or "")[:200])
    except Exception:  # noqa: BLE001
        logger.debug("哨兵上报失败 kind=%s", kind, exc_info=True)


def _classify(status: int, payload: str) -> UpstreamError:
    """HTTP 状态 + 上游错误体 → `UpstreamError`。

    LobsterAI 的错体是 Spring 默认格式（`{"status":404,"error":"Not Found",
    "path":"/api/proxy/v1/models"}`）或业务信封（`{"code":非0,"message":"…"}`），
    两种都要解 —— 只读 `error.message` 的话，Spring 的 404 会变成一句
    「请求被上游拒绝（HTTP 404）」，排查时等于没信息。
    """
    text = (payload or "").strip()
    message, code = "", ""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
            code = str(error.get("code") or error.get("type") or "")
        elif isinstance(error, str):
            # Spring 默认错误页：`{"status":404,"error":"Not Found","path":"…"}`
            message = error
            code = str(data.get("status") or "")
        message = message or str(data.get("message") or data.get("msg") or "")
        code = code or str(data.get("code") or "")
        if not message and data.get("path"):
            message = "%s %s" % (data.get("error") or "HTTP %d" % status,
                                 data.get("path"))
    if not message:
        message = "请求被上游拒绝（HTTP %d）" % status

    if status in (401, 403):
        kind = "auth"
    elif status == 402:
        kind = "quota_exceeded"
    elif status == 429:
        kind = "rate_limit"
    elif status >= 500:
        kind = "upstream_error"
    else:
        kind = "bad_request"
    # 额度耗尽有时被包成 403 + 文案（「积分不足 / credits」）
    lowered = message.lower()
    if kind == "auth" and ("额度" in message or "积分" in message
                           or "quota" in lowered or "credit" in lowered):
        kind = "quota_exceeded"
    # 账号受限（TEMP_RESTRICTED）可能被包在任意状态码里（实测见过 200 / 500），
    # 认 `accountAccess` 比认状态码可靠；带上解禁时间，冷却才能贴着它走。
    access = parse_account_access(data if isinstance(data, dict) else text)
    state = str(access.get("state") or "")
    access_until = str(access.get("restrictedUntil") or "")
    if state and state != "ACTIVE":
        # `TEMP_RESTRICTED` 是 24 小时窗口，`DISABLED` 是永久停用 ——
        # 两者都可能出现在 200 / 500 里，只能按 state 判，不能按状态码判。
        kind = "disabled" if state in ("DISABLED", "BANNED",
                                       "PERMANENT_BANNED") else "restricted"
        message = str(access.get("message") or message)
        code = state
    return UpstreamError(message, status=status, code=code or str(status),
                         kind=kind, detail=text[:800],
                         access_until=access_until)


def _wire_headers(headers: dict | None) -> dict:
    """urllib 会把头名改成首字母大写 —— 这里统一按客户端原样发。"""
    out = {}
    for key, value in (headers or {}).items():
        if value is None:
            continue
        out[str(key)] = str(value)
    return out


def _read(url: str, *, method: str = "GET", body: dict | None = None,
          headers: dict | None = None, timeout: float = ADMIN_TIMEOUT,
          account_id: int = 0) -> dict:
    """发一次请求并解析 JSON（管理类接口）。"""
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    wired = _wire_headers(headers)
    if transport.enabled():
        try:
            status, text = transport.request_json(
                method, url, wired, data, timeout)
        except Exception as exc:  # noqa: BLE001 - 网络层
            note_sentinel(account_id, "network", detail=str(exc)[:200])
            raise UpstreamError("网络失败：%s" % str(exc)[:160], kind="network",
                                detail=str(exc)[:200]) from exc
        if status >= 400:
            error = _classify(status, text)
            note_sentinel(account_id, error.kind, code=error.code,
                          status=error.status, detail=error.detail)
            raise error
        return _parse_json(text)

    request = urllib.request.Request(url, data=data, method=method.upper())
    for key, value in wired.items():
        request.add_header(key, value)
    try:
        with _opener().open(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        error = _classify(exc.code, detail)
        note_sentinel(account_id, error.kind, code=error.code,
                      status=error.status, detail=error.detail)
        raise error from exc
    except Exception as exc:  # noqa: BLE001 - 网络层
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败：%s" % str(exc)[:160], kind="network",
                            detail=str(exc)[:200]) from exc
    return _parse_json(text)


def _parse_json(text: str) -> dict:
    if not text.strip():
        return {}
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise UpstreamError("返回非 JSON", kind="bad_response",
                            detail=text[:300]) from exc
    return value if isinstance(value, dict) else {"data": value}


def _unwrap(payload: dict) -> dict:
    """拆 `{code, message, data}` 信封。

    ⚠️ 业务失败也回 **HTTP 200**（`code != 0`），只看状态码会把「积分不足」
    这类拒绝当成成功。
    """
    if not isinstance(payload, dict):
        raise UpstreamError("上游返回异常", kind="bad_response",
                            detail=str(payload)[:200])
    code = payload.get("code")
    if code not in (0, "0", None):
        raise UpstreamError(str(payload.get("message") or "业务失败"),
                            kind="upstream_business", code=str(code),
                            detail=json.dumps(payload, ensure_ascii=False)[:300])
    data = payload.get("data")
    if isinstance(data, dict):
        return data
    if isinstance(data, list):
        return {"items": data}
    return {}


# ---------------------------------------------------------------------------
# 模型目录 / 余额 / 续期
# ---------------------------------------------------------------------------
def fetch_models(identity: dict, *, account_id: int = 0) -> list[dict]:
    """`GET /api/models/available` → OpenAI `/v1/models` 条目。

    上游字段是 camelCase（`modelId` / `modelName` / `contextWindow` /
    `supportsThinking`），DSH 客户端需要的是 `id` / `name` / `contextWindow`
    / `input` —— 这里一次转换到位，别让每个消费方各转一遍。

    `accessible=False` 的模型**不返回**（那是「套餐不含」的档，
    放出去会让客户端选到一个必失败的模型）。
    """
    query = urllib.parse.urlencode(endpoints.query_of(identity))
    payload = _read(endpoints.server_url(endpoints.MODELS_PATH) + "?" + query,
                    headers=endpoints.auth_headers(identity.get("token") or ""),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    items = _unwrap(payload).get("items") or payload.get("data") or []
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("modelId") or item.get("id") or "").strip()
        if not model_id:
            continue
        if item.get("accessible") is False:
            continue
        thinking = bool(item.get("supportsThinking"))
        weight = _float(item.get("costMultiplier"))
        display = str(item.get("modelName") or model_id)
        # 展示名追加平台名：六个平台可能给出同名同显示名
        # （`deepseek-flash` / `DeepSeek-V4.1-Flash` 在 WorkBuddy、Qoder、
        #  LobsterAI 都有），不写平台用户在模型列表里就分不清是哪个。
        # `models_router` 的聚合路径有同样的 `· <label>` 规则，这里保持一致的
        # 文案，两条路径（无 X-Platform 的聚合 / 带 X-Platform 的直连）看到
        # 的名字才是同一个。幂等：已经含平台名的不再追加。
        platform_label = str(item.get("provider") or "LobsterAI")
        if platform_label and platform_label not in display:
            display = "%s · %s" % (display, platform_label)
        entry = {
            "id": model_id,
            "object": "model",
            "created": 0,
            "owned_by": str(item.get("provider") or "lobsterai"),
            "platform": "lobsterai",
            "platform_label": platform_label,
            "name": display,
            "display_name": display,
            "input": (["text", "image"] if item.get("supportsImage")
                      else ["text"]),
            "inputModalities": (["text", "image"]
                                if item.get("supportsImage") else ["text"]),
            "reasoning": thinking,
            "api_format": str(item.get("apiFormat") or "openai"),
            "cost_multiplier": weight,
            "limited_free": bool(item.get("limitedFree")),
        }
        # 倍率必须放进 `x_<platform>` 命名空间：`_parse_multiplier` 只认
        # `price_factor` 这类字段名，顶层塞 `cost_multiplier` 会被判成
        # 「无倍率概念」→ `-1.0` → 前端显示未知、记账按 1 倍算。
        # 上游 `costMultiplier` 就是本条模型的实时计价倍率（deepseek-flash
        # 实测 0.05，即平峰 5% 价格），所以直接当 `price_factor` 用。
        entry["x_lobsterai"] = {
            "price_factor": weight,
            "limited_free": bool(item.get("limitedFree")),
            "more_model": bool(item.get("moreModel")),
            "api_format": str(item.get("apiFormat") or "openai"),
            "request_capabilities": [
                str(t) for t in (item.get("requestCapabilities") or []) if t],
        }
        window = int(_int(item.get("contextWindow")))
        if window > 0:
            entry["contextWindow"] = window
        # 0 会被前端当成「未知」的更差状态，干脆不写这两个键
        limit = int(_int(item.get("maxTokens")))
        if limit > 0:
            entry["maxTokens"] = limit
        out.append(entry)
    return out


def fetch_balance(identity: dict, *, account_id: int = 0) -> dict:
    """余额：`/api/user/profile-summary` 的积分（credits）口径。

    口径换算（`creditsPerYuan = 100`，实测）：

        totalCreditsRemaining = 1344.98   →  ¥13.45

    账号表的 `balance_remain` / `balance_total` 是**整数列**，所以统一存
    **分的等价值**（`credits`，即 `creditsPerYuan=100` 下的整数）——
    与 QuWork 存美分同理，避免浮点静默截断。
    """
    query = urllib.parse.urlencode(endpoints.query_of(identity))
    payload = _read(endpoints.server_url(endpoints.PROFILE_PATH) + "?" + query,
                    headers=endpoints.auth_headers(identity.get("token") or ""),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    data = _unwrap(payload)
    credits = _float(data.get("totalCreditsRemaining"))
    items = []
    for row in data.get("creditItems") or []:
        if not isinstance(row, dict):
            continue
        items.append({
            "type": str(row.get("type") or ""),
            "label": str(row.get("label") or row.get("labelEn") or ""),
            # 英文名单独留一份：签到要靠它认「每日登录奖励」那条
            # （中文 label 会随语言变化，`Daily Login Reward` 是稳定标识）
            "label_en": str(row.get("labelEn") or ""),
            "credits": _float(row.get("creditsRemaining")),
            "expires_at": str(row.get("expiresAt") or ""),
        })
    return {
        "credits": round(credits, 6),
        # 分（整数列口径）：1 积分 = 1/100 元，即与「分」同刻度
        "remain_cents": int(round(credits)),
        "remain_usd": round(credits / float(endpoints.CREDITS_PER_YUAN), 4),
        "items": items,
        "recommended_credits": _float(data.get("recommendedCredits")),
        "available_reset_count": int(_int(data.get("availableResetCount"))),
        "account_access": str((data.get("accountAccess") or {}).get("state")
                              or ""),
        "nickname": str(data.get("nickname") or ""),
        "user_id": str(data.get("id") or ""),
    }


def fetch_pricing(identity: dict, *, account_id: int = 0) -> dict:
    """价格与能力目录（`{model_id: {contextWindow, costMultiplier, …}}`）。

    模型列表里 `contextWindow` 偶尔缺失，这份目录是更完整的来源 —— 网关只在
    `/v1/models` 需要补字段时读一次，不进热路径。
    """
    query = urllib.parse.urlencode(endpoints.query_of(identity))
    payload = _read(endpoints.server_url(endpoints.PRICING_PATH) + "?" + query,
                    headers=endpoints.auth_headers(identity.get("token") or ""),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    data = _unwrap(payload)
    out: dict = {}
    for item in data.get("textModels") or []:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("modelId") or "").strip()
        if not model_id:
            continue
        out[model_id] = {
            "model_id": model_id,
            "name": str(item.get("modelName") or model_id),
            "context_window": int(_int(item.get("contextWindow"))),
            "cost_multiplier": _float(item.get("costMultiplier")),
            "input_price": _float(item.get("inputPrice")),
            "output_price": _float(item.get("outputPrice")),
            # ★ 上游真正的计费单价：**积分 / 百万 token**，分三类。
            # 这三个字段是核对账的唯一依据 —— 用「总 token × 倍率」折算
            # 会和上游差一个数量级（缓存输入 2 分/百万 vs 输出 400 分/百万，
            # 差 200 倍，压成一个均价必然错）。
            "input_credits": _float(item.get("inputCredits")),
            "output_credits": _float(item.get("outputCredits")),
            "cache_input_credits": _float(item.get("cacheInputCredits")),
            "supports_image": bool(item.get("supportsImage")),
            "supports_thinking": bool(item.get("supportsThinking")),
            "limited_free": bool(item.get("limitedFree")),
            "time_based_pricing": item.get("timeBasedPricing") or {},
        }
    return {"models": out, "credits_per_yuan": _int(data.get("creditsPerYuan"))
            or endpoints.CREDITS_PER_YUAN}


def refresh_token(refresh_token: str, *, account_id: int = 0) -> dict:
    """`POST /api/auth/refresh` → `{accessToken, refreshToken, user?, quota?}`。

    实测 JWT：`accessToken` 有效约 30 天（`exp - iat ≈ 2592000`），
    `refreshToken` 约 180 天。续期失败要不要清号由调用方决定 ——
    `auth` 类失败说明这个号已被踢下线。
    """
    payload = _read(endpoints.server_url(endpoints.REFRESH_PATH),
                    method="POST", body={"refreshToken": str(refresh_token or "")},
                    headers={"Content-Type": "application/json",
                             "Accept": "application/json",
                             "User-Agent": endpoints.user_agent()},
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    return _unwrap(payload) or payload


# ---------------------------------------------------------------------------
# 对话
# ---------------------------------------------------------------------------
def _int(value) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def _float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _force_stream(body: dict) -> dict:
    """上游只吃流式：**不管调用方要什么，发出去一律 stream=true**。

    非流式语义由网关侧聚合实现（`aggregate_sse`）。直接把 `stream:false`
    发上去会得到一坨 SSE，`_read()` 解析 JSON 必然炸。
    """
    payload = dict(body)
    payload["stream"] = True
    _attach_request_options(payload)
    return payload


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _attach_request_options(payload: dict) -> None:
    """带上客户端的 `lobsterai_options` 信封（v1）。

    官方客户端对声明了 `requestOptionsVersion == 1` 的模型会塞：

        "lobsterai_options": {"version": 1, "thinking": {"level": "high"}}

    上游 `lobsterai-server` 负责翻译并剥掉它，所以**带对了不多花钱、带错了
    可能被当成老客户端**。目前只能按 `reasoning_effort` 推档位，没有声明
    就按客户端的默认值 `high`。

    默认关闭：账号被封期间无法验证它对不同模型的影响，用
    `LOBSTERAI_REQUEST_OPTIONS=1` 显式打开后先跑一轮再决定是否默认开。
    """
    if not _truthy("LOBSTERAI_REQUEST_OPTIONS"):
        return
    effort = str(payload.get("reasoning_effort") or "").strip().lower()
    level = effort if effort in endpoints.THINKING_LEVELS else "high"
    payload.setdefault(endpoints.REQUEST_OPTIONS_FIELD,
                       {"version": endpoints.REQUEST_OPTIONS_VERSION,
                        "thinking": {"level": level}})


def _user_text_of(body: dict) -> str:
    """`x-lobster-user-message`：用户这一轮的第一句（客户端取前 200 字）。"""
    for message in body.get("messages") or []:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content[:200]
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    return str(part.get("text") or "")[:200]
    return ""


def _open_chat(url: str, headers: dict, text: str, account_id: int):
    """打开发往 `/api/proxy/v1/chat/completions` 的流。

    默认走 `transport`（Chrome 150 的 TLS + HTTP/2 指纹）；没装 `curl_cffi`
    或 `LOBSTERAI_TRANSPORT=urllib` 时退回 urllib。两条路返回的对象都支持
    `for raw in response` 与 `response.close()`，调用点无需分叉。
    """
    body = text.encode("utf-8")
    if transport.enabled():
        try:
            status, detail, stream = transport.post_stream(
                url, headers, body, CHAT_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - 网络层
            note_sentinel(account_id, "network", detail=str(exc)[:200])
            raise UpstreamError("网络失败：%s" % str(exc)[:160], kind="network",
                                detail=str(exc)[:200]) from exc
        if stream is None:
            error = _classify(status, detail)
            note_sentinel(account_id, error.kind, code=error.code,
                          status=error.status, detail=error.detail)
            raise error
        return stream

    request = urllib.request.Request(url, data=body, method="POST")
    request.headers = _wire_headers(headers)
    try:
        return _opener().open(request, timeout=CHAT_TIMEOUT)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        error = _classify(exc.code, detail)
        note_sentinel(account_id, error.kind, code=error.code,
                      status=error.status, detail=error.detail)
        raise error from exc
    except Exception as exc:  # noqa: BLE001
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败：%s" % str(exc)[:160], kind="network",
                            detail=str(exc)[:200]) from exc


def open_stream(token: str, identity: dict, body: dict, *,
                account_id: int = 0, requested_model: str = "",
                stats: dict | None = None, usage_out: dict | None = None):
    """发起真流式请求，返回**逐行字节**的迭代器。

    产出的是已经带 `\\\\n` 的行（`data:` 行会被重新序列化以换 model 名），
    调用方直接拼成 `StreamingResponse`。`event:` / 注释行 / 空行原样放过。
    """
    payload = _force_stream(body)
    text = json.dumps(payload, ensure_ascii=False)
    query = urllib.parse.urlencode(_chat_query(identity))
    url = endpoints.proxy_url(endpoints.CHAT_PATH)
    if query:
        url += "?" + query
    trace_id, span_id = endpoints.new_trace()
    headers = endpoints.stream_headers(
        token, trace_id=trace_id, span_id=span_id,
        session_id=endpoints.session_id_of(identity),
        user_message=_user_text_of(body))
    started = time.perf_counter()
    response = _open_chat(url, headers, text, account_id)

    def generator():
        first_at = None
        last_at = None
        counters = {"text_chars": 0, "reasoning_chars": 0, "tool_calls": 0,
                    "finish_reason": ""}
        try:
            for raw in response:
                line = raw.decode("utf-8", "replace")
                stripped = line.strip()
                if not stripped:
                    yield b"\n"
                    continue
                if not stripped.startswith("data:"):
                    yield line.encode("utf-8")
                    continue
                payload_text = stripped[5:].strip()
                if not payload_text:
                    yield line.encode("utf-8")
                    continue
                if payload_text == "[DONE]":
                    yield b"data: [DONE]\n\n"
                    continue
                try:
                    chunk = json.loads(payload_text)
                except ValueError:
                    yield line.encode("utf-8")
                    continue
                if isinstance(chunk, dict):
                    _merge_usage(usage_out, chunk)
                    _note_stream_error(chunk, account_id, stats)
                    if requested_model:
                        _rewrite_model(chunk, requested_model)
                    _count_delta(counters, chunk)
                    if _has_content(chunk):
                        now = time.perf_counter()
                        if first_at is None:
                            first_at = now
                            if stats is not None:
                                stats["ttfb_ms"] = int((now - started) * 1000)
                        last_at = now
                yield ("data: %s\n\n"
                       % json.dumps(chunk, ensure_ascii=False)).encode("utf-8")
        finally:
            if stats is not None:
                stats.setdefault("ttfb_ms", 0)
                stats["total_ms"] = int(
                    ((last_at or time.perf_counter()) - started) * 1000)
                _record_shape(stats, counters)
            try:
                response.close()
            except Exception:  # noqa: BLE001
                pass

    return _ChunkStream(generator(), response)


class _ChunkStream:
    """流式响应：可迭代，且**没开始迭代也能 close**。

    裸生成器在从未启动时 `close()` 不会执行 finally，已经打开的上游连接
    只能等 GC —— `protocol_bridge.guard_unstarted` 需要能立即关掉它。
    """

    __slots__ = ("_gen", "_response")

    def __init__(self, gen, response):
        self._gen = gen
        self._response = response

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._gen)

    def close(self) -> None:
        try:
            self._gen.close()
        finally:
            try:
                self._response.close()
            except Exception:  # noqa: BLE001
                pass


def _identity_query(identity: dict) -> dict:
    """账号面接口（`/api/models/*`、`/api/user/*`）要的设备身份参数。"""
    query = {}
    if identity.get("installation_uuid"):
        query["uuid"] = str(identity["installation_uuid"])
    if identity.get("user_id"):
        query["userId"] = str(identity["user_id"])
    query["version"] = str(identity.get("version") or endpoints.client_version())
    return query


def _chat_query(identity: dict) -> dict:
    """对话请求的 query —— 官方客户端是**空的**。

    旧版把 `uuid/userId/version` 也挂在 `/chat/completions` 上，注释写的是
    「上游按它做会话亲和与风控分桶」：那是推测，不是事实。反查客户端
    （`app.asar` 的 `hR()`）里 provider 的 baseURL 就是
    `<host>/api/proxy/v1`，一个参数都没有；带 query 的只有 `/api/models/*`
    与 `/api/user/*`（日志里 `[Auth:getModels] requesting …?uuid=…` 也是那些）。

    所以这里默认不拼，保持一致；要回滚成旧行为设
    `LOBSTERAI_CHAT_QUERY=1`。
    """
    if _truthy("LOBSTERAI_CHAT_QUERY"):
        return _identity_query(identity)
    return {}


def parse_account_access(payload) -> dict:
    """抽出 `accountAccess` —— 它在**HTTP 200 的响应体里**，不在状态码上。

    受限账号的响应长这样（实测 2026-12-15）：

        {"code":0,"message":"success","data":{"accountAccess":{
           "state":"TEMP_RESTRICTED",
           "restrictedUntil":"2026-12-16T14:47:06.462Z",
           "message":"账号暂时无法使用相关服务…请勿通过第三方反向代理…"}}}

    模型面则是 SSE：`event: error` + `{"type":"error","error":{"code":40302,
    "accountAccess":{…}}}`。两种情况都要认，否则「被封」会表现成
    「200 空回」或「HTTP 500」，排查看不出根因。
    """
    data = payload
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return {}
    if not isinstance(data, dict):
        return {}
    for holder in (data, data.get("data"), data.get("error")):
        if isinstance(holder, dict) and isinstance(holder.get("accountAccess"),
                                                   dict):
            return dict(holder["accountAccess"])
    return {}


def _note_stream_error(chunk: dict, account_id: int,
                       stats: dict | None) -> None:
    """流内 `event: error` 可能是「账号受限」—— 认出来并上报哨兵。"""
    access = parse_account_access(chunk)
    if not access:
        return
    state = str(access.get("state") or "")
    if state in ("", "ACTIVE"):
        return
    until = str(access.get("restrictedUntil") or "")
    if stats is not None:
        stats["account_access"] = state
        stats["restricted_until"] = until
    logger.warning("LobsterAI 账号受限 state=%s until=%s acc=%s msg=%s",
                   state, until or "-", account_id,
                   str(access.get("message") or "")[:160])
    note_sentinel(account_id, "restricted", code=state,
                  detail=("%s until=%s" % (state, until))[:200])


def _count_delta(counters: dict, chunk: dict) -> None:
    """累加「这一帧产出了什么」：正文 / 思考链 / 工具调用 / 结束原因。

    ## 为什么要单独统计

    上游（`lobsterai-server`）偶发「思考完就 `finish_reason: stop`、零正文」
    —— 2026-12-14 实测：一轮 114k 上下文的请求 953ms 就结束，只吐了 50 token
    的 `reasoning_content`。客户端 `empty-stop-guard` 会把它判成
    `EMPTY_RESPONSE` 并自动重试，于是同一次对话出现两条记录：一条 0 token 正文、
    一条正常 —— **两条都真实计费**。

    日志里如果只有 `prompt/completion`，用户只会看到「怎么又扣了一次积分」。
    把这两个计数写进 `usage_logs.diagnostic_json`，就能一眼回答
    「这次是不是上游空回、客户端在重试」。
    """
    if not isinstance(chunk, dict):
        return
    for choice in chunk.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        if isinstance(delta, dict):
            if delta.get("content"):
                counters["text_chars"] += len(str(delta["content"]))
            if delta.get("reasoning_content"):
                counters["reasoning_chars"] += len(
                    str(delta["reasoning_content"]))
            if delta.get("tool_calls"):
                counters["tool_calls"] += len(delta["tool_calls"])
        if choice.get("finish_reason"):
            counters["finish_reason"] = str(choice["finish_reason"])


def _record_shape(stats: dict, counters: dict) -> None:
    """把统计结果挂到 `stats` 上（记账时原样写进 diagnostic）。"""
    if stats is None:
        return
    stats["text_chars"] = int(counters.get("text_chars") or 0)
    stats["reasoning_chars"] = int(counters.get("reasoning_chars") or 0)
    stats["tool_calls"] = int(counters.get("tool_calls") or 0)
    stats["finish_reason"] = str(counters.get("finish_reason") or "")


def aggregate_sse(token: str, identity: dict, body: dict, *,
                  account_id: int = 0, requested_model: str = "",
                  usage_out: dict | None = None,
                  stats: dict | None = None) -> dict:
    """非流式语义：把上游 SSE 聚合成一个 `chat.completion`。

    ## 为什么要自己做

    上游 `stream:false` 也回 SSE（见模块 docstring）。直接把 SSE 透出去，
    OpenAI SDK 会因为 `content-type` 不对而解析失败；而只取第一帧又会
    得到一个空回答（首帧的 `content` 是 `""`，内容在后面的 delta 里）。

    ## 聚合规则

    * `content` / `reasoning_content` 按出现顺序拼接（**不丢思考链**，
      有些客户端拿它显示「思考中」）；
    * `tool_calls` 按 `index` 合流（`id` + `function.name` 首帧给，`arguments`
      后续分片拼接）；
    * `usage` 取最后一个非空值（末帧才带完整 usage）；
    * `finish_reason` 取最后一个非空值。
    """
    payload = _force_stream(body)
    text = json.dumps(payload, ensure_ascii=False)
    query = urllib.parse.urlencode(_chat_query(identity))
    url = endpoints.proxy_url(endpoints.CHAT_PATH)
    if query:
        url += "?" + query
    trace_id, span_id = endpoints.new_trace()
    headers = endpoints.stream_headers(
        token, trace_id=trace_id, span_id=span_id,
        session_id=endpoints.session_id_of(identity),
        user_message=_user_text_of(body))
    started = time.perf_counter()
    response = _open_chat(url, headers, text, account_id)

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tools: dict[int, dict] = {}
    finish = ""
    usage: dict = {}
    chunk_id = ""
    created = 0
    model = str(body.get("model") or requested_model or "")
    first_at = None
    last_at = None
    try:
        for raw in response:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload_text = line[5:].strip()
            if not payload_text or payload_text == "[DONE]":
                continue
            try:
                chunk = json.loads(payload_text)
            except ValueError:
                continue
            if not isinstance(chunk, dict):
                continue
            # 流内错误帧：上游把拒绝塞在 200 的 SSE 里
            err = chunk.get("error")
            if isinstance(err, dict) and err:
                raise _classify(
                    int(chunk.get("status") or 400),
                    json.dumps(chunk, ensure_ascii=False))
            chunk_id = chunk_id or str(chunk.get("id") or "")
            created = created or int(chunk.get("created") or 0)
            model = str(chunk.get("model") or model)
            _merge_usage(usage, chunk)
            for choice in chunk.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if isinstance(delta, dict):
                    if delta.get("content"):
                        content_parts.append(str(delta["content"]))
                        now = time.perf_counter()
                        if first_at is None:
                            first_at = now
                            if stats is not None:
                                stats["ttfb_ms"] = int(
                                    (now - started) * 1000)
                        last_at = now
                    if delta.get("reasoning_content"):
                        reasoning_parts.append(
                            str(delta["reasoning_content"]))
                    for call in delta.get("tool_calls") or []:
                        if isinstance(call, dict):
                            _merge_tool(tools, call)
                if choice.get("finish_reason"):
                    finish = str(choice["finish_reason"])
    finally:
        try:
            response.close()
        except Exception:  # noqa: BLE001
            pass
        if stats is not None:
            stats.setdefault("ttfb_ms", 0)
            stats["total_ms"] = int(
                ((last_at or time.perf_counter()) - started) * 1000)
            _record_shape(stats, {
                "text_chars": sum(len(p) for p in content_parts),
                "reasoning_chars": sum(len(p) for p in reasoning_parts),
                "tool_calls": len(tools),
                "finish_reason": finish,
            })
        if usage_out is not None and usage:
            usage_out.update(usage)

    message: dict = {"role": "assistant",
                     "content": "".join(content_parts) or None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tools:
        message["tool_calls"] = [tools[index] for index in sorted(tools)]
    if finish in ("tool_calls", "function_call") and not tools:
        finish = "stop"
    return {
        "id": chunk_id or "chatcmpl-lobsterai",
        "object": "chat.completion",
        "created": created or int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish or "stop"}],
        "usage": usage or {},
    }


def _merge_tool(holder: dict, call: dict) -> None:
    index = int(call.get("index") or 0)
    slot = holder.setdefault(index, {
        "index": index, "id": "", "type": "function",
        "function": {"name": "", "arguments": ""}})
    if call.get("id"):
        slot["id"] = str(call["id"])
    if call.get("type"):
        slot["type"] = str(call["type"])
    function = call.get("function") or {}
    if isinstance(function, dict):
        if function.get("name"):
            slot["function"]["name"] = str(function["name"])
        if function.get("arguments"):
            slot["function"]["arguments"] += str(function["arguments"])
    if not slot["id"]:
        # 有些上游只给 index，没有 id —— 客户端按 id 分组，缺了会显示成
        # 一次「无名调用」。补一个确定的本地 id。
        slot["id"] = "call_lobsterai_%d" % index


def _has_content(chunk: dict) -> bool:
    """这一帧有没有「真的在出字」——TTFB 只认正文，思考链不算。"""
    for choice in chunk.get("choices") or []:
        delta = (choice or {}).get("delta") or {}
        if delta.get("content") or delta.get("reasoning_content"):
            return True
        if delta.get("tool_calls"):
            return True
    return False


def _merge_usage(holder, chunk: dict, *, target: dict | None = None) -> None:
    """从帧里抄 usage（不改帧内容）。

    OpenAI 的 usage 只在末帧出现；有的上游把它放在 `chunk.usage`，
    有的包在 `chunk.choices[].usage`。两处都认。0 不覆盖已知值。
    """
    sink = target if target is not None else holder
    if sink is None or not isinstance(chunk, dict):
        return
    candidates = []
    if isinstance(chunk.get("usage"), dict):
        candidates.append(chunk["usage"])
    for choice in chunk.get("choices") or []:
        if isinstance(choice, dict) and isinstance(choice.get("usage"), dict):
            candidates.append(choice["usage"])
    for usage in candidates:
        for key, value in usage.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            if value == 0 and sink.get(key):
                continue
            sink[key] = value


def _rewrite_model(chunk: dict, model: str) -> None:
    """把 `model` 换回用户请求的名字（客户端按它显示落点）。"""
    try:
        if isinstance(chunk.get("model"), str) and chunk["model"]:
            chunk["model"] = model
    except Exception:  # noqa: BLE001 - 改写失败不能打断流
        logger.debug("model 回显改写失败", exc_info=True)
