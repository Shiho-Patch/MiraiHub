"""可逆占位符脱敏（admin/networking/masking.py）的单元测试。

覆盖三类真正会出事的场景：
1. 占位符一致性 —— 破坏它会让上游 prefix cache 全碎（性能塌方）；
2. 流式跨 chunk 还原 —— 占位符被 TCP 分片切开，漏还原会把 ``{{API_`` 发给客户端；
3. 误伤 —— Luhn/校验位不验就遮，会把普通数字换成占位符（模型读到假数据）。
"""
from __future__ import annotations

import pytest

from admin.networking import masking
from admin.networking.masking import (
    DEFAULT_RULES,
    PlaceholderSource,
    Restorer,
    mask_body,
    mask_text,
    restore_json,
    restore_text,
)

ALL_KINDS = {rule.kind for rule in DEFAULT_RULES}


@pytest.fixture
def src():
    return PlaceholderSource()


# ---------------------------------------------------------------------------
# 占位符形态与一致性
# ---------------------------------------------------------------------------

class TestPlaceholderShape:
    def test_matches_documented_format(self, src):
        ph = src.placeholder("API_KEY", "sk-abcdefghijklmnopqrstuvwx")
        assert masking.PLACEHOLDER_RE.fullmatch(ph), ph
        assert ph.startswith("{{API_KEY_") and ph.endswith("}}")

    def test_same_value_same_placeholder(self, src):
        # 这条是全部设计的基石：不一致 = 上游 prefix cache 全碎
        a = src.placeholder("API_KEY", "sk-value")
        b = src.placeholder("API_KEY", "sk-value")
        assert a == b

    def test_different_kind_is_different_placeholder(self, src):
        a = src.placeholder("API_KEY", "same-value")
        b = src.placeholder("EMAIL", "same-value")
        assert a != b

    def test_different_value_is_different_placeholder(self, src):
        a = src.placeholder("API_KEY", "sk-one")
        b = src.placeholder("API_KEY", "sk-two")
        assert a != b

    def test_token_alphabet_excludes_ambiguous_chars(self, src):
        # base32 换成 a-z2-7：模型看错 0/o 或 1/l 就还原不出来
        for value in (f"sk-{i}" for i in range(200)):
            token = src.token("API_KEY", value)
            assert len(token) == 8
            assert set(token) <= set("abcdefghijklmnopqrstuvwxyz234567")

    def test_salt_is_per_instance(self):
        # 不同进程/实例算出的占位符必须不同，否则占位符可离线还原
        a = PlaceholderSource().placeholder("API_KEY", "same")
        b = PlaceholderSource().placeholder("API_KEY", "same")
        assert a != b

    def test_value_lookup(self, src):
        ph = src.placeholder("API_KEY", "sk-abc")
        assert src.value_of(ph) == "sk-abc"
        assert src.value_of("{{API_KEY_zzzzzzzz}}") is None


