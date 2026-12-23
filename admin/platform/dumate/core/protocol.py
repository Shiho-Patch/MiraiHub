"""协议层：wire-fix / 预算夹取 / 思考归一 / SSE 解析。

## 上游就是标准 OpenAI，但有**三处必须改**，不改就是「200 但空回答」

recon §3.4 / §4 的三条都是实测踩出来的，不是猜的：

| 症状 | 原因 | 修法 |
|---|---|---|
| 直接 400 | `max_tokens` 与 `max_completion_tokens` 同时出现 | **删** `max_completion_tokens` |
| 200 但 `usage` 全 0 / 记 0 token | 云端网关默认不发 usage 帧 | 流式补 `stream_options.include_usage=true` |
| `malformed_json` | `tools[].function.parameters.type must be "object"` | 递归强制 `type: "object"` |

外加一条同样实测的：`parallel_tool_calls` 这些后端不认，必须删。

## SSE 的两个坑（recon §4.1）

1. `:` 开头的注释行是**心跳**（形如 `: keepalive`），空 `data:` 也是心跳 ——
   两者都不得当正文，也**不得续期空闲计时器**。所以事件对象带
   `activity` 标志，看门狗只看它。
2. 一个事件可能被拆成多行（SSE 规范要求以 `\\n` 连接后才是完整载荷），
   收尾的 finish+usage 帧实测会被拆成 2~3 行，逐行 `json.loads` 必丢。
"""
from __future__ import annotations

import hashlib
import json
import re
import time

#: 客户端没给预算时的基准值（recon §3.2）。
DEFAULT_MAX_TOKENS_HINT = 32768
#: 预算下限：低于它的请求一律抬到它（上游对小预算反而更容易触发截断，
#: 而且踩过「客户端发 256，模型还没开口就被 length 掐断」）。
MAX_TOKENS_FLOOR = 65536
#: `cap` 没给时的兜底（与 `catalog.DEFAULT_MAX_TOKENS` 同值，这里独立一份
#: 是为了让 `clamp_max_tokens` 不依赖 catalog 模块，单测可以纯函数地跑）。
FALLBACK_CAP = 131072
#: 上游不认的字段（recon §3.2 / §3.4）。
DROP_FIELDS = ("max_completion_tokens", "parallel_tool_calls")
#: JSON Schema 里会让上游报错的键（recon §3.4）。
SCHEMA_DROP_FIELDS = ("$schema", "$id", "$defs", "$ref", "examples",
                      "exclusiveMinimum", "exclusiveMaximum", "const")
#: 消息 `name` 的上游上限（超过回 `string_above_max_length`）。
NAME_MAX = 128


# ---------------------------------------------------------------------------
# 预算夹取
# ---------------------------------------------------------------------------
def clamp_max_tokens(value, cap) -> int:
    """`max_tokens = min(max(客户端值 or 32768, 65536), cap)`（recon §3.2）。

    注意这是**抬底**不是削顶：客户端要 1024 也会被抬到 65536。
    实测原因是上游按 `max_tokens` 预留 KV 与配额，给小值反而更容易在
    半句话处被 `finish_reason=length` 掐断，用户看到的是「答到一半没了」。
    """
    try:
        base = int(value)
    except (TypeError, ValueError):
        base = DEFAULT_MAX_TOKENS_HINT
    if base <= 0:
        base = DEFAULT_MAX_TOKENS_HINT
    try:
        limit = int(cap) if cap else 0
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        limit = FALLBACK_CAP
    return max(1, min(max(base, MAX_TOKENS_FLOOR), limit))


