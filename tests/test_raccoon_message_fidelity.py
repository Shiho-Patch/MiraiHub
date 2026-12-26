"""小浣熊 messages 归一化回归测试（2026-12-26 优化）。

## 锁的是什么

旧实现把三类上游**实测支持**的协议特性降级成了纯文本：

    role=tool       -> role=user + "[tool result for call_1] ..." 文本
    tool_calls      -> "[上一轮你调用过的工具] ```json ... ```" 代码块
    image_url       -> 直接丢弃（注释写「目录只有 chat 模型」）

真机暗号法验证（把要验证的能力做成唯一能决定答案的条件）：

    role=developer + 暗号 ZQ7  -> 答 "ZQ7"          特性生效
    role=tool      + 暗号 42   -> 答 "18+24=**42**"  特性生效
    带图左红右蓝               -> 答 "红色，蓝色"     特性生效

降级之后模型拿不到 `tool_call_id`，只能靠文本猜是哪次调用的结果 ——
agent 多轮任务里会重复调同一个工具。下面每条断言都对应一个
「改回去就静默复现」的点。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault(
    "ADMIN_DATABASE_URL",
    "sqlite:///" + str(Path(os.environ.get("TEMP", "/tmp"))
                       / "raccoon_messages_test.db"),
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin.platform.raccoon import gateway  # noqa: E402


class ToolCallFidelityTests(unittest.TestCase):
    """assistant.tool_calls 与 role=tool 必须原样保留。"""

    def test_assistant_tool_calls_kept_as_structured_field(self):
        msgs = gateway.normalize_messages([{
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call_abc",
                "type": "function",
                "function": {"name": "get_weather",
                             "arguments": '{"city":"北京"}'},
            }],
        }])
        self.assertEqual(len(msgs), 1)
        msg = msgs[0]
        self.assertEqual(msg["role"], "assistant")
        self.assertIsNone(msg["content"])
        self.assertIn("tool_calls", msg)
        call = msg["tool_calls"][0]
        # id / type / arguments(字符串) 三项都不能被改写
        self.assertEqual(call["id"], "call_abc")
        self.assertEqual(call["type"], "function")
        self.assertEqual(call["function"]["name"], "get_weather")
        self.assertEqual(call["function"]["arguments"], '{"city":"北京"}')
        # 不得再出现 markdown 代码块捏造
        self.assertNotIn("[上一轮你调用过的工具]", str(msg))

    def test_tool_message_keeps_role_and_tool_call_id(self):
        msgs = gateway.normalize_messages([
            {"role": "user", "content": "北京天气"},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "get_weather",
                             "arguments": '{"city":"北京"}'}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "18度晴"},
        ])
        self.assertEqual([m["role"] for m in msgs],
                         ["user", "assistant", "tool"])
        tool_msg = msgs[-1]
        # 关键：角色仍是 tool、关联键仍在、内容未被前缀污染
        self.assertEqual(tool_msg["tool_call_id"], "call_1")
        self.assertEqual(tool_msg["content"], "18度晴")
        self.assertNotIn("[tool result", str(tool_msg))

    def test_tool_call_id_is_preserved_for_multi_call_disambiguation(self):
        """两次并行调用：结果必须能靠 tool_call_id 区分开。"""
        msgs = gateway.normalize_messages([
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "a", "arguments": "{}"}},
                {"id": "c2", "type": "function",
                 "function": {"name": "b", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "A结果"},
            {"role": "tool", "tool_call_id": "c2", "content": "B结果"},
        ])
        ids = [m.get("tool_call_id") for m in msgs if m["role"] == "tool"]
        self.assertEqual(ids, ["c1", "c2"])
        self.assertEqual([m["content"] for m in msgs if m["role"] == "tool"],
                         ["A结果", "B结果"])

    def test_arguments_dict_is_serialized_to_string(self):
        """上游协议要求 arguments 是字符串；dict 必须序列化，不能原样透传。"""
        msgs = gateway.normalize_messages([{
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": "f",
                                         "arguments": {"a": 1}}}],
        }])
        args = msgs[0]["tool_calls"][0]["function"]["arguments"]
        self.assertIsInstance(args, str)
        self.assertIn('"a"', args)

    def test_broken_arguments_becomes_empty_object_string(self):
        """arguments 缺失/非法时给 "{}"，而不是 None（None 会被上游拒）。"""
        msgs = gateway.normalize_messages([{
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": "f"}}],
        }])
        self.assertEqual(
            msgs[0]["tool_calls"][0]["function"]["arguments"], "{}")


class RoleNormalizationTests(unittest.TestCase):
    def test_developer_becomes_system(self):
        msgs = gateway.normalize_messages([
            {"role": "developer", "content": "你是助手"},
            {"role": "user", "content": "hi"},
        ])
        self.assertEqual(msgs[0]["role"], "system")
        self.assertEqual(msgs[0]["content"], "你是助手")

    def test_system_messages_are_hoisted_to_front(self):
        msgs = gateway.normalize_messages([
            {"role": "user", "content": "问"},
            {"role": "system", "content": "指令"},
            {"role": "assistant", "content": "答"},
        ])
        self.assertEqual([m["role"] for m in msgs],
                         ["system", "user", "assistant"])

    def test_unknown_role_dropped(self):
        msgs = gateway.normalize_messages([
            {"role": "wizard", "content": "x"},
            {"role": "user", "content": "hi"},
        ])
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["role"], "user")

    def test_empty_text_message_dropped(self):
        msgs = gateway.normalize_messages([{"role": "user", "content": "   "}])
        self.assertEqual(msgs, [])


class ImageHandlingTests(unittest.TestCase):
    DATA_URL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="

    def _body(self):
        return [{
            "role": "user",
            "content": [
                {"type": "text", "text": "这是什么颜色"},
                {"type": "image_url",
                 "image_url": {"url": self.DATA_URL}},
            ],
        }]

    def test_vision_model_keeps_image_parts(self):
        msgs = gateway.normalize_messages(self._body(), vision=True)
        content = msgs[0]["content"]
        self.assertIsInstance(content, list)
        kinds = [p["type"] for p in content]
        self.assertIn("image_url", kinds)
        img = [p for p in content if p["type"] == "image_url"][0]
        self.assertEqual(img["image_url"]["url"], self.DATA_URL)

    def test_non_vision_model_drops_image_but_keeps_text(self):
        msgs = gateway.normalize_messages(self._body(), vision=False)
        # 图片被丢 → 只剩文本 → 压平成字符串
        self.assertEqual(msgs[0]["content"], "这是什么颜色")

    def test_unknown_capability_drops_image_conservatively(self):
        """能力未知时保守丢弃：宁可少个能力，也不要打出 400。"""
        msgs = gateway.normalize_messages(self._body(), vision=None)
        self.assertEqual(msgs[0]["content"], "这是什么颜色")

    def test_input_image_part_is_normalized(self):
        """Responses 协议的 `input_image` 也要归一成 `image_url`。"""
        msgs = gateway.normalize_messages([{
            "role": "user",
            "content": [{"type": "input_image", "image_url": self.DATA_URL}],
        }], vision=True)
        self.assertEqual(msgs[0]["content"][0]["type"], "image_url")

    def test_non_transportable_url_is_dropped(self):
        """file_id 这类上游取不到的引用必须丢掉（留着只会 400）。"""
        msgs = gateway.normalize_messages([{
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url",
                 "image_url": {"url": "file-abc123"}},
            ],
        }], vision=True)
        self.assertEqual(msgs[0]["content"], "看图")

    def test_text_only_parts_are_flattened(self):
        msgs = gateway.normalize_messages([{
            "role": "user",
            "content": [{"type": "text", "text": "A"},
                        {"type": "text", "text": "B"}],
        }], vision=True)
        self.assertEqual(msgs[0]["content"], "AB")


class ThinkingLevelTests(unittest.TestCase):
    """档位推导（纯函数，不碰能力缓存）。"""

    def test_native_level_passthrough(self):
        self.assertEqual(
            gateway.thinking_level_of({"raccoon_thinking_level": "level_3"}),
            "level_3")

    def test_native_level_in_metadata(self):
        self.assertEqual(
            gateway.thinking_level_of(
                {"metadata": {"raccoon_thinking_level": "level_5"}}),
            "level_5")

    def test_invalid_native_level_ignored(self):
        self.assertEqual(
            gateway.thinking_level_of({"raccoon_thinking_level": "level_9"}),
            "")

    def test_reasoning_effort_mapping(self):
        self.assertEqual(gateway.thinking_level_of({"reasoning_effort": "high"}),
                         "level_4")
        self.assertEqual(gateway.thinking_level_of({"reasoning_effort": "max"}),
                         "level_5")
        self.assertEqual(gateway.thinking_level_of({"reasoning_effort": "auto"}),
                         "")

    def test_responses_reasoning_object(self):
        self.assertEqual(
            gateway.thinking_level_of({"reasoning": {"effort": "low"}}),
            "level_2")

    def test_anthropic_thinking_budget(self):
        self.assertEqual(
            gateway.thinking_level_of({"thinking": {"type": "disabled"}}), "off")
        self.assertEqual(
            gateway.thinking_level_of(
                {"thinking": {"type": "enabled", "budget_tokens": 4096}}),
            "level_2")
        self.assertEqual(
            gateway.thinking_level_of(
                {"thinking": {"type": "enabled", "budget_tokens": 40000}}),
            "level_5")

    def test_nothing_specified_returns_empty(self):
        """绝不替用户开思考 —— 空串表示不改写。"""
        self.assertEqual(gateway.thinking_level_of({}), "")


class LevelConvergenceTests(unittest.TestCase):
    """按模型真实档位集合收敛（真机：不同模型档位并不整齐）。"""

    #: sn-sensenova-6-9-flash 的真实集合（缺 level_2 / level_4）
    SPARSE = {"levels": frozenset({"level_1", "level_3", "level_5"}),
              "can_disable": True, "default_level": "off", "vision": True}
    #: raccoon-090dd3 的真实集合（全五档、不可关）
    FULL = {"levels": frozenset({"level_1", "level_2", "level_3",
                                 "level_4", "level_5"}),
            "can_disable": False, "default_level": "level_1", "vision": True}

    def test_supported_level_unchanged(self):
        self.assertEqual(gateway._converge_level("level_3", self.SPARSE),
                         "level_3")

    def test_unsupported_level_snaps_to_nearest(self):
        # level_2 -> level_1 / level_3 距离相同，取先遇到的（稳定即可）
        out = gateway._converge_level("level_2", self.SPARSE)
        self.assertIn(out, ("level_1", "level_3"))
        # level_4 -> level_3 / level_5 距离相同
        out4 = gateway._converge_level("level_4", self.SPARSE)
        self.assertIn(out4, ("level_3", "level_5"))

    def test_off_kept_when_model_can_disable(self):
        self.assertEqual(gateway._converge_level("off", self.SPARSE), "off")

    def test_off_dropped_when_model_cannot_disable(self):
        """不可关思考的模型，off 要改成空串（沿用上游 default_level），
        而不是硬塞一个它没有的档位。"""
        self.assertEqual(gateway._converge_level("off", self.FULL), "")

    def test_unknown_capability_passes_through(self):
        """能力未知（空集合）时不做猜测，原样返回。"""
        self.assertEqual(gateway._converge_level("level_4", {}), "level_4")
        self.assertEqual(gateway._converge_level("off", {}), "off")

    def test_empty_level_returns_empty(self):
        self.assertEqual(gateway._converge_level("", self.SPARSE), "")


class CapabilityParsingTests(unittest.TestCase):
    def test_parse_capabilities_reads_levels_and_vision(self):
        caps = gateway._parse_capabilities([{
            "name": "sn-sensenova-6-9-flash",
            "tags": ["general", "vision", "fast"],
            "raccoon_thinking": {
                "can_disable": True,
                "default_level": "off",
                "display_levels": [{"value": "level_1", "label": "Low"},
                                   {"value": "level_3", "label": "High"},
                                   {"value": "level_5", "label": "Max"}],
            },
        }])
        cap = caps["sn-sensenova-6-9-flash"]
        self.assertEqual(cap["levels"],
                         frozenset({"level_1", "level_3", "level_5"}))
        self.assertTrue(cap["can_disable"])
        self.assertEqual(cap["default_level"], "off")
        self.assertTrue(cap["vision"])

    def test_parse_capabilities_without_vision_tag(self):
        caps = gateway._parse_capabilities([{
            "name": "raccoon-19b265",
            "tags": ["general"],
            "raccoon_thinking": {"display_levels": []},
        }])
        self.assertFalse(caps["raccoon-19b265"]["vision"])
        self.assertEqual(caps["raccoon-19b265"]["levels"], frozenset())

    def test_capability_lookup_never_raises(self):
        """能力查询失败必须返回空 dict，而不是把请求打成 500。"""
        with mock.patch.object(gateway, "_load_capabilities", return_value=None):
            with mock.patch.object(gateway, "_capability_cache", {}):
                with mock.patch.object(gateway, "_capability_fetched_at", 0.0):
                    with mock.patch.object(gateway, "_capability_failed_at", 0.0):
                        self.assertEqual(
                            gateway.capabilities_of("no-such-model"), {})

    def test_capabilities_allow_fetch_false_does_no_io(self):
        """`allow_fetch=False` 时无论缓存状态都不许拉目录。

        请求主路径（`prepare_body`）就是靠这个保证「不在转发链里做 IO」，
        否则无号部署会每条请求都失败一次、测试环境会真的发网络包。
        """
        called = {"n": 0}

        def boom():
            called["n"] += 1
            raise AssertionError("不该被调用")

        with mock.patch.object(gateway, "_load_capabilities", boom):
            with mock.patch.object(gateway, "_capability_cache", {}):
                with mock.patch.object(gateway, "_capability_fetched_at", 0.0):
                    with mock.patch.object(gateway, "_capability_failed_at", 0.0):
                        self.assertEqual(
                            gateway.capabilities_of("m", allow_fetch=False), {})
        self.assertEqual(called["n"], 0)

    def test_prepare_body_never_fetches_capabilities(self):
        """`prepare_body` 必须零 IO —— 冷缓存下也不能触发目录拉取。"""
        called = {"n": 0}

        def boom():
            called["n"] += 1
            raise AssertionError("prepare_body 不应触发 _load_capabilities")

        with mock.patch.object(gateway, "_load_capabilities", boom):
            with mock.patch.object(gateway, "_capability_cache", {}):
                with mock.patch.object(gateway, "_capability_fetched_at", 0.0):
                    with mock.patch.object(gateway, "_capability_failed_at", 0.0):
                        gateway.prepare_body({
                            "model": "sn-sensenova-6-9-flash",
                            "messages": [{"role": "user", "content": "hi"}],
                            "reasoning_effort": "high",
                        })
        self.assertEqual(called["n"], 0,
                         "prepare_body 在请求路径上做了 IO（会拖垮号池与延迟）")


class PrepareBodyTests(unittest.TestCase):
    def setUp(self):
        # 给能力缓存塞一条固定值，避免测试打网络
        self.caps = {
            "sn-sensenova-6-9-flash": {
                "levels": frozenset({"level_1", "level_3", "level_5"}),
                "can_disable": True, "default_level": "off", "vision": True,
            },
            "raccoon-19b265": {
                "levels": frozenset({"level_1", "level_2", "level_3",
                                     "level_4", "level_5"}),
                "can_disable": False, "default_level": "level_1",
                "vision": False,
            },
        }
        self._patches = [
            mock.patch.object(gateway, "_capability_cache", self.caps),
            mock.patch.object(gateway, "_capability_fetched_at", 10 ** 12),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def test_stream_options_preserves_caller_keys(self):
        """`stream_options` 必须合并而不是整体替换。"""
        out = gateway.prepare_body({
            "model": "sn-sensenova-6-9-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            "stream_options": {"vendor_flag": 1},
        })
        self.assertEqual(out["stream_options"]["vendor_flag"], 1)
        self.assertTrue(out["stream_options"]["include_usage"])

    def test_stream_options_respects_explicit_false(self):
        out = gateway.prepare_body({
            "model": "sn-sensenova-6-9-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            "stream_options": {"include_usage": False},
        })
        self.assertFalse(out["stream_options"]["include_usage"])

    def test_thinking_level_converged_by_model(self):
        out = gateway.prepare_body({
            "model": "sn-sensenova-6-9-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "low",     # -> level_2，模型没有
        })
        self.assertIn(out["raccoon_thinking_level"],
                      ("level_1", "level_3"))

    def test_vision_model_keeps_image(self):
        out = gateway.prepare_body({
            "model": "sn-sensenova-6-9-flash",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64,AAA"}},
            ]}],
        })
        self.assertIsInstance(out["messages"][0]["content"], list)

    def test_non_vision_model_drops_image(self):
        out = gateway.prepare_body({
            "model": "raccoon-19b265",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64,AAA"}},
            ]}],
        })
        self.assertEqual(out["messages"][0]["content"], "看图")

    def test_empty_messages_raises(self):
        with self.assertRaises(ValueError):
            gateway.prepare_body({"model": "sn-sensenova-6-9-flash",
                                  "messages": [{"role": "wizard", "content": "x"}]})


if __name__ == "__main__":
    unittest.main()
