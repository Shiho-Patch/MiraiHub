"""千问办公协议层：请求体信封 / 模型别名 / 响应信封剥离 / 下游帧。

## 上游要什么（recon §5）

上游不收裸的 `{model, messages}`，而是一个带**会话、记录、业务块**的固定
信封（`build_body`）。三个下游协议都先归一成「消息序列 + 参数」再套信封。

## 四条硬约束（每条都踩过）

1. `business` 对象**必须带** —— 缺了不管签名对不对都回 `503 Model catalog
   unavailable`，这个错误信息完全不提 business，排障时只能靠猜。
2. `system` **必须留在 `messages` 里** —— 上游只认 messages 里的 system 角色，
   顶层 `system` 是兼容位、不读。摘出去 = 系统提示词整段丢失。
   （这点和 Qoder 相反：Qoder 是把 system 合进 user 消息的。）
3. `tools` 只留 `{type:"function", ...}` —— 混进 `namespace` / `web_search`
   是**整轮 400**，不是丢弃该工具。
4. `parameters.max_tokens` 上游接受 `[1, 131072]`，131073 起 400；但网关侧下限
   取 16384（recon §7.3 实测：压低上限会撞 `length` 断在工具参数中间）。

## 响应是三层（recon §6）

    SSE 行 data: {"body":"<内层串>","statusCodeValue":200}
      └── 剥 1~6 层 body 信封（body 可能是对象，也可能是字符串）
            └── 标准 OpenAI chunk

上游**不发** `data: [DONE]`，用 `event:finish` + 统计帧收尾 → 必须自己补结束帧，
否则客户端一直等结束标记（表现为「流挂住」）。
"""
from __future__ import annotations

import json
import re
import time
import uuid

# ---------------------------------------------------------------------------
# 上游常量（recon §5.1）
# ---------------------------------------------------------------------------
#: `chat_task`：千问办公的自由输入任务（Qoder 是 `common`）
CHAT_TASK = "FREE_INPUT"
#: `session_type`
SESSION_TYPE = "qoder_work"
#: `agent_id` / `task_id`
AGENT_ID = "agent_common"
TASK_ID = "common"
#: 上游声明的输入上限（recon §5.2：实测 1,022,745 token 通过，1262K 起 502）
MAX_INPUT_TOKENS = 1024000
#: 输出上限的**上游**硬边界
MAX_OUTPUT_TOKENS = 131072
#: 网关侧的**下限**：低于它会撞 `length` 断在工具参数中间（别用 32768）
MIN_OUTPUT_TOKENS = 16384
#: 不指定模型时的默认档位
DEFAULT_MODEL_KEY = "pro"
#: 信封剥壳上限（防上游返回自嵌套结构时死循环）
MAX_UNWRAP = 6

#: 默认放开推理位（上游对这个字段不敏感，实测仅噪声级差异）
DEFAULT_REASONING = True
#: 上游只认这四个 `reasoning_effort`
VALID_EFFORTS = ("low", "medium", "high", "xhigh")

# ---------------------------------------------------------------------------
# 模型表（recon §7.1 / §7.2）
# ---------------------------------------------------------------------------
#: 对外名 → 上游档位键。**单跳映射**（不做链式解析）：表里有就映射，
#: 没有就原样透传 —— 上游键本身也是合法请求名。
MODEL_ALIASES = {
    "auto": "pro",
    "qwork-advanced": "pro",
    "qwork-auto": "pro",
    "qwenwork-advanced": "pro",
    "qwenwork-standard": "flash",
    "qwenwork-lite": "lite",
    "qwenwork-ultimate": "flagship",
    "qwen3.8-max": "qwen3.8-max-preview",
    # 旧键：目录里没有但实测 200（recon §7.2），不做二次解析
    "qwen3.8": "qwork-advanced",
    "qwen3.8max": "qwork-advanced",
    "qwen3.6-plus": "q35model_preview",
    "deepseek-v4.1-flash": "deepseek-flash",
    "deepseek-v4-flash": "deepseek-flash",
    "qwen4-max-preview": "qwen4-max",
}

