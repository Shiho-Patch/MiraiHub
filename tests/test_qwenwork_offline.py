"""千问办公平台离线单测（**不联网、不连库**）。

## 为什么这五件事值得单独钉住

1. **`cosy_encode` 的字节** —— 请求体编码参与签名。三段重排或换表错一个字符，
   上游只回 `Signature invalid`，从错误信息里完全看不出是编码问题；而且
   「错得很像对的」（长度不变、字符都在表里）只能靠**已知向量逐字节对拍**。
2. **`unwrap` 的层数** —— 上游把 OpenAI chunk 包在 1~6 层 `body` 信封里。
   少剥一层就是「空回复」，多剥一层会把正文当信封切开。
3. **`build_body` 的字段纪律** —— `business` 缺了回 503（且错误信息不提
   business）、`system` 摘出 messages 等于系统提示词全丢、工具混非 function
   形状是整轮 400、`max_tokens` 超 131072 直接 400。全是**静默**或**误导性**
   的失败，只有断言能拦住。
4. **别名表** —— 对外名与上游档位键是两套命名（`auto`→`pro`、
   `qwenwork-standard`→`flash`），映射错了要么 403 要么打到别的档位扣钱。
5. **帧顺序** —— 首帧必须带 `role`，思考与正文分通道，`usage` 在 `finish`
   之后单独一帧，最后必须**自己补** `[DONE]`（上游不发）。

## 怎么跑

    python tests/test_qwenwork_offline.py

不用 pytest：这个文件用 `sys.path` 自己插入仓库根，直接 python 跑。
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from admin.platform.qwenwork.core import client, cosy, protocol  # noqa: E402
from admin.platform.qwenwork.services import chat  # noqa: E402

_passed = 0
_failed: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _passed
    if ok:
        _passed += 1
        print("  [ok] %s" % label)
    else:
        _failed.append(label if not detail else "%s -> %s" % (label, detail))
        print("  [FAIL] %s%s" % (label, (" -> " + detail) if detail else ""))


# ---------------------------------------------------------------------------
# ① 请求体自定义 base64（Encode=1）
# ---------------------------------------------------------------------------
#: 与标准 base64 逐字符对应的自定义表（照 recon §4.4 抄）
STD_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
CUSTOM_ALPHABET = "_doRTgHZBKcGVjlvpC,@aFSx#DPuNJme&i*MzLOEn)sUrthbf%Y^w.(kIQyXqWA!"

#: 已知向量：输入 → 期望输出。前四条能手工验算（`a` 的标准 base64 是 `YQ==`，
#: 按 `尾段+中段+首段` 重排成 `=Q=Y`，换表后 `$p$#`），后两条是长串，
#: 用来钉住「三段边界」在长度不被 3 整除时的行为。
ENCODE_VECTORS = (
    ("", ""),
    ("a", "$p$#"),
    ("ab", "$SB#"),
    ("abc", "MSK#"),
    ('{"a":1}', "ep$$BMn%mYKi"),
    ('{"model":"pro","stream":true}',
     "iu,ByJZK.Dxw$EdYuYBrBEjwNOFmYKtu(CLuoByB"),
)


def reference_encode(plain: str) -> str:
    """按 recon §4.4 独立重写一遍（不复用被测实现）。"""
    standard = base64.b64encode(plain.encode("utf-8")).decode("ascii")
    length = len(standard)
    if length == 0:
        return ""
    third = length // 3
    rearranged = (standard[length - third:]
                  + standard[third:length - third]
                  + standard[:third])
    table = {std: custom for std, custom in zip(STD_ALPHABET, CUSTOM_ALPHABET)}
    table["="] = "$"
    return "".join(table[ch] for ch in rearranged)


def test_encode() -> None:
    print("① Encode=1 自定义 base64")
    check("字母表长度 64 且无重复",
          len(CUSTOM_ALPHABET) == 64 and len(set(CUSTOM_ALPHABET)) == 64
          and "=" not in CUSTOM_ALPHABET)
    for plain, expected in ENCODE_VECTORS:
        got = cosy.cosy_encode(plain)
        check("向量 %r -> %r" % (plain, expected), got == expected, got)

    # 长串 / 中文 / 各种长度：与独立实现逐字节一致
    samples = ["x" * n for n in range(0, 40)]
    samples += ['{"text":"你好，世界"}', '{"model":"qwen3.8-max-preview"}',
                json.dumps({"messages": [{"role": "user", "content": "好"}]})]
    mismatched = [text for text in samples
                  if cosy.cosy_encode(text) != reference_encode(text)]
    check("与独立实现对拍（%d 个样本）" % len(samples), not mismatched,
          str(mismatched[:2]))

    # 编码只做替换与重排：长度必须与标准 base64 相同（Content-Length 靠这个）
    text = '{"k":"值"}'
    check("编码后长度 == 标准 base64 长度",
          len(cosy.cosy_encode(text))
          == len(base64.b64encode(text.encode()).decode()))
    check("encode_body 与 cosy_encode 等价",
          cosy.encode_body(text.encode()) == cosy.cosy_encode(text).encode())

    # 签名路径：去掉 /algo、不含 query
    from admin.platform.qwenwork.core import endpoints as ep

    check("对话 pathSig 去 /algo 且去 query",
          cosy.signature_path(ep.chat_url())
          == "/api/v2/service/pro/sse/agent_chat_generation",
          cosy.signature_path(ep.chat_url()))
    check("模型表 pathSig 独立", cosy.signature_path(ep.model_list_url())
          == "/api/v2/model/list")
    check("模型表 URL 不带 Encode=1", "Encode=1" not in ep.model_list_url())


# ---------------------------------------------------------------------------
# ② 信封剥离
# ---------------------------------------------------------------------------
def _wrap(payload: str, times: int) -> str:
    """把 payload 包 `times` 层 `{"body": <内层串>, "statusCodeValue": 200}`。"""
    text = payload
    for _ in range(times):
        text = json.dumps({"body": text, "statusCodeValue": 200},
                          ensure_ascii=False)
    return text


def test_unwrap() -> None:
    print("② 剥 1~6 层 body 信封")
    inner = ('{"id":"chatcmpl-1","choices":[{"index":0,'
             '"delta":{"content":"好"}}]}')
    for depth in range(1, 7):
        result = protocol.unwrap(_wrap(inner, depth))
        ok = (len(result) == 1
              and json.loads(result[0])["choices"][0]["delta"]["content"] == "好")
        check("剥 %d 层得到内层 chunk" % depth, ok, str(result)[:80])

    # 上游的 body 可能是**对象**而不是字符串
    object_wrapped = json.dumps({"body": json.loads(inner), "statusCodeValue": 200})
    result = protocol.unwrap(object_wrapped)
    check("body 是对象也能剥", len(result) == 1
          and json.loads(result[0])["choices"][0]["delta"]["content"] == "好",
          str(result)[:80])
    # 已经是内层 payload 时不再剥（否则会把正文当信封切开）
    check("内层 payload 原样返回", protocol.unwrap(inner) == [inner])
    # [DONE] 出现在任意一层都要认
    check("[DONE] 出现在第 3 层", protocol.unwrap(_wrap("[DONE]", 3)) == ["[DONE]"])
    check("[DONE] 裸帧", protocol.unwrap(" [DONE] ") == ["[DONE]"])
    # 空帧与非 JSON 的处理
    check("空对象返回空列表", protocol.unwrap("{}") == [])
    check("空串返回空列表", protocol.unwrap("") == [])
    check("非 JSON 原样返回", protocol.unwrap("pong") == ["pong"])
    # 超过 6 层：不炸、不死循环，返回仍被包着的文本（上限是防死循环的兜底）
    deep = protocol.unwrap(_wrap(inner, 8))
    check("超过 6 层不死循环", isinstance(deep, list) and len(deep) == 1)


# ---------------------------------------------------------------------------
# ③ 请求体关键字段
# ---------------------------------------------------------------------------
def test_build_body() -> None:
    print("③ build_body 字段纪律")
    messages = protocol.normalize_messages([
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": "说一个字：好"},
        {"role": "user", "content": [{"type": "text", "text": "补充"},
                                     {"type": "image_url", "image_url": {"url": "x"}}]},
        {"role": "", "content": "空 role 会被上游 400"},
    ])
    # system 必须留在 messages 里（上游只认 messages 的 system 角色）
    check("system 留在 messages 首位",
          messages[0] == {"role": "system", "content": "你是助手"}, str(messages[:1]))
    check("图片块被丢弃（端点不支持图片）",
          "image_url" not in json.dumps(messages, ensure_ascii=False))
    check("连续同角色合并", len(messages) == 2, str(len(messages)))
    check("空 role 被丢弃", all(row["role"] for row in messages))

    tools = [
        {"type": "function", "function": {"name": "read_file",
                                          "parameters": {"type": "object"}}},
        {"type": "web_search", "name": "web"},
        {"type": "function", "function": {"name": "no_params"}},
        {"type": "function", "function": {"name": ""}},
    ]
    body = protocol.build_body(
        model_key="pro", messages=messages, tools=tools,
        max_tokens=200000, temperature=0.7, top_p=0.9,
        reasoning_effort="xhigh")
    check("business 必带且 version 用 COSY 版本",
          body["business"]["version"] == cosy.COSY_VERSION
          and body["business"]["product"] == "qoder_work"
          and body["business"]["stage"] == "processing"
          and bool(body["business"]["id"]), str(body["business"]))
    check("顶层 system 是兼容位空串", body["system"] == "")
    check("messages 原样带上（含 system）",
          body["messages"] is messages, str(body["messages"][:1]))
    names = [tool["function"]["name"] for tool in body["tools"]]
    check("tools 只留 function 且补齐 parameters", names == ["read_file", "no_params"],
          str(names))
    check("无参数的 function 补了空 schema",
          body["tools"][1]["function"]["parameters"] ==
          {"type": "object", "properties": {}})
    check("有工具时带 tool_choice", body.get("tool_choice") == "auto")
    check("max_tokens 夹到 131072", body["parameters"]["max_tokens"] == 131072,
          str(body["parameters"]["max_tokens"]))
    check("temperature / top_p 透传",
          body["parameters"]["temperature"] == 0.7
          and body["parameters"]["top_p"] == 0.9)
    check("reasoning_effort 透传", body["parameters"]["reasoning_effort"] == "xhigh")
    check("chat_task / session_type / agent_id",
          body["chat_task"] == "FREE_INPUT"
          and body["session_type"] == "qoder_work"
          and body["agent_id"] == "agent_common"
          and body["task_id"] == "common")
    check("stream 恒 true", body["stream"] is True)
    check("imageUrls 恒 null", body["chat_context"]["imageUrls"] is None)
    check("模型键同时进 model_config 与 chat_context.extra",
          body["model_config"]["key"] == "pro"
          and body["chat_context"]["extra"]["modelConfig"]["key"] == "pro")
    check("max_input_tokens 声明 1024000",
          body["model_config"]["max_input_tokens"] == 1024000)
    check("chat_context.text 取最后一条 user 文本",
          body["chat_context"]["text"] == "说一个字：好\n\n补充",
          repr(body["chat_context"]["text"]))
    check("请求 id 三件同源",
          body["request_id"] == body["request_set_id"] == body["chat_record_id"])

    # 无工具：不带 tool_choice（带上会被拒）
    bare = protocol.build_body(model_key="flash", messages=messages)
    check("无工具时不带 tool_choice", "tool_choice" not in bare)
    check("无工具时 tools 为空列表", bare["tools"] == [])

    # max_tokens：协议层夹到上游硬范围 [1,131072]，网关下限是**另一层**策略
    check("max_tokens=None -> 131072", protocol.resolve_max_tokens(None) == 131072)
    check("max_tokens=0 -> 131072", protocol.resolve_max_tokens(0) == 131072)
    check("max_tokens=131073 -> 131072",
          protocol.resolve_max_tokens(131073) == 131072)
    check("max_tokens=100 在协议层保留（不偷偷改用户参数）",
          protocol.resolve_max_tokens(100) == 100)
    check("网关下限 16384 由 floor 施加",
          protocol.resolve_max_tokens(100, floor=protocol.MIN_OUTPUT_TOKENS)
          == 16384
          and protocol.resolve_max_tokens(
              131073, floor=protocol.MIN_OUTPUT_TOKENS) == 131072)

    # reasoning_effort 只认四个值，none/off 视为关闭
    check("effort=none 不注入",
          "reasoning_effort" not in protocol.build_body(
              model_key="pro", messages=messages,
              reasoning_effort="none")["parameters"])
    check("effort=medium 保留",
          protocol.normalize_effort("medium") == "medium")


# ---------------------------------------------------------------------------
# ④ 别名表
# ---------------------------------------------------------------------------
ALIAS_CASES = (
    ("", "pro"),
    ("auto", "pro"),
    ("qwork-advanced", "pro"),
    ("qwenwork-advanced", "pro"),
    ("qwenwork-standard", "flash"),
    ("qwenwork-lite", "lite"),
    ("qwenwork-ultimate", "flagship"),
    ("qwen3.8-max", "qwen3.8-max-preview"),
    ("qwen3.8", "qwork-advanced"),
    ("qwen3.8max", "qwork-advanced"),
    ("qwen3.6-plus", "q35model_preview"),
    ("deepseek-v4.1-flash", "deepseek-flash"),
    ("qwen4-max-preview", "qwen4-max"),
    # 上游键本身也是合法请求名 → 原样透传
    ("pro", "pro"),
    ("minimax-m3.1-flash", "minimax-m3.1-flash"),
    ("some-new-model", "some-new-model"),
)


def test_aliases() -> None:
    print("④ 模型别名表")
    mapping = {name: protocol.resolve_model_key(name) for name, _ in ALIAS_CASES}
    wrong = [(name, mapping[name], expected) for name, expected in ALIAS_CASES
             if mapping[name] != expected]
    check("别名映射全部命中（%d 条）" % len(ALIAS_CASES), not wrong, str(wrong[:3]))
    check("别名表是单跳（qwork-advanced 不再被解析成 pro）",
          mapping["qwen3.8"] == "qwork-advanced")
    # 被套餐挡的键：必须判 model_unavailable，而不是发出去撞 403
    for blocked in sorted(protocol.BLOCKED_MODEL_KEYS):
        try:
            protocol.resolve_model_key(blocked)
            check("被挡键 %s 判 model_unavailable" % blocked, False, "没抛异常")
        except client.UpstreamError as exc:
            check("被挡键 %s 判 model_unavailable" % blocked,
                  exc.kind == "model_unavailable" and exc.status == 403,
                  "%s / %s" % (exc.kind, exc.status))
    # 目录归一 + 列表：被挡键不进目录，空 key 丢弃
    catalog = {"models": client.normalize_catalog({"qwork": [
        {"key": "pro", "display_name": "高级", "price_factor": 1,
         "original_price_factor": 0, "is_vl": True, "is_reasoning": True,
         "provider": "openai",
         "context_config": {"200K": {"token_count": 200000},
                            "1M": {"token_count": 1000000}}},
        {"key": "standard", "display_name": "被挡"},
        {"key": "minimax-m3.1-flash", "display_name": "MiniMax-M3.1-flash"},
        {"key": "", "display_name": "无名"},
    ]})}
    keys = [row["key"] for row in catalog["models"]]
    check("目录归一：丢弃空 key 与被挡键", keys == ["pro", "minimax-m3.1-flash"],
          str(keys))
    pro = catalog["models"][0]
    check("context_config 升序成档位", [tier["tokens"] for tier in pro["context_tiers"]]
          == [200000, 1000000])
    check("context_window 取最大档", pro["context_window"] == 1000000)
    # recon §7：`anthropic → /v1/messages`、`openai → /v1/responses`、其余 → chat
    check("provider -> protocol 映射",
          pro["protocol"] == "responses"
          and catalog["models"][1]["protocol"] == "chat",
          "%s / %s" % (pro["protocol"], catalog["models"][1]["protocol"]))
    check("免费档位标记", catalog["models"][1]["is_free"] is True
          and pro["is_free"] is False)
    check("pick_model 走别名", chat.pick_model(catalog, "auto")["key"] == "pro")
    check("pick_model 未知名字原样透传（隐藏档不拒绝）",
          chat.pick_model(catalog, "lite")["key"] == "lite")
    listed = [row["id"] for row in chat.model_list(catalog)]
    check("model_list 只列可用档位", listed == ["pro", "minimax-m3.1-flash"],
          str(listed))


# ---------------------------------------------------------------------------
# ⑤ SSE 帧 → OpenAI chunk 顺序
# ---------------------------------------------------------------------------
def _envelope(payload_obj) -> str:
    return "data: " + json.dumps(
        {"body": json.dumps(payload_obj, ensure_ascii=False),
         "statusCodeValue": 200}, ensure_ascii=False)


STREAM_LINES = [
    # `event:` 行一律忽略（不要依赖事件名做状态机）
    "event:message",
    _envelope({"id": "c1", "choices": [{"index": 0,
                                        "delta": {"role": "assistant"}}]}),
    _envelope({"id": "c1", "choices": [{"index": 0,
                                        "delta": {"reasoning_content": "先想"}}]}),
    _envelope({"id": "c1", "choices": [{"index": 0,
                                        "delta": {"content": "好"}}]}),
    # 上游把 tool_calls 分片下发，网关要原样透传
    _envelope({"id": "c1", "choices": [{"index": 0, "delta": {"tool_calls": [
        {"index": 0, "id": "call_1", "type": "function",
         "function": {"name": "read_file", "arguments": "{\"pa"}}]}}]}),
    _envelope({"id": "c1", "choices": [{"index": 0,
                                        "delta": {"content": ""},
                                        "finish_reason": "tool_calls"}]}),
    _envelope({"id": "c1", "choices": [{"index": 0, "delta": {},
                                        "finish_reason": None}],
               "usage": {"prompt_tokens": 18, "completion_tokens": 3,
                         "total_tokens": 21,
                         "completion_tokens_details": {"cached_tokens": 7}}}),
    # 收尾统计帧：不是数据帧，不能被转发
    "event:finish",
    'data: {"statusCodeValue":200}',
]


def test_frames() -> None:
    print("⑤ SSE 帧 → OpenAI chunk 顺序")
    holder: dict = {}
    frames: list[str] = []
    for raw in chat.stream_frames(
            protocol.inner_chunks(STREAM_LINES), model_name="pro",
            chunk_id="chatcmpl-test", created=1766000000, want_usage=True,
            plan={"storage": "qwenwork"}, holder=holder):
        text = raw.decode("utf-8")
        check("帧以 data: 开头", text.startswith("data: "))
        frames.append(text[6:].strip())

    order = []
    for item in frames:
        if item == "[DONE]":
            order.append("done")
            continue
        chunk = json.loads(item)
        delta = chunk["choices"][0]["delta"]
        if delta.get("role"):
            order.append("role")
        if delta.get("reasoning_content"):
            order.append("reasoning")
        if delta.get("content"):
            order.append("content")
        if delta.get("tool_calls"):
            order.append("tool_call")
        if "usage" in chunk:
            order.append("usage")
        if chunk["choices"][0].get("finish_reason"):
            order.append("finish")
    expected = ["role", "reasoning", "content", "tool_call", "finish",
                "usage", "done"]
    check("帧顺序 = %s" % " / ".join(expected), order == expected, str(order))
    check("首帧带 role", json.loads(frames[0])["choices"][0]["delta"] ==
          {"role": "assistant"})
    check("最后一帧是自己补的 [DONE]", frames[-1] == "[DONE]")
    check("统计帧没有转发给下游",
          all("statusCodeValue" not in item for item in frames))
    usage_frame = json.loads(frames[-2])["usage"]
    check("usage 帧在 finish 之后",
          "usage" in json.loads(frames[-2]))
    check("缓存命中按 Qwen 口径读 completion_tokens_details",
          usage_frame.get("cached_tokens") == 7, str(usage_frame))
    check("usage 三件套齐",
          (usage_frame["prompt_tokens"], usage_frame["completion_tokens"],
           usage_frame["total_tokens"]) == (18, 3, 21))
    check("记账用的 usage 已回写 holder",
          holder.get("usage", {}).get("total_tokens") == 21, str(holder))
    tool_frame = json.loads(frames[3])
    calls = tool_frame["choices"][0]["delta"]["tool_calls"]
    check("tool_calls 原样透传（含分片参数）",
          calls[0]["id"] == "call_1"
          and calls[0]["function"]["arguments"] == '{"pa', str(calls))

    # want_usage=False 时不要 usage 帧（但 [DONE] 仍然要有）
    no_usage = [raw.decode()[6:].strip() for raw in chat.stream_frames(
        protocol.inner_chunks(STREAM_LINES), model_name="pro",
        chunk_id="c2", created=0, want_usage=False)]
    check("want_usage=False 时没有 usage 帧",
          all('"usage"' not in item for item in no_usage))
    check("want_usage=False 仍然补 [DONE]", no_usage[-1] == "[DONE]")

    # 错误帧必须抛，而不是当正文转发（HTTP 头早已发出，转发会变「空回复」）
    # 排队那一条按上游**真实的三层嵌套**构造：信封 → {code,message} →
    # 转义的排队 JSON。判限流必须解到最内层（subCode 常在 150 字符之后）。
    queue_payload = {"isQueued": True, "modelKey": "dfmodel", "queueCount": 0,
                     "queueType": "p3", "retryAfterSeconds": 30,
                     "serviceAvailable": False, "subCode": "RESOURCE_LIMIT"}

    def _error_line(status: int, body: dict) -> str:
        return "data: " + json.dumps(
            {"statusCodeValue": status, "statusCode": "oops",
             "body": json.dumps(body, ensure_ascii=False)}, ensure_ascii=False)

    cases = (
        ("排队 10605", _error_line(
            403, {"code": "10605", "message": json.dumps(queue_payload)}), "queued"),
        ("模型不可用", _error_line(
            403, {"code": "403",
                  "message": "Model is not available for this user"}),
         "model_unavailable"),
        ("402 积分耗尽", _error_line(
            402, {"code": "402", "message": "Error in upstream response"}),
         "quota_exceeded"),
        ("签名错", _error_line(
            403, {"code": "101", "message": "Signature invalid"}),
         "signature_invalid"),
    )
    for label, line, kind in cases:
        try:
            list(protocol.inner_chunks([line]))
            check("错误帧 %s 抛 UpstreamError" % label, False, "没抛异常")
        except client.UpstreamError as exc:
            check("错误帧 %s 抛 UpstreamError" % label, exc.kind == kind,
                  "%s != %s" % (exc.kind, kind))
            if kind == "queued":
                check("排队帧对外转 429 并给 Retry-After 5",
                      exc.status == 429 and exc.retry_after == 5,
                      "%s / %s" % (exc.status, exc.retry_after))

    # 402 与 400 的**上游文案完全一样**，只能靠码区分
    same_text = "Error in upstream response"
    e402 = protocol.payload_error({"code": "402", "message": same_text})
    e400 = protocol.payload_error({"code": "400", "message": same_text})
    check("同文案靠码区分：402 -> quota_exceeded",
          e402 and e402["kind"] == "quota_exceeded", str(e402))
    check("同文案靠码区分：400 -> bad_request",
          e400 and e400["kind"] == "bad_request", str(e400))
    check("限流不采信上游 30 秒（RESOURCE_LIMIT 固定 5 秒）",
          protocol.queue_wait_seconds(
              '{"isQueued":true,"serviceAvailable":false,'
              '"subCode":"RESOURCE_LIMIT","retryAfterSeconds":30}') == 5)
    check("CALL_COUNT_LIMIT 按上游时长（上限 600）",
          protocol.queue_wait_seconds(
              '"subCode":"CALL_COUNT_LIMIT","serviceAvailable":true,'
              '"waitTime":66') == 66)
    check("正常帧不误判", protocol.payload_error(
        {"choices": [{"index": 0, "delta": {"content": "x"}}]}) is None)
    check("code:0 不认", protocol.payload_error({"code": 0}) is None)
    check("code:success 不认",
          protocol.payload_error({"code": "success"}) is None)


# ---------------------------------------------------------------------------
# ⑥ 凭证续期（24h 提前量 / RT 轮换落盘 / 退场标记）
#
# 这一节不联网：`client.refresh_device_token` 被替换成内存桩。它钉的是
# **账号报废级**的那条规则（recon §3.4）：refresh_token 只在 access 有效期
# 内可用，所以必须在到期前 24 小时就刷，而不是等到快过期。
# ---------------------------------------------------------------------------
def _jwt(exp: int) -> str:
    """造一个只有 exp 的假 JWT（`jwt_expiry` 只读 payload.exp）。"""
    header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": int(exp)}).encode()).decode().rstrip("=")
    return "%s.%s.sig" % (header, payload)


class _FakeDB:
    """只有 commit/rollback 的假会话（`ensure_token` 只用这两个）。"""

    def __init__(self) -> None:
        self.commits = 0

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        pass


class _FakeAccount:
    def __init__(self, data: dict) -> None:
        self.id = 1
        self.name = "t"
        self.auth_json = json.dumps(data)
        self.last_sync_at = None


def test_refresh() -> None:
    print("⑥ 凭证续期（24h / RT 轮换 / 退场）")
    import time

    from admin.platform.qwenwork.services import accounts

    now = int(time.time())
    origin = client.refresh_device_token
    calls: list[str] = []
    behaviour = {"fail": False}

    def _stub(refresh_token: str) -> dict:
        calls.append(refresh_token)
        if behaviour["fail"]:
            raise client.UpstreamError(
                "令牌续期失败（HTTP 401）：invalid_grant",
                status=401, code="401", kind="auth",
                detail='{"message":"invalid_grant:令牌未激活或缺少用户ID"}')
        return {"token": _jwt(now + 30 * 86400), "refresh_token": "rt-new",
                "expires_at": None, "refresh_token_expires_at": None}

    client.refresh_device_token = _stub
    try:
        # 1) access 还剩 3 天：不刷新（避免无谓轮换 RT）
        db = _FakeDB()
        account = _FakeAccount({"token": _jwt(now + 3 * 86400),
                                "refresh_token": "rt-1", "uid": "u1"})
        accounts.ensure_token(db, account)
        check("有效期充裕时不刷新", calls == [], str(calls))

        # 2) access 只剩 2 小时：提前 24 小时刷新，新 RT 必须落盘
        calls.clear()
        db = _FakeDB()
        account = _FakeAccount({"token": _jwt(now + 2 * 3600),
                                "refresh_token": "rt-1", "uid": "u1"})
        data = accounts.ensure_token(db, account)
        check("提前 24 小时就刷新（剩 2 小时时触发）", calls == ["rt-1"], str(calls))
        check("新 RT 落盘", data.get("refresh_token") == "rt-new")
        check("新令牌写入 auth_json",
              json.loads(account.auth_json)["token"] == data["token"])
        check("续期后落库一次", db.commits >= 1, str(db.commits))

        # 2b) 带退场标记的号被**强制**刷一次（上游回 401 时的路径）：
        #     成功拿到新 RT 就要清标记，否则重登之后仍被判不可刷新。
        calls.clear()
        db = _FakeDB()
        account = _FakeAccount({"token": _jwt(now + 2 * 3600),
                                "refresh_token": "rt-1", "uid": "u1",
                                "refresh_retired_at": now - 10})
        accounts.ensure_token(db, account, force=True)
        check("force=True 时带退场标记也会刷", calls == ["rt-1"], str(calls))
        check("拿到新 RT 后清掉退场标记",
              "refresh_retired_at" not in json.loads(account.auth_json))

        # 3) RT 被明确判死：打退场标记，且不再反复撞刷新端点
        calls.clear()
        behaviour["fail"] = True
        db = _FakeDB()
        account = _FakeAccount({"token": _jwt(now + 2 * 3600),
                                "refresh_token": "rt-1", "uid": "u1"})
        try:
            accounts.ensure_token(db, account)
            check("被判死的 RT 抛 auth 错误", False, "没抛异常")
        except client.UpstreamError as exc:
            check("被判死的 RT 抛 auth 错误", exc.kind == "auth", exc.kind)
        marked = json.loads(account.auth_json)
        check("写入了退场标记", bool(marked.get("refresh_retired_at")))
        check("判死也落了盘", db.commits >= 1, str(db.commits))
        second = len(calls)
        try:
            accounts.ensure_token(db, account)
            check("退场后不再撞刷新端点", False, "没抛异常")
        except client.UpstreamError as exc:
            check("退场后不再撞刷新端点",
                  len(calls) == second and exc.kind == "auth",
                  "calls=%d kind=%s" % (len(calls), exc.kind))
        behaviour["fail"] = False

        # 4) 缺 refresh_token：直接判「需要重新授权」，连一次请求都不发
        calls.clear()
        account = _FakeAccount({"token": _jwt(now + 60), "uid": "u1"})
        try:
            accounts.ensure_token(_FakeDB(), account)
            check("缺 RT 时抛 auth 错误", False, "没抛异常")
        except client.UpstreamError as exc:
            check("缺 RT 时抛 auth 错误", exc.kind == "auth" and not calls,
                  "%s calls=%s" % (exc.kind, calls))

        # 5) 导入时缺 RT 直接拒收（没有 RT 的号过期即报废）
        try:
            accounts.import_record(None, {"token": _jwt(now + 60)})
            check("导入缺 RT 直接拒收", False, "没抛异常")
        except ValueError as exc:
            check("导入缺 RT 直接拒收", "refresh_token" in str(exc), str(exc)[:60])
    finally:
        client.refresh_device_token = origin


def main() -> int:
    test_encode()
    test_unwrap()
    test_build_body()
    test_aliases()
    test_frames()
    test_refresh()
    print("\nPASS=%d  FAIL=%d" % (_passed, len(_failed)))
    if _failed:
        print("\n失败项:")
        for item in _failed:
            print("  -", item)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
