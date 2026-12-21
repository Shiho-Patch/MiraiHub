"""Loomy HTTP 客户端。

## 上游形态（实测 2026-10-28）

    GET  {base}/models
      → {"object":"list","data":[{id, reasoning_efforts, default..., }]}

    POST {base}/chat/completions
      → {"id","object":"chat.completion","model",
         "choices":[{"message":{"role","content","reasoning_content"},
                     "finish_reason"}],
         "usage":{"prompt_tokens","completion_tokens","total_tokens",
                  "points_consumed"}}

## 两个必须处理的点

1. **双 token 头 + traceparent** —— 缺 traceparent 会挂死到超时
2. `usage.points_consumed` 是计费字段，要带回给上层记账
3. `reasoning_content` 与 `content` 分开（思考内容不能拼进正文）
"""
from __future__ import annotations

import json
import time
import logging
import re
import threading
import urllib.error
import urllib.request

from . import endpoints

logger = logging.getLogger("admin.platform.loomy.client")
# 600s 是**帧间隔**上限（socket read timeout），不是总时长：
# 深度思考模型会在静默期"想 3~4 分钟"才吐第一帧（或 reasoning 帧间静默），
# 按 120s 掐就会把"上游正在正常工作"误判为网关超时（用户实测反馈）。
# 流式下只要上游还在出帧，这条就不会触发。
DEFAULT_TIMEOUT = 600.0

#: 哪些 kind 上报哨兵
SENTINEL_KINDS = frozenset({"auth", "quota_exceeded", "network",
                            "signature_invalid", "upstream_business"})

#: 上游业务码 -> 处置
#: `100002` 在客户端源码里归类为 AUTH_ERROR_CODES（认证失效）
BIZ_AUTH_CODES = frozenset({"020002", "100002"})
#: 成功码（Loomy 用六位零）
BIZ_OK_CODES = frozenset({"", "0", "200", "000000"})
#: 业务提示但不算故障（如「当前未切换到团队」）
BIZ_SOFT_CODES = frozenset({"100001"})
#: 账号被上游停用（2026-11-13 实测，13/21 个号都是这个）：
#: 凭证本身没过期、余额看着也够，但对话一律回
#: `{"code":"100003","desc":"账号已被停用"}`。这类号必须**禁用 + 长冷却**，
#: 否则每轮选号都会撞它一次。
BIZ_BANNED_CODES = frozenset({"100003"})

#: 上游频控 / 限并发（2026-11-30 实测）。
#:
#: `6004` = 「使用过于频繁，请稍后再试」。它以两种形态出现：
#:   · `HTTP 429` + `{"code":6004,...}` —— `_raise_http_error` 已经翻成
#:     `kind="rate_limit"`；
#:   · `HTTP 400` / `200` + 同样的 body —— 原来落到 `upstream_business`，
#:     `retryable()` 语义虽然也是「换号」，但**不会触发降并发**，
#:     于是网关继续按原并发撞，直到整号被上游降级（`/models` 只剩 spark）。
#: 这里按业务码统一认成 `rate_limit`。
BIZ_RATE_CODES = frozenset({"6004"})


def _is_rate_limit_message(text: str) -> bool:
    """消息里是否带「太频繁 / 限流」语义（中英文都认）。"""
    t = str(text or "").lower()
    if not t:
        return False
    for kw in ("too many requests", "rate limit", "rate_limit", "throttl"):
        if kw in t:
            return True
    for kw in ("使用过于频繁", "请求过于频繁", "过于频繁", "频率过高", "限流"):
        if kw in t:
            return True
    return False


