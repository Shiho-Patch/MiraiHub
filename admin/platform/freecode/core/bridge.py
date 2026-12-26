"""OpenAI ⟷ Anthropic 协议桥（双向 + 流式）。

## 为什么这个平台需要自己写桥

FreeCode 上游只有一套协议：Anthropic Messages。而 MiraiHub 的对外主入口是
`/v1/chat/completions`（OpenAI）—— 绝大多数客户端只认它。所以这里是**唯一**
必须做字段翻译的平台入口之一。

`admin/platform/protocol_bridge.py` 里那条是「Anthropic 客户端 → OpenAI 上游」，
方向正好相反，不能复用：那边的 `openai_to_anthropic` 是把 **OpenAI 响应**
转成 Anthropic 响应，不是请求。这里按同一风格实现反方向。

## 翻译只做「有对应关系」的字段

OpenAI 的 `response_format` / `frequency_penalty` / `presence_penalty` /
`logit_bias` / `seed` 在 Anthropic 里没有对应项。**静默丢弃会让用户以为生效了**，
所以 `openai_to_anthropic` 把这些丢掉的键名放进返回体的 `_dropped`（网关会写日志），
而不是悄悄吃掉。
"""
from __future__ import annotations

import json
import time
import uuid

from . import endpoints

#: 上游要求 `max_tokens` 必填；客户端没给时用这个（对绝大多数对话足够）
DEFAULT_MAX_TOKENS = 8192

#: Anthropic 没有对应项、会被丢弃的 OpenAI 参数
UNSUPPORTED_OPENAI_KNOBS = (
    "response_format", "frequency_penalty", "presence_penalty", "logit_bias",
    "seed", "logprobs", "top_logprobs", "n", "parallel_tool_calls",
    "modalities", "audio", "prediction", "service_tier", "store", "metadata",
)

#: Anthropic stop_reason → OpenAI finish_reason
FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
    "pause_turn": "stop",
}


# ---------------------------------------------------------------------------
# 请求：OpenAI → Anthropic
# ---------------------------------------------------------------------------
def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in ("text", "input_text", "output_text"):
                    parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return ""


def _image_block(url: str) -> dict | None:
    """`image_url` → Anthropic image block。

    data URL 直接解成 base64；http(s) 用 `type: url` 让上游自己取。
    """
    text = str(url or "")
    if not text:
        return None
    if text.startswith("data:"):
        try:
            meta, payload = text.split(",", 1)
        except ValueError:
            return None
        media = "image/png"
        marker = meta.find(";")
        if marker > 5:
            media = meta[5:marker] or media
        return {"type": "image",
                "source": {"type": "base64", "media_type": media, "data": payload}}
    if text.startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": text}}
    return None


def _user_blocks(content) -> list[dict]:
    """OpenAI user content → Anthropic content blocks。"""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict] = []
    for item in content or []:
        if isinstance(item, str):
            blocks.append({"type": "text", "text": item})
            continue
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "")
        if kind in ("text", "input_text", "output_text"):
            blocks.append({"type": "text", "text": str(item.get("text") or "")})
        elif kind in ("image_url", "input_image"):
            holder = item.get("image_url")
            url = (holder.get("url") if isinstance(holder, dict) else holder) or item.get("url")
            block = _image_block(url)
            if block:
                blocks.append(block)
    return blocks


def _tool_result_blocks(message: dict) -> list[dict]:
    block = {"type": "tool_result", "tool_use_id": str(message.get("tool_call_id") or ""),
             "content": _text_of(message.get("content"))}
    return [block]


def _assistant_blocks(message: dict) -> list[dict]:
    blocks: list[dict] = []
    for item in _user_blocks(message.get("content")):
        blocks.append(item)
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        raw = function.get("arguments")
        if isinstance(raw, str):
            try:
                arguments = json.loads(raw) if raw.strip() else {}
            except ValueError:
                arguments = {"_raw": raw}
        elif isinstance(raw, dict):
            arguments = raw
        else:
            arguments = {}
        blocks.append({"type": "tool_use", "id": str(call.get("id") or "toolu_%s" % uuid.uuid4().hex[:16]),
                       "name": str(function.get("name") or "tool"),
                       "input": arguments})
    return blocks


def _merge(messages: list[dict], role: str, blocks: list[dict]) -> None:
    """相邻同角色消息必须合并：Anthropic 要求 user/assistant 交替。"""
    if not blocks:
        return
    if messages and messages[-1].get("role") == role:
        messages[-1]["content"].extend(blocks)
        return
    messages.append({"role": role, "content": blocks})


