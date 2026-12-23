"""千问办公对话转发：三个下游协议 → 上游信封 → 下游帧。

## 协议对照

| 下游 | 入参 | 出帧 |
|---|---|---|
| `/v1/chat/completions` | `{model, messages, stream, ...}` | OpenAI chunk |
| `/v1/messages` | Anthropic `{model, messages, system, max_tokens}` | Anthropic event（桥接层转换） |
| `/v1/responses` | `{model, input}` | Responses event（桥接层转换） |

上游本身是 OpenAI 形态（`model_config.format = "openai"`），所以 OpenAI 那条
路近乎直通，Anthropic / Responses 交给 `protocol_bridge` 做事件映射。

## 三件必须在流里做的事

1. **业务错误在信封里**（`statusCodeValue`），HTTP 永远 200 —— 不判就会把
   「额度耗尽」渲染成「空回复」。
2. **自己补结束信号**：上游不发 `data: [DONE]`，用 `event:finish` 收尾。
   不补的话客户端会一直等结束标记（表现为「流挂住」）。
3. **`content` 与 `reasoning_content` 分通道**：思考内容按下游协议决定放哪，
   不能直接拼进正文。
"""
from __future__ import annotations

import logging
import time
import uuid

from admin.platform.qwenwork.core import client, protocol
from admin.platform.qwenwork.services import accounts as qwen_accounts

logger = logging.getLogger("admin.platform.qwenwork.chat")

#: 上游帧里表示「思考中」的字段
REASONING_KEY = "reasoning_content"


def _thinking_choice(body: dict) -> bool | None:
    """从下游请求里读「要不要思考」。

    两种写法都认：OpenAI 的 `reasoning_effort`（`none/off` = 关）与
    Anthropic 的 `thinking: {type: enabled|disabled}`。
    """
    thinking = body.get("thinking")
    if isinstance(thinking, dict):
        kind = str(thinking.get("type") or "").lower()
        if kind == "enabled":
            return True
        if kind == "disabled":
            return False
    effort = str(body.get("reasoning_effort") or "").strip().lower()
    if effort:
        return effort not in ("none", "off")
    return None


def _effort_of(body: dict) -> str:
    """下游档位 → 上游认的四个值。

    上游只接受 `low/medium/high/xhigh`；`minimal` 收成 low、`max/ultra` 收成
    high，其余（`none/off`）视为关闭不注入 —— 静默丢弃会让「档位设了没变化」，
    而用量日志里又记着原值，看起来像上游不认。
    """
    effort = str(body.get("reasoning_effort") or "").strip().lower()
    effort = {"minimal": "low", "max": "high", "ultra": "high"}.get(effort, effort)
    if effort in protocol.VALID_EFFORTS:
        return effort
    thinking = body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("budget_tokens"):
        try:
            budget = int(thinking["budget_tokens"])
        except (TypeError, ValueError):
            return ""
        if budget <= 2048:
            return "low"
        if budget <= 8192:
            return "medium"
        return "high"
    return ""


def stable_session_seed(account, body: dict) -> str:
    """上游 `session_id` 的派生种子（按「账号 + 对话」确定性派生）。

    直接 `uuid4()` 每请求新建会话会让上游的上下文缓存永远命中不了，
    一个号在几分钟里就"新建"几十个会话 —— 风控视角的脚本特征。
    """
    merged = body if isinstance(body, dict) else {}
    if isinstance(body, dict):
        explicit = (body.get("session_id") or body.get("conversation_id")
                    or body.get("user"))
        if isinstance(explicit, str) and explicit.strip():
            merged = dict(body)
            merged.setdefault("conversation_id", explicit.strip())
    try:
        from admin import pool

        return pool.stable_session_id(
            "qwenwork", int(getattr(account, "id", 0) or 0), merged, size=24)
    except Exception:  # noqa: BLE001 - 派生失败退回「不指定」，不能挡住调用
        logger.debug("qwenwork session seed 派生失败", exc_info=True)
        return ""