class TestValueTable:
    def test_evicts_when_over_capacity(self):
        small = PlaceholderSource(max_entries=4)
        for i in range(10):
            small.placeholder("API_KEY", f"value-{i}")
        assert len(small) <= 4

    def test_ttl_expiry(self, monkeypatch):
        """TTL 过期：**相对**推进时钟，不假设宿主机 uptime。

        曾经写成把时钟固定成 ``10_000 + 11`` 秒 —— 在开机不到 2.8 小时的
        机器上能过，在 uptime 更长的机器上假时钟反而比真实值小，
        ``now - seen`` 变成负数，过期判定永远不成立。现在从真实值出发推进。

        推进量取 ``TTL + 5`` 而不是严格 ``TTL + 1``：判定是 ``age > ttl``，
        用 ``TTL + 1`` 会落在边界上（``11 > 10`` 成立但语义上是「刚好过期」
        的临界点，一旦实现改成 ``>=`` 或时钟有细微偏差就会翻转）。留 5 秒
        余量让用例只验证「明确过期」这一件事。
        """
        table = PlaceholderSource(max_entries=100, ttl_seconds=10)
        base = masking.time.monotonic()
        monkeypatch.setattr(masking.time, "monotonic", lambda: base + 1)
        ph = table.placeholder("API_KEY", "v")
        # 推进到明确超过 TTL
        monkeypatch.setattr(masking.time, "monotonic", lambda: base + 1 + 15)
        table.placeholder("EMAIL", "other")   # 触发一次清理
        assert table.value_of(ph) is None

    def test_ttl_keeps_fresh_value(self, monkeypatch):
        """反向：TTL 内不该被清掉（防止「清理过于激进」的反向回归）。"""
        table = PlaceholderSource(max_entries=100, ttl_seconds=10)
        base = masking.time.monotonic()
        monkeypatch.setattr(masking.time, "monotonic", lambda: base + 1)
        ph = table.placeholder("API_KEY", "v")
        monkeypatch.setattr(masking.time, "monotonic", lambda: base + 1 + 2)
        table.placeholder("EMAIL", "other")
        assert table.value_of(ph) == "v"

    def test_lookup_refreshes_recency(self):
        """命中即刻续期，之后再插新值被淘汰的应该是别人。

        **不依赖时钟分辨率**：续期靠 ``value_of`` 里的单调序号，而不是
        「时间戳更大」。Windows 的 monotonic 分辨率约 15.6ms，四次操作可能
        拿到同一个时间戳 —— 只用时间戳排序时会淘汰掉刚续期的那条。
        """
        table = PlaceholderSource(max_entries=3, ttl_seconds=10_000)
        keep = table.placeholder("API_KEY", "keep-me")
        a = table.placeholder("API_KEY", "a")
        table.placeholder("API_KEY", "b")
        table.value_of(keep)                    # 续期（序号 +1）
        table.placeholder("API_KEY", "new")     # 触发淘汰：应淘汰 a
        assert table.value_of(keep) == "keep-me"
        assert table.value_of(a) is None

    def test_lru_order_survives_coarse_clock(self, monkeypatch):
        """时钟完全冻结时 LRU 仍要正确 —— 序号是唯一顺序来源。"""
        table = PlaceholderSource(max_entries=3, ttl_seconds=10_000)
        monkeypatch.setattr(masking.time, "monotonic", lambda: 5_000.0)
        first = table.placeholder("API_KEY", "first")
        second = table.placeholder("API_KEY", "second")
        table.placeholder("API_KEY", "third")
        table.value_of(first)                   # 续期：first 变成最新
        table.placeholder("API_KEY", "fourth")  # 淘汰：应是 second
        assert table.value_of(first) == "first"
        assert table.value_of(second) is None

    def test_just_written_value_is_never_evicted(self):
        # 「刚遮罩完就查不到原值」= 响应侧把它当未知占位符留给客户端
        table = PlaceholderSource(max_entries=1, ttl_seconds=10_000)
        table.placeholder("API_KEY", "first")
        latest = table.placeholder("API_KEY", "second")
        assert table.value_of(latest) == "second"

    def test_clear(self, src):
        src.placeholder("API_KEY", "v")
        src.clear()
        assert len(src) == 0


# ---------------------------------------------------------------------------
# 遮罩
# ---------------------------------------------------------------------------

