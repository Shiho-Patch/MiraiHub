"""把发往星驰的请求**按 token 预算裁剪**，避免上游用 `context_length_exceeded` 打回。

## 为什么需要（2026-12-09 事故）

上游 `gpt-6.1-sol` 公布 `context_window=500000`、`effective_context_window_percent=95`，
也就是**约 47.5 万 token** 的硬上限。（该模型已在 2026-12-13 下线，接替它的
`gpt-6.3-astra` 只有 `context_window=272000` —— 所以预算必须**按模型**算，
写死 46 万会让 Astra 的请求稳定超出窗口。）
超过窗口时上游回：

    response.failed / code=context_length_exceeded
    "prompt is too long: 对话内容太长了，请新开对话或删减内容后重试。"

在此之前网关侧只有「对话轮次」预算（`compaction.py`，默认 90 轮 / 上限 100），
它管的是**条数**，不是**体积**：一次 183 条、5.7 MB 的 Codex 请求折到 137 条
依然远超 token 上限。表现就是「发出去半天，然后失败」——用户没法自己判断
是上游挂了还是自己上下文太长。

## 取舍：为什么可以丢历史

`compaction` 的立场是「无损归档、不裁剪正文」。那条规则解决的是**轮次预算**
（丢一条用户消息会改变语义）。这里解决的是**体积预算**：上游物理上装不下，
除了丢更早的历史没有第二条路 —— 客户端（Codex）自己也是这么做的。
所以这里的裁剪遵循三条：

  1. 只从头丢，**保留 developer/system 前缀**（角色设定）与**尾部全部**（当前任务）；
  2. 丢掉一条 `function_call` 就同时丢掉它的 `*_output`，不留悬空配对；
  3. 被丢的部分用**一条显式的 developer 消息**说明省略了多少条 —— 让模型
     知道「之前的东西不在上下文里」，而不是假装那些历史从未存在。

宁可显式说「被省略」也不造假工具结果：这是与 `compaction` 一致的底线。

## 开关

    XINGCHI_FIT_CONTEXT=0           关闭（回到「超了就让上游打回」的旧行为）
    XINGCHI_FIT_CONTEXT=reject      不裁剪，只做**发送前快速拒绝**（省一次 20s 往返）
    XINGCHI_CONTEXT_TOKENS=470000   模型上下文预算（token）
    XINGCHI_CONTEXT_CHARS_PER_TOKEN=2.5  估算比例（保守值，宁多算不少算）
    XINGCHI_MAX_PROMPT_BYTES=0      额外的字节硬上限（0 = 不限，只按 token 算）

估算为什么要保守：中英混排在不同分词器上的 token 密度差距明显。用 3.0
字符/token 意味着「估算值 ≥ 真实值」，宁可多裁一点也不会把上游喂爆。
内联图片的 base64 长度只代表文件编码体积，不参与文本字符估算，单独按视觉预算计。
"""
from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger("admin.platform.xingchi.fit_context")

#: 估算比例：字符数 / 这个数 = 估算 token 数。越小越保守。
#:
#: 3.0 是实测口径：英文散文约 4 字符/token，代码 / JSON / 中英混排接近 2.5~3。
#: 取 3.0 意味着一份「真实 Codex 会话」会被估得偏保守（宁可多裁一点），
#: 这样一次 trim 就能落进上游窗口，而不是反复 20 秒往返试错。
CHARS_PER_TOKEN_ENV = "XINGCHI_CONTEXT_CHARS_PER_TOKEN"
CHARS_PER_TOKEN_DEFAULT = 3.0

#: 上下文预算（token）。gpt-6.1-sol 公布 500k × 95% = 475k，留 3% 余量。
BUDGET_ENV = "XINGCHI_CONTEXT_TOKENS"
BUDGET_DEFAULT = 460_000

#: 各模型公布的 `context_window`（token）。站点换模型时**必须**一起更新，
#: 否则按旧窗口裁出来的请求会超新模型的窗口，上游直接 `context_length_exceeded`。
#:
#: 实测来源（2026-12-13，`GET /v1/models?client_version=…` 的 Codex 目录）：
#:   gpt-6.3-astra  context_window=272000  max_context_window=872000
#:   gpt-6.1-sol    context_window=500000（已下线，保留以兼容历史配置）
MODEL_CONTEXT_WINDOWS = {
    "gpt-6.3-astra": 272_000,
    "gpt-6.1-sol": 500_000,
}

#: 上游公布的 `effective_context_window_percent`（95%），再留 3% 给分词器误差。
EFFECTIVE_WINDOW_PERCENT = 0.95
SAFETY_MARGIN = 0.97