class UpstreamError(Exception):
    def __init__(self, message: str, *, status: int = 0, code: str = "",
                 kind: str = "http_error", detail: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.kind = kind
        self.detail = detail

    def retryable(self) -> bool:
        """这次失败值不值得换号重试。

        ## 为什么 400 也要重试

        DashScope 在**瞬时状态**下会回 400 `invalid_request_error`，
        消息里自己就写着「请求有误，请重试；若多次出现请更新应用版本」：

            {"code":400,"type":"invalid_request_error",
             "metadata":{"provider_name":"alibaba-dashscope"}}

        同一请求体过几秒再发就成功（实测无法稳定复现）。原逻辑把 400
        当「参数错、重试无意义」，直接放弃并抛给客户端 —— 表现就是
        「同一个模型明明能用，偶尔整次请求直接 400 失败」。

        但要**排除真正由我校验错误的 400**（鉴权类 401/403 已单独分类）：
        这里只把「上游明确建议重试」的 400 视为可重试。

        ## 402 必须可重试

        402 = 这个号积分用光了，**换一个号就能成**。把它当「不可重试」
        会让一个空号毒死整个号池（详见 `_raise_http_error`）。
        冷却与换号由网关的 `note_failure(cool_seconds=600)` 负责。
        """
        if self.status in (402, 408, 429) or self.status >= 500:
            return True
        if self.status == 400:
            detail = str(self.detail or "")
            return ("请重试" in detail or "retry" in detail.lower()
                    or "try again" in detail.lower())
        return False

    def to_dict(self) -> dict:
        return {"message": self.message, "status": self.status,
                "code": self.code, "kind": self.kind,
                "detail": self.detail[:300]}


def note_sentinel(realm: str, account_id: int, kind: str, *,
                  code: str = "", status: int = 0, detail: str = "") -> None:
    """上报风控哨兵。**绝不抛异常**。"""
    if kind not in SENTINEL_KINDS:
        return
    try:
        from admin import sentinel

        sentinel.note_failure("loomy", int(account_id or 0), kind,
                              code=str(code or ""), status=int(status or 0),
                              detail=str(detail or "")[:200])
    except Exception:  # noqa: BLE001
        logger.debug("哨兵上报失败 kind=%s", kind, exc_info=True)


#: 最近一次请求的分段耗时（毫秒）。`_bill` 把它们分别记进 usage_logs，
#: 这样 TPS 才能按「纯解码耗时」算，而不是被首包等待稀释。
#:
#: ⚠️ **必须用 contextvars 按请求隔离**：原来用模块级全局变量，
#: 并发时后一个请求会覆盖前一个的时间，`_bill` 于是拿到别的时间戳，
#: `latency - ttfb` 变成几毫秒，TPS 算出 6 万~26 万这种荒谬值。
import contextvars as _ctxvars

LAST_TTFB_MS: "_ctxvars.ContextVar[int]" = _ctxvars.ContextVar(
    "loomy_ttfb_ms", default=0)
LAST_TOTAL_MS: "_ctxvars.ContextVar[int]" = _ctxvars.ContextVar(
    "loomy_total_ms", default=0)


def _upstream_message(payload: str) -> str:
    """从上游错误 body 里抠一句**能给人看**的话。

    上游的 402 长这样（实测账号 #194 的 `last_upstream_error`）：

        {"error":{"message":"积分余额不足，请获取积分后再试",
                  "type":"insufficient_quota","param":null}}

    以及 200 业务错误长这样：`{"code":"100002","desc":"..."}`。
    两种形状都要认，认不出就返回空串（调用方兜底自己的文案）。
    """
    text = str(payload or "").strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    err = data.get("error")
    if isinstance(err, dict):
        for key in ("message", "msg", "detail"):
            value = err.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:200]
    for key in ("desc", "message", "msg", "detail"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    return ""


def _raise_http_error(code: int, payload: str, realm: str,
                      account_id: int) -> None:
    """把 urllib 的 HTTPError 翻译成带**处置语义**的 UpstreamError。

    ## 为什么 402 单独拎出来

    `402 Payment Required` 在 Loomy 上就是「这个号的积分用光了」。
    原来它掉进 else 分支变成 `kind="http_error"`、`retryable()=False`：

      · 网关**立刻放弃**，不换下一个号；
      · 号也不进冷却，下一次选号仍然会选到它。

    而选号按 `last_used_at` 升序取最闲的号，那些「一次都没成功过」的空号
    `last_used_at` 永远是 NULL，永远排在最前面 —— 于是每次请求都选中同一个
    空号、每次都 402、每次都不换号。表现就是用户说的「一直 402，用不了」。

    所以 402 必须归到 `quota_exceeded`（可重试 + 冷却换号），
    并且把上游那句「积分余额不足」原样透出来，别吞成「请求失败」。
    """
    if code == 402:
        note_sentinel(realm, account_id, "quota_exceeded", code="402",
                      status=402, detail=payload)
        raise UpstreamError(_upstream_message(payload) or "账号积分不足（HTTP 402）",
                            status=402, code="402", kind="quota_exceeded",
                            detail=payload)
    kind = ("auth" if code in (401, 403)
            else "rate_limit" if code == 429
            else "upstream_error" if code >= 500 else "http_error")
    note_sentinel(realm, account_id, kind, code=str(code),
                  status=code, detail=payload)
    # **4xx 要把上游原话带出来**（2026-11-30 用户实报）：
    # 原来一律回「请求失败（HTTP 400）」，用户拿着它既不知道是上下文超长、
    # 参数不支持还是模型名错 —— 而上游其实给了话：
    #   {"error":{"message":"请求有误，请重试；若多次出现请更新应用版本",
    #             "metadata":{"provider_name":"volces-ark"}}}
    # 认不出上游话术时才退回通用文案。
    message = _upstream_message(payload) or ("请求失败（HTTP %d）" % code)
    raise UpstreamError(message, status=code,
                        code=str(code), kind=kind, detail=payload)


def _request(url: str, *, method: str = "GET", body: dict | None = None,
             token: str = "", timeout: float = DEFAULT_TIMEOUT,
             account_id: int = 0, realm: str = "",
             headers: dict | None = None) -> dict:
    """通用请求。

    `headers` 显式给出时**完全覆盖**默认鉴权头 ——
    积分接口只要 `token` 一个头，不能混入 chat 那套双头。
    """
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=data, method=method.upper())
    effective = headers if headers is not None else endpoints.auth_headers(token)
    for key, value in effective.items():
        req.add_header(str(key), str(value))
    if data:
        req.add_header("Content-Type", "application/json")

    start_at = time.perf_counter()
    first_byte_at = None
    try:
        from admin.upstream_http import urllib_opener
        with urllib_opener().open(req, timeout=timeout) as resp:
            # `urlopen` 返回时**响应头已经到了**，这一步的时间就是可测的
            # 首字节时间（TTFT 的近似值）。之后 `read()` 才是真正的等待
            # 传输/生成，两者相减就是**纯解码耗时** —— 有它才能算出
            # 与 DeepSeek Harness 同口径的 TPS（参考 `bench_router`）。
            first_byte_at = time.perf_counter()
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        payload = ""
        try:
            payload = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        _raise_http_error(exc.code, payload, realm, account_id)
    except Exception as exc:  # noqa: BLE001
        note_sentinel(realm, account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败", status=0, kind="network",
                            detail=str(exc)[:200]) from exc

    # 分段耗时写进 contextvar（按请求/协程隔离，并发安全）
    if first_byte_at is not None:
        LAST_TTFB_MS.set(int((first_byte_at - start_at) * 1000))
        LAST_TOTAL_MS.set(int((time.perf_counter() - start_at) * 1000))

    if not text.strip():
        return {}

    try:
        data = json.loads(text)
    except ValueError as exc:
        raise UpstreamError("返回非 JSON", status=0, kind="bad_response",
                            detail=text[:200]) from exc
    if not isinstance(data, dict):
        return {"data": data}

    # 业务码检查：Loomy 的失败也可能是 HTTP 200 + code
    #
    # ⚠️ 成功码是 **`000000`**（六位零），不是 `0` / `200`。
    # 漏了它会把「成功」当失败，抛出的错误信息就是「成功」两字。
    code = str(data.get("code") or "")
    if code and code not in BIZ_OK_CODES:
        message = str(data.get("desc") or data.get("message") or "上游业务错误")
        # `100001` 这类是业务提示（如「当前未切换到团队」），不算故障
        if code in BIZ_SOFT_CODES:
            return data
        # ---- 额度耗尽也可能以 HTTP 200 + 业务码的形态出现（2026-11-07）----
        # 此前一律 upstream_business/auth → retryable()=False → 网关直接
        # break 抛给客户端，不换下一个号（用户主诉「老是撞到没额度的号
        # 直接打断」）。识别出额度语义就按 quota_exceeded/402 走：
        # 冷却 600s + 余额归零 + 换号重试。
        blob = json.dumps(data, ensure_ascii=False)
        if _is_quota_message(message) or _is_quota_message(blob):
            note_sentinel(realm, account_id, "quota_exceeded", code=code,
                          status=402, detail=message)
            raise UpstreamError(message or "该账号积分已用尽",
                                status=402, code=str(code), kind="quota_exceeded",
                                detail=blob[:400])
        if code in BIZ_RATE_CODES or _is_rate_limit_message(message):
            # 限并发：按 `rate_limit` 走，让网关降该号并发 + 短冷却
            # （见 `services/throttle`）。归到 `upstream_business` 的话
            # `retryable()` 虽然也是换号，但不会退让，会被越撞越狠。
            note_sentinel(realm, account_id, "rate_limit", code=code,
                          status=429, detail=message)
            raise UpstreamError(message or "请求过于频繁",
                                status=429, code=str(code), kind="rate_limit",
                                detail=blob[:400])
        kind = "auth" if code in BIZ_AUTH_CODES else "upstream_business"
        note_sentinel(realm, account_id, kind, code=code, status=200,
                      detail=message)
        raise UpstreamError(message, status=200, code=code, kind=kind,
                            detail=json.dumps(data, ensure_ascii=False)[:300])
    return data