#: 静态兜底档位（目录接口失败时至少这些键还能发）。
#: `lite` / `flagship` 是隐藏档：目录不返但实测 200。
FALLBACK_MODELS = (
    "pro", "flash", "qwen3.8-max-preview", "lite", "flagship",
    "deepseek-flash", "deepseek-v4-pro", "glm-5.3", "glm-5.3-flash",
    "qwen4-max", "qwen3.8-flash", "glm-5.4", "ling-3.1-flash",
    "kimi-k3.1-pro", "minimax-m3.1-flash", "step-5-preview",
)

#: **被套餐挡**的键：无权限账号回 `403 Model is not available for this user`，
#: 收进目录只会让人选到必然失败的模型（recon §7.1）。
BLOCKED_MODEL_KEYS = frozenset({
    "standard", "premium", "qwork-lite",
    "qmodel_latest", "dmodel_latest", "gmodel_latest",
})

#: provider → 下游协议端点（recon §7「协议映射」）。
#: 千问办公这条链路实际只走 chat；表留着是为了如实回报目录里的协议归属。
PROTOCOL_BY_PROVIDER = {"anthropic": "messages", "openai": "responses"}

#: 免费档位（**测模型只许用这一档**，其它档位真扣积分 —— recon §7.1）
FREE_MODEL_KEY = "minimax-m3.1-flash"


def resolve_model_key(name: str) -> str:
    """对外名 → 上游档位键。

    被套餐挡的键直接判 `model_unavailable`：让调用方拿到「这个档位你的号
    没有权限」，而不是发出去撞 403 再被当成账号故障。
    """
    raw = str(name or "").strip()
    key = MODEL_ALIASES.get(raw.lower(), raw) if raw else DEFAULT_MODEL_KEY
    if key.lower() in BLOCKED_MODEL_KEYS:
        raise_model_unavailable(key)
    return key


def raise_model_unavailable(key: str) -> None:
    """抛 `model_unavailable`（这里延迟导入，避免 protocol ↔ client 循环依赖）。"""
    from .client import UpstreamError

    raise UpstreamError(
        "该档位被上游套餐拦截：%s（403 Model is not available for this user）" % key,
        status=403, code="403", kind="model_unavailable",
        detail="blocked_model_key=%s" % key)