def _tools_of(raw) -> list[dict]:
    tools: list[dict] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        function = item.get("function") if item.get("type") == "function" else item
        if not isinstance(function, dict):
            continue
        name = str(function.get("name") or "")
        if not name:
            continue
        tools.append({
            "name": name,
            "description": str(function.get("description") or ""),
            "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
        })
    return tools


def _tool_choice_of(raw):
    if isinstance(raw, str):
        if raw == "auto":
            return {"type": "auto"}
        if raw == "none":
            return None
        if raw == "required":
            return {"type": "any"}
        return {"type": "auto"}
    if isinstance(raw, dict):
        function = raw.get("function") or {}
        name = str(function.get("name") or raw.get("name") or "")
        if name:
            return {"type": "tool", "name": name}
        if raw.get("type") == "any":
            return {"type": "any"}
    return None


def openai_to_anthropic(body: dict) -> dict:
    """把 `/v1/chat/completions` 的请求体翻成 Anthropic Messages 请求体。"""
    source = dict(body or {})
    messages: list[dict] = []
    system_blocks: list[dict] = []
    pending_tool_results: list[dict] = []
    for message in source.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user").lower()
        if role in ("system", "developer"):
            text = _text_of(message.get("content"))
            if text:
                system_blocks.append({"type": "text", "text": text})
            continue
        if role == "tool":
            pending_tool_results.extend(_tool_result_blocks(message))
            continue
        if pending_tool_results:
            _merge(messages, "user", pending_tool_results)
            pending_tool_results = []
        if role == "assistant":
            _merge(messages, "assistant", _assistant_blocks(message))
        else:
            _merge(messages, "user", _user_blocks(message.get("content")))
    if pending_tool_results:
        _merge(messages, "user", pending_tool_results)

    result: dict = {
        "model": endpoints.canonical_model(source.get("model")),
        "messages": messages,
        "max_tokens": int(source.get("max_completion_tokens") or source.get("max_tokens")
                          or DEFAULT_MAX_TOKENS),
    }
    if system_blocks:
        result["system"] = system_blocks
    if source.get("temperature") is not None:
        result["temperature"] = source["temperature"]
    if source.get("top_p") is not None:
        result["top_p"] = source["top_p"]
    stop = source.get("stop")
    if isinstance(stop, str) and stop:
        result["stop_sequences"] = [stop]
    elif isinstance(stop, list) and stop:
        result["stop_sequences"] = [str(x) for x in stop][:4]
    tools = _tools_of(source.get("tools"))
    if tools:
        result["tools"] = tools
        choice = _tool_choice_of(source.get("tool_choice"))
        if choice:
            result["tool_choice"] = choice
    if source.get("stream"):
        result["stream"] = True
    dropped = [key for key in UNSUPPORTED_OPENAI_KNOBS if source.get(key) is not None]
    if dropped:
        result["_dropped"] = dropped
    return result


