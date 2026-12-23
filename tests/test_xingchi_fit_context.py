"""上下文预算裁剪（`services/fit_context.py`）回归。

事故背景（2026-12-09）：一条 5.7 MB / 183 条的 Codex 请求在网关里挂了 3 分钟，
最后落 `upstream_error`。复现后发现**直连上游同样失败**：

    response.failed / code=context_length_exceeded
    "prompt is too long: 对话内容太长了，请新开对话或删减内容后重试。"

也就是「这条请求本来就装不下」，而网关侧只有轮次预算、没有体积预算。
这里的用例锁定裁剪的三条底线：
  1. 前缀（developer/system）与尾部（当前任务）必须保留；
  2. 工具调用与结果不能留悬空配对；
  3. 裁不动时明确判 `over`，由网关就地 413，而不是发出去等 20 秒。
"""
from __future__ import annotations

import json

import pytest

from admin.platform.xingchi.services import fit_context as fc


def _msg(role: str, text: str) -> dict:
    return {"type": "message", "role": role,
            "content": [{"type": "input_text", "text": text}]}


def _big_body(items: int = 200, chunk: int = 10_000, model: str = "gpt-6.1-sol") -> dict:
    payload = "x" * chunk
    body_items = [_msg("developer", "You are Codex.")]
    for i in range(items):
        body_items.append(_msg("user", "%04d %s" % (i, payload)))
    body_items.append(_msg("user", "final question"))
    return {"model": model, "stream": True, "input": body_items}


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.delenv(fc.MODE_ENV, raising=False)
    monkeypatch.delenv(fc.BUDGET_ENV, raising=False)
    monkeypatch.delenv(fc.CHARS_PER_TOKEN_ENV, raising=False)
    monkeypatch.delenv(fc.MAX_BYTES_ENV, raising=False)


def test_small_body_is_kept_untouched():
    body = _big_body(items=3, chunk=100)
    fitted, stats = fc.fit(body)
    assert fitted is body
    assert stats["action"] == "kept"
    assert stats["dropped_items"] == 0


def test_inline_image_base64_is_not_estimated_as_text():
    """base64 长度是图片文件体积，不是模型看到的文本 token 数。"""
    encoded = "A" * 987_310
    image_url = "data:image/png;base64," + encoded
    content_variants = [
        [{"type": "input_image", "image_url": image_url, "detail": "auto"}],
        [{"type": "image_url", "image_url": {"url": image_url, "detail": "high"}}],
    ]
    text_body = {"model": "gpt-6.3-astra",
                 "input": [_msg("user", encoded)]}
    assert fc.estimate_tokens(text_body) > 300_000
    for content in content_variants:
        body = {"model": "gpt-6.3-astra",
                "input": [{"type": "message", "role": "user", "content": content}]}
        assert fc.estimate_tokens(body) < 5_000


def test_trimming_preserves_large_inline_image_tool_pair(monkeypatch):
    """看图结果要参与视觉预算，且裁剪后调用与结果必须成对保留。"""
    monkeypatch.setenv(fc.BUDGET_ENV, "40000")
    encoded = "A" * 987_310
    image_url = "data:image/png;base64," + encoded
    call = {"type": "custom_tool_call", "call_id": "view-image-1",
            "name": "view_image", "input": "{}"}
    output = {"type": "custom_tool_call_output", "call_id": "view-image-1",
              "output": [
                  {"type": "input_text", "text": "Script completed\nOutput:\n"},
                  {"type": "input_image", "image_url": image_url, "detail": "auto"},
              ]}
    items = [_msg("developer", "You are Codex.")]
    items.extend(_msg("user", "%02d %s" % (i, "x" * 20_000)) for i in range(6))
    items.extend([call, output, _msg("user", "final question")])
    body = {"model": "gpt-6.3-astra", "input": items}

    fitted, stats = fc.fit(body)

    assert stats["action"] == "trimmed"
    assert stats["after_tokens"] <= 40000
    assert call in fitted["input"]
    assert output in fitted["input"]
    assert fitted["input"][-1] == items[-1]
    kept_output = next(item for item in fitted["input"] if item is output)
    assert kept_output["output"][1]["image_url"] == image_url


def test_oversize_body_is_trimmed_under_budget(monkeypatch):
    monkeypatch.setenv(fc.BUDGET_ENV, "40000")   # 40k token ≈ 120k 字符
    body = _big_body(items=60, chunk=10_000)     # ≈ 600 KB → 保留约 20%
    assert fc.estimate_tokens(body) > 40000
    fitted, stats = fc.fit(body)
    assert stats["action"] == "trimmed"
    assert stats["after_tokens"] <= 40000
    assert stats["dropped_items"] > 0
    # 前缀与最后一条必须还在
    assert fitted["input"][0] == body["input"][0]
    assert fitted["input"][-1] == body["input"][-1]
    # 裁剪说明必须显式出现（不假装历史从未存在）
    assert any("[网关裁剪]" in json.dumps(item, ensure_ascii=False)
               for item in fitted["input"])


def test_trim_keeps_trailing_items_in_order(monkeypatch):
    monkeypatch.setenv(fc.BUDGET_ENV, "40000")
    body = _big_body(items=60, chunk=10_000)
    fitted, _stats = fc.fit(body)
    last = fitted["input"][-2]
    assert last.get("content", [{}])[0].get("text", "")[:4] == "0059"