# ---------------------------------------------------------------------------
# 消息归一
# ---------------------------------------------------------------------------
def content_to_text(content) -> str:
    """把各种形态的 content 拍平成纯文本。

    `chat_context.imageUrls` 恒 null（客户端写死）—— 这个端点**结构上不支持
    图片，`text` 是唯一载荷**，所以图片块在这里被丢弃而不是转成占位符。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                kind = str(block.get("type") or "")
                if kind in ("image_url", "image", "input_image"):
                    continue
                if "text" in block:
                    parts.append(str(block.get("text") or ""))
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def normalize_messages(messages: list[dict]) -> list[dict]:
    """规整下游 messages。

    与 Qoder 的关键差异：**system 保留在 messages 里**（合并成最前面的一条
    system 消息），不要折进 user —— 上游只认 messages 里的 system 角色。

    同时处理：丢弃 role 为空的消息（上游 400）、content 统一字符串、
    连续同角色 user/assistant 合并（上游对交替有偏好）。
    """
    system_parts: list[str] = []
    out: list[dict] = []

    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").strip()
        if not role:
            continue
        text = content_to_text(message.get("content"))
        if role in ("system", "developer"):
            if text:
                system_parts.append(text)
            continue
        if role not in ("user", "assistant", "tool"):
            continue
        item = {"role": role, "content": text}
        if role == "tool" and message.get("tool_call_id"):
            item["tool_call_id"] = message["tool_call_id"]
        if message.get("tool_calls"):
            item["tool_calls"] = message["tool_calls"]
        if out and out[-1]["role"] == role and role in ("user", "assistant"):
            out[-1]["content"] = (out[-1]["content"] + "\n\n" + text).strip()
            if message.get("tool_calls"):
                out[-1].setdefault("tool_calls", []).extend(message["tool_calls"])
            continue
        out.append(item)

    if system_parts:
        out.insert(0, {"role": "system",
                       "content": "\n\n".join(p for p in system_parts if p)})
    return out


def last_user_text(messages: list[dict]) -> str:
    """最后一条 user 文本（上游 `chat_context.text` 用它）。"""
    for message in reversed(messages or []):
        if message.get("role") == "user":
            return content_to_text(message.get("content"))
    return ""


def filter_tools(tools) -> list[dict]:
    """只保留 `type == "function"` 的工具。

    上游对非 function 形状（`namespace` / `web_search` / 内置工具）是**整轮
    400**，不是忽略该工具 —— 客户端表现是「模型反复重试、任务卡死」。
    """
    if not isinstance(tools, list):
        return []
    out: list[dict] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if str(tool.get("type") or "") != "function":
            continue
        function = tool.get("function")
        if not isinstance(function, dict):
            continue
        name = str(function.get("name") or "").strip()
        if not name:
            continue
        item = {"type": "function", "function": dict(function)}
        item["function"]["name"] = name
        if not isinstance(item["function"].get("parameters"), dict):
            item["function"]["parameters"] = {"type": "object", "properties": {}}
        out.append(item)
    return out


def resolve_max_tokens(value, *, floor: int = 1) -> int:
    """`parameters.max_tokens` 夹取。

    两套边界必须分开，混在一起会写出「悄悄改了用户参数」的缺陷：

      * **上游硬范围** `[1, 131072]`（131073 起 400）—— 这是协议层的事，
        `floor` 默认 1 就是它；
      * **网关下限** `MIN_OUTPUT_TOKENS`（16384）—— 这是策略层的事，由
        `services/chat.prepare` 传 `floor=MIN_OUTPUT_TOKENS` 施加。
        压低上限会让输出被上游截断，`stop_reason=length` 断在工具参数中间时，
        客户端只看到「调用了一半」（recon §7.3 明确别用 32768）。

    省略 / 非法值 → 默认 131072（上游默认值远大于客户端常用值，别自己压低）。
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        return MAX_OUTPUT_TOKENS
    if number <= 0:
        return MAX_OUTPUT_TOKENS
    low = max(1, min(int(floor), MAX_OUTPUT_TOKENS))
    return max(low, min(number, MAX_OUTPUT_TOKENS))


def normalize_effort(value) -> str:
    """`reasoning_effort` 只透传上游认的四个值；`none/off` 视为关闭。"""
    effort = str(value or "").strip().lower()
    if not effort or effort in ("none", "off", "minimal"):
        return ""
    return effort if effort in VALID_EFFORTS else ""


