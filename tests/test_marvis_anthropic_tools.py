# -*- coding: utf-8 -*-
"""issue #194：Marvis 的 Anthropic 请求转换曾把工具块静默丢掉。

## 现象

Claude Code 经 Marvis 走 `/v1/messages`，工具执行完之后模型像没收到结果：
反复调同一个工具，或者回一句「无可见输出」。现场请求**照样 HTTP 200**、
照样记 token、照样扣费，日志里没有任何异常。

## 根因

`admin/platform/marvis/gateway.py` 的 `_anthropic_to_openai()` 是**手写**的
一份转换，遍历 content 时只收 `type == "text"` 的块：

    assistant + [{"type": "tool_use", ...}]     -> {"role": "assistant", "content": ""}
    user      + [{"type": "tool_result", ...}]  -> {"role": "user",      "content": ""}

工具名、参数、调用 id、结果正文全部消失。上游当然不知道「刚才调过工具」，
也不知道「结果是什么」，于是继续调同一个工具 —— 一个自洽的死循环。

## 本文件锁定的契约

1. `tool_use` → `tool_calls`（id / name / arguments 全保留，input 序列化成 JSON 字符串）；
2. `tool_result` → 独立的 `role="tool"` 消息，`tool_call_id` 与调用**同一个 id**；
3. 顺序：`assistant(tool_calls)` 紧跟 `role=tool`，中间不插消息（上游严格要求）；
4. 上游每轮从 `call_0` 数起的重复 id 要重新编号，并把结果一起改过去；
5. 客户端插在工具循环中间的 user 文本不能被丢掉，也不能破坏配对；
6. Marvis 侧兼容性保持不变：`metadata` 摘掉、不补默认 `max_tokens`、
   `tool_choice=auto` 省略而其余语义保留。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from admin.platform.marvis.gateway import _anthropic_to_openai  # noqa: E402

READ_TOOL = {
    "name": "Read",
    "description": "读取测试文件",
    "input_schema": {"type": "object",
                     "properties": {"file_path": {"type": "string"}},
                     "required": ["file_path"]},
}


def body_of(messages, **extra):
    payload = {"model": "main-auto", "max_tokens": 1024,
               "tools": [READ_TOOL], "messages": messages}
    payload.update(extra)
    return payload


class ToolBlockMappingTests(unittest.TestCase):
    def test_tool_use_becomes_tool_calls(self):
        out = _anthropic_to_openai(body_of([
            {"role": "user", "content": "读一下 /x"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_01A", "name": "Read",
                 "input": {"file_path": "/x"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_01A",
                 "content": "文件内容 ABCDEF"}]},
        ]))
        messages = out["messages"]
        self.assertEqual(len(messages), 3, messages)

        assistant = messages[1]
        self.assertEqual(assistant["role"], "assistant")
        self.assertIsNone(assistant["content"])
        calls = assistant["tool_calls"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["id"], "toolu_01A")
        self.assertEqual(calls[0]["type"], "function")
        self.assertEqual(calls[0]["function"]["name"], "Read")
        # arguments 必须是 JSON **字符串**，上游不认对象
        self.assertIsInstance(calls[0]["function"]["arguments"], str)
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]),
                         {"file_path": "/x"})

        tool_msg = messages[2]
        self.assertEqual(tool_msg["role"], "tool")
        self.assertEqual(tool_msg["tool_call_id"], "toolu_01A")
        self.assertIsInstance(tool_msg["content"], str)
        self.assertIn("ABCDEF", tool_msg["content"])

    def test_empty_content_placeholders_must_not_come_back(self):
        """老实现产出的是两条空 content —— 这条断言就是防止它回来。"""
        out = _anthropic_to_openai(body_of([
            {"role": "user", "content": "读一下 /x"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_01A", "name": "Read",
                 "input": {"file_path": "/x"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_01A",
                 "content": "文件内容 ABCDEF"}]},
        ]))
        dumped = json.dumps(out["messages"], ensure_ascii=False)
        self.assertIn("tool_calls", dumped)
        self.assertIn("ABCDEF", dumped)
        self.assertTrue(any(m.get("role") == "tool" for m in out["messages"]))
        # 空壳 assistant / user 是那次事故的指纹
        self.assertFalse(any(m.get("role") == "assistant" and m.get("content") == ""
                            and not m.get("tool_calls") for m in out["messages"]))

    def test_text_alongside_tool_use_is_kept(self):
        out = _anthropic_to_openai(body_of([
            {"role": "user", "content": "读一下 /x"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "我先看一下这个文件。"},
                {"type": "tool_use", "id": "toolu_01A", "name": "Read",
                 "input": {"file_path": "/x"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_01A",
                 "content": "文件内容"}]},
        ]))
        assistant = out["messages"][1]
        self.assertEqual(assistant["content"], "我先看一下这个文件。")
        self.assertEqual(assistant["tool_calls"][0]["id"], "toolu_01A")

    def test_unanswered_call_is_stripped_not_forwarded(self):
        """没有结果回灌的调用**必须**摘掉：留着上游回 400，整轮全废。

        这是 `repair_tool_pairing` 的 dangling 处理 —— 只摘配对，不摘正文。
        """
        out = _anthropic_to_openai(body_of([
            {"role": "user", "content": "读一下 /x"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "我先看一下这个文件。"},
                {"type": "tool_use", "id": "toolu_01A", "name": "Read",
                 "input": {"file_path": "/x"}}]},
        ]))
        assistant = out["messages"][1]
        self.assertEqual(assistant["content"], "我先看一下这个文件。")
        self.assertNotIn("tool_calls", assistant)

    def test_parallel_tool_calls_keep_order(self):
        out = _anthropic_to_openai(body_of([
            {"role": "user", "content": "同时读两个文件"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_A", "name": "Read",
                 "input": {"file_path": "/a"}},
                {"type": "tool_use", "id": "toolu_B", "name": "Read",
                 "input": {"file_path": "/b"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_A", "content": "AAA"},
                {"type": "tool_result", "tool_use_id": "toolu_B", "content": "BBB"}]},
        ]))
        messages = out["messages"]
        self.assertEqual([c["id"] for c in messages[1]["tool_calls"]],
                         ["toolu_A", "toolu_B"])
        self.assertEqual([m.get("tool_call_id") for m in messages[2:]],
                         ["toolu_A", "toolu_B"])
        # 两个结果都必须真正到达，一个都不能少
        self.assertIn("AAA", messages[2]["content"])
        self.assertIn("BBB", messages[3]["content"])

    def test_tool_result_as_text_blocks(self):
        out = _anthropic_to_openai(body_of([
            {"role": "user", "content": "读一下 /x"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_01A", "name": "Read",
                 "input": {"file_path": "/x"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_01A",
                 "content": [{"type": "text", "text": "第一段"},
                             {"type": "text", "text": "第二段"}]}]},
        ]))
        self.assertIn("第一段", out["messages"][2]["content"])
        self.assertIn("第二段", out["messages"][2]["content"])

    def test_error_result_is_marked(self):
        out = _anthropic_to_openai(body_of([
            {"role": "user", "content": "读一下 /x"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_01A", "name": "Read",
                 "input": {"file_path": "/x"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_01A",
                 "is_error": True, "content": "ENOENT"}]},
        ]))
        self.assertIn("ENOENT", out["messages"][2]["content"])

    def test_tools_schema_is_translated(self):
        out = _anthropic_to_openai(body_of([
            {"role": "user", "content": "hi"}]))
        tools = out["tools"]
        self.assertEqual(tools[0]["type"], "function")
        self.assertEqual(tools[0]["function"]["name"], "Read")
        # Anthropic 的 input_schema 必须落到 parameters，否则工具根本发不出去
        self.assertEqual(tools[0]["function"]["parameters"],
                         READ_TOOL["input_schema"])


class ToolIdPairingTests(unittest.TestCase):
    def test_duplicate_upstream_ids_are_renumbered(self):
        """上游每轮从 `call_0` 数起：两轮历史里 id 必然相撞。"""
        out = _anthropic_to_openai(body_of([
            {"role": "user", "content": "第一轮"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "call_0", "name": "Read",
                 "input": {"file_path": "/a"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_0", "content": "AAA"}]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "看完了。"}]},
            {"role": "user", "content": "第二轮"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "call_0", "name": "Read",
                 "input": {"file_path": "/b"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_0", "content": "BBB"}]},
        ]))
        messages = out["messages"]
        call_ids = [c["id"] for m in messages if m.get("tool_calls")
                    for c in m["tool_calls"]]
        self.assertEqual(len(call_ids), 2)
        self.assertNotEqual(call_ids[0], call_ids[1], call_ids)

        result_ids = [m["tool_call_id"] for m in messages if m.get("role") == "tool"]
        self.assertEqual(result_ids, call_ids,
                         "结果 id 必须跟各自那轮的调用 id 对上")
        # 结果正文要跟着自己的调用走，不能错位
        by_id = {m["tool_call_id"]: m["content"] for m in messages
                 if m.get("role") == "tool"}
        self.assertIn("AAA", by_id[call_ids[0]])
        self.assertIn("BBB", by_id[call_ids[1]])

    def test_renumbering_is_deterministic(self):
        """同一段历史每轮都会被重新整理，随机 id 会废掉上游前缀缓存。"""
        payload = body_of([
            {"role": "user", "content": "第一轮"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "call_0", "name": "Read",
                 "input": {"file_path": "/a"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_0", "content": "AAA"}]},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "call_0", "name": "Read",
                 "input": {"file_path": "/b"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_0", "content": "BBB"}]},
        ])
        first = _anthropic_to_openai(json.loads(json.dumps(payload)))
        second = _anthropic_to_openai(json.loads(json.dumps(payload)))
        self.assertEqual(first["messages"], second["messages"])

    def test_user_text_between_call_and_result_does_not_break_pairing(self):
        """Claude Code 会在工具循环中间追加「工具被中断」这类 user 消息。"""
        out = _anthropic_to_openai(body_of([
            {"role": "user", "content": "读一下 /x"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_01A", "name": "Read",
                 "input": {"file_path": "/x"}}]},
            {"role": "user", "content": "打断一下，换个思路"},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_01A",
                 "content": "文件内容"}]},
        ]))
        messages = out["messages"]
        call_at = next(i for i, m in enumerate(messages) if m.get("tool_calls"))
        self.assertEqual(messages[call_at + 1]["role"], "tool",
                         "role=tool 必须紧跟在 tool_calls 之后")
        self.assertEqual(messages[call_at + 1]["tool_call_id"], "toolu_01A")
        blob = json.dumps(messages, ensure_ascii=False)
        # 用户那句不能被丢掉，只是挪到工具结果之后
        self.assertIn("换个思路", blob)
        self.assertIn("文件内容", blob)


class MarvisCompatTests(unittest.TestCase):
    def test_metadata_is_stripped(self):
        """上游严格实例不认 `metadata`，透传就是一条 3000101。"""
        out = _anthropic_to_openai(body_of(
            [{"role": "user", "content": "hi"}],
            metadata={"user_id": "u-1"}))
        self.assertNotIn("metadata", out)

    def test_no_default_max_tokens(self):
        payload = body_of([{"role": "user", "content": "hi"}])
        payload.pop("max_tokens", None)
        out = _anthropic_to_openai(payload)
        self.assertNotIn("max_tokens", out,
                         "客户端没给长度时不许补 4096，那会把输出钉死")

    def test_explicit_max_tokens_is_kept(self):
        out = _anthropic_to_openai(body_of(
            [{"role": "user", "content": "hi"}], max_tokens=777))
        self.assertEqual(out["max_tokens"], 777)

    def test_tool_choice_auto_is_omitted(self):
        out = _anthropic_to_openai(body_of(
            [{"role": "user", "content": "hi"}],
            tool_choice={"type": "auto"}))
        self.assertNotIn("tool_choice", out)

    def test_tool_choice_semantics_are_preserved(self):
        required = _anthropic_to_openai(body_of(
            [{"role": "user", "content": "hi"}],
            tool_choice={"type": "any"}))
        self.assertEqual(required["tool_choice"], "required")

        forced = _anthropic_to_openai(body_of(
            [{"role": "user", "content": "hi"}],
            tool_choice={"type": "tool", "name": "Read"}))
        self.assertEqual(forced["tool_choice"],
                         {"type": "function", "function": {"name": "Read"}})

        none = _anthropic_to_openai(body_of(
            [{"role": "user", "content": "hi"}],
            tool_choice={"type": "none"}))
        self.assertEqual(none["tool_choice"], "none")

    def test_reasoning_content_never_leaks_into_messages(self):
        out = _anthropic_to_openai(body_of([
            {"role": "assistant", "content": [
                {"type": "thinking", "text": "内部的思考过程"},
                {"type": "text", "text": "答案"}]},
            {"role": "user", "content": "继续"},
        ]))
        blob = json.dumps(out["messages"], ensure_ascii=False)
        self.assertNotIn("reasoning_content", blob)

    def test_system_and_stop_sequences(self):
        out = _anthropic_to_openai(body_of(
            [{"role": "user", "content": "hi"}],
            system="你是助手",
            stop_sequences=["END"]))
        self.assertEqual(out["messages"][0], {"role": "system", "content": "你是助手"})
        self.assertEqual(out["stop"], ["END"])

    def test_model_defaults_when_client_sends_none(self):
        payload = body_of([{"role": "user", "content": "hi"}])
        payload.pop("model", None)
        out = _anthropic_to_openai(payload)
        self.assertTrue(out["model"])


if __name__ == "__main__":
    unittest.main()