def _models_of(catalog: dict | None) -> list[dict]:
    if isinstance(catalog, dict):
        rows = catalog.get("models")
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    if isinstance(catalog, list):
        return [row for row in catalog if isinstance(row, dict)]
    return []


def pick_model(catalog: dict | None, model_name: str) -> dict:
    """按名字找模型目录条目；找不到就**原样透传**。

    透传是有意的（recon §7.2 末行）：目录里不返的键也可能是合法请求名
    （`lite` / `flagship` 是隐藏档，实测 200；`qwork-advanced` 是旧键）。
    拒绝未知名字只会把「上游能跑的模型」挡在门外。
    """
    key = protocol.resolve_model_key(model_name)
    rows = _models_of(catalog)
    for row in rows:
        if str(row.get("key") or "") == key:
            return row
    lowered = key.lower()
    for row in rows:
        if str(row.get("key") or "").lower() == lowered:
            return row
        if str(row.get("display_name") or "").lower() == lowered:
            return row
    # 透传：合成一条最小元数据，让下游拿到自己请求的名字而不是空模型名
    return {"key": key, "display_name": str(model_name or key), "rate": 0.0,
            "context_window": protocol.MAX_INPUT_TOKENS, "multimodal": False,
            "enabled": True, "reasoning": protocol.DEFAULT_REASONING,
            "tool_call": None, "is_free": key == protocol.FREE_MODEL_KEY,
            "passthrough": True}