# ---------------------------------------------------------------------------
# 请求体构造（recon §5.1）
# ---------------------------------------------------------------------------
def build_body(*, model_key: str, messages: list[dict],
               tools: list | None = None,
               max_tokens=None, temperature=None, top_p=None,
               reasoning_effort: str = "", is_reasoning: bool = DEFAULT_REASONING,
               is_vl: bool = False, display_name: str = "",
               session_id: str = "", tool_choice=None) -> dict:
    """组装上游信封。字段与顺序照 recon §5.1，`business` 必带。"""
    from . import cosy

    key = str(model_key or DEFAULT_MODEL_KEY)
    prompt_text = last_user_text(messages)
    request_id = str(uuid.uuid4())
    record_id = str(uuid.uuid4())
    business_id = str(uuid.uuid4())
    session = str(session_id or uuid.uuid4())
    filtered_tools = filter_tools(tools)

    parameters: dict = {"max_tokens": resolve_max_tokens(max_tokens)}
    if temperature is not None:
        try:
            parameters["temperature"] = float(temperature)
        except (TypeError, ValueError):
            pass
    if top_p is not None:
        try:
            parameters["top_p"] = float(top_p)
        except (TypeError, ValueError):
            pass
    effort = normalize_effort(reasoning_effort)
    if effort:
        parameters["reasoning_effort"] = effort

    body: dict = {
        "request_id": request_id,
        "request_set_id": request_id,
        "chat_record_id": request_id,
        "session_id": session,
        "stream": True,          # 上游只走 SSE，非流式由网关自己聚合
        "chat_task": CHAT_TASK,
        "chat_context": {
            "text": prompt_text,
            "features": [],
            "extra": {
                "context": [],
                "modelConfig": {"key": key, "is_reasoning": bool(is_reasoning)},
                "originalContent": prompt_text,
                "chatPrompt": "",
            },
            "chatPrompt": "",
            # 恒 null：客户端写死，这个端点结构上不支持图片
            "imageUrls": None,
        },
        "is_reply": True,
        "is_retry": False,
        "source": 1,
        "version": "3",
        "agent_id": AGENT_ID,
        "task_id": TASK_ID,
        "session_type": SESSION_TYPE,
        "aliyun_user_type": "",
        "model_config": {
            "key": key,
            "display_name": str(display_name or key),
            "model": "",
            "format": "openai",
            "is_vl": bool(is_vl),
            "is_reasoning": bool(is_reasoning),
            "api_key": "",
            "url": "",
            "source": "system",
            "max_input_tokens": MAX_INPUT_TOKENS,
        },
        # **必带**：缺了不管签名对不对都回 503 Model catalog unavailable。
        # version 用 COSY 版本：两个值不一致会被版本门挡下。
        "business": {
            "product": cosy.BUSINESS_PRODUCT,
            "version": cosy.COSY_VERSION,
            "type": cosy.BUSINESS_TYPE,
            "id": business_id,
            "name": "",
            "begin_at": int(time.time() * 1000),
            "stage": "processing",
        },
        # 兼容位：上游不读，真正的 system 在 messages 里
        "system": "",
        "messages": messages,
        "tools": filtered_tools,
        "parameters": parameters,
    }
    # `tool_choice` 只在有工具时带，无工具时带上会被拒（recon §5.2）
    if filtered_tools:
        body["tool_choice"] = str(tool_choice or "auto")
    return body


# ---------------------------------------------------------------------------
# 响应信封剥离（recon §6.4 / §9.2）
# ---------------------------------------------------------------------------
def unwrap(raw: str) -> list[str]:
    """剥 1~6 层 `body` 信封，返回最内层文本列表。

    `body` 可能是对象（转回紧凑 JSON）也可能是字符串（继续剥）；
    `[DONE]` 出现在任意一层都要认；`{}` / `[]` / `null` 视为空帧。
    """
    text = str(raw or "").strip()
    if not text:
        return []
    for _ in range(MAX_UNWRAP):
        if text == "[DONE]":
            return ["[DONE]"]
        if text in ("{}", "[]", "null"):
            return []
        try:
            outer = json.loads(text)
        except ValueError:
            return [text]
        if not isinstance(outer, dict):
            return [text]
        # 已经是内层 payload（OpenAI chunk / completion）就不再剥
        if "choices" in outer or outer.get("object") in (
                "chat.completion.chunk", "chat.completion"):
            return [text]
        inner = outer.get("body")
        if inner is None:
            return [text]
        if isinstance(inner, (dict, list)):
            text = json.dumps(inner, separators=(",", ":"), ensure_ascii=False)
        else:
            text = str(inner).strip()
        if not text:
            return []
    return [text]


