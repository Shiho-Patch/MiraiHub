"""DuMate 对话转发：三个下游协议 → 同一个 OpenAI 上游。

## 上游就是标准 OpenAI，所以这里**不做私有信封**

`POST /gateway/apis/v1/chat/completions` 收的是标准 OpenAI body，响应
（含 SSE）也是 OpenAI 形状，没有 `{headers, body, statusCodeValue}` 那种信封。
所以 `chat_completions` 是「换 token + 补头 + wire-fix + 透传」，
`messages` / `responses` 走 `protocol_bridge` 做协议转换。

## 本模块负责的两件事

1. **组包**：模型名映射（5 步）、预算夹取、三处 wire-fix、思考归一、
   会话 ID（只在请求头里，body 里没有这个字段）
2. **解流**：把上游事件流翻成下游帧，同时把 `usage` / 首字时刻写回
   `holder` 供网关记账
"""
from __future__ import annotations

import json
import logging
import time
import uuid

from admin.platform.dumate.core import catalog, client, endpoints, protocol
from admin.platform.dumate.services import accounts as dm_accounts

logger = logging.getLogger("admin.platform.dumate.chat")

PLATFORM = endpoints.PLATFORM

#: 上游帧里表示「思考中」的字段（与 OpenAI 生态一致）
REASONING_KEY = "reasoning_content"


def session_id_of(account, body: dict) -> str:
    """会话 ID：客户端给了就用，否则按「账号 + 对话」确定性派生。

    **不能是随机值**：上游按会话做前缀缓存，每请求新建会话等于让上游
    重算整段上下文（首字延迟和费用都翻倍，风控眼里还像脚本）。
    """
    for key in ("x-dumate-session-id", "session_id", "conversation_id"):
        value = body.get(key) if isinstance(body, dict) else None
        if isinstance(value, str) and value.strip():
            return endpoints.session_id_for(value.strip())
    seed = "dumate|%s|%s" % (
        int(getattr(account, "id", 0) or 0),
        str(body.get("user") or "")[:64] if isinstance(body, dict) else "")
    return endpoints.session_id_for(seed)


def prepare(db, account, body: dict, *, catalog_override: dict | None = None
            ) -> dict:
    """准备一次对话：换 token、映射模型、组上游 body。返回 `plan`。"""
    del catalog_override  # 参数位保留：真机核对目录时不需要额外数据源
    data = dm_accounts.ensure_token(db, account)
    requested = str((body or {}).get("model") or "")
    # 静态表（内置目录/别名）认不出时，先拿一次上游真清单再判 ——
    # 进程刚起时 `catalog.live_ids()` 是空的，只靠静态表会把
    # `model-tm-deepseek` 这种「只有上游才认识」的名字误判成不存在。
    if requested and not catalog.is_known(requested) and not catalog.live_ids():
        try:
            raw = client.fetch_models(dm_accounts.token_of(data))
            catalog.register_live([
                str(row.get("id")) for row in (raw.get("data") or [])
                if isinstance(row, dict)])
        except Exception:  # noqa: BLE001 - 拉不到就按静态表判
            logger.debug("DuMate 真清单预取失败", exc_info=True)
    # 不在本平台清单里的名字**直接 400**，不要静默兜底成 `model-text`。
    # 典型：模型管理页里有 `gpt-6-2-astra`（别的平台同步进库的跨平台别名），
    # 它不在上游 43 条里；兜底会让「选 GPT」实际跑默认档，用户以为生效了。
    if requested and not catalog.is_known(requested):
        raise client.UpstreamError(
            "模型 %s 不在 DuMate 可用清单里（可用名字见 /v1/models）" % requested,
            status=404, kind="model_unknown",
            detail="catalog=%d 条；未知名字不再兜底到 model-text" % len(catalog.models()))
    upstream_model = catalog.resolve_model(requested)
    cap = catalog.cap_of(upstream_model)
    upstream_body = protocol.build_upstream_body(
        body, model=upstream_model, cap=cap)
    # **上游一律走流式**，非流式由网关自己聚合（`collect_openai`）。
    #
    # 2026-12-23 真机：下游 `stream:false` 时若把 `stream:false` 透给上游，
    # 上游回的是**整段 JSON**（不是 SSE），而 `iter_chat_stream` 只按 SSE 解，
    # 于是 200 但正文与 usage 全空（`/v1/messages` 也跟着空）。
    # 强制流式 + `stream_options.include_usage` 后，两个模式共用一条解码链路。
    upstream_body["stream"] = True
    upstream_body = protocol.wire_fix(upstream_body, stream=True)
    cookies = dm_accounts.cookies_of(data)
    plan = {
        "account_id": int(getattr(account, "id", 0) or 0),
        "token": dm_accounts.token_of(data),
        # 两个头必须同值：上游用它校验「token 是不是这个号的」
        "account_header": dm_accounts.account_id_of(data),
        "device_id": dm_accounts.device_of(data),
        "session_id": session_id_of(account, body),
        "requested_model": requested,
        # 回给客户端的模型名：用户请求什么就回什么（映射是内部行为，
        # 回显成上游名会让客户端以为选错了模型）
        "model_name": requested or upstream_model,
        "upstream_model": upstream_model,
        "upstream_body": upstream_body,
        "cap": cap,
        "cookie_keys": len(cookies),
    }
    logger.debug("DuMate 组包 acc=%s model=%s→%s cap=%s stream=%s",
                 plan["account_id"], requested, upstream_model, cap,
                 bool(upstream_body.get("stream")))
    return plan