def model_list(catalog: dict | None) -> list[dict]:
    """目录 → OpenAI `/v1/models` 形状（只列可用档位）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for row in _models_of(catalog):
        key = str(row.get("key") or "")
        if not key or key in seen:
            continue
        if row.get("enabled") is False:
            continue
        if key.lower() in protocol.BLOCKED_MODEL_KEYS:
            # 被套餐挡的键不收：收了只会让人选到必然失败的模型
            continue
        seen.add(key)
        out.append({
            "id": key,
            "object": "model",
            "created": 0,
            "owned_by": "qwenwork",
            "name": str(row.get("display_name") or key),
            "x_qwenwork": {
                "display_name": row.get("display_name") or key,
                "rate": row.get("rate"),
                "rate_original": row.get("rate_original"),
                "context_window": row.get("context_window"),
                "context_tiers": row.get("context_tiers") or [],
                "multimodal": bool(row.get("multimodal")),
                "reasoning": bool(row.get("reasoning")),
                "tool_call": row.get("tool_call"),
                "protocol": row.get("protocol") or "chat",
                "provider": row.get("provider") or "",
                "max_output_tokens": row.get("max_output_tokens"),
                "is_free": bool(row.get("is_free")),
            },
        })
    return out


def prepare(db, account, body: dict, *, catalog: dict | None = None) -> dict:
    """准备一次对话：拿 token、定模型、组信封。"""
    data = qwen_accounts.ensure_token(db, account)
    token = qwen_accounts.token_of(data)
    uid = qwen_accounts.uid_of(data)
    if not uid:
        # uid 是 COSY 身份 JSON 的必需输入，缺了发不出任何对话请求
        raise client.UpstreamError(
            "凭证缺少 uid（COSY 身份字段必需），请重新授权该账号",
            status=401, kind="auth")
    machine_id = qwen_accounts.machine_id_of(data)

    if catalog is None:
        catalog = client.fetch_model_catalog(
            token, uid=uid, machine_id=machine_id,
            account_id=int(getattr(account, "id", 0) or 0))

    model = pick_model(catalog, str(body.get("model") or ""))
    messages = protocol.normalize_messages(body.get("messages") or [])
    if not messages:
        raise client.UpstreamError("messages 不能为空", status=400,
                                   kind="bad_request")

    thinking = _thinking_choice(body)
    is_reasoning = protocol.DEFAULT_REASONING if thinking is None else bool(thinking)
    seed = stable_session_seed(account, body)
    # 网关侧下限 16384（策略层），与上游硬范围 [1,131072] 分开：见
    # `protocol.resolve_max_tokens` 的说明。
    max_tokens = protocol.resolve_max_tokens(
        body.get("max_tokens") or body.get("max_completion_tokens"),
        floor=protocol.MIN_OUTPUT_TOKENS)
    upstream = protocol.build_body(
        model_key=str(model.get("key") or ""),
        messages=messages,
        tools=body.get("tools"),
        max_tokens=max_tokens,
        temperature=body.get("temperature"),
        top_p=body.get("top_p"),
        reasoning_effort=_effort_of(body),
        is_reasoning=is_reasoning,
        is_vl=bool(model.get("multimodal")),
        display_name=str(model.get("display_name") or ""),
        session_id=("sess-" + seed[:32]) if seed else "",
        tool_choice=body.get("tool_choice"),
    )
    return {
        "token": token,
        "uid": uid,
        "machine_id": machine_id,
        "account_id": int(getattr(account, "id", 0) or 0),
        "model": model,
        "upstream": upstream,
        # 对外回显的模型名：用**调用方请求的名字**（别名映射对客户端是透明的）
        "model_name": str(body.get("model") or model.get("key") or ""),
    }


def _plan_iterator(plan: dict):
    """按 plan 打上游（唯一一条链路：COSY 签名 + Encode=1）。"""
    yield from client.iter_chat_stream(
        plan["token"], uid=plan["uid"], machine_id=plan["machine_id"],
        body=plan["upstream"], account_id=plan.get("account_id", 0),
        abort=plan.get("abort"), model=str(plan.get("model_name") or ""))


def _credit_of(usage: dict, model_name: str, plan: dict) -> float:
    """估算积分：上游 usage 里没给 credit 时按模型倍率补。

    客户端底部「消耗 N 积分」读的就是 `credit/credits/cost` 这三个同义键。
    """
    if not isinstance(usage, dict):
        return 0.0
    raw = usage.get("credit")
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    try:
        from admin.db import SessionLocal
        from admin.platform.shared import credits_for

        tokens = usage.get("total_tokens") or usage.get("completion_tokens") or 0
        storage = str(plan.get("storage") or plan.get("platform") or "qwenwork")
        with SessionLocal() as _db:
            return credits_for(_db, storage, model_name, tokens)
    except Exception:  # noqa: BLE001 - 算不出积分不能影响正文
        return 0.0


def stream_frames(inner_chunks, *, model_name: str, chunk_id: str,
                  created: int, want_usage: bool = True,
                  plan: dict | None = None, holder: dict | None = None):
    """上游 chunk → 下游 OpenAI SSE 字节帧（**纯逻辑，可离线单测**）。

    `holder` 由网关传入：流结束时把累计 `usage`、首字/末字耗时写回去 ——
    生成器的返回值拿不到，而记账只能从这里读。
    """
    holder = holder if isinstance(holder, dict) else {}
    plan = plan if isinstance(plan, dict) else {}
    usage: dict = {}
    emitted_role = False
    started_at = time.perf_counter()
    first_at = last_at = 0.0

    for inner in inner_chunks:
        if not isinstance(inner, dict):
            continue
        choices = inner.get("choices") or []
        if choices:
            choice = choices[0] or {}
            delta = choice.get("delta") or choice.get("message") or {}
            finish = choice.get("finish_reason")
            content = delta.get("content") or ""
            reasoning = delta.get(REASONING_KEY) or ""
            tool_calls = delta.get("tool_calls")
            if not emitted_role and (content or reasoning or tool_calls):
                yield protocol.sse(protocol.openai_chunk(
                    chunk_id=chunk_id, model_name=model_name, created=created,
                    role="assistant"))
                emitted_role = True
            if tool_calls:
                # tool_calls 必须透传：harness 客户端靠它决定下一步调哪个工具
                yield protocol.sse(protocol.openai_chunk(
                    chunk_id=chunk_id, model_name=model_name, created=created,
                    tool_calls=tool_calls))
            if content or reasoning:
                now = time.perf_counter()
                first_at = first_at or now
                last_at = now
                yield protocol.sse(protocol.openai_chunk(
                    chunk_id=chunk_id, model_name=model_name, created=created,
                    content=content, reasoning=reasoning))
            if finish:
                yield protocol.sse(protocol.openai_chunk(
                    chunk_id=chunk_id, model_name=model_name, created=created,
                    finish_reason=str(finish)))
        # 上游的真实用量可能在 `usage`，也可能只在 `raw_usage.data` 里 ——
        # 统一走 `protocol.usage_of`（含 provider_model / ttft 等自报元信息）
        frame_usage = protocol.usage_of(inner)
        if frame_usage:
            usage = frame_usage

    if want_usage and usage:
        yield protocol.sse(protocol.openai_usage_frame(
            chunk_id=chunk_id, model_name=model_name, usage=usage,
            created=created, credit=_credit_of(usage, model_name, plan)))
    holder["usage"] = usage
    if first_at:
        holder["ttfb_ms"] = int((first_at - started_at) * 1000)
    if last_at:
        holder["total_ms"] = int((last_at - started_at) * 1000)
    # 上游不发 [DONE] → 这里补，否则客户端一直等结束标记
    yield protocol.sse_done()


def stream_openai(plan: dict, *, want_usage: bool = False,
                  holder: dict | None = None):
    """产出 OpenAI SSE 字节帧。"""
    chunk_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    yield from stream_frames(
        _plan_iterator(plan), model_name=str(plan.get("model_name") or ""),
        chunk_id=chunk_id, created=created, want_usage=want_usage,
        plan=plan, holder=holder)


def _merge_tool_calls(store: dict, calls) -> None:
    """按 `index` 累加 tool_calls 的 JSON 片段（上游是分片下发的）。"""
    for call in calls or []:
        if not isinstance(call, dict):
            continue
        index = int(call.get("index") or 0)
        slot = store.setdefault(index, {"id": "", "type": "function",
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


def collect_openai(plan: dict) -> dict:
    """非流式：把流收成一个完整 `chat.completion`。"""
    chunk_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    model_name = str(plan.get("model_name") or "")
    parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict = {}
    finish = "stop"
    usage: dict = {}

    for inner in _plan_iterator(plan):
        if not isinstance(inner, dict):
            continue
        choices = inner.get("choices") or []
        if choices:
            choice = choices[0] or {}
            delta = choice.get("delta") or choice.get("message") or {}
            if delta.get("content"):
                parts.append(str(delta["content"]))
            if delta.get(REASONING_KEY):
                reasoning_parts.append(str(delta[REASONING_KEY]))
            _merge_tool_calls(tool_calls, delta.get("tool_calls"))
            if choice.get("finish_reason"):
                finish = str(choice["finish_reason"])
        frame_usage = protocol.usage_of(inner)
        if frame_usage:
            usage = frame_usage

    message: dict = {"role": "assistant", "content": "".join(parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [tool_calls[index] for index in sorted(tool_calls)]
        finish = "tool_calls" if finish in ("stop", "length") else finish
    out = {
        "id": chunk_id,
        "object": "chat.completion",
        "created": created,
        "model": model_name,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    if usage:
        out["usage"] = protocol.normalize_usage(usage)
        credit = _credit_of(usage, model_name, plan)
        if credit:
            out["usage"]["credit"] = credit
    return out


def describe_catalog_health(catalog: dict | None) -> dict:
    """目录健康度（给 `health()` 用）：条数 + 是否来自静态兜底。"""
    rows = _models_of(catalog)
    return {"models": len(rows),
            "fallback": bool(isinstance(catalog, dict) and catalog.get("_fallback"))}


def summarize_aliases() -> dict:
    """别名表（管理接口回显，便于排障时确认名字映射）。"""
    return dict(protocol.MODEL_ALIASES)
