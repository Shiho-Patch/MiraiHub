"""脱敏实现的内存与性能边界（轻量化回归）。

这些用例锁的是「能跑通但会悄悄吃内存/拖慢请求」的那类问题 —— 它们不会
报错，只会让服务在跑一段时间后 OOM 或变慢，靠日志看不出来。

阈值都留了很大余量（真实值比阈值好一个数量级），因为 CI 机器性能不稳定，
但**数量级**的退化会被抓住（例如「值表没有字节上限」会让内存差 2 倍以上）。
"""
from __future__ import annotations

import gc
import time
import tracemalloc

import pytest

from admin.networking import masking
from admin.networking.masking import (
    DEFAULT_RULES,
    PlaceholderSource,
    Restorer,
    mask_body,
    mask_text,
    restore_text,
)

ALL_KINDS = {rule.kind for rule in DEFAULT_RULES}

_PEM = ("-----BEGIN RSA PRIVATE KEY-----\n"
        + "A" * 1600
        + "\n-----END RSA PRIVATE KEY-----")


def _traced(fn):
    """跑一个函数并返回 (返回値, 额外分配字节数)。"""
    gc.collect()
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    result = fn()
    current = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    return result, current - base


# ---------------------------------------------------------------------------
# 值表内存：双上限
# ---------------------------------------------------------------------------

class TestValueTableMemory:
    def test_byte_cap_bounds_long_values(self):
        """只限条数时，长私钥能把表撑爆 —— 必须有字节上限。

        真实场景：一个含 2KB 私钥的会话，每轮重发都插一条新值（内容略有
        不同），4096 条 × 1.6KB ≈ 7.4MB 常驻。加字节上限后稳定在 4MB。
        """
        table = PlaceholderSource(max_entries=4096, max_bytes=4 << 20)
        for index in range(3000):
            table.placeholder("PRIVATE_KEY", _PEM + str(index))
        assert table.byte_size() <= 4 << 20
        assert len(table) < 4096, "字节上限应先于条数上限触发"

    def test_byte_cap_is_configurable(self):
        table = PlaceholderSource(max_entries=1000, max_bytes=8 << 10)
        for index in range(200):
            table.placeholder("PRIVATE_KEY", _PEM + str(index))
        assert table.byte_size() <= 8 << 10

    def test_entry_cap_still_works_for_short_values(self):
        # 短值场景下条数上限才是约束
        table = PlaceholderSource(max_entries=10, max_bytes=1 << 20)
        for index in range(100):
            table.placeholder("API_KEY", f"sk-{index}")
        assert len(table) <= 10

    def test_byte_count_tracks_deletions(self):
        table = PlaceholderSource(max_entries=2, max_bytes=1 << 20)
        for index in range(10):
            table.placeholder("API_KEY", "x" * 100)
        # 每次淘汰都要把字节数减回去，否则计数只增不减
        assert table.byte_size() <= 200 + 100

    def test_same_value_counted_once(self):
        table = PlaceholderSource(max_bytes=1 << 20)
        for _ in range(500):
            table.placeholder("API_KEY", "sk-identical-value")
        assert len(table) == 1
        assert table.byte_size() == len("sk-identical-value")

    def test_clear_resets_byte_count(self):
        table = PlaceholderSource()
        table.placeholder("API_KEY", "sk-abc")
        table.clear()
        assert table.byte_size() == 0 and len(table) == 0

    def test_typical_load_is_small(self):
        """常规负载（4000 个短 key）应停留在 1MB 量级。"""
        table = PlaceholderSource()
        _, used = _traced(lambda: [
            table.placeholder("API_KEY", f"sk-{i:04d}" + "x" * 28)
            for i in range(2000)])
        assert used < 2 << 20, f"2000 条短值用了 {used / 1024 / 1024:.2f} MB"


# ---------------------------------------------------------------------------
# 结构共享：无命中不复制
# ---------------------------------------------------------------------------

class TestStructuralSharing:
    def test_untouched_body_returns_same_object(self):
        """Agent 每轮重发整段历史，无命中时必须零拷贝。"""
        body = {"model": "m", "messages": [
            {"role": "user", "content": f"普通对话 {i} " * 20} for i in range(200)]}
        table = PlaceholderSource()
        out = mask_body(body, table, ALL_KINDS)
        assert out is body
        assert out["messages"] is body["messages"]

    def test_no_copy_when_nothing_masked_memory(self):
        body = {"model": "m", "messages": [
            {"role": "user", "content": "普通内容 " * 50} for _ in range(300)]}
        table = PlaceholderSource()
        _, used = _traced(lambda: mask_body(body, table, ALL_KINDS))
        assert used < 64 << 10, f"无命中却分配了 {used} 字节"

    def test_only_touched_branch_rebuilt(self):
        body = {"model": "m", "messages": [
            {"role": "user", "content": f"普通 {i}"} for i in range(100)]}
        body["messages"][50]["content"] = "sk-abcdefghijklmnopqrstuvwx"
        table = PlaceholderSource()
        out = mask_body(body, table, {"API_KEY"})
        assert out is not body
        assert out["messages"][0] is body["messages"][0]      # 未命中：共享
        assert out["messages"][50] is not body["messages"][50]  # 命中：重建

    def test_original_never_mutated(self):
        body = {"messages": [{"content": "mail a@b.co"}]}
        mask_body(body, PlaceholderSource(), {"EMAIL"})
        assert body["messages"][0]["content"] == "mail a@b.co"

    def test_keys_never_masked(self):
        # {"password": "..."} 的键名是 schema，换了上游就不认识
        out = mask_body({"password": "hunter2"}, PlaceholderSource(), ALL_KINDS)
        assert "password" in out