def _iterator(plan: dict):
    """上游事件迭代器（`plan["abort"]` 由网关在客户端断开时触发）。"""
    return client.iter_chat_stream(
        plan["token"],
        account_id=plan.get("account_header", ""),
        device_id=plan.get("device_id", ""),
        session_id=plan.get("session_id", ""),
        body=plan.get("upstream_body") or {},
        db_account_id=int(plan.get("account_id") or 0),
        abort=plan.get("abort"))


def _estimate_credit(model_name: str, tokens: int) -> float:
    """上游没给 `credit` 时按本地倍率估一个（客户端底部「消耗 N 积分」读它）。"""
    if not tokens:
        return 0.0
    try:
        from admin.db import SessionLocal
        from admin.platform.shared import credits_for

        with SessionLocal() as db:
            return float(credits_for(db, PLATFORM, model_name, int(tokens)))
    except Exception:  # noqa: BLE001 - 估算失败不能影响响应
        return 0.0


# ---------------------------------------------------------------------------
# 流式
# ---------------------------------------------------------------------------
def stream_openai(plan: dict, *, want_usage: bool = True,
                  holder: dict | None = None):
    """产出 OpenAI SSE 字节帧。

    `holder` 由网关传入：流结束时把累计 `usage` 与**真实首字时刻**写回去
    供记账 —— 生成器的返回值拿不到，而用量只在最后一帧里。
    """
    holder = holder if isinstance(holder, dict) else {}
    chunk_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    model_name = str(plan.get("model_name") or "")
    usage: dict = {}
    role_sent = False
    started_at = time.perf_counter()
    first_at = last_at = 0.0

    for event in _iterator(plan):
        kind = event.get("kind")
        payload = event.get("payload")
        if kind == protocol.KIND_USAGE:
            frame_usage = protocol.usage_of(payload)
            if frame_usage:
                usage = frame_usage
            continue
        if kind != protocol.KIND_CHUNK:
            # 心跳 / 未知帧：不算正文，也不向后端发任何东西
            continue

        delta = protocol.chunk_delta(payload)
        if not role_sent and (delta["content"] or delta["reasoning"]
                              or delta["tool_calls"]):
            yield protocol.sse(protocol.openai_chunk(
                chunk_id=chunk_id, model_name=model_name, created=created,
                role="assistant"))
            role_sent = True
        if delta["tool_calls"]:
            yield protocol.sse(protocol.openai_chunk(
                chunk_id=chunk_id, model_name=model_name, created=created,
                tool_calls=delta["tool_calls"]))
        if delta["content"] or delta["reasoning"]:
            now = time.perf_counter()
            if not first_at:
                first_at = now
            last_at = now
            yield protocol.sse(protocol.openai_chunk(
                chunk_id=chunk_id, model_name=model_name, created=created,
                content=delta["content"], reasoning=delta["reasoning"]))
        if delta["finish_reason"]:
            yield protocol.sse(protocol.openai_chunk(
                chunk_id=chunk_id, model_name=model_name, created=created,
                finish_reason=delta["finish_reason"]))
        frame_usage = protocol.usage_of(payload)
        if frame_usage:
            # 有些后端把 usage 挂在最后一个正文帧上（不是独立帧）
            usage = frame_usage

    holder["usage"] = usage or holder.get("usage") or {}
    if first_at:
        holder["ttfb_ms"] = int((first_at - started_at) * 1000)
    if last_at:
        holder["total_ms"] = int((last_at - started_at) * 1000)

    if want_usage and usage:
        tokens = int(usage.get("total_tokens")
                     or usage.get("completion_tokens") or 0)
        credit = _estimate_credit(model_name, tokens)
        reported = usage.get("credit")
        if isinstance(reported, (int, float)) and not isinstance(reported, bool):
            credit = float(reported)
        yield protocol.sse(protocol.openai_usage_frame(
            chunk_id=chunk_id, model_name=model_name, usage=usage,
            created=created, credit=credit))
    yield protocol.sse_done()


