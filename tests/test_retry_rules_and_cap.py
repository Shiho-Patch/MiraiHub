"""重试规则与出口 Retry-After 截断（移植自 yetone/magpie）。

两个模块都是「纯逻辑 + 默认关闭」：
``admin/networking/retry_rules.py`` 是纯函数，``admin/networking/retry_cap.py``
只在 ``RETRY_AFTER_CAP > 0`` 时挂载。这些用例不碰数据库、不发网络。
"""
from __future__ import annotations

import asyncio
import time

import pytest

from admin.networking import retry_cap, retry_rules
from admin.networking.retry_rules import (
    RETRY_COUNT_MOST,
    CodeSpan,
    RetryRules,
    codes_have,
    in_place_wait,
    over,
    parse_codes,
    validate,
)


# ---------------------------------------------------------------------------
# parse_codes
# ---------------------------------------------------------------------------

class TestParseCodes:
    @pytest.mark.parametrize("text,expected", [
        ("429", [(429, 429)]),
        ("429, 500-599", [(429, 429), (500, 599)]),
        ("500-599;429", [(500, 599), (429, 429)]),
        ("429 500", [(429, 429), (500, 500)]),
        # 全角标点：中文输入法下的默认产物，不认等于让人反复试错
        ("429，500-599", [(429, 429), (500, 599)]),
        ("429、500", [(429, 429), (500, 500)]),
        ("  429 ,  " , [(429, 429)]),
    ])
    def test_accepts_lists_and_ranges(self, text, expected):
        assert [(s.start, s.end) for s in parse_codes(text)] == expected

    def test_empty_is_no_list(self):
        for text in ("", "   ", None):
            assert parse_codes(text) == ()

    @pytest.mark.parametrize("text", [
        "200",          # 不是失败
        "399",          # 不是失败
        "600",          # 超出 HTTP 状态码
        "599-500",      # 区间反了
        "429-",         # 缺右端
        "-429",         # 缺左端
        "四二九",        # 不是数字
        "500-abc",
    ])
    def test_rejects_impossible_codes(self, text):
        with pytest.raises(ValueError, match="400~599"):
            parse_codes(text)

    def test_codes_have(self):
        spans = (CodeSpan(429, 429), CodeSpan(500, 599))
        assert codes_have(spans, 429) and codes_have(spans, 500) and codes_have(spans, 599)
        assert not codes_have(spans, 499) and not codes_have(spans, 600)
        assert not codes_have((), 429)


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------

class TestValidate:
    def test_valid_rules_pass(self):
        assert validate(None, "", "") is None
        assert validate(3, "429,500-599", "401,403") is None
        assert validate(0, None, None) is None
        assert validate(RETRY_COUNT_MOST, "", "") is None

    def test_count_out_of_range(self):
        assert "-1" in validate(-1, "", "")
        assert str(RETRY_COUNT_MOST + 1) in validate(RETRY_COUNT_MOST + 1, "", "")

    def test_bad_code_list_reports_which(self):
        # 面板一次只报一个错即可，但消息要能定位到是哪一项的值有问题
        assert "retry" not in (validate(None, "200", "") or "")
        assert "200" in validate(None, "200", "")
        assert "'abc'" in validate(None, "", "abc")


# ---------------------------------------------------------------------------
# RetryRules：三个判定的语义边界
# ---------------------------------------------------------------------------