def _biz_error(payload: str) -> UpstreamError | None:
    """流式响应头是 `application/json` 时，把业务错误体翻成 UpstreamError。

    ## 为什么必须有这一步（2026-11-13 线上「对话发不出去」的直接根因）

    Loomy 的 `/chat/completions` 在**账号被停用**时不回 SSE，而是回
    `200 application/json`：

        {"code":"100003","desc":"账号已被停用","trace_id":"…","data":{}}

    `chat_stream` 只按 `data:` 行解析 SSE —— 这一整行 JSON 既不以 `data:`
    开头也没有 `choices`，于是被**静默丢弃**，生成器直接结束。上层看到的是
    「流正常结束了但一帧都没有」，客户端只能报
    `Stream ended without finish_reason`，用户侧就是「对话发不出去」，
    而且面板上这条请求还记成成功（0 token）。

    这里把它识别出来，交给调用方走「换号 + 冷却」的既有路径。
    """
    text = str(payload or "").strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    code = str(data.get("code") or "")
    if not code or code in BIZ_OK_CODES or code in BIZ_SOFT_CODES:
        return None
    message = str(data.get("desc") or data.get("message") or "上游业务错误")
    blob = json.dumps(data, ensure_ascii=False)[:400]
    if code in BIZ_BANNED_CODES:
        return UpstreamError(message or "账号已被停用", status=403,
                             code=code, kind="auth", detail=blob)
    if code in BIZ_AUTH_CODES:
        return UpstreamError(message, status=401, code=code,
                             kind="auth", detail=blob)
    if _is_quota_message(message) or _is_quota_message(blob):
        return UpstreamError(message or "该账号积分已用尽", status=402,
                             code=code, kind="quota_exceeded", detail=blob)
    if code in BIZ_RATE_CODES or _is_rate_limit_message(message):
        return UpstreamError(message or "请求过于频繁", status=429,
                             code=code, kind="rate_limit", detail=blob)
    return UpstreamError(message, status=502, code=code,
                         kind="upstream_business", detail=blob)