def _int(value, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _is_normal_frame(obj: dict) -> bool:
    """正常数据帧：不当错误判，避免把正文/用量帧误伤成错误。"""
    return "choices" in obj or obj.get("object") in (
        "chat.completion.chunk", "chat.completion")


def _marks(text: str) -> str:
    """把转义层数与空白全部抹平，用于匹配限流标记。

    上游把排队信息塞在 **1~3 层转义的 JSON 字符串**里（`RESOURCE_LIMIT` 常在
    150 字符之后），按原串截断 200 字再匹配会时灵时不灵 —— 所以先去反斜杠、
    去空白，再找标记。
    """
    return re.sub(r"\s+", "", str(text or "").replace("\\", ""))


_WAIT_RE = re.compile(r'"(?:retryAfterSeconds|waitTime)"\s*:\s*(\d+)')
#: 限流标记（recon §9.4）。先于状态码判定：10605 是 HTTP 403，按状态码会落进
#: 熔断（30 分钟~6 小时），而真实条件 30 秒后就恢复了。
_THROTTLE_MARKS = ("RESOURCE_LIMIT", "CALL_COUNT_LIMIT",
                   '"isQueued":true', '"serviceAvailable":false')

#: 文案里的错误标记：上游有时配一个 < 400 的业务码（例如 `code:"101"` +
#: `message:"Signature invalid"`），只看码会把它当正文帧转发出去。
_ERROR_TEXT_MARKS = ("signature invalid",
                     "model is not available for this user",
                     "catalog unavailable", "login expired",
                     "invalid_refresh_token", "invalid_grant")


def _looks_like_error_text(text: str) -> bool:
    lowered = str(text or "").lower()
    if any(mark in lowered for mark in _ERROR_TEXT_MARKS):
        return True
    marks = _marks(text)
    return any(mark in marks for mark in _THROTTLE_MARKS)


def queue_wait_seconds(text: str) -> int:
    """从限流载荷里取等待时长（秒）。

    * `RESOURCE_LIMIT`（真排队）：**不采信上游的 30 秒** —— 照它记账会让下一次
      请求在 1~2ms 内被本地拒掉，用户看到的是「秒失败」。固定 5 秒。
    * `CALL_COUNT_LIMIT`（真配额）：按上游时长，上限 600 秒。
    """
    marks = _marks(text)
    if "RESOURCE_LIMIT" in marks or '"serviceAvailable":false' in marks:
        return 5
    waits = [int(m) for m in _WAIT_RE.findall(marks)]
    if not waits:
        return 5
    return max(1, min(max(waits), 600))


def _error_fields(status: int, code: str, message: str, raw: str) -> dict:
    """状态码 + 文案 → `UpstreamError` 的构造参数（含 kind 与冷却时长提示）。

    优先级：限流标记 > 签名/模型权限文案 > 状态码。`402` 与 `400` 的上游文案
    **完全一样**（都是 `Error in upstream response`），只能靠码区分 ——
    所以这里先看码、再看文案，绝不反过来。
    """
    lowered = "%s %s" % (code, message)
    lowered = lowered.lower()
    marks = _marks(raw)

    if any(mark in marks for mark in _THROTTLE_MARKS) or "10605" in marks:
        return {"message": "上游排队/限流中（10605 %s，稍后自动重试）"
                           % ("RESOURCE_LIMIT" if "RESOURCE_LIMIT" in marks
                              else "CALL_COUNT_LIMIT" if "CALL_COUNT_LIMIT" in marks
                              else "queued"),
                "status": 429, "code": "10605", "kind": "queued",
                "detail": str(raw)[:400], "retry_after": queue_wait_seconds(raw)}
    if "signature invalid" in lowered or code.strip() == "101":
        return {"message": "签名被上游拒绝（Signature invalid）：自查 COSY 常量 / "
                           "pathSig / Encode，不是账号问题",
                "status": 403, "code": code or "101", "kind": "signature_invalid",
                "detail": str(raw)[:400]}
    if "model is not available for this user" in lowered:
        # 账号维度的模型不可用，**间歇性**（几分钟自愈）→ 换号/换模型，不是号死了
        return {"message": "该账号的套餐不支持这个模型（%s）" % (message or ""),
                "status": 403, "code": code or "403",
                "kind": "model_unavailable", "detail": str(raw)[:400]}
    if "catalog unavailable" in lowered:
        # 缺 business 对象的表现，属**请求构造**问题：换号一样错
        return {"message": "上游拒绝请求体（503 Model catalog unavailable）："
                           "检查 business 块是否带全",
                "status": 503, "code": code or "503", "kind": "bad_request",
                "detail": str(raw)[:400]}
    if status == 402:
        return {"message": "该账号积分已耗尽（402）",
                "status": 402, "code": code or "402",
                "kind": "quota_exceeded", "detail": str(raw)[:400]}
    if status == 401:
        return {"message": "凭证已失效（401）：刷新或重新授权",
                "status": 401, "code": code or "401", "kind": "auth",
                "detail": str(raw)[:400]}
    if status == 403:
        return {"message": message or "上游拒绝（403）",
                "status": 403, "code": code or "403",
                "kind": "upstream_business", "detail": str(raw)[:400]}
    if status == 400:
        return {"message": message or "请求体被上游拒绝（400）",
                "status": 400, "code": code or "400",
                "kind": "bad_request", "detail": str(raw)[:400]}
    if status >= 500 or status == 0:
        return {"message": message or "上游内部错误",
                "status": status or 502, "code": code or str(status),
                "kind": "upstream_business", "detail": str(raw)[:400]}
    return {"message": message or ("上游返回 %s" % (code or status)),
            "status": status or 502, "code": code or str(status),
            "kind": "upstream_business", "detail": str(raw)[:400]}


def payload_error(obj: dict, *, raw: str = "") -> dict | None:
    """按 recon §9.2 的六条规则判定一个已解析对象是不是错误帧。

    返回 `UpstreamError` 的构造参数，或 None（正常帧）。
    """
    if not isinstance(obj, dict):
        return None
    if _is_normal_frame(obj):
        return None
    text = raw or json.dumps(obj, ensure_ascii=False)
    message = str(obj.get("message") or obj.get("msgInfo")
                  or obj.get("errorMsg") or "")
    code = obj.get("code")
    kind_hint = str(obj.get("type") or "")
    error = obj.get("error")
    status = 0

    if isinstance(error, dict):
        # `error` 对象优先于 `type`；码 < 400 归 500（上游用它表达「内部错」）
        status = _int(error.get("code"))
        if status < 400:
            status = 500
        message = message or str(error.get("message") or "")
        code = error.get("code") or code
    elif isinstance(error, str) and error.strip():
        status = 500
        message = message or error.strip()
    elif isinstance(code, bool):
        code = None
    elif isinstance(code, (int, float)):
        status = int(code)
        if status < 400:
            # code:0 / 2xx 明确不认 —— **除非文案本身就是错误文案**
            if not _looks_like_error_text("%s %s" % (message, kind_hint)):
                return None
            status = 500
    elif isinstance(code, str) and code.strip():
        if code.strip().isdigit():
            status = int(code.strip())
            if status < 400:
                if not _looks_like_error_text("%s %s" % (message, kind_hint)):
                    return None
                status = 500
        elif message or kind_hint:
            status = 500         # provider_error / LoginExpired 这类非数字码
        else:
            return None
    elif kind_hint.endswith("_error") or kind_hint == "error":
        if not message:
            return None
        status = 500
    else:
        return None

    if "success" == str(code or "").strip().lower():
        return None
    return _error_fields(status, str(code or status), message, text)


def _envelope_error(text: str) -> dict | None:
    """信封错误：`statusCodeValue` → 外层 → 内层（recon §9.2 规则 6）。"""
    try:
        outer = json.loads(text)
    except ValueError:
        return None
    if not isinstance(outer, dict):
        return None
    status = _int(outer.get("statusCodeValue"))
    inner = outer.get("body")
    inner_obj = None
    if isinstance(inner, dict):
        inner_obj = inner
    elif isinstance(inner, str) and inner.strip():
        try:
            parsed = json.loads(inner)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            inner_obj = parsed

    if status >= 400:
        message = ""
        if isinstance(inner_obj, dict):
            message = str(inner_obj.get("message") or inner_obj.get("msgInfo") or "")
        code = ""
        if isinstance(inner_obj, dict):
            code = str(inner_obj.get("code") or "")
        return _error_fields(status, code or str(status), message, text)
    # 外层自己可能是错误体（裸错误，无信封）
    outer_error = payload_error(outer, raw=text)
    if outer_error:
        return outer_error
    if isinstance(inner_obj, dict):
        return payload_error(inner_obj, raw=text)
    return None


def _raise_error(fields: dict) -> None:
    """构造并抛出 `client.UpstreamError`（延迟导入，避免循环依赖）。"""
    from .client import UpstreamError

    raise UpstreamError(fields.get("message") or "上游错误",
                        status=int(fields.get("status") or 0),
                        code=str(fields.get("code") or ""),
                        kind=str(fields.get("kind") or "upstream_business"),
                        detail=str(fields.get("detail") or ""),
                        retry_after=int(fields.get("retry_after") or 0))


def inner_chunks(lines):
    """SSE 行 → 内层 OpenAI chunk dict（**纯函数**，便于离线单测）。

    `lines` 是任意可迭代的文本行（client 负责从 socket 增量解码）。
    遇到错误帧抛 `UpstreamError`：错误帧**绝不能**转发给下游 —— HTTP 头早已
    发出（恒 200），写进 SSE 客户端会当数据帧收下，最后表现为「空回复」。
    """
    for raw_line in lines:
        line = str(raw_line or "").strip()
        if not line:
            continue
        # `event:` / `id:` / 注释行一律跳过：上游不发 [DONE]，也**不要**依赖
        # 事件名做状态机（结束靠 finish_reason + usage + 连接关闭三件套判）
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        if payload == "[DONE]":
            return
        error = _envelope_error(payload)
        if error:
            _raise_error(error)
        for inner_text in unwrap(payload):
            if inner_text == "[DONE]":
                return
            try:
                obj = json.loads(inner_text)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            nested = payload_error(obj, raw=inner_text)
            if nested:
                _raise_error(nested)
            # 统计帧（`{"statusCodeValue":200}`）不是数据帧：上游用
            # `event:finish` + 统计帧收尾，转发出去会让客户端收到一个空对象。
            if not obj.get("choices") and not obj.get("usage") \
                    and not obj.get("object"):
                continue
            yield obj


# ---------------------------------------------------------------------------
# 下游帧（OpenAI）
# ---------------------------------------------------------------------------
def normalize_usage(usage) -> dict:
    """归一 usage，并补出缓存命中位。

    Qwen 系把缓存命中放在 `completion_tokens_details.cached_tokens`
    （标准位是 `prompt_tokens_details.cached_tokens`）。两个都给，
    客户端/记账读哪个都行（recon §6.2、§12 最后一条）。
    """
    if not isinstance(usage, dict):
        return {}
    out = dict(usage)
    out["prompt_tokens"] = _int(usage.get("prompt_tokens")
                                or usage.get("input_tokens"))
    out["completion_tokens"] = _int(usage.get("completion_tokens")
                                    or usage.get("output_tokens"))
    out["total_tokens"] = _int(usage.get("total_tokens")) or (
        out["prompt_tokens"] + out["completion_tokens"])
    if "cached_tokens" not in out:
        details = out.get("completion_tokens_details")
        if isinstance(details, dict) and "cached_tokens" in details:
            out["cached_tokens"] = _int(details.get("cached_tokens"))
    return out


def usage_of(frame: dict) -> dict:
    """从一帧里取**上游真实用量**（记账与日志都读它）。

    2026-12-23 实测上游统计帧的形状（一次真实对话抓下来的）：

        {
          "choices": [],
          "usage": {"prompt_tokens": 15, "completion_tokens": 336,
                    "total_tokens": 351,
                    "completion_tokens_details": {"reasoning_tokens": 334},
                    "prompt_tokens_details": {"cached_tokens": 0}},
          "raw_usage": {
            "data": { …与上面那份完全相同… },
            "provider_model": "flash",      ← 上游真实档位
            "ttft": 598,                    ← 上游自报首字耗时(ms)
            "account_discount": 0,          ← 折扣
            "model_level": "none", "target": "maas-…-1",
            "model_context": { …调度信息… }
          },
          "sub_usages": […]
        }

    两个坑：
      1. 有的帧只有 `raw_usage.data`，顶层 `usage` 缺失/为空 —— 那就用 data；
      2. 计费口径要的是 **上游真实数字**，不是估算：`provider_model` /
         `account_discount` / `ttft` 一并带出来，写日志时能对上上游。
    """
    if not isinstance(frame, dict):
        return {}
    usage = frame.get("usage")
    raw = frame.get("raw_usage") if isinstance(frame.get("raw_usage"), dict) else {}
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    picked = usage if isinstance(usage, dict) and usage else data
    if not isinstance(picked, dict) or not picked:
        return {}
    out = normalize_usage(picked)
    # 上游自报的元信息：记账/排障要看「实际打到哪个档、上游自己报了多少毫秒」
    for key in ("provider_model", "model", "account_discount", "ttft",
                "model_level", "target", "task_mode"):
        if key in raw and key not in out:
            out[key] = raw[key]
    return out


def openai_chunk(*, chunk_id: str, model_name: str, created: int | None = None,
                 content: str = "", reasoning: str = "",
                 finish_reason: str | None = None, role: str | None = None,
                 tool_calls: list | None = None) -> dict:
    """OpenAI `chat.completion.chunk` 帧。

    `tool_calls` 必须能透传：harness 类客户端靠它决定下一步调哪个工具，
    丢了就只剩一个 `finish_reason=tool_calls` 的空收尾。
    """
    delta: dict = {}
    if role:
        delta["role"] = role
    if content:
        delta["content"] = content
    if reasoning:
        delta["reasoning_content"] = reasoning
    if tool_calls:
        delta["tool_calls"] = tool_calls
    return {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created or int(time.time()),
        "model": model_name,
        "choices": [{"index": 0, "delta": delta,
                     "finish_reason": finish_reason}],
    }


def openai_usage_frame(*, chunk_id: str, model_name: str, usage: dict,
                       created: int | None = None,
                       credit: float | None = None) -> dict:
    """收尾 usage 帧（客户端底部「消耗 N 积分」读 `credit/credits/cost`）。"""
    out = normalize_usage(usage)
    if credit is not None:
        out["credit"] = credit
        out["credits"] = credit
        out["cost"] = credit
    return {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created or int(time.time()),
        "model": model_name,
        "choices": [{"index": 0, "delta": {}, "finish_reason": None}],
        "usage": out,
    }


def sse(payload) -> bytes:
    """SSE 帧编码。`payload` 为 dict 时自动 JSON 序列化（不转义中文）。"""
    text = payload if isinstance(payload, str) else json.dumps(
        payload, ensure_ascii=False)
    return ("data: %s\n\n" % text).encode()


def sse_done() -> bytes:
    """结束帧：**上游不发 [DONE]**，必须由网关补（否则客户端一直等）。"""
    return b"data: [DONE]\n\n"
