"""Codex 写坏的 `encrypted_content` 修复（`services/history_repair.py`）。

事故（2026-12-09）：Codex 把个别子代理的**纯文本**塞进 `encrypted_content`，
星驰上游一律当 Fernet 密文解，解不开就 `invalid_encrypted_content`，
**整条请求失败**。网关原来只原样转发。

真上游实测过的四条路（用户自己在 8791 上跑的对照）：

| 方案 | 上游接受 | 模型能读到正文 |
|---|---|---|
| 只改键名（保留 type=encrypted_content） | 是 | 否 |
| content part 的 type 改 input_text，保留 agent_message | 是 | **是** |
| 整个 item 改成普通 message | 是 | **是** |
| 直接删掉坏项 | 是 | 否 |

所以这里的断言围绕「改结构、不动正文、不误伤真密文」。
"""
from __future__ import annotations

import base64
import os

import pytest

from admin.platform.xingchi.services import history_repair as hr


def _fernet_like(payload: bytes | None = None) -> str:
    """造一个真的 Fernet 形状：版本字节 0x80 + 足够长的体（对齐真实长度）。"""
    body = payload or (b"\x11" * 72)
    return base64.urlsafe_b64encode(b"\x80" + body).decode("ascii")


def _body(items: list) -> dict:
    return {"model": "gpt-6.1-sol", "stream": True, "input": items}


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.delenv(hr.ENV, raising=False)


def test_fernet_detection():
    assert hr.looks_like_fernet(_fernet_like())
    assert not hr.looks_like_fernet("这只是一段普通文本")
    assert not hr.looks_like_fernet("gAAAAA")             # 太短，解不出 0x80
    assert not hr.looks_like_fernet("E:\\work\\report.txt")
    assert not hr.looks_like_fernet("")


def test_part_level_plaintext_becomes_input_text():
    items = [{"type": "agent_message", "role": "assistant",
              "content": [{"type": "encrypted_content",
                           "encrypted_content": "worker PID 是 14644"}]}]
    body, stats = hr.repair(_body(items))
    part = body["input"][0]
    assert stats["parts"] == 1
    assert part["type"] == "agent_message"          # 保留原 item 类型
    assert part["content"] == [{"type": "input_text", "text": "worker PID 是 14644"}]


def test_item_level_plaintext_becomes_message():
    items = [{"type": "encrypted_content", "id": "item-7544", "status": "completed",
              "encrypted_content": "SENTINEL-7544"}]
    body, stats = hr.repair(_body(items))
    item = body["input"][0]
    assert stats["items"] == 1
    assert item["type"] == "message"
    assert item["role"] == "assistant"
    assert item["id"] == "item-7544" and item["status"] == "completed"
    assert item["content"] == [{"type": "input_text", "text": "SENTINEL-7544"}]


def test_real_ciphertext_is_left_alone():
    token = _fernet_like()
    items = [{"type": "agent_message", "role": "assistant",
              "content": [{"type": "encrypted_content", "encrypted_content": token}]},
             {"type": "encrypted_content", "encrypted_content": token}]
    body, stats = hr.repair(_body(items))
    assert body["input"] == items                   # 一个字节都不改
    assert stats == {"items": 0, "parts": 0, "dropped": 0,
                     "sanitized": 2, "disabled": False}


def test_reasoning_item_is_never_touched():
    token = _fernet_like()
    items = [{"type": "reasoning", "encrypted_content": token,
              "summary": [{"type": "summary_text", "text": "思考中"}]}]
    body, stats = hr.repair(_body(items))
    assert body["input"] == items
    assert stats["items"] == 0


def test_mixed_content_only_repairs_the_bad_part():
    items = [{"type": "agent_message", "role": "assistant", "content": [
        {"type": "output_text", "text": "先说明"},
        {"type": "encrypted_content", "encrypted_content": "第二段正文"},
        {"type": "input_image", "image_url": "data:image/png;base64,AAA"},
    ]}]
    body, stats = hr.repair(_body(items))
    content = body["input"][0]["content"]
    assert stats["parts"] == 1
    assert content[0] == {"type": "output_text", "text": "先说明"}
    assert content[1] == {"type": "input_text", "text": "第二段正文"}
    assert content[2]["type"] == "input_image"      # 富内容原样


def test_disabled_leaves_body_untouched(monkeypatch):
    monkeypatch.setenv(hr.ENV, "0")
    items = [{"type": "encrypted_content", "encrypted_content": "纯文本"}]
    body, stats = hr.repair(_body(items))
    assert body["input"] == items
    assert stats["disabled"] is True


def test_repair_is_idempotent():
    items = [{"type": "agent_message", "role": "assistant",
              "content": [{"type": "encrypted_content", "encrypted_content": "一段话"}]}]
    once, _ = hr.repair(_body(items))
    twice, stats = hr.repair(once)
    assert stats["parts"] == 0
    assert twice["input"] == once["input"]


def test_non_dict_items_are_ignored():
    body, stats = hr.repair({"input": ["just a string", 42, None]})
    assert body["input"] == ["just a string", 42, None]
    assert stats["items"] == 0


def test_unknown_item_content_is_opaque():
    items = [{"type": "subagent_output", "role": "assistant",
              "content": [{"type": "encrypted_content", "encrypted_content": "正文"}]}]
    original = _body(items)
    body, stats = hr.repair(original)
    assert body is original
    assert stats["parts"] == 0


def test_missing_input_is_safe():
    body, stats = hr.repair({"model": "gpt-6.1-sol"})
    assert "input" not in body
    assert stats["items"] == 0


def test_tool_arguments_input_output_and_nonmessage_content_are_opaque():
    payload = {'type': 'encrypted_content', 'encrypted_content': 'business plaintext'}
    original = _body([
        {'type': 'function_call', 'arguments': payload, 'content': [payload]},
        {'type': 'custom_tool_call', 'input': payload},
        {'type': 'function_call_output', 'output': payload, 'content': [payload]},
        {'type': 'reasoning', 'content': [payload]},
    ])
    body, stats = hr.repair(original)
    assert body is original
    assert stats['items'] == stats['parts'] == 0


@pytest.mark.parametrize('payload', ['gAAAAA-broken-token', 'ZXhhbXBsZS1vcGFxdWUtZW5jb2RlZC1kYXRh'])
def test_uncertain_encrypted_payload_stays_opaque(payload):
    original = _body([{'type': 'message', 'role': 'assistant', 'content': [
        {'type': 'encrypted_content', 'encrypted_content': payload}]}])
    repaired, stats = hr.repair(original)
    assert repaired is original and stats['parts'] == 0