#: 开关：`1` 裁剪（默认）、`0` 关闭、`reject` 只快速拒绝。
MODE_ENV = "XINGCHI_FIT_CONTEXT"

#: 额外字节上限（可选）。0 = 不按字节判，只按 token。
MAX_BYTES_ENV = "XINGCHI_MAX_PROMPT_BYTES"

#: 裁剪后至少保留原体积的这个比例，否则判 over（把对话删空没有意义）。
MIN_RETAIN_RATIO = 0.10

#: 「超预算但差距不大」时**照发**，让上游自己判定。
#:
#: 为什么要有（2026-12-09 现场）：一条 482k（估算）的请求被我们 413 挡在门外，
#: 而估算用的是保守的 3 字符/token —— 真实 token 很可能远低于 48 万，上游本来是
#: 收得下的。估算错误不该变成硬拒绝：差距在该倍数以内就放行，真超了上游会用自己的
#: `context_length_exceeded` 快速回绝（十几秒），比我们猜错更靠谱。
FORCE_SEND_RATIO = 1.4


def force_send_ratio() -> float:
    return _env_float("XINGCHI_FIT_FORCE_RATIO", FORCE_SEND_RATIO, 1.0, 4.0)


def should_send_anyway(stats: dict) -> bool:
    """`action=over` 时判断：差距不大就照发。"""
    if mode() == "reject" or stats.get("byte_limit_exceeded"):
        return False
    before = int(stats.get("before_tokens") or 0)
    budget = int(stats.get("budget") or 0)
    if not before or not budget:
        return False
    return before <= budget * force_send_ratio()

#: 前缀角色：这些条目是「角色设定」，永远保留
_PREFIX_ROLES = frozenset({"developer", "system"})

#: 工具调用 / 结果配对
_CALL_TYPES = frozenset({"function_call", "custom_tool_call", "shell_call",
                         "local_shell_call", "apply_patch_call", "computer_call",
                         "mcp_call", "multi_agent_call", "web_search_call",
                         "file_search_call", "image_generation_call",
                         "code_interpreter_call", "tool_call"})

_TRIM_NOTE = ("[网关裁剪] 为适配上游上下文窗口，已省略更早的 %d 条历史"
              "（约 %d token）。被省略的内容不在本次上下文里；"
              "如需完整历史请新开会话或缩短对话。")


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if low <= value <= high else default


def chars_per_token() -> float:
    return _env_float(CHARS_PER_TOKEN_ENV, CHARS_PER_TOKEN_DEFAULT, 1.0, 8.0)


def model_budget(model: str) -> int:
    """按模型公布的窗口算预算；不认识的模型退回全局默认。"""
    window = MODEL_CONTEXT_WINDOWS.get(str(model or "").strip().lower())
    if not window:
        return BUDGET_DEFAULT
    return int(window * EFFECTIVE_WINDOW_PERCENT * SAFETY_MARGIN)


def budget_tokens(model: str = "") -> int:
    """上下文预算（token）。

    显式配置的 `XINGCHI_CONTEXT_TOKENS` **永远优先** —— 那是操作者的明确意图，
    不该被模型表覆盖。没配时按 `model` 查表，查不到才用 `BUDGET_DEFAULT`。
    """
    raw = (os.environ.get(BUDGET_ENV) or "").strip()
    if raw:
        # 下限放到 1000：允许在测试 / 小模型上把预算调得很小来验证裁剪路径。
        return int(_env_float(BUDGET_ENV, float(BUDGET_DEFAULT), 1_000.0, 2_000_000.0))
    return model_budget(model)


def max_bytes() -> int:
    return int(_env_float(MAX_BYTES_ENV, 0.0, 0.0, 64_000_000.0))


def mode() -> str:
    raw = (os.environ.get(MODE_ENV) or "").strip().lower()
    if raw in {"0", "false", "off", "no", "none"}:
        return "off"
    if raw in {"reject", "strict", "guard"}:
        return "reject"
    return "trim"


def enabled() -> bool:
    return mode() != "off"


# ---------------------------------------------------------------------------
# 估算
# ---------------------------------------------------------------------------
#: 每张内联图片预留的视觉 token。上游按图片切分块，不按 base64 字符数计费；
#: 不知道具体切图算法时用固定保守预算，避免一张 1 MB 图片被虚估成几十万文本 token。
INLINE_IMAGE_TOKEN_BUDGET = 4096


def _is_inline_base64_image(value) -> bool:
    """只识别内联图片 data URL；普通文本和远程 URL 仍按原字符数估算。"""
    if not isinstance(value, str) or value[:11].lower() != "data:image/":
        return False
    header_end = value.find(",", 0, 256)
    return header_end > 0 and value[:header_end].lower().endswith(";base64")