class TestRetryRulesSemantics:
    def test_default_has_no_user_say(self):
        rules = RetryRules()
        assert not rules.retry_set
        assert not rules.passes(401)
        assert not rules.left_out(429)      # 没配 = 不干预
        assert not rules.listed(429)
        assert rules.most(3) == 3           # 沿用平台内置

    def test_pass_codes_are_handed_to_client(self):
        rules = RetryRules.from_text(pass_codes="401,403")
        assert rules.passes(401) and rules.passes(403)
        assert not rules.passes(402)
        # pass 同时意味着不原地重试
        assert rules.left_out(401)

    def test_retry_list_restricts_in_place_retry(self):
        rules = RetryRules.from_text(retry="429,500-599")
        assert rules.listed(429) and rules.listed(503)
        assert not rules.left_out(429) and not rules.left_out(503)
        # 不在列表里：不原地重试（但换号仍可发生 —— 那是另一层）
        assert rules.left_out(404)

    def test_pass_wins_over_retry(self):
        # 同时出现在两个列表里时，「交给客户端」优先：rety 是手段，pass 是结论
        rules = RetryRules.from_text(retry="401,429", pass_codes="401")
        assert rules.passes(401)
        assert not rules.listed(401)
        assert rules.listed(429)

    def test_empty_retry_means_unset_not_nothing(self):
        # 区分「没给」(不干预) 与「给了空列表」是不可能的，按 magpie 口径当成没给
        assert not RetryRules.from_text(retry="").retry_set
        assert not RetryRules.from_text(retry="   ").retry_set

    def test_count_none_uses_platform_own(self):
        assert RetryRules.from_text().most(8) == 8
        assert RetryRules.from_text(count=0).most(8) == 0
        assert RetryRules.from_text(count=2).most(8) == 2

    def test_non_4xx_is_never_reported(self):
        # 判定入口只接受 >=400；传 200 不能让规则「意外生效」
        rules = RetryRules.from_text(retry="429", pass_codes="401")
        assert not rules.passes(200)
        assert not rules.left_out(200)
        assert rules.listed(429)


# ---------------------------------------------------------------------------
# over()：平台覆盖全局
# ---------------------------------------------------------------------------

class TestOver:
    def test_blank_platform_keeps_global(self):
        base = RetryRules.from_text(count=2, retry="429", pass_codes="401")
        merged = over(base)
        assert merged == base

    def test_platform_overrides_one_field_only(self):
        base = RetryRules.from_text(count=2, retry="429", pass_codes="401")
        merged = over(base, own_count=0)
        assert merged.count == 0
        # 另外两项必须原样继承 —— 整体替换会逼着把没改的项抄一遍
        assert merged.retry == base.retry and merged.pass_codes == base.pass_codes

    def test_platform_replaces_code_lists(self):
        base = RetryRules.from_text(retry="429", pass_codes="401")
        merged = over(base, own_retry="500-599", own_pass="403")
        assert merged.retry == (CodeSpan(500, 599),)
        assert merged.pass_codes == (CodeSpan(403, 403),)
        assert merged.count is None

    def test_over_revalidates_count(self):
        with pytest.raises(ValueError, match="0~10"):
            over(RetryRules(), own_count=RETRY_COUNT_MOST + 1)

    def test_over_rejects_bad_codes(self):
        with pytest.raises(ValueError, match="400~599"):
            over(RetryRules(), own_retry="200")


# ---------------------------------------------------------------------------
# in_place_wait：指数退避 + Retry-After + 封顶
# ---------------------------------------------------------------------------

class TestInPlaceWait:
    def test_exponential_growth(self):
        waits = [in_place_wait(i, 0.5, 8.0) for i in range(5)]
        assert waits == [0.5, 1.0, 2.0, 4.0, 8.0]

    def test_capped(self):
        # 不封顶的话第 10 次要等到下一次发版
        assert in_place_wait(20, 0.5, 8.0) == 8.0

    def test_retry_after_wins_when_longer(self):
        assert in_place_wait(0, 0.5, 30.0, retry_after_seconds=10.0) == 10.0

    def test_retry_after_shorter_does_not_shrink_our_backoff(self):
        assert in_place_wait(3, 2.0, 60.0, retry_after_seconds=1.0) == 16.0

    def test_gives_up_past_cap(self):
        # 上游说等 2 小时，cap 是 60s：不在这里干等，如实告诉客户端
        assert in_place_wait(0, 1.0, 60.0, retry_after_seconds=7200.0) is None

    def test_negative_again_is_treated_as_first(self):
        assert in_place_wait(-5, 0.5, 8.0) == 0.5