# ---------------------------------------------------------------------------
# JSON Schema 修正
# ---------------------------------------------------------------------------
def _fix_schema(schema, *, top: bool = False) -> dict:
    """递归修 JSON Schema（上游严格模式，不做就 `malformed_json`）。"""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}} if top else {}
    out = {k: v for k, v in schema.items() if k not in SCHEMA_DROP_FIELDS}

    # `type` 是数组（`["string","null"]`）→ 取首个非 null 类型
    kind = out.get("type")
    if isinstance(kind, list):
        kind = next((x for x in kind if str(x).lower() != "null"), "")
    if top:
        # 参数的顶层**必须**是 object —— 这是上游报错原文里点名的
        out["type"] = "object"
    elif kind:
        out["type"] = kind
    elif "type" in out:
        out.pop("type", None)

    props = out.get("properties")
    if isinstance(props, dict):
        out["properties"] = {str(k): _fix_schema(v) for k, v in props.items()}
    elif top:
        out["properties"] = {}
    else:
        out.pop("properties", None)

    items = out.get("items")
    if isinstance(items, dict):
        out["items"] = _fix_schema(items)

    required = out.get("required")
    if isinstance(required, list):
        declared = out.get("properties") if isinstance(out.get("properties"),
                                                       dict) else {}
        # 仅当「properties 为空」或「明确不允许额外属性」时才过滤未声明项，
        # 否则会把上游本来接受的写法改坏
        if not declared or out.get("additionalProperties") is False:
            required = [x for x in required if x in declared]
        required = [str(x) for x in required]
        if required:
            out["required"] = required
        else:
            out.pop("required", None)
    return out