def _is_quota_message(text: str) -> bool:
    """消息里是否带「积分/额度用尽」语义（中英文都认）。"""
    t = str(text or "").lower()
    if not t:
        return False
    if ("insufficient" in t and "quota" in t) or "quota_exceeded" in t:
        return True
    for kw in ("积分不足", "余额不足", "积分已用", "额度已用", "额度用尽",
               "积分用尽", "积分余额不足"):
        if kw in t:
            return True
    return False


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------
#: 显示名末尾的倍率：` x0.5`
_NAME_SUFFIX_MULT_RE = re.compile(r"\s+[xX](\d+(?:\.\d+)?)\s*$")
#: 末尾括号（半角或全角）
_NAME_PAREN_RE = re.compile(r"^(.*?)\s*(?:[（(]([^（）()]*)[）)])\s*$")
#: 括号里恰好是 `x0.5`
_PAREN_MULT_RE = re.compile(r"^[xX](\d+(?:\.\d+)?)$")


def _split_display_multiplier(value: str) -> tuple[str, str]:
    """从显示名拆出 `(纯名称, 倍率)`。

    照抄客户端 `splitModelDisplayName` 的逻辑（`app.asar` 实测）：

        "DeepSeek V4.1 Flash(x2.0)"        -> ("DeepSeek V4.1 Flash", "2.0")
        "MiniMax M3 （x4.0）"               -> ("MiniMax M3", "4.0")
        "Spark-X2.6 正式版(限时免费)(x0.0)"  -> ("Spark-X2.6 正式版", "0.0")
        "Kimi k2.6 x6.5"                   -> ("Kimi k2.6", "6.5")

    注意两种情况：
      * 全角括号 `（）` 与半角 `()` 混用
      * 两层后缀：徽标 + 倍率，如 `(限时免费)(x0.0)`
    """
    original = str(value or "").strip()
    if not original:
        return "", ""
    name = original
    multiplier = ""
    for _ in range(2):
        match = _NAME_SUFFIX_MULT_RE.search(name)
        if match:
            multiplier = match.group(1)
            name = name[:match.start()].strip()
            continue
        parent = _NAME_PAREN_RE.match(name)
        if not parent:
            break
        next_name = (parent.group(1) or "").strip()
        next_badge = (parent.group(2) or "").strip()
        if not next_name or not next_badge:
            break
        name = next_name
        mult_match = _PAREN_MULT_RE.match(next_badge)
        if mult_match:
            multiplier = mult_match.group(1)
    return (name or original), multiplier



#: 图像模型（不走 `/chat/completions`，对它们发对话会 404）
IMAGE_MODEL_MARKERS = ("image", "seedream", "hy-image", "draw", "vision-gen")


def _is_chat_model(model_id: str, item: dict) -> bool:
    """该模型能否用于 `/chat/completions`。

    判据（实测）：
      * 有 `reasoning_efforts` → 文本模型
      * 名字含 image/seedream → 图像模型，不走 chat
    """
    lowered = model_id.lower()
    if any(marker in lowered for marker in IMAGE_MODEL_MARKERS):
        return False
    efforts = item.get("reasoning_efforts")
    if isinstance(efforts, list) and efforts:
        return True
    # 没有 efforts 但有 max_tokens 之类也当文本模型
    return bool(item.get("context_length") or item.get("max_tokens"))


def fetch_models(token: str, realm: str = "cn",
                 account_id: int = 0, *, chat_only: bool = True) -> list[dict]:
    """模型清单 → OpenAI `/v1/models` 形状。

    `chat_only=True` 时**只返回能走 /chat/completions 的模型** ——
    图像模型（`Hy-Image-*` / `doubao-seedream-*` / `qwen-image-*`）
    对对话端点会返回 404，暴露给客户端只会让用户选到必然失败的模型。
    """
    data = _request(endpoints.base_of(realm) + endpoints.MODELS_PATH,
                    token=token, account_id=account_id, realm=realm)
    items = data.get("data") or data.get("models") or []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or item.get("name") or "")
        if not model_id:
            continue
        if chat_only and not _is_chat_model(model_id, item):
            continue
        # ★ 上游的 `name` 里带倍率：`"DeepSeek V4.1 Flash(x2.0)"`。
        # 不能覆盖成 model_id —— 那会把倍率信息丢掉（实测踩过：
        # 因此误判成「Loomy 没有倍率概念」）。
        display_name = str(item.get("displayName")
                           or item.get("display_name")
                           or item.get("name")
                           or model_id)
        clean_name, multiplier_text = _split_display_multiplier(display_name)
        out.append({
            "id": model_id,
            "object": "model",
            "created": 0,
            "owned_by": "loomy",
            # 保留上游原名（含倍率后缀），前端/同步层都能看到
            "name": display_name,
            "x_loomy": {
                "display_name": display_name,
                "clean_name": clean_name,
                # "2.0" / "0.0" / "" —— 给同步层直接用
                "multiplier": multiplier_text,
                "reasoning_efforts": item.get("reasoning_efforts") or [],
                "default_reasoning_effort": item.get("default_reasoning_effort"),
                # 能力字段：`describe_model` 靠这些拼描述
                "context_length": item.get("context_length"),
                "max_output_tokens": item.get("max_output_tokens"),
                "capabilities": item.get("capabilities") or {},
                "type": item.get("type") or "",
                "is_default_model": bool(item.get("is_default_model")),
            },
        })
    return out