# ---------------------------------------------------------------------------
# cap_headers：Retry-After 的两种形式 + Retry-After-Ms
# ---------------------------------------------------------------------------

def _headers(*pairs):
    return [(k.lower().encode(), v.encode()) for k, v in pairs]


def _get(headers, name):
    # ASGI 头名大小写不敏感（HTTP/2 全是小写，HTTP/1.1 可能是原样大小写）
    wanted = name.lower().encode()
    for key, value in headers:
        if key.lower() == wanted:
            return value.decode()
    return None


class TestCapHeaders:
    def test_caps_seconds(self):
        out, original = retry_cap.cap_headers(_headers(("Retry-After", "7200")), 60)
        assert _get(out, "retry-after") == "60"
        assert original == 7200.0

    def test_short_value_untouched(self):
        headers = _headers(("Retry-After", "5"))
        out, _ = retry_cap.cap_headers(headers, 60)
        assert out is headers          # 没改就返回同一对象，零分配
        assert _get(out, "retry-after") == "5"

    def test_caps_ms_too(self):
        # SDK 会先读 Retry-After-Ms；只截秒数等于没截
        out, original = retry_cap.cap_headers(
            _headers(("Retry-After", "7200"), ("Retry-After-Ms", "7200000")), 60)
        assert _get(out, "retry-after-ms") == "60000"
        assert _get(out, "retry-after") == "60"
        assert original == 7200.0

    def test_ms_alone_is_capped_and_reported(self):
        out, original = retry_cap.cap_headers(
            _headers(("Retry-After-Ms", "300000")), 60)
        assert _get(out, "retry-after-ms") == "60000"
        assert original == 300.0

    def test_http_date_form(self):
        when = time.time() + 7200
        stamp = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(when))
        out, original = retry_cap.cap_headers(
            _headers(("Retry-After", stamp)), 60, now=time.time())
        assert _get(out, "retry-after") == "60"
        assert 7000 < original < 7400

    def test_unparseable_left_alone(self):
        headers = _headers(("Retry-After", "soon"))
        out, original = retry_cap.cap_headers(headers, 60)
        assert out is headers and original is None

    def test_negative_and_zero_are_not_negative(self):
        out, original = retry_cap.cap_headers(_headers(("Retry-After", "-30")), 60)
        assert original == 0.0 and _get(out, "retry-after") == "-30"

    def test_no_headers_no_work(self):
        assert retry_cap.cap_headers([], 60) == ([], None)

    def test_cap_zero_is_disabled(self):
        headers = _headers(("Retry-After", "7200"))
        out, original = retry_cap.cap_headers(headers, 0)
        assert out is headers and original is None

    def test_capped_429_gains_should_not_retry(self):
        # 不告诉客户端「别再重试」的话，它会拿着被截短的时间反复重问
        out, _ = retry_cap.cap_headers(
            _headers(("Retry-After", "7200")), 60, status=429)
        assert _get(out, "x-should-retry") == "false"

    def test_existing_should_not_retry_not_duplicated(self):
        out, _ = retry_cap.cap_headers(
            _headers(("Retry-After", "7200"), ("X-Should-Retry", "false")),
            60, status=429)
        assert [k.lower() for k, _ in out].count(b"x-should-retry") == 1

    @pytest.mark.parametrize("status", [503, 500, 502])
    def test_non_429_capped_does_not_gain_header(self, status):
        # 5xx 截断是对的（客户端该快点回来），但「别重试」是 429 专属语义
        out, _ = retry_cap.cap_headers(
            _headers(("Retry-After", "7200")), 60, status=status)
        assert _get(out, "x-should-retry") is None

    @pytest.mark.parametrize("status", [200, 202, 302])
    def test_success_untouched(self, status):
        headers = _headers(("Retry-After", "7200"))
        out, original = retry_cap.cap_headers(headers, 60, status=status)
        assert out is headers and original is None