def test_orphan_tool_outputs_are_dropped():
    """调用被丢掉时，它的结果不能留在上下文里（上游会报配对错误）。"""
    items = [_msg("developer", "You are Codex.")]
    items.append({"type": "function_call", "call_id": "call-1", "name": "shell",
                  "arguments": "{}"})
    items.append({"type": "function_call_output", "call_id": "call-1", "output": "ok"})
    for i in range(30):
        items.append(_msg("user", "%02d %s" % (i, "z" * 100_000)))
    items.append(_msg("user", "final question"))
    body = {"model": "gpt-6.1-sol", "input": items}
    fitted, stats = fc.fit(body)
    assert stats["action"] == "trimmed"
    types = [item.get("type") for item in fitted["input"] if isinstance(item, dict)]
    # 前缀被丢掉时，调用与结果必须一起消失 —— 不允许只剩一个
    assert ("function_call" in types) == ("function_call_output" in types)


def test_collapsing_history_is_rejected_instead_of_sent_empty(monkeypatch):
    """裁到只剩一句「final」等于把对话删空：应当 over，让客户端自己新开会话。"""
    monkeypatch.setenv(fc.BUDGET_ENV, "10000")
    items = [_msg("developer", "You are Codex."), _msg("user", "y" * 900_000),
             _msg("user", "final")]
    body = {"model": "gpt-6.1-sol", "input": items}
    fitted, stats = fc.fit(body)
    assert stats["action"] == "over"
    assert fitted is body


def test_single_huge_item_cannot_be_trimmed(monkeypatch):
    monkeypatch.setenv(fc.BUDGET_ENV, "10000")
    items = [_msg("developer", "You are Codex."),
             _msg("user", "y" * 5_000_000)]     # 唯一一条就远超预算
    body = {"model": "gpt-6.1-sol", "input": items}
    fitted, stats = fc.fit(body)
    assert stats["action"] == "over"
    assert fitted is body
    assert "token" in fc.guard_message(stats)


def test_reject_mode_never_modifies_body(monkeypatch):
    monkeypatch.setenv(fc.MODE_ENV, "reject")
    monkeypatch.setenv(fc.BUDGET_ENV, "20000")
    body = _big_body(items=60, chunk=10_000)
    fitted, stats = fc.fit(body)
    assert fitted is body
    assert stats["action"] == "over"
    assert fc.mode() == "reject"


def test_off_mode_disables_everything(monkeypatch):
    monkeypatch.setenv(fc.MODE_ENV, "0")
    assert fc.enabled() is False


def test_estimate_counts_instructions_and_tools():
    body = {"instructions": "i" * 1000, "input": [_msg("user", "u" * 1000)],
            "tools": [{"type": "function", "name": "shell", "parameters": {"a": "b" * 500}}]}
    plain = {"input": []}
    assert fc.estimate_tokens(body) > fc.estimate_tokens(plain)
    assert fc.body_chars(body) > 2500


def test_invalid_env_falls_back_to_defaults(monkeypatch):
    monkeypatch.setenv(fc.BUDGET_ENV, "not-a-number")
    monkeypatch.setenv(fc.CHARS_PER_TOKEN_ENV, "-3")
    assert fc.budget_tokens() == fc.BUDGET_DEFAULT
    assert fc.chars_per_token() == fc.CHARS_PER_TOKEN_DEFAULT


def test_over_within_force_ratio_is_sent_anyway():
    """482k/460k 这种「估算超一点」不该硬拒 —— 估算是保守值，上游可能收得下。"""
    assert fc.should_send_anyway({"before_tokens": 481953, "budget": 460000}) is True
    assert fc.should_send_anyway({"before_tokens": 900000, "budget": 460000}) is False
    assert fc.should_send_anyway({"before_tokens": 0, "budget": 460000}) is False


def test_force_ratio_is_configurable(monkeypatch):
    monkeypatch.setenv("XINGCHI_FIT_FORCE_RATIO", "1.0")
    assert fc.should_send_anyway({"before_tokens": 481953, "budget": 460000}) is False


@pytest.mark.parametrize('as_string', [False, True])
def test_utf8_byte_limit_applies_to_single_input(monkeypatch, as_string):
    monkeypatch.setenv(fc.MAX_BYTES_ENV, '300')
    body = {'input': '中' * 150 if as_string else [_msg('user', '中' * 150)]}
    assert fc.body_chars(body) < 300 < fc.body_bytes(body)
    fitted, stats = fc.fit(body)
    assert fitted is body and stats['action'] == 'over'
    assert stats['byte_limit_exceeded']
    assert not fc.should_send_anyway(stats)


def test_strict_reject_cannot_be_overridden_by_force_ratio(monkeypatch):
    monkeypatch.setenv(fc.MODE_ENV, 'reject')
    assert not fc.should_send_anyway({'before_tokens': 1100, 'budget': 1000})


def test_trim_respects_utf8_bytes_with_tools_and_note(monkeypatch):
    monkeypatch.setenv(fc.MAX_BYTES_ENV, '4000')
    body = {'input': [_msg('user', '中' * 200) for _ in range(30)],
            'tools': [{'type': 'function', 'name': 'tool', 'description': '中' * 80}]}
    fitted, stats = fc.fit(body)
    assert stats['action'] == 'trimmed'
    assert fc.body_bytes(fitted) <= 4000