#: 实测「思考链会吃满 max_tokens 且正文为空」的模型。
#:
#: `/no_think` 前缀 + `enable_thinking=false` 对它们**都无效**
#: （实测 spark-x2.6 仍然 finish=length + content=''）。
#: 所以：默认不把它们作为首选（选号时靠后），并给调用方一个明确标记。
THINKING_HUNGRY = frozenset({"spark-x2.6", "spark-x", "auto"})


def is_thinking_hungry(model_id: str) -> bool:
    return model_id in THINKING_HUNGRY


def _chat_session_id(account_id: int, body: dict) -> str:
    """按「账号 + 对话」派生的稳定 `ChatId`（见 `pool.stable_session_id`）。

    同账号同对话恒定 → 上游前缀缓存能命中；换号必换 id → 一个会话不会
    跨号乱串；客户端没给会话标识时用首条 user 文本派生（同一段对话恒定），
    连消息都没有才退化成「每账号一个固定会话」。**任何一层都不是随机值。**
    """
    try:
        from admin import pool

        return pool.stable_session_id("loomy", account_id, body,
                                      prefix="gwchat-", size=16)
    except Exception:  # noqa: BLE001 - 派生失败退回每请求随机，不能挡住调用
        return ""


def chat_completions(token: str, realm: str, body: dict, *,
                     account_id: int = 0, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """对话（非流式）。走 `chat_headers`（含归因头）。"""
    return _request(endpoints.base_of(realm) + endpoints.CHAT_PATH,
                    method="POST", body=body, token=token,
                    timeout=timeout, account_id=account_id, realm=realm,
                    headers=endpoints.chat_headers(
                        token, session_id=_chat_session_id(account_id, body)))


class _OwnedChatStream:
    """Own the opened response even before the parsing generator starts.

    Serialize next/close: closing waits for a blocking read to finish or time
    out, rather than closing an executing generator from a different thread.
    This iterator does not provide an asynchronous transport-abort operation.
    """

    def __init__(self, source, close_response):
        self._source = source
        self._close_response = close_response
        self._lock = threading.RLock()
        self._closed = False

    def __iter__(self):
        return self

    def __next__(self):
        with self._lock:
            if self._closed:
                raise StopIteration
            try:
                return next(self._source)
            except BaseException as original:
                try:
                    self.close()
                except BaseException as cleanup:
                    raise original from cleanup
                raise

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._source.close()
            finally:
                self._close_response()


def _guarded(lines, realm: str, account_id: int):
    """把「读流期间的传输层异常」翻译成 `UpstreamError(kind="network")`。

    ## 为什么必须翻译（2026-12-19 线上：Loomy 平台堵塞）

    上游堵塞时最典型的死法是**读到一半连接被重置 / 读超时**，抛的是
    `IncompleteRead` / `ConnectionResetError` / `socket.timeout` 这类原生异常：

      * 它们不是 `UpstreamError`，网关的重试分支（`BACKOFF_KINDS`）认不出来，
        于是既不按「平台侧故障」退避，也不记哨兵；
      * 更糟的是在**已经提交过字节**之后抛出来 —— 它会一路穿到 ASGI 层，
        响应体迭代器中断，客户端只看到 `Stream ended without finish_reason`
        并自行重试，又撞上同一波堵塞，形成「一直重试」。

    翻译之后：建连阶段能走既有的「退避 + 换号」，流中阶段也能被
    `gateway._sse_from_chunks` / `gateway._StreamLease.read` 收成终止帧
    （见 gateway 里同名注释）。
    """
    try:
        for line in lines:
            yield line
    except UpstreamError:
        raise
    except Exception as exc:  # noqa: BLE001 - 传输层什么都可能抛
        detail = "%s: %s" % (type(exc).__name__, str(exc)[:180])
        note_sentinel(realm, account_id, "network", detail=detail)
        raise UpstreamError("上游流中断（连接被重置或读超时）", status=0,
                            kind="network", detail=detail) from exc


def chat_stream(token: str, realm: str, body: dict, *,
                account_id: int = 0, timeout: float = DEFAULT_TIMEOUT,
                stats: dict | None = None):
    """对话（**真流式**）：逐行产出上游 SSE 的原始 `data:` 负载（dict）。

    ## 为什么必须有这个函数

    原来 Loomy 走 `_request` → `resp.read()`，那是**一次性读完整个响应**。
    上游明明支持 SSE（`stream: true` 返回 `text/event-stream`，实测首帧
    1.6 秒就到），我们却等它全部生成完才把内容吐给客户端 ——
    看到的是「先干等几十秒，然后一大坨文字瞬间出现」，
    并且 `TTFT` 被记成「全部生成完的时间」，TPS 也完全算不出来。

    这里保持流式：上游来一帧就解析一帧、yield 一帧。网关上层据此
    边转边发，客户端才能像直连一样看到逐字输出。

    产出的是**上游原始 chunk**（已经 `json.loads` 过），不做协议转换 ——
    转换交给 `gateway._sse_from_chunks`，职责分离。
    """
    url = endpoints.base_of(realm) + endpoints.CHAT_PATH
    data = json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    # 归因头（ChatId/MsgId/TurnId/X-Loomy-Request-Purpose）与鉴权头一起带 ——
    # 官方客户端每个模型请求都注入，缺了上游计费归因失败
    for key, value in endpoints.chat_headers(
            token, session_id=_chat_session_id(account_id, body)).items():
        req.add_header(str(key), str(value))
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "text/event-stream")

    start_at = time.perf_counter()
    first_byte_at = None
    try:
        from admin.upstream_http import urllib_opener
        resp = urllib_opener().open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        payload = ""
        try:
            payload = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                exc.close()
            except Exception:  # noqa: BLE001 - keep the original HTTP classification
                pass
        _raise_http_error(exc.code, payload, realm, account_id)
    except Exception as exc:  # noqa: BLE001
        note_sentinel(realm, account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败", status=0, kind="network",
                            detail=str(exc)[:200]) from exc

    response_closed = False

    def close_response():
        nonlocal response_closed
        if response_closed:
            return
        response_closed = True
        try:
            resp.close()
        except Exception:  # noqa: BLE001 - cleanup must not replace a read failure
            pass

    def gen():
        first_at = None       # 首个 chunk（含 reasoning）到达
        first_content_at = None   # **首个正文**到达（TTFT 的准确定义）
        last_content_at = None    # **最后一个正文**到达（解码段终点）
        last_at = None
        saw_chunk = False
        try:
            # ① 先看响应头：不是 SSE 就说明上游回的是业务错误体
            #    （`账号已被停用` / 额度不足 / 鉴权失效），见 `_biz_error`。
            ctype = str(resp.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype:
                payload = ""
                try:
                    payload = resp.read().decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    pass
                error = _biz_error(payload)
                if error is not None:
                    note_sentinel(realm, account_id, error.kind,
                                  code=error.code, status=error.status,
                                  detail=error.detail)
                    raise error
                if not payload.strip():
                    raise UpstreamError("上游返回空响应", status=0,
                                        kind="bad_response",
                                        detail="content-type=%s" % ctype)
                # 认不出来的 JSON：交给下面按 SSE 行解析（有些网关会混着发）
            for raw_line in _guarded(resp, realm, account_id):
                line = raw_line.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if line.startswith("event:"):
                    continue
                if not line.startswith("data:"):
                    # ② 流里也可能夹着**整段 JSON 错误体**（不是 `data:` 前缀）。
                    #    以前这里直接 continue，错误被静默吞掉 ——
                    #    客户端只看到「流结束了但没有 finish_reason」。
                    error = _biz_error(line)
                    if error is not None:
                        note_sentinel(realm, account_id, error.kind,
                                      code=error.code, status=error.status,
                                      detail=error.detail)
                        raise error
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                now = time.perf_counter()
                if first_at is None:
                    first_at = now
                last_at = now
                # **思考链也算出字**（2026-11-04 修正）。
                #
                # 原来的口径是「只认正文」，理由是「DSH 的 ttft 到第一个正文
                # token 才截止」。但 DeepSeek-V4.1 这类模型会先流式思考 5~10 秒、
                # 正文在最后 100~300ms 才一次性吐完，于是：
                #     ttfb 9.33s / latency 9.49s -> 解码段 160ms
                #     -> bench_router 判「量不出来」-> TPS 永远缺失
                # 而前端明明是一路在出字的（思考块），用户也会觉得"早开始了"。
                #
                # 口径改成「首个 token（含 reasoning）」：
                #   · TTFT = 用户看到第一个字的时刻，对思考模型才诚实；
                #   · 解码段与 completion_tokens（含 reasoning_tokens）同口径，
                #     TPS 才算得出来。
                _has_text = False
                for _c in (chunk.get("choices") or []):
                    if not isinstance(_c, dict):
                        continue
                    _d = _c.get("delta") or {}
                    if (_d.get("content") or _d.get("tool_calls")
                            or _d.get("reasoning_content")
                            or _d.get("reasoning")):
                        _has_text = True
                        break
                if _has_text:
                    if first_content_at is None:
                        first_content_at = now
                    last_content_at = now
                saw_chunk = True
                yield chunk
            # ③ 一帧都没拿到就结束：必须报错，不能静默收流。
            #    否则上层发出 usage 汇总帧 + [DONE]，客户端渲染成
            #    「Stream ended without finish_reason」而看不出真正原因。
            if not saw_chunk:
                raise UpstreamError("上游未返回任何数据帧",
                                    status=0, kind="bad_response",
                                    detail="content-type=%s, chunks=0" % ctype)
        finally:
            close_response()
            # 分段耗时写 contextvar（并发安全）。
            # `LAST_TTFB_MS` = **首个正文字**到达（TTFT）
            # `LAST_TOTAL_MS` = **最后一个正文字**到达（解码段终点）
            # 两者相减才是纯解码耗时；用首帧/末帧会把思考链算进解码段。
            _ttft_at = first_content_at or first_at
            _end_at = last_content_at or last_at
            _ttft = (int((_ttft_at - start_at) * 1000)
                     if _ttft_at is not None else 0)
            _end = (int((_end_at - start_at) * 1000)
                    if _end_at is not None else 0)
            if _ttft_at is not None:
                LAST_TTFB_MS.set(_ttft)
            if _end_at is not None:
                LAST_TOTAL_MS.set(_end)
            # **同时写进调用方传进来的 dict**：`_bill` 在另一个协程里跑，
            # contextvar 拿不到这里的值（`ttfb == latency` 就是这么来的）。
            # 显式传值最可靠。
            if isinstance(stats, dict):
                stats["ttfb_ms"] = _ttft
                stats["total_ms"] = _end

    return _OwnedChatStream(gen(), close_response)


def fetch_points_balance(token: str, realm: str = "cn",
                         account_id: int = 0) -> dict:
    """积分余额（**真实可用余额在这里**）。

    ## 关键：走 chat 的同一个 base，但路径与鉴权都不同

        GET {base}/points/balance
        headers: {"token": <session>}          ← 不是 Authorization: Bearer

    返回（实测）：
        {"code":"000000","data":{
           "balance": 5500,          # 基础余额
           "dailyBalance": 4960,     # 当日额度（每日重置）
           "availableBalance": 10460 # ★ 可用总额 = 两者之和
        }}

    `availableBalance` 才是看到的「余额」，不能只看 `balance`。
    """
    url = endpoints.base_of(realm) + endpoints.POINTS_BALANCE_PATH
    data = _request(url, token="", timeout=30.0,
                    account_id=account_id, realm=realm,
                    headers=endpoints.points_headers(token))
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    balance = int(payload.get("balance") or 0)
    daily = int(payload.get("dailyBalance") or 0)
    available = int(payload.get("availableBalance") or (balance + daily))
    return {"balance": balance, "daily_balance": daily,
            "available": available, "unit": "points",
            "raw": payload}


def first_login(token: str, realm: str = "cn",
                account_id: int = 0) -> dict:
    """每日签到：领取当日赠送额度（5000 积分）。

    实测：`POST /points/first-login`，鉴权只要 `token` 头。

    响应：
        {"code":"000000","data":{
           "alreadyProcessed": true,      # 今天已领过（幂等，不是错误）
           "currentBalance": 10500,       # 可用总额
           "permanentBalance": 5500,      # 长期积分（不清零）
           "dailyBalance": 5000,          # 当日额度（每天重置）
           "dailyQuota": 5000,            # 当日上限
           "dailyConsumed": 0,
           "dailyCycleDate": "2026-10-29"
        }}

    ## 为什么定时任务每天调一次就够

    这个接口**幂等**：当天第一次调用触发发放，之后返回
    `alreadyProcessed: true`。不需要先判断「今天领过没」。

    ## 消耗顺序

    活动/兑换码积分**优先**消耗，然后才是普通长期积分。
    所以 `permanentBalance` 不会因每日刷新而清零。
    """
    url = endpoints.base_of(realm) + endpoints.POINTS_FIRST_LOGIN_PATH
    return _request(url, method="POST", body={}, token="",
                    timeout=30.0, account_id=account_id, realm=realm,
                    headers=endpoints.points_headers(token))


def fetch_onboarding(token: str, realm: str = "cn",
                     account_id: int = 0) -> dict:
    """新手任务进度（8 个一次性任务，合计 10000 积分）。

        GET {base}/onboarding/tasks
        headers: {"token": <session>}
    返回（实测 2026-11-09）：
        {"tasks": {"first_message": true, "pick_skill": false, ...},
         "earned": 500, "total": 10000}

    ⚠️ 客户端默认走 **mock 后端**（只写本地 json，不发请求），
    所以"客户端显示已获得 500"与"服务端记了账"是两件事 —— 必须调这个接口才知道真相。
    """
    url = endpoints.base_of(realm) + endpoints.ONBOARDING_TASKS_PATH
    data = _request(url, token="", timeout=25.0,
                    account_id=account_id, realm=realm,
                    headers=endpoints.points_headers(token))
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    tasks = payload.get("tasks") if isinstance(payload.get("tasks"), dict) else {}
    # 以本地注册表为准补齐缺失 key（服务端新增/删减 key 时前端不会崩）
    normalized = {key: tasks.get(key) is True for key in endpoints.ONBOARDING_TASKS}
    earned = int(payload.get("earned") or 0)
    return {
        "tasks": normalized,
        "earned": earned,
        "total": int(payload.get("total") or sum(endpoints.ONBOARDING_TASKS.values())),
        "pending": [key for key, done in normalized.items() if not done],
        "raw": payload,
    }


def complete_onboarding(token: str, realm: str, key: str, *,
                        account_id: int = 0) -> dict:
    """完成一个新手任务并领积分。

        POST {base}/onboarding/tasks/complete   body {"key": "<task>"}
    返回（实测）：
        {"alreadyCompleted": false, "balance": 1500}

    `alreadyCompleted: true` 是**幂等**结果（重复调用不重复加分），不是错误。
    key 必须是 `endpoints.ONBOARDING_TASKS` 里的 8 个之一：服务端对空/未知 key
    回 `100001`（不是 0 分，而是直接拒绝）。
    """
    if key not in endpoints.ONBOARDING_TASKS:
        raise UpstreamError("bad_task_key", "未知的新手任务 key：%s" % key, 400,
                            kind="invalid_request")
    url = endpoints.base_of(realm) + endpoints.ONBOARDING_COMPLETE_PATH
    data = _request(url, method="POST", body={"key": key}, token="",
                    timeout=25.0, account_id=account_id, realm=realm,
                    headers=endpoints.points_headers(token))
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    return {"key": key,
            "already": payload.get("alreadyCompleted") is True,
            "balance": int(payload.get("balance") or 0),
            "points": int(endpoints.ONBOARDING_TASKS.get(key) or 0),
            "raw": payload}


def fetch_activation(token: str, realm: str = "cn",
                     account_id: int = 0) -> dict:
    """查邀请码绑定状态（客户端 `checkActivation`）。

        GET {base}/points/activation   headers: {"token": ...}
    """
    url = endpoints.base_of(realm) + endpoints.POINTS_ACTIVATION_PATH
    data = _request(url, token="", timeout=25.0, account_id=account_id,
                    realm=realm, headers=endpoints.points_headers(token))
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    return {"raw": payload, **{k: payload.get(k) for k in payload}}


def bind_invite_code(token: str, realm: str, code: str, *,
                     device_id: str = "", account_id: int = 0) -> dict:
    """绑定邀请码（客户端 `bindInviteCode`）。

        POST {base}/points/activation   body {"inviteCode": "...", "deviceId": "..."}
    """
    code = str(code or "").strip()
    if not code:
        raise UpstreamError("bad_invite_code", "邀请码不能为空", 400,
                            kind="invalid_request")
    body: dict = {"inviteCode": code}
    if device_id:
        body["deviceId"] = device_id
    url = endpoints.base_of(realm) + endpoints.POINTS_ACTIVATION_PATH
    data = _request(url, method="POST", body=body, token="", timeout=25.0,
                    account_id=account_id, realm=realm,
                    headers=endpoints.points_headers(token))
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    return {"code": code, "raw": payload}


def redeem_code(token: str, realm: str, code: str, *,
                account_id: int = 0) -> dict:
    """兑换码换积分（客户端 `redeemRedemptionCode`）。

        POST {base}/points/redemption-codes/redeem   body {"code": "..."}

    返回里通常带 `currentBalance` / 本次到账积分数（字段名不固定，原样透出）。
    """
    code = str(code or "").strip()
    if not code:
        raise UpstreamError("bad_redeem_code", "兑换码不能为空", 400,
                            kind="invalid_request")
    url = endpoints.base_of(realm) + endpoints.POINTS_REDEEM_PATH
    data = _request(url, method="POST", body={"code": code}, token="",
                    timeout=25.0, account_id=account_id, realm=realm,
                    headers=endpoints.points_headers(token))
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    return {"code": code, "raw": payload}


def fetch_invitation_codes(token: str, realm: str = "cn",
                           account_id: int = 0) -> dict:
    """查这个账号**自己**的邀请码（客户端 `queryInvitationCodes`）。"""
    url = endpoints.base_of(realm) + endpoints.POINTS_INVITATION_CODES_PATH
    data = _request(url, token="", timeout=25.0, account_id=account_id,
                    realm=realm, headers=endpoints.points_headers(token))
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    return {"raw": payload}


def fetch_points_records(token: str, realm: str = "cn", *, page: int = 1,
                         page_size: int = 20, account_id: int = 0) -> dict:
    """积分流水（按页）。"""
    url = "%s%s?pageNo=%d&pageSize=%d" % (
        endpoints.base_of(realm), endpoints.POINTS_RECORDS_PATH,
        max(1, int(page)), max(1, min(int(page_size), 100)))
    data = _request(url, token="", timeout=30.0,
                    account_id=account_id, realm=realm,
                    headers=endpoints.points_headers(token))
    return data.get("data") if isinstance(data.get("data"), dict) else {}


def fetch_quota(token: str, realm: str = "cn", account_id: int = 0) -> dict:
    """额度。

    Loomy 没有独立的额度接口 —— 计费信息在每轮对话的
    `usage.points_consumed` 里。所以这里的「额度」由本网关账本累计，
    上游只提供一个「是否能调通」的探针。

    返回 `{"reachable": bool, "models": n}`。
    """
    models = fetch_models(token, realm, account_id)
    return {"reachable": True, "models": len(models),
            "unit": "points", "note": "Loomy 无独立额度接口，计费见每轮 points_consumed"}


def refresh_token(refresh: str, realm: str = "cn") -> dict:
    """Loomy **没有 refresh 机制**（`/session/refresh` 是 404）。

    显式抛错，让上层走「请重新登录」。
    """
    raise UpstreamError(
        "Loomy 无 token 续期机制，session 失效需在客户端重新登录",
        status=401, kind="auth")