# ---------------------------------------------------------------------------
# RetryAfterCapMiddleware：ASGI 层
# ---------------------------------------------------------------------------

def _run(app, scope=None):
    """跑一遍中间件，收集发出的 ASGI 消息。"""
    messages = []

    async def send(message):
        messages.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    asyncio.run(app(scope or {"type": "http", "path": "/v1/chat/completions",
                              "method": "POST"}, receive, send))
    return messages


def _app(status, headers=(), body=b"{}"):
    """合成一个只回固定状态与头的下游应用。"""
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(k.encode(), v.encode()) for k, v in headers]})
        await send({"type": "http.response.body", "body": body})
    return app


class TestMiddleware:
    def test_caps_when_configured(self):
        app = retry_cap.RetryAfterCapMiddleware(
            _app(429, [("Retry-After", "7200")]), cap_seconds=60)
        messages = _run(app)
        start = messages[0]
        assert start["status"] == 429
        assert _get(start["headers"], "retry-after") == "60"
        assert _get(start["headers"], "x-should-retry") == "false"

    def test_disabled_is_transparent(self):
        inner = _app(429, [("Retry-After", "7200")])
        app = retry_cap.RetryAfterCapMiddleware(inner, cap_seconds=0)
        start = _run(app)[0]
        assert _get(start["headers"], "retry-after") == "7200"

    def test_dynamic_reads_runtime_setting(self, monkeypatch):
        # 面板保存后立即生效，不需要重启 —— 所以必须是「每次请求现读」
        calls = []

        def tuning(attr, default=None):
            calls.append(attr)
            return 30

        monkeypatch.setattr("admin.runtime.runtime_settings.tuning", tuning)
        app = retry_cap.RetryAfterCapMiddleware(
            _app(503, [("Retry-After", "3600")]), dynamic=True)
        start = _run(app)[0]
        assert _get(start["headers"], "retry-after") == "30"
        assert calls == ["RETRY_AFTER_CAP"]

    def test_non_http_scope_passes_through(self):
        seen = []

        async def inner(scope, receive, send):
            seen.append(scope["type"])

        app = retry_cap.RetryAfterCapMiddleware(inner, cap_seconds=60)
        _run(app, {"type": "websocket", "path": "/ws"})
        assert seen == ["websocket"]

    def test_body_untouched(self):
        app = retry_cap.RetryAfterCapMiddleware(
            _app(429, [("Retry-After", "7200")], body=b'{"error":"slow down"}'),
            cap_seconds=60)
        messages = _run(app)
        assert messages[1]["body"] == b'{"error":"slow down"}'

    def test_streaming_pieces_are_not_buffered(self):
        # 纯 ASGI 的意义：SSE 分片必须原样逐条发出，不能被攒成一条
        async def inner(scope, receive, send):
            await send({"type": "http.response.start", "status": 200,
                        "headers": []})
            for chunk in (b"data: a\n\n", b"data: b\n\n", b"data: [DONE]\n\n"):
                await send({"type": "http.response.body", "body": chunk,
                            "more_body": True})
            await send({"type": "http.response.body", "body": b"",
                        "more_body": False})

        app = retry_cap.RetryAfterCapMiddleware(inner, cap_seconds=60)
        body_messages = [m for m in _run(app) if m["type"] == "http.response.body"]
        assert [m["body"] for m in body_messages] == [
            b"data: a\n\n", b"data: b\n\n", b"data: [DONE]\n\n", b""]
        assert all(m.get("more_body", False) for m in body_messages[:3])

    @pytest.mark.parametrize("status", [200, 201, 202, 304])
    def test_success_status_untouched(self, status):
        app = retry_cap.RetryAfterCapMiddleware(
            _app(status, [("Retry-After", "7200")]), cap_seconds=60)
        start = _run(app)[0]
        assert _get(start["headers"], "retry-after") == "7200"