# ---------------------------------------------------------------------------
# 非流式
# ---------------------------------------------------------------------------
def collect_openai(plan: dict) -> dict:
    """非流式：把上游流收成一个完整 `chat.completion`。

    上游对 `stream:false` 也回整段 JSON，但**统一走流式再聚合**更稳：
    流式路径已经处理了心跳、多行 data、错误帧，非流式复用同一套逻辑
    就不会出现「流式能用、非流式 500」的分裂。
    """
    chunk_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    model_name = str(plan.get("model_name") or "")
    parts: list[str] = []
    reasoning: list[str] = []
    tool_calls: list[dict] = []
    finish = "stop"
    usage: dict = {}

    for event in _iterator(plan):
        if event.get("kind") == protocol.KIND_USAGE:
            frame_usage = protocol.usage_of(event.get("payload"))
            if frame_usage:
                usage = frame_usage
            continue
        if event.get("kind") != protocol.KIND_CHUNK:
            continue
        delta = protocol.chunk_delta(event.get("payload"))
        if delta["content"]:
            parts.append(delta["content"])
        if delta["reasoning"]:
            reasoning.append(delta["reasoning"])
        if delta["tool_calls"]:
            tool_calls.extend(delta["tool_calls"])
        if delta["finish_reason"]:
            finish = delta["finish_reason"]
        frame_usage = protocol.usage_of(event.get("payload"))
        if frame_usage:
            usage = frame_usage

    message: dict = {"role": "assistant", "content": "".join(parts)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["tool_calls"] = _merge_tool_calls(tool_calls)
    out = {
        "id": chunk_id,
        "object": "chat.completion",
        "created": created,
        "model": model_name,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    if usage:
        out["usage"] = {
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or 0),
        }
        if isinstance(usage.get("credit"), (int, float)):
            out["usage"]["credit"] = float(usage["credit"])
    return out


def _merge_tool_calls(frames: list[dict]) -> list[dict]:
    """把 `arguments` 字符串碎片按 `index` 归并成完整调用（recon §4.2）。"""
    merged: dict[int, dict] = {}
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        try:
            index = int(frame.get("index") or 0)
        except (TypeError, ValueError):
            index = 0
        target = merged.setdefault(index, {
            "index": index, "id": "", "type": "function",
            "function": {"name": "", "arguments": ""}})
        if frame.get("id"):
            target["id"] = str(frame["id"])
        if frame.get("type"):
            target["type"] = str(frame["type"])
        function = frame.get("function")
        if isinstance(function, dict):
            if function.get("name"):
                target["function"]["name"] += str(function["name"])
            if function.get("arguments"):
                target["function"]["arguments"] += str(function["arguments"])
    out = [merged[key] for key in sorted(merged)]
    for item in out:
        if not item["function"]["arguments"]:
            item["function"]["arguments"] = "{}"
        if not item["id"]:
            item["id"] = "call_" + uuid.uuid4().hex[:16]
    return out


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------
def model_list(rows: list[dict] | None = None) -> list[dict]:
    """`/v1/models` 的 data 段（默认就是内置 33 个）。"""
    if isinstance(rows, list):
        return rows
    return catalog.models_payload()


def local_model_list() -> list[dict]:
    """内置目录（无号时也能返回，客户端至少能选到模型）。"""
    return catalog.models_payload()


def describe(plan: dict) -> dict:
    """一次组包的诊断信息（`/api/dumate/test` 用，**不含 token/cookie**）。"""
    body = plan.get("upstream_body") or {}
    return {
        "requested_model": plan.get("requested_model"),
        "upstream_model": plan.get("upstream_model"),
        "auto_tier": catalog.auto_tier_of(plan.get("upstream_model")),
        "auto_backend": catalog.auto_tier_backend(plan.get("upstream_model")),
        "max_tokens": body.get("max_tokens"),
        "cap": plan.get("cap"),
        "stream": bool(body.get("stream")),
        "stream_options": body.get("stream_options"),
        "reasoning_effort": body.get("reasoning_effort"),
        "thinking": body.get("thinking"),
        "tools": len(body.get("tools") or []),
        "messages": len(body.get("messages") or []),
        "session_id": plan.get("session_id"),
        "body_bytes": len(json.dumps(body, ensure_ascii=False).encode("utf-8")),
    }