def fix_tools(tools) -> list[dict]:
    """修工具声明：参数 type 强制 object、去重、只动参数不动名字。

    **不改工具名**：改名会让模型按新名调用、客户端按原名匹配，工具直接废掉。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for item in tools if isinstance(tools, list) else []:
        if not isinstance(item, dict):
            continue
        function = item.get("function")
        if not isinstance(function, dict):
            # 非 function 形态（responses 的内置工具）原样保留，让上游自己判
            out.append(item)
            continue
        fixed = dict(function)
        name = str(fixed.get("name") or "")
        if name and name in seen:
            continue  # 同名工具重复：上游静默，这里显式丢弃第二条
        seen.add(name)
        fixed["parameters"] = _fix_schema(fixed.get("parameters"), top=True)
        item = dict(item)
        item["function"] = fixed
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# 消息修正
# ---------------------------------------------------------------------------
def _short_name(name) -> str:
    """`name` 超 128 字符 → 截断 + 8 位哈希后缀（上游 `string_above_max_length`）。"""
    text = str(name or "")
    if len(text) <= NAME_MAX:
        return text
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    head = re.sub(r"[\x00-\x1f\x7f]", "", text)[: NAME_MAX - 9]
    return "%s-%s" % (head, digest)


def fix_messages(messages) -> list[dict]:
    """消息序列的确定性修正（**不丢内容**，只修上游拒收的形态）。"""
    out: list[dict] = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        item = dict(message)
        if item.get("name"):
            item["name"] = _short_name(item["name"])
        tool_calls = item.get("tool_calls")
        if isinstance(tool_calls, list):
            fixed_calls = []
            for call in tool_calls:
                if not isinstance(call, dict):
                    continue
                call = dict(call)
                function = call.get("function")
                if isinstance(function, dict):
                    function = dict(function)
                    arguments = function.get("arguments")
                    # `arguments` **必须是字符串**；空则 "{}"
                    if not isinstance(arguments, str):
                        try:
                            function["arguments"] = json.dumps(
                                arguments or {}, ensure_ascii=False)
                        except (TypeError, ValueError):
                            function["arguments"] = "{}"
                    elif not arguments.strip():
                        function["arguments"] = "{}"
                    call["function"] = function
                fixed_calls.append(call)
            item["tool_calls"] = fixed_calls
            # 纯工具调用的 assistant 轮 content 用 null（不是 ""）
            if (item.get("role") == "assistant" and fixed_calls
                    and item.get("content") == ""):
                item["content"] = None
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# 思考档位归一（recon §3.5）
# ---------------------------------------------------------------------------
#: 只有这 5 个模型认 `reasoning_effort` / `thinking`（同一后端
#: `deepseek-v4.1-flash-low-latency`）。其它模型下发这些字段会被忽略甚至 400。
THINKING_WHITELIST = frozenset({
    "deepseek-v41-flash",
    "model-text",
    "dm-auto-model/text.L0",
    "dm-auto-model/mm.L0",
    "dm-auto-model/mm.L2",
})

#: 上游只认 none / low / high / max。`low` 与 `high` 同强度（百度渠道），
#: `minimal` / `medium` 不认 —— 统一收敛，避免「设了档位没反应」。
_EFFORT_TO_UPSTREAM = {"low": "high", "minimal": "high", "medium": "high",
                       "high": "high", "max": "max"}
_EFFORT_OFF = frozenset({"none", "off", "disable", "disabled", "false", "0"})


def normalize_thinking(body: dict, model: str) -> dict:
    """把思考档位翻译成上游要的三个字段（**只对白名单模型生效**）。

    白名单外模型：纯 OpenAI 透传路径**不剥** —— 上游会自己忽略，
    剥了反而让「客户端设了档位」与「上游收到什么」对不上，排障时看不出。
    """
    out = dict(body)
    if str(model or "") not in THINKING_WHITELIST:
        return out

    effort = out.get("reasoning_effort")
    if effort is None:
        effort = out.get("reasoningEffort")
        if effort is not None:
            out.pop("reasoningEffort", None)

    if isinstance(effort, str) and effort.strip():
        lowered = effort.strip().lower()
        if lowered in _EFFORT_OFF:
            out.pop("reasoning_effort", None)
            out["thinking"] = {"type": "disabled"}
            out["enable_thinking"] = False
        else:
            out["reasoning_effort"] = _EFFORT_TO_UPSTREAM.get(lowered, "high")
            out["thinking"] = {"type": "enabled"}
            out["enable_thinking"] = True
        return out

    thinking = out.get("thinking")
    if isinstance(thinking, dict):
        kind = str(thinking.get("type") or "").lower()
        if kind in ("disabled", "none", "off"):
            out["thinking"] = {"type": "disabled"}
            out["enable_thinking"] = False
            out.pop("reasoning_effort", None)
        elif kind in ("enabled", "adaptive", "auto"):
            out["thinking"] = {"type": "enabled"}
            out["enable_thinking"] = True
    return out


# ---------------------------------------------------------------------------
# 组包
# ---------------------------------------------------------------------------
def wire_fix(body: dict, *, stream: bool | None = None) -> dict:
    """三处必改 + 两处清理。**返回新字典**，不改调用方的入参。"""
    out = dict(body if isinstance(body, dict) else {})
    # 网关内部标记（`_dumate_anthropic` 这类）绝不能发给上游
    for key in [k for k in out if str(k).startswith("_")]:
        out.pop(key, None)
    for key in DROP_FIELDS:
        out.pop(key, None)

    is_stream = bool(out.get("stream")) if stream is None else bool(stream)
    if is_stream:
        options = out.get("stream_options")
        merged = dict(options) if isinstance(options, dict) else {}
        # 不补这一项 → 云端网关不发 usage 帧 → token 全记 0（实测）
        merged["include_usage"] = True
        out["stream_options"] = merged
    else:
        # 非流式带 stream_options 没有语义，部分后端会判参数非法
        out.pop("stream_options", None)

    if isinstance(out.get("tools"), list):
        fixed = fix_tools(out["tools"])
        if fixed:
            out["tools"] = fixed
        else:
            out.pop("tools", None)

    # 没有 tools 时 `tool_choice=required` / 对象形态一律上游 400
    if "tools" not in out:
        choice = out.get("tool_choice")
        if isinstance(choice, dict) or str(choice or "").lower() in (
                "required", "auto"):
            out.pop("tool_choice", None)

    if isinstance(out.get("messages"), list):
        out["messages"] = fix_messages(out["messages"])
    return out


def build_upstream_body(body: dict, *, model: str, cap: int) -> dict:
    """下游 body → 上游 body（映射模型名 → 夹预算 → wire-fix → 思考归一）。"""
    out = dict(body if isinstance(body, dict) else {})
    out["model"] = model
    # 必须在 wire_fix 之前读 `max_completion_tokens`：wire_fix 会把它删掉，
    # 而客户端经常只发这一个字段。
    raw_budget = out.get("max_tokens")
    if raw_budget in (None, "", 0):
        raw_budget = out.get("max_completion_tokens")
    out = wire_fix(out)
    out["max_tokens"] = clamp_max_tokens(raw_budget, cap)
    out = normalize_thinking(out, model)
    # 顶层 `null` 一律去掉：`reasoning_effort: null` / `temperature: null`
    # 这类写法在严格后端上会被判「参数非法」。注意只动顶层 ——
    # `messages[].content = null`（纯工具调用的 assistant 轮）是**必须保留**的。
    for key in [k for k, v in out.items() if v is None]:
        out.pop(key, None)
    return out


# ---------------------------------------------------------------------------
# SSE 解码
# ---------------------------------------------------------------------------
#: 事件种类
KIND_CHUNK = "chunk"        # 带 choices 的正文/思考/工具帧 → activity=True
KIND_USAGE = "usage"        # `{"choices":[],"usage":{...}}` 独立收尾帧
KIND_DONE = "done"          # `data: [DONE]`
KIND_HEARTBEAT = "heartbeat"  # `:` 注释 / 空 data —— **不算活动**
KIND_INVALID = "invalid"    # 解析失败（丢弃，但不续期看门狗）


def _decode_line(raw) -> str:
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", "replace").rstrip("\r\n")
    return str(raw or "").rstrip("\r\n")


def _flush(parts: list[str]) -> list[dict]:
    """把缓冲的 `data:` 行拼成一个事件。"""
    if not parts:
        return []
    text = "\n".join(parts).strip()
    parts.clear()
    if not text:
        # 空 `data:` 也是心跳（recon §4.1 实测）
        return [{"kind": KIND_HEARTBEAT, "activity": False, "payload": None,
                 "raw": ""}]
    if text == "[DONE]":
        return [{"kind": KIND_DONE, "activity": False, "payload": None,
                 "raw": text}]
    try:
        payload = json.loads(text)
    except ValueError:
        return [{"kind": KIND_INVALID, "activity": False, "payload": None,
                 "raw": text[:200]}]
    if not isinstance(payload, dict):
        return [{"kind": KIND_INVALID, "activity": False, "payload": None,
                 "raw": text[:200]}]
    if _is_error_frame(payload):
        return [{"kind": KIND_INVALID, "activity": False, "payload": payload,
                 "raw": text[:400], "error": True}]
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        return [{"kind": KIND_CHUNK, "activity": True, "payload": payload,
                 "raw": ""}]
    if isinstance(payload.get("usage"), dict) and payload["usage"]:
        # 用量是**独立帧**（`choices: []`），它不是正文，也不算活动
        return [{"kind": KIND_USAGE, "activity": False, "payload": payload,
                 "raw": ""}]
    # `choices: []` 且没有 usage：上游的探测帧/心跳帧
    return [{"kind": KIND_HEARTBEAT, "activity": False, "payload": payload,
             "raw": ""}]


def _is_error_frame(payload: dict) -> bool:
    if payload.get("error"):
        return True
    kind = str(payload.get("type") or "")
    return kind == "error" or kind.endswith("_error")


def iter_events(lines):
    """原始行流 → 事件**生成器**（含心跳，`activity` 标明是否算活动）。

    `activity=False` 的心跳**不得**续期空闲看门狗 —— 这是 recon §4.5
    「正文空闲 90s 断流」能生效的前提：上游会一直发 `: keepalive`，
    如果拿它当活动，卡死的流永远不会超时。
    """
    parts: list[str] = []
    for raw in lines:
        line = _decode_line(raw)
        if line == "":
            for event in _flush(parts):
                yield event
            continue
        if line.startswith(":"):
            yield {"kind": KIND_HEARTBEAT, "activity": False, "payload": None,
                   "raw": line}
            continue
        if line.startswith("data:"):
            parts.append(line[5:].strip())
            continue
        # `event:` / `id:` / `retry:` 不影响 OpenAI 语义，忽略
        continue
    for event in _flush(parts):
        yield event


def decode_frames(lines) -> list[dict]:
    """`iter_events` 的列表形态（离线单测 / 非流式收集用）。"""
    return list(iter_events(lines))


# ---------------------------------------------------------------------------
# 帧 → 归一化 delta / 下游帧
# ---------------------------------------------------------------------------
def chunk_delta(payload: dict) -> dict:
    """上游 chunk → 归一化增量（正文 / 思考 / 工具 / 收尾原因）。

    recon §4.2 的字段路径：`choices[0].delta.content`、
    `delta.reasoning_content`、`delta.tool_calls[]`（`arguments` 是字符串碎片）、
    `choices[0].finish_reason`。
    """
    choices = payload.get("choices") if isinstance(payload, dict) else None
    choice = (choices[0] if isinstance(choices, list) and choices else None) or {}
    if not isinstance(choice, dict):
        choice = {}
    delta = choice.get("delta")
    if not isinstance(delta, dict):
        delta = {}
    if not delta and isinstance(choice.get("message"), dict):
        delta = choice["message"]  # 非流式形态复用同一套解析
    tool_calls = delta.get("tool_calls")
    return {
        "content": str(delta.get("content") or ""),
        "reasoning": str(delta.get("reasoning_content")
                         or delta.get("reasoning") or ""),
        "tool_calls": tool_calls if isinstance(tool_calls, list) else [],
        "role": str(delta.get("role") or ""),
        "finish_reason": (str(choice["finish_reason"])
                          if choice.get("finish_reason") else None),
        "model": str(payload.get("model") or ""),
    }


def openai_chunk(*, chunk_id: str, model_name: str, created: int | None = None,
                 content: str = "", reasoning: str = "",
                 tool_calls: list | None = None,
                 finish_reason: str | None = None,
                 role: str | None = None) -> dict:
    """OpenAI `chat.completion.chunk` 帧。

    `tool_calls` **必须能转发**：客户端靠它决定下一步调哪个工具，丢了就只剩
    一个 `finish_reason=tool_calls` 的空收尾 —— 界面上表现为「说了要做，
    然后什么都没发生」。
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
    """带 usage 的独立收尾帧（`choices: []`，与上游同形状）。"""
    src = usage if isinstance(usage, dict) else {}
    out = dict(src)
    out["prompt_tokens"] = int(src.get("prompt_tokens") or 0)
    out["completion_tokens"] = int(src.get("completion_tokens") or 0)
    out["total_tokens"] = (int(src.get("total_tokens") or 0)
                           or out["prompt_tokens"] + out["completion_tokens"])
    if credit is not None:
        # 三个同义键都写：不同客户端读不同键，缺一个就显示不出消耗
        out["credit"] = credit
        out["credits"] = credit
        out["cost"] = credit
    return {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created or int(time.time()),
        "model": model_name,
        "choices": [],
        "usage": out,
    }


def sse(payload) -> bytes:
    """SSE 帧编码（dict 自动序列化）。"""
    text = payload if isinstance(payload, str) else json.dumps(
        payload, ensure_ascii=False)
    return ("data: %s\n\n" % text).encode()


def sse_done() -> bytes:
    return b"data: [DONE]\n\n"


def usage_of(payload) -> dict:
    """从任意帧里取 usage（缺失返回空字典，**不要回填空值**）。"""
    if not isinstance(payload, dict):
        return {}
    usage = payload.get("usage")
    return usage if isinstance(usage, dict) and usage else {}