# ---------------------------------------------------------------------------
# 热路径开销
# ---------------------------------------------------------------------------

class TestHotPathCost:
    def test_config_parse_is_cached(self, monkeypatch):
        """同一份配置重复读不该反复解析（6.2µs -> 0.6µs）。"""
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", True)
        monkeypatch.setattr(settings, "MASK_KINDS", "EMAIL,PHONE,API_KEY")
        monkeypatch.setattr(settings, "MASK_WORDS", "Acme,Internal")
        monkeypatch.setattr(settings, "MASK_ALLOW", "keep-1,keep-2")
        masking.reset_config_cache()

        masking.current_config()          # 首次：解析
        first = masking.current_config()
        second = masking.current_config()
        # 缓存命中要返回同一个对象（不是「相等的新对象」）
        assert first is second

    def test_config_change_takes_effect_immediately(self, monkeypatch):
        """面板保存后必须立即生效 —— 缓存不能把变更挡住。"""
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", True)
        monkeypatch.setattr(settings, "MASK_KINDS", "EMAIL")
        masking.reset_config_cache()
        assert masking.current_config()["kinds"] == {"EMAIL"}

        monkeypatch.setattr(settings, "MASK_KINDS", "PHONE")
        assert masking.current_config()["kinds"] == {"PHONE"}

    def test_disabled_returns_shared_singleton(self, monkeypatch):
        """关闭态是绝大多数部署的状态，不该每次新建 dict。"""
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", False)
        assert masking.current_config() is masking.current_config()
        assert masking.current_config()["enabled"] is False

    def test_config_read_is_microseconds(self, monkeypatch):
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", True)
        monkeypatch.setattr(settings, "MASK_KINDS", "EMAIL,PHONE,API_KEY,JWT")
        masking.reset_config_cache()
        masking.current_config()
        start = time.perf_counter()
        for _ in range(5000):
            masking.current_config()
        per_call = (time.perf_counter() - start) / 5000
        assert per_call < 20e-6, f"每次 {per_call * 1e6:.1f}us，缓存失效了"

    def test_restore_short_circuits_without_placeholder(self):
        """响应侧绝大多数文本没有占位符，必须快速返回。"""
        table = PlaceholderSource()
        plain = "普通中文内容，没有任何占位符。" * 2000
        start = time.perf_counter()
        for _ in range(100):
            restore_text(plain, table)
        per_call = (time.perf_counter() - start) / 100
        assert per_call < 0.002, f"每次 {per_call * 1000:.2f}ms"

    def test_restorer_per_chunk_cost_is_low(self):
        """SSE 每 chunk 都要过一遍 Restorer。"""
        table = PlaceholderSource()
        restorer = Restorer(table)
        start = time.perf_counter()
        for _ in range(1000):
            restorer.feed("delta content here ")
        restorer.flush()
        per_chunk = (time.perf_counter() - start) / 1000
        assert per_chunk < 100e-6, f"每 chunk {per_chunk * 1e6:.0f}us"

    def test_large_text_throughput(self):
        """100KB 正文（Agent 常见的历史长度）应远低于 100ms。"""
        table = PlaceholderSource()
        text = "这是一段普通的对话内容，没有任何敏感信息。" * 1200
        start = time.perf_counter()
        mask_text(text, table, ALL_KINDS)
        elapsed = time.perf_counter() - start
        assert elapsed < 0.1, f"100KB 用了 {elapsed * 1000:.1f}ms"


# ---------------------------------------------------------------------------
# 设计约束：为什么不是单次扫描
# ---------------------------------------------------------------------------

class TestRuleStrategyDocumented:
    def test_rules_are_separate_patterns(self):
        """每条规则必须是独立 pattern。

        **不要**把它们合并成一个 ``(?P<A>..)|(?P<B>..)`` 交替正则 ——
        实测所有场景都慢 1.4~3.7 倍（CPython 的 re 在交替+命名分组下为每个
        候选建 match 对象，而独立编译的正则走 C 层快速路径）。
        具体数字见 ``_mask_string`` 的 docstring。
        """
        for rule in DEFAULT_RULES:
            assert isinstance(rule.pattern, type(masking.re.compile("")))
            # 分组名只用于占位符 kind，不该出现「把多条规则塞进一个 pattern」
            assert "|" not in rule.pattern.pattern or rule.kind == "API_KEY", (
                f"{rule.kind} 内部用了 | —— 若是为了合并规则请先读 docstring")