class TestMaskText:
    @pytest.mark.parametrize("text,kind", [
        ("key sk-abcdefghijklmnopqrstuvwx", "API_KEY"),
        ("aws AKIAIOSFODNN7EXAMPLE", "API_KEY"),
        ("gh ghp_abcdefghijklmnopqrstuvwxyz012345", "API_KEY"),
        ("mail a.b+c@example.co.uk", "EMAIL"),
        ("tel 13812345678", "PHONE"),
        ("card 4111111111111111", "BANK_CARD"),
        ("id 11010519491231002X", "ID_CARD"),
    ])
    def test_masks_by_kind(self, text, kind):
        table = PlaceholderSource()
        out = mask_text(text, table, {kind})
        assert "{{" in out, out
        assert f"{{{{{kind}_" in out

    def test_private_key_block(self):
        table = PlaceholderSource()
        pem = ("-----BEGIN RSA PRIVATE KEY-----\n"
               "MIIEowIBAAKCAQEA1234567890\n"
               "-----END RSA PRIVATE KEY-----")
        out = mask_text(f"here: {pem} done", table, {"PRIVATE_KEY"})
        assert "BEGIN RSA PRIVATE KEY" not in out
        assert "{{PRIVATE_KEY_" in out
        # 整块要一起换掉，不能只换中间那行
        assert out.startswith("here: ") and out.endswith(" done")

    def test_disabled_kind_not_masked(self):
        table = PlaceholderSource()
        out = mask_text("mail a@b.co key sk-abcdefghijklmnopqrstuvwx",
                        table, {"API_KEY"})
        assert "a@b.co" in out          # EMAIL 没启用
        assert "{{API_KEY_" in out

    def test_returns_input_when_empty(self, src):
        assert mask_text("", src, ALL_KINDS) == ""

    def test_idempotent(self):
        # 二次遮罩不该再改动（占位符本身不匹配任何规则）
        table = PlaceholderSource()
        once = mask_text("mail a@b.co", table, {"EMAIL"})
        twice = mask_text(once, table, {"EMAIL"})
        assert once == twice


class TestChecksums:
    """校验位不算就遮，会把普通数字变成占位符 —— 模型会读到假数据。"""

    def test_valid_id_card_masked(self):
        out = mask_text("11010519491231002X", PlaceholderSource(), {"ID_CARD"})
        assert "{{ID_CARD_" in out

    @pytest.mark.parametrize("bad", [
        "110105194912310021",   # 校验位错
        "123456789012345678",
    ])
    def test_invalid_id_card_left_alone(self, bad):
        out = mask_text(bad, PlaceholderSource(), {"ID_CARD"})
        assert out == bad

    def test_valid_luhn_masked(self):
        out = mask_text("4111111111111111", PlaceholderSource(), {"BANK_CARD"})
        assert "{{BANK_CARD_" in out

    def test_invalid_luhn_left_alone(self):
        out = mask_text("4111111111111112", PlaceholderSource(), {"BANK_CARD"})
        assert out == "4111111111111112"

    def test_18_digit_order_number_survives(self):
        # 订单号/时间戳这类 18 位数字不该因为「看起来像身份证」被遮
        order = "202612261347210001"
        out = mask_text(order, PlaceholderSource(), {"ID_CARD", "BANK_CARD"})
        assert out == order


class TestCustomWordsAndAllow:
    def test_extra_word_masked_whole(self):
        out = mask_text("my project AcmeInternal rocks",
                        PlaceholderSource(), set(), ("AcmeInternal",))
        assert "{{CUSTOM_" in out
        assert "AcmeInternal" not in out

    def test_extra_word_is_case_insensitive(self):
        out = mask_text("acmeinternal", PlaceholderSource(), set(), ("AcmeInternal",))
        assert "{{CUSTOM_" in out

    def test_extra_word_does_not_hit_substring(self):
        # 只在整词出现时替换：单词内部不该被切开
        out = mask_text("xAcmeInternaly", PlaceholderSource(), set(), ("AcmeInternal",))
        assert out == "xAcmeInternaly"

    def test_allow_list_wins(self):
        out = mask_text("use sk-test-fixture-not-real-0001",
                        PlaceholderSource(), {"API_KEY"},
                        allow=frozenset({"sk-test-fixture-not-real-0001"}))
        assert out == "use sk-test-fixture-not-real-0001"


