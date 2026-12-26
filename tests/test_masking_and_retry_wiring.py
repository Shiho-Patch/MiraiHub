"""脱敏与重试规则在网关路由里的接线验证。

测的是**接线**而不是算法（算法在 test_masking.py / test_retry_rules_and_cap.py）：

* 默认关闭时必须逐字节透传 —— 这是「装上代码但不配置 = 零行为变化」的契约；
* 遮罩失败时 503 + ``masking_failed``，而不是 500；
* 响应侧 ``_restoring`` 必须 flush 扣住的尾部（漏了就是流末尾少一截）。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from admin.routers import proxy


# ---------------------------------------------------------------------------
# _restoring：响应侧出口
# ---------------------------------------------------------------------------

def _collect(source):
    async def run():
        return [chunk async for chunk in source]
    return asyncio.run(run())


class TestRestoring:
    def test_disabled_passes_through_unchanged(self, monkeypatch):
        # 默认关闭时连 Restorer 都不该建：零开销、零改写
        monkeypatch.setattr(proxy._masking, "current_config",
                            lambda: {"enabled": False})

        async def source():
            for chunk in ("a", "b", "c"):
                yield chunk

        assert _collect(proxy._restoring(source())) == ["a", "b", "c"]

    def test_enabled_restores_placeholder(self, monkeypatch):
        from admin.networking.masking import PlaceholderSource

        table = PlaceholderSource()
        ph = table.placeholder("API_KEY", "sk-real-secret")
        monkeypatch.setattr(proxy._masking, "current_config",
                            lambda: {"enabled": True})
        monkeypatch.setattr(proxy._masking, "current_source", lambda: table)

        async def source():
            yield f"key={ph} done"

        out = "".join(_collect(proxy._restoring(source())))
        assert out == "key=sk-real-secret done"

    def test_flushes_held_tail(self, monkeypatch):
        from admin.networking.masking import PlaceholderSource

        table = PlaceholderSource()
        ph = table.placeholder("API_KEY", "sk-real-secret")
        monkeypatch.setattr(proxy._masking, "current_config",
                            lambda: {"enabled": True})
        monkeypatch.setattr(proxy._masking, "current_source", lambda: table)

        async def source():
            # 占位符被切在两个 chunk 之间
            yield f"key={ph[:6]}"
            yield ph[6:]

        out = "".join(_collect(proxy._restoring(source())))
        assert out == "key=sk-real-secret"
        assert "{{" not in out

    def test_unresolvable_placeholder_survives(self, monkeypatch):
        # 查不到原值时保留原样：宁可让模型看到占位符，也不要猜一个值
        monkeypatch.setattr(proxy._masking, "current_config",
                            lambda: {"enabled": True})
        monkeypatch.setattr(proxy._masking, "current_source",
                            lambda: proxy._masking.PlaceholderSource())

        async def source():
            yield "{{API_KEY_zzzzzzzz}}"

        out = "".join(_collect(proxy._restoring(source())))
        assert out == "{{API_KEY_zzzzzzzz}}"

    def test_bytes_chunks_decoded(self, monkeypatch):
        monkeypatch.setattr(proxy._masking, "current_config",
                            lambda: {"enabled": False})

        async def source():
            yield b"hello"
            yield "world"

        out = _collect(proxy._restoring(source()))
        # 关闭时原样返回，不碰类型
        assert out == [b"hello", "world"]

    def test_empty_chunks_skipped_when_enabled(self, monkeypatch):
        from admin.networking.masking import PlaceholderSource

        table = PlaceholderSource()
        monkeypatch.setattr(proxy._masking, "current_config",
                            lambda: {"enabled": True})
        monkeypatch.setattr(proxy._masking, "current_source", lambda: table)

        async def source():
            yield ""
            yield "text"
            yield ""

        out = _collect(proxy._restoring(source()))
        assert out == ["text"]


# ---------------------------------------------------------------------------
# _mask_body_or_error：请求侧拦截
# ---------------------------------------------------------------------------

class _Boom:
    """遮罩内部爆炸的桩。"""

    def __init__(self, on_fail):
        self._on_fail = on_fail

    def current_config(self):
        return {"enabled": True, "kinds": {"EMAIL"}, "extra_words": (),
                "allow": frozenset(), "on_fail": self._on_fail}

    def mask_body(self, *args, **kwargs):
        raise RuntimeError("synthetic masking failure")

    def current_source(self):
        raise AssertionError("失败时不该访问值表")


class TestMaskBodyOrError:
    def test_block_returns_503(self, monkeypatch):
        monkeypatch.setattr(proxy, "_masking", _Boom("block"))
        monkeypatch.setattr(proxy, "_MASKING_AVAILABLE", True)
        body, err = proxy._mask_body_or_error({"messages": []})
        assert body is None
        assert err.status_code == 503
        payload = json.loads(err.body)
        assert payload["error"]["code"] == "masking_failed"
        # 必须告诉客户端「别拿这个 503 反复重试」
        assert err.headers["X-Should-Retry"] == "false"

    def test_block_anthropic_includes_type(self, monkeypatch):
        monkeypatch.setattr(proxy, "_masking", _Boom("block"))
        monkeypatch.setattr(proxy, "_MASKING_AVAILABLE", True)
        _, err = proxy._mask_body_or_error({"messages": []}, anthropic=True)
        assert json.loads(err.body)["type"] == "error"

    def test_pass_returns_original_body(self, monkeypatch):
        monkeypatch.setattr(proxy, "_masking", _Boom("pass"))
        monkeypatch.setattr(proxy, "_MASKING_AVAILABLE", True)
        original = {"messages": [{"role": "user", "content": "x"}]}
        body, err = proxy._mask_body_or_error(original)
        assert err is None
        assert body == original

    def test_disabled_returns_body_untouched(self, monkeypatch):
        class Off(_Boom):
            def current_config(self):
                return {"enabled": False}
        monkeypatch.setattr(proxy, "_masking", Off("block"))
        monkeypatch.setattr(proxy, "_MASKING_AVAILABLE", True)
        original = {"messages": []}
        body, err = proxy._mask_body_or_error(original)
        assert err is None and body is original

    def test_module_missing_degrades_silently(self, monkeypatch):
        monkeypatch.setattr(proxy, "_MASKING_AVAILABLE", False)
        original = {"messages": []}
        body, err = proxy._mask_body_or_error(original)
        assert err is None and body is original


# ---------------------------------------------------------------------------
# 用户重试规则在 _stream 里的语义
# ---------------------------------------------------------------------------

class TestRetryRuleSemantics:
    """`rules` 在 _stream 里的两个判定点。

    不跑完整 `_stream`（它要数据库与上游），只验证「取到的规则确实按配置
    生效」—— 真正的接线位置由源码断言保证。
    """

    def test_default_rules_never_intervene(self, monkeypatch):
        from admin.networking import retry_rules
        from admin.config import settings
        monkeypatch.setattr(settings, "RETRY_COUNT", -1)
        monkeypatch.setattr(settings, "RETRY_CODES", "")
        monkeypatch.setattr(settings, "RETRY_PASS_CODES", "")
        rules = retry_rules.current()
        for status in (401, 403, 429, 500, 502, 503):
            assert not rules.passes(status)
            assert not rules.left_out(status)

    def test_pass_codes_stop_switching(self, monkeypatch):
        from admin.networking import retry_rules
        from admin.config import settings
        monkeypatch.setattr(settings, "RETRY_PASS_CODES", "401")
        rules = retry_rules.current()
        assert rules.passes(401)
        assert not rules.passes(429)

    def test_retry_list_restricts_in_place(self, monkeypatch):
        from admin.networking import retry_rules
        from admin.config import settings
        monkeypatch.setattr(settings, "RETRY_CODES", "429,500-599")
        rules = retry_rules.current()
        assert not rules.left_out(503)
        assert rules.left_out(404)

    def test_stream_reads_rules_once_outside_loop(self):
        """`rules = ...` 必须在轮转循环外读 —— 循环内读会让配置变更多次生效。"""
        import inspect
        source = inspect.getsource(proxy.chat_completions)
        lines = source.splitlines()
        rule_line = next(i for i, line in enumerate(lines)
                         if "_retry_rules.current()" in line)
        # `while retry_budget.available()` 在 `_stream` 内部，位置必须在 rule_line 之后
        loop_line = next(i for i, line in enumerate(lines)
                         if "while retry_budget.available()" in line)
        assert rule_line < loop_line