# ---------------------------------------------------------------------------
# Restorer 的缓冲上限
# ---------------------------------------------------------------------------

class TestRestorerMemory:
    def test_held_buffer_is_bounded(self):
        """扣住的尾部必须有上限，否则一个恶意的未闭合 ``{`` 能攒住整条流。"""
        table = PlaceholderSource()
        table.placeholder("API_KEY", "sk-x")      # 非空表才会走 hold 逻辑
        restorer = Restorer(table)
        restorer.feed("{")
        total_released = 0
        for _ in range(20):
            total_released += len(restorer.feed("x" * 100))
        # 超过 hold 上限后必须持续放行，不能只进不出
        assert total_released > 1000
        assert len(restorer._held) <= masking._HOLD_MAX + 200

    def test_flush_clears_buffer(self):
        table = PlaceholderSource()
        table.placeholder("API_KEY", "sk-x")
        restorer = Restorer(table)
        restorer.feed("{{API")
        restorer.flush()
        assert restorer._held == ""


# ---------------------------------------------------------------------------
# 空表必须完全旁路（作者 review 指出的阻塞项）
# ---------------------------------------------------------------------------

class TestEmptyTableBypass:
    """值表为空时不可能有占位符可还原，**一个字节都不该扣住**。

    这里是曾经的真回归：``Restorer`` 无条件做 hold 判定，导致任何以 ``{``
    开头、整段短于 ``_HOLD_MAX`` 的输出在流式模式下被缓冲到流结束。
    JSON、代码块、结构化输出全中 —— 最终字节一致，但**流式节奏变了**，
    客户端从「逐 token 出字」变成「等到最后一次性拿到」。
    """

    CHUNKS = ['{"name": ', '"mirai"', ', "ok": ', "true", "}"]

    def test_empty_table_streams_every_chunk_immediately(self):
        """作者的复现场景：5 个增量的 JSON 流，每块都必须立刻出去。"""
        restorer = Restorer(PlaceholderSource())
        emitted = []
        for chunk in self.CHUNKS:
            emitted.append(restorer.feed(chunk))
        # 每一块都要原样、立刻返回 —— 而不是空字符串
        assert emitted == self.CHUNKS, f"被扣住了: {emitted}"
        assert restorer.flush() == ""

    def test_short_json_not_buffered(self):
        for payload in ('{"a": 1}',
                        '{"name": "x", "ok": true}',
                        '{"nested": {"deep": [1, 2, 3]}}'):
            restorer = Restorer(PlaceholderSource())
            assert restorer.feed(payload) == payload, payload

    def test_code_block_not_buffered(self):
        chunk = "def f():\n    return {'a': 1}\n"
        restorer = Restorer(PlaceholderSource())
        assert restorer.feed(chunk) == chunk

    def test_flush_does_not_restore_scan_when_empty(self):
        # 表为空时 flush 也不该跑还原正则
        restorer = Restorer(PlaceholderSource())
        assert restorer.flush() == ""

    def test_table_emptied_mid_stream_releases_buffer(self):
        """流中途表被清空（TTL 全过期）时，扣住的东西不能丢。"""
        table = PlaceholderSource()
        table.placeholder("API_KEY", "sk-x")
        restorer = Restorer(table)
        head = restorer.feed('{"na')    # 非空表：尾部可能被扣住
        table.clear()                   # 表空了
        tail = restorer.feed('me": 1}')
        # 拼起来必须完整，不能丢字节
        assert head + tail == '{"name": 1}'

    def test_enabled_with_values_still_holds(self):
        """反向验证：表非空时 hold 逻辑必须**仍然生效**。

        否则上面那些「不扣住」的用例可能只是因为 hold 被彻底删掉了。
        """
        table = PlaceholderSource()
        ph = table.placeholder("API_KEY", "sk-real-secret")
        restorer = Restorer(table)
        # 占位符被切开：前半截必须扣住，不能立刻发出去
        first = restorer.feed("key=" + ph[:6])
        assert first == "key=", f"应该只放行前缀，实际 {first!r}"
        rest = restorer.feed(ph[6:] + " done")
        assert rest == "sk-real-secret done"

    def test_wiring_bypasses_when_mask_disabled(self, monkeypatch):
        """``_restoring`` 在 MASK_ENABLED=0 时逐块透传（端到端）。"""
        import asyncio

        from admin.routers import proxy

        monkeypatch.setattr(proxy._masking, "current_config",
                            lambda: {"enabled": False})

        async def run():
            async def source():
                for chunk in self.CHUNKS:
                    yield chunk
            return [c async for c in proxy._restoring(source())]

        assert asyncio.run(run()) == self.CHUNKS