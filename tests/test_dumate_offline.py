"""DuMate 平台离线单测（**不联网、不碰数据库**）。

## 这个测试防什么

DuMate 的三处 wire-fix、预算夹取、模型映射五步、SSE 解码，全部是
「不做就静默降级」的类型：

  * 不删 `max_completion_tokens` → 直接 400
  * 不补 `stream_options.include_usage` → 200 但 usage 全 0（记账为 0）
  * 不修 tools 参数 type → `malformed_json`
  * 预算不夹 → 400 越界，或者客户端要 1024 被 `length` 掐断
  * 映射少一步 → 用户选 A 拿到 B，响应还是 200，无从察觉
  * SSE 把 `: keepalive` 当正文 → 下游收到空 delta，看门狗永不超时

任何一条退化都不会抛异常，只会「结果不对」。所以钉成断言。

## 怎么跑

    python tests/test_dumate_offline.py

退出码 0 = 全过；1 = 有失败项（末行会列出来）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from admin.platform.dumate.core import catalog, device, protocol

_passed = 0
_failed: list[str] = []
_skipped = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global _passed
    if ok:
        _passed += 1
        print("  [ok] %s" % label)
    else:
        _failed.append(label if not detail else "%s -> %s" % (label, detail))
        print("  [FAIL] %s%s" % (label, (" -> " + detail) if detail else ""))


def equal(label: str, actual, expected) -> None:
    check(label, actual == expected, "得到 %r，期望 %r" % (actual, expected))


# ---------------------------------------------------------------------------
# 1. 设备 ID
# ---------------------------------------------------------------------------
def test_device_id() -> None:
    print("设备 ID（`1|windows.<64hex>`，HMAC 确定性）")
    seed = "6f2b0c1e-1c1a-4c3a-9d1e-000000000001"
    device_id = device.derive_device_id(seed)

    check("格式符合上游正则", device.is_valid_device_id(device_id), device_id)
    check("前缀是 1|windows.", device_id.startswith("1|windows."), device_id)
    equal("hex 段长度", len(device_id) - len("1|windows."), 64)
    equal("确定性（同 seed 同结果）", device.derive_device_id(seed), device_id)
    check("不同 seed 不同 ID",
          device.derive_device_id(seed + "x") != device_id)

    # 手算一遍 HMAC，确认不是随便拼的字符串
    import hashlib
    import hmac

    expect = hmac.new(seed.encode(), b"qianfan", hashlib.sha256).hexdigest()
    equal("与 HMAC-SHA256(seed, 'qianfan') 一致",
          device_id[len("1|windows."):], expect)

    # 非法值必须被判否
    for bad in ("", "1|windows.", "1|windows." + "A" * 64,
                "1|linux." + "a" * 64, "windows." + "a" * 64,
                "1|windows." + "a" * 63):
        check("拒绝非法值 %.24r" % bad, not device.is_valid_device_id(bad))

    # 落库取值的三种状态
    data: dict = {}
    got, got_seed = device.ensure_device_id(data)
    check("空凭证生成合法 ID", device.is_valid_device_id(got), got)
    equal("seed 写回 data", data.get("machine_seed"), got_seed)
    equal("device_id 写回 data", data.get("device_id"), got)
    again, again_seed = device.ensure_device_id(data)
    equal("二次取值复用同一个 ID", again, got)
    equal("二次取值复用同一个 seed", again_seed, got_seed)

    broken = {"device_id": "garbage", "machine_seed": seed}
    repaired, repaired_seed = device.ensure_device_id(broken)
    equal("坏 device_id 用已有 seed 重算", repaired, device_id)
    equal("重算不改 seed", repaired_seed, seed)

    equal("日志打码只留 16 位",
          device.mask_device_id(device_id), device_id[:16] + "…")


# ---------------------------------------------------------------------------
# 2. wire-fix 三处断言
# ---------------------------------------------------------------------------
def test_wire_fix() -> None:
    print("\nwire-fix（三处必改，不做就 400 / 记 0 token）")
    body = {
        "model": "model-text",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 8000,
        "max_completion_tokens": 9000,
        "parallel_tool_calls": True,
        "stream": True,
        "tools": [{
            "type": "function",
            "function": {"name": "read_file",
                         "parameters": {"type": "object",
                                        "properties": {
                                            "path": {"type": "string"}}}},
        }],
    }
    fixed = protocol.wire_fix(body)

    check("① 删掉 max_completion_tokens",
          "max_completion_tokens" not in fixed, repr(fixed.keys()))
    equal("① 保留 max_tokens", fixed.get("max_tokens"), 8000)
    check("① 删掉 parallel_tool_calls",
          "parallel_tool_calls" not in fixed)
    equal("② 补 stream_options.include_usage",
          fixed.get("stream_options"), {"include_usage": True})
    equal("② 原 stream_options 被合并而不是覆盖",
          protocol.wire_fix({"stream": True,
                             "stream_options": {"foo": 1}})["stream_options"],
          {"foo": 1, "include_usage": True})
    check("② 非流式不带 stream_options",
          "stream_options" not in protocol.wire_fix(
              {"stream": False, "stream_options": {"include_usage": True}}))
    equal("③ tools 参数 type 保持 object",
          fixed["tools"][0]["function"]["parameters"]["type"], "object")
    equal("③ 嵌套属性不被改成 object",
          fixed["tools"][0]["function"]["parameters"]["properties"]["path"]["type"],
          "string")

    # 参数缺 type / 是布尔 / 是数组：上游三种都会报 malformed_json
    for raw, label in (
            ({"properties": {"a": {"type": "string"}}}, "缺 type"),
            (True, "是布尔"),
            ([{"type": "string"}], "是数组"),
            (None, "是 null")):
        out = protocol.wire_fix({"tools": [{"type": "function",
                                           "function": {"name": "f",
                                                        "parameters": raw}}]})
        params = out["tools"][0]["function"]["parameters"]
        check("③ 参数「%s」被规范成 object" % label,
              params.get("type") == "object"
              and isinstance(params.get("properties"), dict), repr(params))

    # 同名工具去重（上游静默，我们显式丢弃第二条）
    dup = protocol.wire_fix({"tools": [
        {"type": "function", "function": {"name": "a",
                                          "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "a",
                                          "parameters": {"type": "object"}}},
    ]})
    equal("同名工具去重", len(dup["tools"]), 1)

    # type 数组取首个非 null
    arr = protocol.wire_fix({"tools": [{"type": "function", "function": {
        "name": "f", "parameters": {"type": "object", "properties": {
            "x": {"type": ["string", "null"]}}}}}]})
    equal("type 数组取非 null",
          arr["tools"][0]["function"]["parameters"]["properties"]["x"]["type"],
          "string")

    # 工具名不许改（改名会让模型按新名调用、客户端按原名匹配）
    named = protocol.wire_fix({"tools": [{"type": "function", "function": {
        "name": "keep_me", "parameters": {}}}]})
    equal("工具名不改写", named["tools"][0]["function"]["name"], "keep_me")

    # tool_calls.arguments 必须是字符串；空则 "{}"
    msgs = protocol.wire_fix({"messages": [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "f", "arguments": {"a": 1}}},
            {"id": "c2", "type": "function",
             "function": {"name": "g", "arguments": ""}}]}]})
    calls = msgs["messages"][0]["tool_calls"]
    equal("arguments 对象被转成字符串", calls[0]["function"]["arguments"], '{"a": 1}')
    equal("arguments 空串变 {}", calls[1]["function"]["arguments"], "{}")
    equal("纯工具调用的 content 用 null", msgs["messages"][0]["content"], None)

    # 消息 name 超 128 → 截断 + 哈希后缀
    long_name = protocol.wire_fix({"messages": [
        {"role": "user", "name": "x" * 300, "content": "hi"}]})
    shrunk = long_name["messages"][0]["name"]
    check("超长 name 被截断到 128", len(shrunk) <= 128, str(len(shrunk)))

    # 无 tools 时 `tool_choice=required` 上游 400
    check("无 tools 时丢掉 tool_choice=required",
          "tool_choice" not in protocol.wire_fix({"tool_choice": "required"}))
    equal("有 tools 时保留 tool_choice",
          protocol.wire_fix({"tool_choice": "required", "tools": [
              {"type": "function",
               "function": {"name": "f", "parameters": {}}}]}).get("tool_choice"),
          "required")

    # 内部标记不许发给上游
    check("下划线内部字段被剥掉",
          "_dumate_anthropic" not in protocol.wire_fix(
              {"_dumate_anthropic": True, "model": "x"}))


# ---------------------------------------------------------------------------
# 3. 预算夹取与 cap 回落
# ---------------------------------------------------------------------------
def test_max_tokens() -> None:
    print("\nmax_tokens 夹取（min(max(v or 32768, 65536), cap)）")
    equal("客户端给 1000 → 抬到 65536", protocol.clamp_max_tokens(1000, 393216),
          65536)
    equal("客户端没给 → 65536", protocol.clamp_max_tokens(None, 393216), 65536)
    equal("客户端给 0 → 65536", protocol.clamp_max_tokens(0, 393216), 65536)
    equal("客户端给字符串数字", protocol.clamp_max_tokens("8000", 393216), 65536)
    equal("客户端给垃圾值 → 65536", protocol.clamp_max_tokens("abc", 393216),
          65536)
    equal("超 cap 被削到 cap", protocol.clamp_max_tokens(999999, 393216),
          393216)
    equal("cap 缺失回落 131072", protocol.clamp_max_tokens(500000, None), 131072)
    equal("cap=0 回落 131072", protocol.clamp_max_tokens(500000, 0), 131072)
    equal("cap 比下限还小时以 cap 为准",
          protocol.clamp_max_tokens(None, 4096), 4096)

    # cap 取值优先级：实测表 > 目录值 > 全局兜底
    equal("model-text 实测 cap", catalog.cap_of("model-text"), 393216)
    equal("text.L1 实测 cap（≥2M，未探顶）",
          catalog.cap_of("dm-auto-model/text.L1"), 2000000)
    equal("text.L2 实测 cap", catalog.cap_of("dm-auto-model/text.L2"), 131072)
    equal("glm-5 实测 cap", catalog.cap_of("glm-5"), 131072)
    equal("目录里有但实测表没有 → 用目录 limit.output",
          catalog.cap_of("glm-53"), 128000)
    equal("目录里没有 → 回落 131072", catalog.cap_of("no-such-model-xyz"), 131072)
    equal("带 [1M] 后缀也能查到 cap",
          catalog.cap_of("model-text[1M]"), 393216)

    # 400 错误体自学（三条实测文案）
    cases = (
        ("max_tokens range is [1, 393216]", 393216),
        ("max_tokens参数非法：限制数值范围[1,131072]", 131072),
        ("Range of max_tokens should be [1, 131072]", 131072),
    )
    for text, want in cases:
        equal("从错误体读上限 %r" % text[:28],
              catalog.parse_cap_from_error(text), want)
    equal("错误体里没有范围 → None",
          catalog.parse_cap_from_error("required headers invalid"), None)
    equal("范围明显不合理 → 不采纳",
          catalog.parse_cap_from_error("max_tokens range is [1, 999999999]"),
          None)

    # 自学值优先于目录值（TTL 7 天）
    learned_model = "unit-test-learned-model"
    catalog.remember_cap(learned_model, 262144)
    equal("自学值参与 cap 计算", catalog.cap_of(learned_model), 262144)


# ---------------------------------------------------------------------------
# 4. 模型映射 5 步
# ---------------------------------------------------------------------------
def test_model_mapping() -> None:
    print("\n模型映射（5 步，顺序命中即停）")
    equal("目录条目数 33", len(catalog.models()), 33)

    # 第 1 步：实测云端路由 → 原样
    for name in sorted(catalog.CLOUD_UPSTREAM):
        equal("① 云端路由原样 %s" % name, catalog.resolve_model(name), name)

    # 第 2 步：目录 33 个 id → 原样（不许兜底）
    equal("② 目录 id 原样（客户端路由）",
          catalog.resolve_model("gpt-6-sol"), "gpt-6-sol")
    equal("② 目录 id 原样（dm-auto-model 档位）",
          catalog.resolve_model("dm-auto-model/text.L1"),
          "dm-auto-model/text.L1")
    equal("② 目录 id 大小写不敏感",
          catalog.resolve_model("KIMI-K3"), "kimi-k3")

    # 第 3 步：cloud_aliases
    pairs = (
        ("glm-5", "glm-53"),
        ("glm-5.3", "glm-53"),
        ("glm-5.3-flash", "glm-53-flash"),
        ("deepseek-v4.1", "deepseek-v4-pro"),
        ("deepseek-v4.1-flash", "deepseek-v41-flash"),
        ("kimi-k3.1-pro", "kimi-k31"),
        ("qwen-3.8-flash", "qwen38-flash"),
    )
    for name, want in pairs:
        equal("③ 云端别名 %s → %s" % (name, want),
              catalog.resolve_model(name), want)

    # 第 4 步：普通别名
    equal("④ 普通别名 gpt-4o → model-text",
          catalog.resolve_model("gpt-4o"), "model-text")
    equal("④ 普通别名 qwen-max → qwen3.8-max",
          catalog.resolve_model("qwen-max"), "qwen3.8-max")
    equal("④ 普通别名 kimi → kimi-k3", catalog.resolve_model("kimi"), "kimi-k3")

    # 第 5 步：兜底
    equal("⑤ 未知模型回落 model-text",
          catalog.resolve_model("totally-unknown-xyz"), "model-text")
    equal("⑤ 空模型名回落 model-text", catalog.resolve_model(""), "model-text")

    # 预处理：剥 [1M]（大小写不敏感）
    equal("[1M] 剥离后走第 1 步", catalog.resolve_model("model-text[1M]"),
          "model-text")
    equal("[1m] 小写也剥", catalog.resolve_model("model-text[1m]"),
          "model-text")
    equal("剥离后仍未知 → 兜底",
          catalog.resolve_model("whatever[1M]"), "model-text")

    # 预处理：claude-* 通道改写
    equal("claude-sonnet-4-5 → text.L0",
          catalog.resolve_model("claude-sonnet-4-5"),
          "dm-auto-model/text.L0")
    equal("claude-opus-4 → text.L1",
          catalog.resolve_model("claude-opus-4"), "dm-auto-model/text.L1")
    equal("claude-haiku-3 → model-text",
          catalog.resolve_model("claude-haiku-3"), "model-text")
    equal("claude-fable-2 → text.L2",
          catalog.resolve_model("claude-fable-2"), "dm-auto-model/text.L2")

    # dm-auto-model 三档
    equal("裸 dm-auto-model → text.L0",
          catalog.resolve_model("dm-auto-model"), "dm-auto-model/text.L0")
    equal("dm-auto-model-l1 → text.L1",
          catalog.resolve_model("dm-auto-model-l1"), "dm-auto-model/text.L1")
    equal("dm-auto-model-l2 → text.L2",
          catalog.resolve_model("dm-auto-model-l2"), "dm-auto-model/text.L2")
    equal("档位判定 L0", catalog.auto_tier_of("dm-auto-model/text.L0"), "L0")
    equal("档位判定 L2", catalog.auto_tier_of("dm-auto-model/mm.L2"), "L2")
    equal("非自动档没有档位", catalog.auto_tier_of("model-text"), "")
    equal("L0 真实后端", catalog.auto_tier_backend("dm-auto-model/text.L0"),
          "deepseek-v4.1-flash-low-latency")
    equal("L1 真实后端", catalog.auto_tier_backend("dm-auto-model/text.L1"),
          "kimi-k3")
    equal("L2 真实后端", catalog.auto_tier_backend("dm-auto-model/text.L2"),
          "qwen3.8-max")

    # mm.* 是视觉命名空间，与同名 text 档共用同一个真实后端
    equal("mm.L0 与 text.L0 同后端",
          catalog.auto_tier_backend("dm-auto-model/mm.L0"),
          catalog.auto_tier_backend("dm-auto-model/text.L0"))

    # 目录元信息（来源 / asOf 必须可追溯）
    meta = catalog.catalog_meta()
    equal("目录 asOf", meta["asOf"], "2026-12-07")
    check("目录来源已标注 MIT", "MIT" in meta["license"], meta["license"])
    check("目录来源指向 dumate2api", "dumate2api" in meta["source"],
          meta["source"])
    equal("排除条目数 23", meta["excluded"], 23)

    # /v1/models 形状
    rows = catalog.models_payload()
    equal("/v1/models 条目数", len(rows), 33)
    sample = next(row for row in rows if row["id"] == "model-text")
    equal("/v1/models object 字段", sample["object"], "model")
    equal("/v1/models 能力块 context",
          sample["x_dumate"]["context"], 1000000)
    equal("/v1/models 能力块 cap",
          sample["x_dumate"]["max_tokens_cap"], 393216)
    check("/v1/models 能力块识别视觉", sample["x_dumate"]["vision"] is True)
    equal("model-text 无自动档位", sample["x_dumate"]["auto_tier"], "")

    # 上游目录转形状时会过滤非对话入口
    filtered = catalog.upstream_models_payload({"data": [
        {"id": "model-text", "limit": {"input": 1048576, "output": 393216}},
        {"id": "model-embedding-1"},
        {"id": "dumate-image-2"},
        {"id": "tmp-abc"},
        {"id": "reranker-base"},
        {"id": "llm-mock"},
    ]})
    equal("上游目录只留对话入口",
          [row["id"] for row in filtered], ["model-text"])


# ---------------------------------------------------------------------------
# 5. SSE 帧 → OpenAI chunk
# ---------------------------------------------------------------------------
def test_sse() -> None:
    print("\nSSE 解码（心跳不计活动 / 用量独立帧 / 多行事件）")
    lines = [
        b": keepalive\n",
        b"\n",
        b"data: \n",
        b"\n",
        b'data: {"id":"c1","object":"chat.completion.chunk","choices":'
        b'[{"index":0,"delta":{"role":"assistant","content":""},'
        b'"finish_reason":null}]}\n',
        b"\n",
        b'data: {"id":"c1","choices":[{"index":0,"delta":'
        b'{"reasoning_content":"\xe7\x94\xa8\xe6\x88\xb7\xe9\x97\xae\xe7\x9a\x84\xe6\x98\xaf"},'
        b'"finish_reason":null}]}\n',
        b"\n",
        b'data: {"id":"c1","choices":[{"index":0,"delta":'
        b'{"content":"SSE \xe6\x98\xaf"},'
        b'"finish_reason":null}]}\n',
        b"\n",
        b'data: {"id":"c1","choices":[{"index":0,"delta":{},'
        b'"finish_reason":"stop"}]}\n',
        b"\n",
        b'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":1234,'
        b'"completion_tokens":56,"total_tokens":1290}}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]
    events = protocol.decode_frames(lines)

    kinds = [event["kind"] for event in events]
    equal("注释行是心跳", kinds[0], protocol.KIND_HEARTBEAT)
    check("`:` 注释不计活动", events[0]["activity"] is False)
    # `:` 注释一条 + 空 `data:` 一条（空行本身只是事件边界，不产生事件）
    equal("心跳只有注释与空 data 两种",
          kinds.count(protocol.KIND_HEARTBEAT), 2)
    check("空 data 也不计活动",
          all(event["activity"] is False for event in events
              if event["kind"] == protocol.KIND_HEARTBEAT))

    # 正文帧：kind=chunk 且算活动
    chunks = [event for event in events
              if event["kind"] == protocol.KIND_CHUNK]
    equal("正文帧数量", len(chunks), 4)
    check("正文帧算活动", all(event["activity"] is True for event in chunks))

    deltas = [protocol.chunk_delta(event["payload"]) for event in chunks]
    equal("首帧只有 role", (deltas[0]["role"], deltas[0]["content"]),
          ("assistant", ""))
    equal("思考增量落到 reasoning", deltas[1]["reasoning"], "用户问的是")
    equal("正文增量落到 content", deltas[2]["content"], "SSE 是")
    equal("收尾原因可读", deltas[3]["finish_reason"], "stop")

    # 用量帧：独立 kind、不算活动、不带 choices
    usage_events = [event for event in events
                    if event["kind"] == protocol.KIND_USAGE]
    equal("用量是独立帧", len(usage_events), 1)
    check("用量帧不算活动", usage_events[0]["activity"] is False)
    usage = protocol.usage_of(usage_events[0]["payload"])
    equal("用量 prompt_tokens", usage["prompt_tokens"], 1234)
    equal("用量 total_tokens", usage["total_tokens"], 1290)

    equal("[DONE] 单独一种 kind",
          [event["kind"] for event in events][-1], protocol.KIND_DONE)

    # 多行事件：SSE 规范要求以 \n 连接后才是完整载荷
    split = protocol.decode_frames([
        b'data: {"id":"x","choices":[{"index":0,\n',
        b'data: "delta":{"content":"ab"}}]}\n',
        b"\n",
    ])
    split_chunks = [event for event in split
                    if event["kind"] == protocol.KIND_CHUNK]
    check("多行 data 被拼成一个事件", len(split_chunks) == 1,
          str(len(split_chunks)))
    if split_chunks:
        equal("多行 data 的内容完整",
              protocol.chunk_delta(split_chunks[0]["payload"])["content"], "ab")

    # 流里回业务错误：要有 error 标记（上层据此换号/冷却）
    err = protocol.decode_frames([
        b'data: {"error":{"message":"token invalid","code":"401"}}\n', b"\n"])
    check("错误帧被标记", bool(err and err[0].get("error")), repr(err))
    check("错误帧不算活动", bool(err) and err[0]["activity"] is False)

    # 垃圾桶帧：非法 JSON 不抛异常
    junk = protocol.decode_frames([b"data: {not json", b""])
    equal("非法 JSON → invalid", junk[0]["kind"], protocol.KIND_INVALID)

    # 下游帧形状
    chunk = protocol.openai_chunk(chunk_id="chatcmpl-1", model_name="model-text",
                                  content="hi", created=1)
    equal("chunk object 字段", chunk["object"], "chat.completion.chunk")
    equal("chunk 回显模型名", chunk["model"], "model-text")
    equal("chunk delta 内容", chunk["choices"][0]["delta"]["content"], "hi")
    equal("sse 编码带 data: 前缀", protocol.sse(chunk)[:6], b"data: ")
    check("sse 以空行收尾", protocol.sse(chunk).endswith(b"\n\n"))
    equal("done 帧内容", protocol.sse_done(), b"data: [DONE]\n\n")
    usage_frame = protocol.openai_usage_frame(
        chunk_id="chatcmpl-1", model_name="model-text",
        usage={"prompt_tokens": 1, "completion_tokens": 2}, created=1,
        credit=0.5)
    equal("用量帧 choices 为空", usage_frame["choices"], [])
    equal("用量帧 total_tokens 自动补",
          usage_frame["usage"]["total_tokens"], 3)
    equal("用量帧同时给三个同义积分键",
          (usage_frame["usage"]["credit"], usage_frame["usage"]["credits"],
           usage_frame["usage"]["cost"]), (0.5, 0.5, 0.5))


# ---------------------------------------------------------------------------
# 6. 组包 + 平台登记 + 契约
# ---------------------------------------------------------------------------
def test_build_and_contract() -> None:
    print("\n组包 / 平台登记 / 契约")
    body = {
        "model": "dm-auto-model-l1",
        "messages": [{"role": "user", "content": "hi"}],
        "max_completion_tokens": 1234,
        "stream": True,
        "reasoning_effort": "low",
    }
    built = protocol.build_upstream_body(
        body, model=catalog.resolve_model(body["model"]),
        cap=catalog.cap_of("dm-auto-model/text.L1"))
    equal("组包映射模型名", built["model"], "dm-auto-model/text.L1")
    equal("组包用 max_completion_tokens 兜底后夹取",
          built["max_tokens"], 65536)
    check("组包后没有 max_completion_tokens",
          "max_completion_tokens" not in built)
    equal("组包补上 stream_options",
          built["stream_options"], {"include_usage": True})
    # `dm-auto-model/text.L1` 不在思考白名单里 → 不翻译档位（纯透传）
    equal("白名单外不翻译 thinking", built.get("thinking"), None)
    equal("白名单外保留原始档位", built.get("reasoning_effort"), "low")

    # 白名单内：low 归一成 high，同时下发 thinking + enable_thinking
    whitelisted = protocol.build_upstream_body(
        {"model": "model-text", "reasoning_effort": "low", "stream": False},
        model="model-text", cap=393216)
    equal("白名单内 low → high", whitelisted.get("reasoning_effort"), "high")
    equal("白名单内开思考", whitelisted.get("thinking"), {"type": "enabled"})
    equal("白名单内 enable_thinking", whitelisted.get("enable_thinking"), True)

    none_case = protocol.build_upstream_body(
        {"model": "model-text", "reasoning_effort": "none", "stream": False},
        model="model-text", cap=393216)
    check("none 时删掉档位字段",
          "reasoning_effort" not in none_case, repr(none_case.keys()))
    equal("none 时显式关思考", none_case.get("thinking"),
          {"type": "disabled"})
    equal("none 时 enable_thinking=False",
          none_case.get("enable_thinking"), False)

    # 契约：平台登记 + Gateway / AccountOps / ClientProbe
    from admin.platform import registry
    from admin.platform.dumate import PLATFORM, REALM, REALMS, TASK_NAMES
    from admin.platform.dumate.platform_gateway import DumateAccountOps
    from admin.platform.dumate.platform_gateway import DumateGateway
    from admin.platform.gateway import AccountOps as _AO
    from admin.platform.gateway import ClientProbe as _CP
    from admin.platform.gateway import Gateway as _GW

    equal("PLATFORM", PLATFORM, "dumate")
    equal("单区 REALMS", tuple(REALMS), ("",))
    equal("固定区 REALM", REALM, "")

    spec = registry.get(PLATFORM)
    check("PlatformSpec 已登记", spec is not None)
    if spec is not None:
        equal("spec.id", spec.id, "dumate")
        equal("spec.label", spec.label, "百度搭子")
        equal("spec.storage()", spec.storage(), "dumate")
        equal("spec.gateway", spec.gateway, "admin.platform.dumate.gateway")
        equal("spec.platform_gateway", spec.platform_gateway,
              "admin.platform.dumate.platform_gateway:DumateGateway")
        equal("spec 不支持本机扫描", spec.supports_local_scan, False)
        # 有浏览器授权入口 → 不能是 `import-only`（那会把 phone/authorize
        # 两种「添加账号」方式在抽屉里整段过滤掉）
        equal("spec.auth_mode", spec.auth_mode, "device-auth")
        check("actions 含 begin-auth",
              "begin-auth" in (spec.extra.get("actions") or []),
              str(spec.extra.get("actions")))
        equal("spec.realm", spec.realm, "")
        equal("spec.icon", spec.icon, "dumate")
        equal("extra.quota_unit", spec.extra.get("quota_unit"), "points")
        equal("extra.protocols", sorted(spec.extra.get("protocols") or []),
              ["anthropic", "openai", "responses"])
        for action in ("import", "refresh-quota", "checkin", "usage",
                       "export", "import-file"):
            check("extra.actions 含 %s" % action,
                  action in (spec.extra.get("actions") or []),
                  repr(spec.extra.get("actions")))
        # `import-batch` 不是 UI 认识的动作名（它只是后端路径），
        # 写进 actions 会渲染出一个没有显示名的按钮
        check("extra.actions 不含 UI 不认识的 import-batch",
              "import-batch" not in (spec.extra.get("actions") or []),
              repr(spec.extra.get("actions")))
        equal("extra.task_runners", spec.extra.get("task_runners"),
              list(TASK_NAMES))
        check("rating 有 tier", bool(spec.rating.get("tier")),
              repr(spec.rating))

    # install() 必须幂等
    from admin.platform.dumate import install

    before = registry.get(PLATFORM)
    install()
    after = registry.get(PLATFORM)
    check("install() 幂等", before is after)

    gateway = DumateGateway("")
    ops = gateway.account_ops()
    check("DumateGateway 满足 Gateway", isinstance(gateway, _GW))
    check("account_ops 满足 AccountOps", isinstance(ops, _AO))
    check("client_probe 满足 ClientProbe",
          isinstance(gateway.client_probe(), _CP))
    equal("platform_id 是类属性", DumateGateway.platform_id, "dumate")
    equal("task_runners 与 TASK_NAMES 一致", sorted(gateway.task_runners()),
          sorted(TASK_NAMES))
    equal("注册表能按名字取到实例",
          type(registry.load_platform_gateway(spec)).__name__, "DumateGateway")

    # 12 项账号池操作一个都不能少（漏了只能靠 isinstance 的模糊报错发现）
    for name in ("list", "scan", "import_local", "import_record", "refresh",
                 "keepalive", "checkin", "credits", "usage", "health",
                 "inject", "export"):
        check("AccountOps.%s 可调用" % name, callable(getattr(ops, name, None)))

    # 本机扫描如实不支持
    scan = ops.scan()
    equal("scan().supported", scan.get("supported"), False)
    check("scan() 给出原因", bool(scan.get("reason")), repr(scan.get("reason")))
    equal("import_local().supported",
          ops.import_local(None).get("supported"), False)

    # 转发入口必须是 async 且带 PATHS
    import inspect

    from admin.platform.dumate import gateway as impl

    check("dispatch 是 async", inspect.iscoroutinefunction(impl.dispatch))
    equal("PATHS 覆盖六条入口", sorted(impl.PATHS),
          sorted(["/v1/chat/completions", "/v1/messages",
                  "/v1/messages/count_tokens", "/v1/responses",
                  "/v1/models", "/v1/balance"]))
    for name in ("chat_completions", "messages", "responses", "count_tokens",
                 "list_models", "balance"):
        check("gateway.%s 是 async" % name,
              inspect.iscoroutinefunction(getattr(impl, name, None)))

    # 账号池视图不含任何凭证字段
    class _FakeAccount:
        id = 1
        name = "demo"
        uid = "1000123456"
        status = "active"
        balance_remain = 500
        balance_total = 1000
        credits_snapshot = json.dumps({"remain": 500, "total": 1000,
                                       "is_subscribed": True})
        credits_expire_at = None
        credits_synced_at = None
        last_sync_at = None
        created_at = None
        last_used_at = None
        auth_json = json.dumps({
            "cookies": {"BDUSS": "secret-bduss",
                        "bce-long-term-sessionid": "secret-sess"},
            "account_id": "1000123456",
            "token": "secret-token",
            "device_id": "1|windows." + "a" * 64,
            "machine_seed": "seed-xyz"})

    from admin.platform.dumate.services import accounts as dm_accounts

    view = dm_accounts.public_view(_FakeAccount())
    blob = json.dumps(view, ensure_ascii=False)
    check("账号视图不含 cookie 明文", "secret-bduss" not in blob, blob[:120])
    check("账号视图不含 token 明文", "secret-token" not in blob, blob[:120])
    equal("账号视图标注额度单位", view.get("balance_unit"), "points")

    # 导出：脱敏档不含 cookie，完整档带去回来能还原
    plain = dm_accounts.export_record(_FakeAccount(), reveal=False)
    check("脱敏导出不含 cookies", "cookies" not in plain, repr(plain)[:120])
    backup = dm_accounts.export_record(_FakeAccount(), reveal=True)
    equal("完整导出带 cookie 键数",
          sorted(backup.get("cookies") or []),
          ["BDUSS", "bce-long-term-sessionid"])
    equal("完整导出带设备种子",
          backup.get("machine_seed"), "seed-xyz")
    check("完整导出设备 ID 未打码",
          device.is_valid_device_id(backup.get("device_id") or ""),
          str(backup.get("device_id"))[:20])

    # cookie 解析：整行 / JSON / 浏览器数组三种形态
    line = "BDUSS=abc; bce-long-term-sessionid=def; bce-login-accountid=123"
    equal("整行 cookie 解析",
          dm_accounts.parse_cookie_text(line),
          {"BDUSS": "abc", "bce-long-term-sessionid": "def",
           "bce-login-accountid": "123"})
    equal("JSON 对象解析",
          dm_accounts.parse_cookie_text('{"BDUSS":"a","bce-sessionid":"b"}'),
          {"BDUSS": "a", "bce-sessionid": "b"})
    equal("JSON 嵌套 cookies 解析",
          dm_accounts.parse_cookie_text('{"cookies":{"BDUSS":"a"}}'),
          {"BDUSS": "a"})
    equal("浏览器数组解析",
          dm_accounts.parse_cookie_text(
              '[{"name":"BDUSS","value":"a"},{"name":"bce-sessionid",'
              '"value":"b"}]'),
          {"BDUSS": "a", "bce-sessionid": "b"})

    # 判据：缺必需键必须报出**缺哪个**
    for bad, marker in ((("bce-sessionid", "x"), "BDUSS"),
                        (("BDUSS", "x"), "bce-long-term-sessionid")):
        cookies = dict([bad]) if isinstance(bad, tuple) and len(bad) == 2 else {}
        try:
            dm_accounts.validate_cookies(cookies)
        except ValueError as exc:
            check("缺键报出具体键名（缺 %s）" % marker,
                  marker in str(exc), str(exc)[:80])
        else:
            check("缺键应报错（缺 %s）" % marker, False, "没有抛 ValueError")


def test_catalog_merge() -> None:
    """上游清单 + 内置目录合并（2026-12-23 反馈：只看到 3 个档位）。"""
    from admin.platform.dumate.core import catalog, client, endpoints

    builtin = catalog.merge_payload(None)
    counts = catalog.payload_counts(builtin)
    check("无上游时回内置目录", counts["total"] >= 30, str(counts))
    equal("内置条目全部打 builtin 标记", counts["builtin"], counts["total"])

    narrow = [
        {"id": "model-text", "object": "model", "x_dumate": {"context": 1}},
        {"id": "dm-auto-model/text.L0", "object": "model", "x_dumate": {}},
        {"id": "dm-auto-model/text.L1", "object": "model", "x_dumate": {}},
    ]
    merged = catalog.merge_payload(narrow)
    ids = [item["id"] for item in merged]
    check("合并后条数大于窄清单", len(merged) > len(narrow), str(len(merged)))
    equal("上游条目排在最前", ids[:3],
          ["model-text", "dm-auto-model/text.L0", "dm-auto-model/text.L1"])
    equal("上游条目计数", catalog.payload_counts(merged)["upstream"], 3)
    check("内置补齐了 deepseek",
          any(name.startswith("deepseek") for name in ids), str(ids[:6]))
    equal("同 id 不重复", len(ids), len(set(ids)))
    equal("同 id 以上游那条为准（context 保留）",
          merged[0]["x_dumate"].get("context"), 1)
    equal("内置补的那条标 builtin",
          merged[3]["x_dumate"].get("source"), "builtin")

    check("models_all_url 指向 /models/all",
          endpoints.models_all_url().endswith("/gateway/apis/v1/models/all"),
          endpoints.models_all_url())
    check("client 提供 fetch_models_all",
          callable(getattr(client, "fetch_models_all", None)))
    check("窄清单阈值存在",
          isinstance(getattr(__import__(
              "admin.platform.dumate.gateway", fromlist=["x"]),
              "_SMALL_CATALOG", None), int))


def test_probe_classification() -> None:
    """探针结论五档分类 + 只有 `dead` 才允许从 `/v1/models` 隐藏。"""
    from admin.platform.dumate.core import client, probe

    def err(message, *, status=0, kind="http_error"):
        return client.UpstreamError(message, status=status, kind=kind)

    cases = [
        (None, True, "ok"),
        (err("model not found", status=404), False, "dead"),
        (err("api not registered", status=400), False, "dead"),
        (err("invalid_model", status=400), False, "dead"),
        (err("未知模型", status=400, kind="model_unknown"), False, "dead"),
        (err("required headers invalid", status=400), False, "required_headers"),
        (err("model_access_denied", status=403), False, "denied"),
        (err("too many requests", status=429), False, "error"),
        (err("internal", status=500), False, "error"),
    ]
    for exc, ok, want in cases:
        equal("分类 %s -> %s" % (str(exc.message if exc else "ok")[:22], want),
              probe._classify(exc, ok=ok), want)

    # dead 才隐藏：denied / required_headers 一律不隐藏（换号可能就能用）
    probe.reset()
    probe._RESULTS.update({
        "dead-one": {"model": "dead-one", "status": "dead", "at": 9e9},
        "denied-one": {"model": "denied-one", "status": "denied", "at": 9e9},
        "hdr-one": {"model": "hdr-one", "status": "required_headers", "at": 9e9},
        "ok-one": {"model": "ok-one", "status": "ok", "at": 9e9},
    })
    equal("只有 dead 进隐藏集合", probe.dead_models(), {"dead-one"})
    equal("过期结论会被清掉",
          (probe._RESULTS.update({"stale": {"status": "dead", "at": 1}}),
           "stale" in probe.results())[1], False)
    probe.reset()
    equal("reset 清空", probe.results(), {})


def test_login_guards() -> None:
    """登录链路的本地校验（**不联网、不发短信**）。"""
    from admin.platform.dumate.core import login as dm_login

    for phone in ("", "abc", "1380013800", "138001380000", "23800138000"):
        try:
            dm_login.send_code(phone)
        except dm_login.LoginError as exc:
            equal("发码拒收非法手机号（%r）" % phone, exc.code, "bad_phone")
        else:
            check("发码应拒收非法手机号 %r" % phone, False, "没有抛 LoginError")

    for code in ("", "abc", "12", "123456789"):
        try:
            dm_login.login("13800138000", code)
        except dm_login.LoginError as exc:
            check("登录拒收非法验证码（%r）" % code,
                  exc.code in ("bad_code", "bad_phone"), exc.code)
        else:
            check("登录应拒收非法验证码 %r" % code, False, "没有抛 LoginError")

    # 手机号先于验证码校验：非法手机号永远不该走到发码/登录网络请求
    try:
        dm_login.login("12345", "123456")
    except dm_login.LoginError as exc:
        equal("手机号优先校验", exc.code, "bad_phone")

    dm_login.reset()
    equal("reset 清空发码会话", dm_login._TOKENS, {})


def test_prepare_forces_upstream_stream() -> None:
    """下游 `stream:false` 时，上游仍必须走流式（否则正文/usage 全空）。"""
    from admin.platform.dumate.services import chat as dm_chat

    class _Account:
        id = 7
        name = "demo"
        domain = ""

    fake = {"token": "tok", "expires_at": 9999999999, "cookies": {"BDUSS": "x"},
            "account_id": "1", "device_id": "1|windows." + "a" * 64,
            "machine_seed": "s"}
    original = dm_chat.dm_accounts.ensure_token
    dm_chat.dm_accounts.ensure_token = lambda db, acc, force=False: dict(fake)
    try:
        plan = dm_chat.prepare(None, _Account(), {
            "model": "model-text", "stream": False,
            "messages": [{"role": "user", "content": "hi"}]})
    finally:
        dm_chat.dm_accounts.ensure_token = original
    body = plan["upstream_body"]
    equal("上游强制流式", body.get("stream"), True)
    equal("流式带 include_usage",
          (body.get("stream_options") or {}).get("include_usage"), True)
    check("非流式不带 max_completion_tokens", "max_completion_tokens" not in body)


def main() -> int:
    test_device_id()
    test_wire_fix()
    test_max_tokens()
    test_model_mapping()
    test_sse()
    test_build_and_contract()
    test_catalog_merge()
    test_probe_classification()
    test_login_guards()
    test_prepare_forces_upstream_stream()

    print("\nPASS=%d  FAIL=%d  SKIP=%d" % (_passed, len(_failed), _skipped))
    if _failed:
        print("\n失败项:")
        for item in _failed:
            print("  -", item)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