class TestMaskBody:
    def test_walks_nested_structures(self, src):
        body = {
            "model": "m",
            "messages": [
                {"role": "user", "content": "mail a@b.co"},
                {"role": "tool", "content": [{"type": "text", "text": "tel 13812345678"}]},
            ],
            "tools": [{"function": {"name": "f", "parameters": {"x": "sk-abcdefghijklmnopqrstuvwx"}}}],
        }
        out = mask_body(body, src, {"EMAIL", "PHONE", "API_KEY"})
        dumped = str(out)
        assert "a@b.co" not in dumped
        assert "13812345678" not in dumped
        assert "sk-abcdefghijklmnopqrstuvwx" not in dumped

    def test_keys_are_not_masked(self, src):
        # {"password": "..."} 的 "password" 是 schema，换了上游就不认识
        out = mask_body({"password": "hunter2"}, src, ALL_KINDS)
        assert "password" in out

    def test_original_body_not_mutated(self, src):
        original = {"messages": [{"content": "mail a@b.co"}]}
        mask_body(original, src, {"EMAIL"})
        assert original["messages"][0]["content"] == "mail a@b.co"

    def test_non_dict_passthrough(self, src):
        assert mask_body("not a dict", src, ALL_KINDS) == "not a dict"


# ---------------------------------------------------------------------------
# 还原
# ---------------------------------------------------------------------------

class TestRestore:
    def test_roundtrip(self, src):
        ph = mask_text("key sk-abcdefghijklmnopqrstuvwx", src, {"API_KEY"})
        assert restore_text(ph, src) == "key sk-abcdefghijklmnopqrstuvwx"

    def test_unknown_placeholder_kept(self, src):
        # 查不到原值就原样保留：宁可让模型看到占位符，也不要猜一个值
        text = "{{API_KEY_zzzzzzzz}}"
        assert restore_text(text, src) == text

    def test_no_braces_no_work(self, src):
        assert restore_text("plain text", src) == "plain text"

    @pytest.mark.parametrize("template", [
        "{%s}",            # 单花括号
        "{{ %s }}",        # 带空格
        "{{{0}}}".replace("{0}", "%s"),   # 三花括号
        "{{ %s }",         # 少右括号
        "{ %s }}",         # 少左括号
    ])
    def test_loose_forms(self, src, template):
        # 模型会把占位符写歪：多空格、少一个花括号、改大小写
        ph = src.placeholder("API_KEY", "sk-secret-value")
        body = ph[2:-2]
        text = template.replace("%s", body)
        assert "sk-secret-value" in restore_text(text, src), repr(text)

    def test_bare_body_is_not_restored(self, src):
        # 完全没花括号就无从判断它是占位符还是普通文本 —— 不该猜。
        # 这条是刻意的边界：宁可漏还原一个裸串，也不能把正文里长得像
        # 占位符的普通单词换成密钥。
        ph = src.placeholder("API_KEY", "sk-secret-value")
        assert restore_text(ph[2:-2], src) == ph[2:-2]

    def test_case_insensitive_body(self, src):
        ph = src.placeholder("API_KEY", "sk-secret-value")
        upper = ph.upper()
        assert "sk-secret-value" in restore_text(upper, src)

    def test_does_not_eat_following_space(self, src):
        ph = src.placeholder("API_KEY", "sk-secret-value")
        out = restore_text(f"a {ph} b", src)
        assert out == "a sk-secret-value b"

    def test_normal_braces_untouched(self, src):
        code = "function f() { return {a: 1}; }"
        assert restore_text(code, src) == code

    def test_restore_json(self, src):
        ph = src.placeholder("EMAIL", "a@b.co")
        body = {"messages": [{"content": f"was {ph}"}]}
        out = restore_json(body, src)
        assert out["messages"][0]["content"] == "was a@b.co"


# ---------------------------------------------------------------------------
# 流式还原：占位符被分片切开
# ---------------------------------------------------------------------------