class TestInstall:
    def test_not_installed_when_cap_zero(self, monkeypatch):
        monkeypatch.setattr("admin.runtime.runtime_settings.tuning",
                            lambda attr, default=None: 0)

        class App:
            added = []

            def add_middleware(self, *args, **kwargs):
                App.added.append(args)

        retry_cap.install(App())
        assert App.added == []

    def test_installed_with_cap(self, monkeypatch):
        monkeypatch.setattr("admin.runtime.runtime_settings.tuning",
                            lambda attr, default=None: 45)

        class App:
            added = []

            def add_middleware(self, *args, **kwargs):
                App.added.append((args, kwargs))

        retry_cap.install(App())
        assert App.added and App.added[0][1]["dynamic"] is True


# ---------------------------------------------------------------------------
# 配置接线：面板能改，且保存时会校验
# ---------------------------------------------------------------------------

class TestRuntimeWiring:
    def test_fields_are_registered(self):
        from admin.runtime import runtime_settings as runtime
        attrs = {f.attr for f in runtime.CATALOG}
        assert {"RETRY_AFTER_CAP", "RETRY_COUNT", "RETRY_CODES",
                "RETRY_PASS_CODES"} <= attrs
        assert runtime.BY_ATTR["RETRY_AFTER_CAP"].group == runtime.G_RETRY

    def test_default_leaves_existing_behaviour_alone(self):
        from admin.config import settings
        # 关键契约：装上代码但不配置，行为与改动前完全一致
        assert settings.RETRY_AFTER_CAP == 0
        assert settings.RETRY_COUNT == -1

    def test_bad_codes_rejected_at_save_time(self):
        from admin.runtime import runtime_settings as runtime
        field = runtime.BY_ATTR["RETRY_CODES"]
        with pytest.raises(ValueError, match="400~599"):
            runtime._coerce(field, "200")
        assert runtime._coerce(field, "429,500-599") == "429,500-599"

    def test_bad_pass_codes_rejected_at_save_time(self):
        from admin.runtime import runtime_settings as runtime
        with pytest.raises(ValueError, match="400~599"):
            runtime._coerce(runtime.BY_ATTR["RETRY_PASS_CODES"], "abc")

    def test_count_bounds_enforced(self):
        from admin.runtime import runtime_settings as runtime
        field = runtime.BY_ATTR["RETRY_COUNT"]
        with pytest.raises(ValueError):
            runtime._coerce(field, "11")
        with pytest.raises(ValueError):
            runtime._coerce(field, "-2")
        assert runtime._coerce(field, "-1") == -1


class TestCurrent:
    """``current()`` 读配置：面板保存即生效，写错则退回不干预。"""

    def test_default_is_no_intervention(self):
        rules = retry_rules.current()
        assert not rules.retry_set
        assert rules.count is None
        # pass 列表默认也空：填上就等于悄悄改掉「401/403 换号」的产线行为
        assert not rules.passes(401)
        assert not rules.left_out(401)

    def test_reads_settings(self, monkeypatch):
        from admin.config import settings
        monkeypatch.setattr(settings, "RETRY_COUNT", 2)
        monkeypatch.setattr(settings, "RETRY_CODES", "429,500-599")
        monkeypatch.setattr(settings, "RETRY_PASS_CODES", "401")
        rules = retry_rules.current()
        assert rules.count == 2
        assert rules.listed(503) and not rules.left_out(429)
        assert rules.passes(401)

    def test_negative_count_means_platform_default(self, monkeypatch):
        from admin.config import settings
        monkeypatch.setattr(settings, "RETRY_COUNT", -1)
        assert retry_rules.current().most(8) == 8

    def test_bad_config_degrades_to_no_intervention(self, monkeypatch):
        # 手改 .env 写错不该让请求路径崩
        from admin.config import settings
        monkeypatch.setattr(settings, "RETRY_CODES", "不是状态码")
        rules = retry_rules.current()
        assert not rules.retry_set and rules.count is None