def _inline_image_marker() -> str:
    # 这里只构造**用于计数的副本**，绝不会写回或发送给上游。
    return "i" * int(INLINE_IMAGE_TOKEN_BUDGET * chars_per_token())


def _visual_estimate_value(value):
    """把内联图片数据替换成视觉预算标记，保留其余 JSON 结构及文本。"""
    if isinstance(value, list):
        return [_visual_estimate_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    estimated = {}
    for key, item in value.items():
        if key == "image_url" and _is_inline_base64_image(item):
            estimated[key] = _inline_image_marker()
        elif (key == "image_url" and isinstance(item, dict)
              and _is_inline_base64_image(item.get("url"))):
            # Chat Completions 形态：image_url={"url": "data:image/...", ...}
            estimated[key] = dict(item, url=_inline_image_marker())
        else:
            estimated[key] = _visual_estimate_value(item)
    return estimated


def _item_chars(item) -> int:
    """一条 input 条目的估算字符量；内联图片使用视觉预算而非 base64 长度。"""
    if isinstance(item, str):
        return len(item)
    try:
        return len(json.dumps(_visual_estimate_value(item), ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(item))


def body_chars(body: dict) -> int:
    """整个请求的字符量：`input` 逐条 + `instructions` + `tools`。"""
    total = 0
    items = body.get("input")
    if isinstance(items, list):
        total += sum(_item_chars(item) for item in items)
    elif isinstance(items, str):
        total += len(items)
    for key in ("instructions", "prompt", "system"):
        value = body.get(key)
        if isinstance(value, str):
            total += len(value)
    tools = body.get("tools")
    if isinstance(tools, list):
        total += sum(_item_chars(tool) for tool in tools)
    return total


def estimate_tokens(body: dict) -> int:
    return int(body_chars(body) / chars_per_token()) + 1


def body_bytes(body: dict) -> int:
    """UTF-8 wire size, including envelope, tools and instructions."""
    return len(json.dumps(body, ensure_ascii=False).encode("utf-8"))


def _is_prefix_item(item) -> bool:
    return isinstance(item, dict) and str(item.get("role") or "") in _PREFIX_ROLES


def _call_id(item) -> str:
    if not isinstance(item, dict):
        return ""
    return str(item.get("call_id") or item.get("id") or "")


def _output_for(item) -> str:
    if not isinstance(item, dict):
        return ""
    if str(item.get("type") or "").endswith("_output"):
        return _call_id(item)
    return ""


def _is_output(item) -> bool:
    return bool(_output_for(item))


def _is_call(item) -> bool:
    return isinstance(item, dict) and str(item.get("type") or "") in _CALL_TYPES


# ---------------------------------------------------------------------------
# 裁剪
# ---------------------------------------------------------------------------
def _drop_range(items: list, start: int, count: int) -> tuple[list, int]:
    """丢掉 `items[start:start+count]`，并顺手清理因此悬空的工具配对。

    返回 (新列表, 实际丢掉的条数)。**不碰**配对完整的工具调用。
    """
    dropped = items[start:start + count]
    if not dropped:
        return items, 0
    keep = items[:start] + items[start + count:]
    dropped_calls = {_call_id(it) for it in dropped if _is_call(it)}
    dropped_outputs = {_output_for(it) for it in dropped if _is_output(it)}
    cleaned = []
    for item in keep:
        if _is_call(item) and _call_id(item) in dropped_outputs:
            continue  # 结果已被丢掉，留着调用只会让上游报配对错误
        if _is_output(item) and _output_for(item) in dropped_calls:
            continue  # 调用已被丢掉，孤立的输出同样非法
        cleaned.append(item)
    return cleaned, len(items) - len(cleaned)


def fit(body: dict) -> tuple[dict, dict]:
    """按预算裁剪请求体。返回 (新 body, 统计)。

    统计字段：`action`（kept / trimmed / over）、`before_tokens`、`after_tokens`、
    `dropped_items`、`budget`。`action=over` 表示裁到只剩尾部也装不下 —— 调用方
    应当**在发上游之前**直接拒绝。
    """
    budget = budget_tokens(body.get("model") if isinstance(body, dict) else "")
    stats = {"action": "kept", "budget": budget,
             "before_tokens": estimate_tokens(body), "after_tokens": 0,
             "dropped_items": 0}
    items = body.get("input")
    byte_limit = max_bytes()
    stats["byte_limit_exceeded"] = bool(byte_limit and body_bytes(body) > byte_limit)
    if not isinstance(items, list) or len(items) <= 1:
        stats["after_tokens"] = stats["before_tokens"]
        # 只有一条历史且它本身就超预算：没有可裁的东西，直接判 over
        if stats["before_tokens"] > stats["budget"] or stats["byte_limit_exceeded"]:
            stats["action"] = "over"
        return body, stats

    limit_chars = int(budget * chars_per_token())
    chars = body_chars(body)
    within = chars <= limit_chars and not stats["byte_limit_exceeded"]
    if within:
        stats["after_tokens"] = stats["before_tokens"]
        return body, stats
    if mode() == "reject":
        stats.update(action="over", after_tokens=stats["before_tokens"])
        return body, stats

    # 前缀（角色设定）永远保留；尾部从后往前装，装不下为止。
    prefix_end = 0
    while prefix_end < len(items) and _is_prefix_item(items[prefix_end]):
        prefix_end += 1
    prefix = items[:prefix_end]
    prefix_chars = sum(_item_chars(item) for item in prefix)
    overhead_chars = chars - sum(_item_chars(item) for item in items)
    note_reserve = {"type": "message", "role": "developer",
                    "content": [{"type": "input_text", "text": _TRIM_NOTE % (
                        len(items), stats["before_tokens"])}]}
    budget_chars = limit_chars - prefix_chars - overhead_chars - _item_chars(note_reserve)
    if budget_chars <= 0:
        stats.update(action="over", after_tokens=stats["before_tokens"])
        return body, stats

    tail: list = []
    used = 0
    wire_base = dict(body, input=prefix)
    wire_used = (body_bytes(wire_base)
                 + len(json.dumps(note_reserve, ensure_ascii=False).encode("utf-8")) + 2
                 if byte_limit else 0)
    for item in reversed(items[prefix_end:]):
        cost = _item_chars(item)
        wire_cost = (len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 2
                     if byte_limit else 0)
        if tail and (used + cost > budget_chars
                     or byte_limit and wire_used + wire_cost > byte_limit):
            break
        # 第一条（也就是最后一条历史）无论如何都留：它的语义不能被裁掉
        tail.append(item)
        used += cost
        wire_used += wire_cost
    tail.reverse()
    if len(tail) >= len(items) - prefix_end:
        stats["after_tokens"] = stats["before_tokens"]
        # 只有一条历史且它本身就超预算：没有可裁的东西了，直接判 over
        if stats["before_tokens"] > stats["budget"] or stats["byte_limit_exceeded"]:
            stats["action"] = "over"
        return body, stats

    dropped = len(items) - len(prefix) - len(tail)
    if dropped <= 0:
        stats["after_tokens"] = stats["before_tokens"]
        return body, stats
    # 用统一的「丢中间 + 清悬空配对」路径，别让裁剪边界留下孤立的工具结果
    kept_items, dropped = _drop_range(items, prefix_end, dropped)
    note = {"type": "message", "role": "developer",
            "content": [{"type": "input_text", "text": _TRIM_NOTE % (
                dropped, max(0, stats["before_tokens"] - int(used / chars_per_token())))}]}
    new_items = kept_items[:prefix_end] + [note] + kept_items[prefix_end:]
    new_body = dict(body)
    new_body["input"] = new_items
    after_tokens = estimate_tokens(new_body)
    stats.update(action="trimmed", after_tokens=after_tokens,
                 dropped_items=dropped)
    # 裁掉 90% 以上等于「把对话删空」：那种回答没有意义，不如直接判 over
    # 让客户端自己新开会话。真实场景（5.7 MB → 1.3 MB）保留 ~24%，不会被误判。
    if body_chars(new_body) < chars * MIN_RETAIN_RATIO:
        stats["action"] = "over"
        return body, stats
    if after_tokens > stats["budget"] or byte_limit and body_bytes(new_body) > byte_limit:
        stats["action"] = "over"
        return body, stats
    stats["byte_limit_exceeded"] = False
    return new_body, stats


def guard_message(stats: dict) -> str:
    """`action=over` 且确实差太远时给客户端看的说明：带上具体数字。"""
    if stats.get("byte_limit_exceeded"):
        return ("prompt UTF-8 请求体超过 XINGCHI_MAX_PROMPT_BYTES=%d 字节上限；"
                "请缩短输入、工具定义或历史。" % max_bytes())
    before = stats.get("before_tokens") or 0
    budget = stats.get("budget") or 0
    ratio = (before / budget) if budget else 0
    if mode() == "reject":
        return ("prompt 估算 %d token，超过严格预算 %d token；请缩短输入或调整 "
                "XINGCHI_CONTEXT_TOKENS。" % (before, budget))
    return ("prompt 估算 %d token，是预算 %d token 的 %.1f 倍（估算按 %.1f 字符/token，"
            "偏保守；%.1f 倍以内会照发让上游判）。请新开会话或删减历史，"
            "也可调大 XINGCHI_CONTEXT_TOKENS。"
            % (before, budget, ratio, chars_per_token(), force_send_ratio()))