def anthropic_to_openai(data: dict, model: str = "") -> dict:
    """Anthropic 消息体 → OpenAI `chat.completion`。"""
    blocks = data.get("content") or []
    texts: list[str] = []
    tool_calls: list[dict] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            texts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            tool_calls.append({
                "id": str(block.get("id") or ""),
                "type": "function",
                "function": {"name": str(block.get("name") or ""),
                             "arguments": json.dumps(block.get("input") or {},
                                                     ensure_ascii=False)},
            })
    usage = data.get("usage") or {}
    message: dict = {"role": "assistant", "content": "".join(texts) or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    prompt_tokens = int(usage.get("input_tokens") or 0)
    completion_tokens = int(usage.get("output_tokens") or 0)
    return {
        "id": str(data.get("id") or "chatcmpl-%s" % uuid.uuid4().hex[:24]),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or str(data.get("model") or ""),
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": FINISH_REASONS.get(str(data.get("stop_reason") or ""), "stop"),
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def usage_of_anthropic(usage: dict) -> dict:
    """给记账用：Anthropic usage → OpenAI 口径。"""
    usage = usage or {}
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "cache_read_tokens": int(usage.get("cache_read_input_tokens") or 0)}


def usage_of_openai(usage: dict) -> dict:
    """反向：OpenAI usage → Anthropic 口径（`/v1/messages` 回包要用）。"""
    usage = usage or {}
    return {"input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0)}


def count_tokens(body: dict) -> int:
    """本地估算（上游没有 count_tokens 接口）。

    口径：英文约 4 字符/token、中文约 1 字/token，取折中 3 字符/token，
    再按消息条数补固定开销。**只用于客户端预算提示**，不参与计费。
    """
    total = 0
    for key in ("system", "instructions"):
        total += len(_text_of(body.get(key)))
    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        total += len(_text_of(message.get("content")))
        for call in message.get("tool_calls") or []:
            total += len(json.dumps(call.get("function") or {}, ensure_ascii=False))
        total += 8
    for tool in body.get("tools") or []:
        total += len(json.dumps(tool, ensure_ascii=False))
    return max(1, total // 3)


# ---------------------------------------------------------------------------
# 流式：Anthropic SSE → OpenAI chunk
# ---------------------------------------------------------------------------
class AnthropicToOpenAiStream:
    """把 Anthropic 的 SSE 事件流翻译成 OpenAI `chat.completion.chunk`。

    ## 状态机为什么长这样

    两边的事件切分粒度不同：Anthropic 先声明 block（text / tool_use），再往里
    塞 delta；OpenAI 只认「一个 delta 一把梭」。所以这里记住当前 block 的序号，
    以及 tool_use 在 OpenAI 侧的 `tool_calls[].index`（与 content block index 不同）。
    """

    def __init__(self, model: str = "") -> None:
        self.model = model
        self.id = "chatcmpl-%s" % uuid.uuid4().hex[:24]
        self.created = int(time.time())
        self.started = False
        self.tool_ordinal = -1
        self.block_kind: dict[int, str] = {}
        self.block_tool: dict[int, int] = {}
        self.finish_reason = "stop"
        self.usage: dict = {}

    def _chunk(self, delta: dict, finish_reason=None) -> dict:
        return {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    def feed(self, event: str, data: dict) -> list[dict]:
        """吃一个上游事件，吐出 0~N 个 OpenAI chunk。"""
        out: list[dict] = []
        kind = event or str((data or {}).get("type") or "")
        if kind == "message_start":
            message = (data or {}).get("message") or {}
            usage = message.get("usage") or {}
            if usage:
                self.usage.update(usage)
            if not self.started:
                self.started = True
                out.append(self._chunk({"role": "assistant", "content": ""}))
            return out
        if kind == "content_block_start":
            index = int((data or {}).get("index") or 0)
            block = (data or {}).get("content_block") or {}
            block_type = str(block.get("type") or "")
            self.block_kind[index] = block_type
            if block_type == "tool_use":
                self.tool_ordinal += 1
                self.block_tool[index] = self.tool_ordinal
                out.append(self._chunk({"tool_calls": [{
                    "index": self.tool_ordinal,
                    "id": str(block.get("id") or ""),
                    "type": "function",
                    "function": {"name": str(block.get("name") or ""), "arguments": ""},
                }]}))
            elif block_type == "text":
                text = str(block.get("text") or "")
                if text:
                    out.append(self._chunk({"content": text}))
            return out
        if kind == "content_block_delta":
            index = int((data or {}).get("index") or 0)
            delta = (data or {}).get("delta") or {}
            if delta.get("type") == "text_delta":
                text = str(delta.get("text") or "")
                if text:
                    out.append(self._chunk({"content": text}))
            elif delta.get("type") == "input_json_delta":
                partial = str(delta.get("partial_json") or "")
                ordinal = self.block_tool.get(index)
                if ordinal is not None and partial:
                    out.append(self._chunk({"tool_calls": [{
                        "index": ordinal, "function": {"arguments": partial}}]}))
            return out
        if kind == "message_delta":
            delta = (data or {}).get("delta") or {}
            reason = str(delta.get("stop_reason") or "")
            if reason:
                self.finish_reason = FINISH_REASONS.get(reason, "stop")
            usage = (data or {}).get("usage") or {}
            if usage:
                self.usage.update(usage)
            return out
        if kind in ("message_stop", "done"):
            chunk = self._chunk({}, self.finish_reason)
            prompt = int(self.usage.get("input_tokens") or 0)
            completion = int(self.usage.get("output_tokens") or 0)
            chunk["usage"] = {"prompt_tokens": prompt, "completion_tokens": completion,
                             "total_tokens": prompt + completion}
            out.append(chunk)
            return out
        return out

    def finish(self) -> list[dict]:
        """上游没发 message_stop 就断了：补一个收尾 chunk，别让客户端一直等。"""
        chunk = self._chunk({}, self.finish_reason)
        out = [chunk]
        return out