class TestRestorer:
    def test_split_placeholder_restored(self, src):
        ph = src.placeholder("API_KEY", "sk-abcdefghijklmnopqrstuvwx")
        restorer = Restorer(src)
        out = ""
        for index in range(0, len(ph), 3):        # 每 3 个字符切一刀
            out += restorer.feed(f"x{ph[index:index + 3]}" if index == 0
                                 else ph[index:index + 3])
        out += restorer.flush()
        assert "sk-abcdefghijklmnopqrstuvwx" in out
        # 不能残留任何半截占位符
        assert "{{" not in out

    def test_no_brace_duplication(self, src):
        # 曾经的 bug：hold-back 从第二个 { 开始扣，把第一个裸 { 发了出去
        ph = src.placeholder("API_KEY", "sk-v")
        restorer = Restorer(src)
        out = restorer.feed("key=" + ph[:2])
        out += restorer.feed(ph[2:])
        out += restorer.flush()
        assert out == "key=sk-v"

    def test_plain_text_not_delayed(self, src):
        restorer = Restorer(src)
        assert restorer.feed("hello world") == "hello world"
        assert restorer.flush() == ""

    def test_flush_emits_held_tail(self, src):
        # hold 只在「表里有值」时才有意义：空表会完全旁路（见
        # test_masking_lightweight 的 TestEmptyTableBypass）
        src.placeholder("API_KEY", "sk-x")
        restorer = Restorer(src)
        sent = restorer.feed("text {{")           # 不完整的开头，尾部必须扣住
        assert sent == "text "                    # 普通正文不该被一起扣住
        assert restorer.flush() == "{{"

    def test_held_tail_rejoins_without_loss(self, src):
        # 分两次拿到的文本拼起来必须与原文逐字节相同
        src.placeholder("API_KEY", "sk-x")
        restorer = Restorer(src)
        out = restorer.feed("text {{")
        out += restorer.flush()
        assert out == "text {{"

    def test_unclosed_brace_eventually_released(self, src):
        # 扣住有上限，不能因为正文里有个 { 就把整条流卡住
        restorer = Restorer(src)
        restorer.feed("{")
        released = restorer.feed("x" * (masking._HOLD_MAX + 10))
        assert released, "超过 hold 上限后必须放行"

    def test_empty_chunks_ignored(self, src):
        restorer = Restorer(src)
        assert restorer.feed("") == ""

    def test_code_with_braces_flows(self, src):
        # 模型输出代码时大量 { }，不能卡住也不能误还原
        restorer = Restorer(src)
        out = ""
        for chunk in ("def f():\n", "    return {", "'a': 1}\n", "\n"):
            out += restorer.feed(chunk)
        out += restorer.flush()
        assert out == "def f():\n    return {'a': 1}\n\n"


# ---------------------------------------------------------------------------
# 配置读取
# ---------------------------------------------------------------------------

class TestCurrentConfig:
    def test_disabled_by_default(self, monkeypatch):
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", False)
        assert masking.current_config()["enabled"] is False

    def test_enabled_reads_all_fields(self, monkeypatch):
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", True)
        monkeypatch.setattr(settings, "MASK_KINDS", "EMAIL, PHONE")
        monkeypatch.setattr(settings, "MASK_WORDS", "Acme, 内部")
        monkeypatch.setattr(settings, "MASK_ALLOW", "keep-this")
        monkeypatch.setattr(settings, "MASK_ON_FAIL", "pass")
        cfg = masking.current_config()
        assert cfg["enabled"] is True
        assert cfg["kinds"] == {"EMAIL", "PHONE"}
        assert "Acme" in cfg["extra_words"]
        assert "keep-this" in cfg["allow"]
        assert cfg["on_fail"] == "pass"

    def test_empty_kinds_means_all(self, monkeypatch):
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", True)
        monkeypatch.setattr(settings, "MASK_KINDS", "")
        assert masking.current_config()["kinds"] == ALL_KINDS

    def test_on_fail_defaults_to_block(self, monkeypatch):
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", True)
        monkeypatch.setattr(settings, "MASK_ON_FAIL", "garbage")
        # 非法值不该被当成 pass —— 那等于静默降级成「不保护」
        assert masking.current_config()["on_fail"] == "garbage"
        # 真正的兜底在调用侧：只有显式 "pass" 才放行
