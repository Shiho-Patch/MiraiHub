"""wps_lingxi 模型目录：`fetch_plans` 必须真的发出请求并解析。

## 回归背景

`d00ce2aa`（v1.1.8）做批量重构时，把 `fetch_plans` 的实现体整段删掉，
只留下 docstring —— 函数变成空壳、恒返回 `None`。后果是控制台永远显示
`models: 目录不可达（回落内置快照）`，而 `catalog_of(None)` 又恰好会回落
内置快照，所以**表面上还能用**，只有模型列表永远不更新。

这些用例锁住「真的发了请求、真的解析了 plans 与 models 两段」，
空壳实现会直接失败。
"""
from __future__ import annotations

import inspect

import pytest

from admin.platform.wps_lingxi.core import client, endpoints


CANNED = {
    "data": {
        "plans": [
            {
                "key": "plan_pro",
                "name": "Pro 模式",
                "desc": "专业模式",
                "max_context_tokens": 1048576,
                "max_new_tokens": 131072,
                "reasoning_efforts": ["low", "high"],
                "support_multimodal": True,
            }
        ],
        "models": [
            {
                "key": "GLM-5.4",
                "name": "GLM-5.4",
                "desc": "智谱",
                "max_context_tokens": 1048576,
                "max_new_tokens": 131072,
                "multiplier": "0.75x",
                "reasoning_efforts": ["high"],
                "support_multimodal": True,
            },
            {
                "key": "mimo-v2.6-pro",
                "name": "MiMo",
                "intro": "无 desc 时用 intro",
                "multiplier": "0.10x",
                "support_multimodal": False,
            },
        ],
    }
}


def test_fetch_plans_is_not_an_empty_shell():
    """函数体必须有语句（空壳只有 docstring）。

    直接对着源码查：空壳实现是「只有 docstring、没有 return」，
    运行期只会恒返回 None，用 mock 也测不出来（因为根本没发请求）。
    """
    source = inspect.getsource(client.fetch_plans)
    body = [line.strip() for line in source.splitlines()
            if line.strip() and not line.strip().startswith(('def ', '"""'))]
    assert len(body) > 3, "fetch_plans 实现体被删空了"
    assert "return" in " ".join(body), "fetch_plans 没有 return"


def test_fetch_plans_hits_upstream_and_parses_both_sections(monkeypatch):
    """真的发请求，并且 plans 与 models 两段都要解析出来。"""
    called: dict = {}

    def fake_request_json(url, *, headers, what="", **_kw):
        called["url"] = url
        called["what"] = what
        called["headers"] = headers
        return CANNED

    monkeypatch.setattr(client, "request_json", fake_request_json)

    plans = client.fetch_plans("cookie-value", "https://lingxi.example.com")

    # 1) 确实发了一次目录请求
    assert called["url"] == "https://lingxi.example.com" + endpoints.PLANS_PATH
    assert called["what"] == "plans"

    # 2) plans 与 models 两段都进了结果（空壳实现这里会是空列表）
    ids = [item["id"] for item in plans]
    assert "plan_pro" in ids, "plans 段没有解析"
    assert "GLM-5.4" in ids, "models 段没有解析"
    assert "mimo-v2.6-pro" in ids
    assert len(plans) == 3

    by_id = {item["id"]: item for item in plans}
    # plans 段：固定 multiplier=模式、reasoning=True
    assert by_id["plan_pro"]["multiplier"] == "模式"
    assert by_id["plan_pro"]["reasoning"] is True
    assert by_id["plan_pro"]["efforts"] == ["low", "high"]
    assert by_id["plan_pro"]["vision"] is True
    # models 段：用上游给的 multiplier，reasoning 由 efforts 推导
    assert by_id["GLM-5.4"]["multiplier"] == "0.75x"
    assert by_id["GLM-5.4"]["reasoning"] is True
    # desc 缺失时回落 intro
    assert by_id["mimo-v2.6-pro"]["description"] == "无 desc 时用 intro"
    assert by_id["mimo-v2.6-pro"]["reasoning"] is False
    assert by_id["mimo-v2.6-pro"]["vision"] is False
    # 缺 max_context_tokens / max_new_tokens 时给默认值
    assert by_id["mimo-v2.6-pro"]["context_window"] == 1048576
    assert by_id["mimo-v2.6-pro"]["max_tokens"] == 65536


def test_fetch_plans_skips_malformed_entries(monkeypatch):
    """没有 key 的条目要被跳过，不能让整份目录崩掉。"""
    monkeypatch.setattr(client, "request_json", lambda *a, **k: {
        "data": {
            "plans": [{"name": "没有 key"}, {"key": "ok_plan"}],
            "models": ["不是 dict", {"key": ""}, {"key": "ok_model"}],
        }
    })
    ids = [item["id"] for item in client.fetch_plans("c", "https://x")]
    assert ids == ["ok_plan", "ok_model"]


def test_fetch_plans_returns_empty_on_upstream_error(monkeypatch):
    """上游失败返回空列表（由调用方回落快照），不向上抛。"""

    def boom(*_a, **_k):
        raise client.UpstreamError("上游挂了", status=500, kind="http_error")

    monkeypatch.setattr(client, "request_json", boom)
    assert client.fetch_plans("c", "https://x") == []


def test_fetch_plans_defaults_base_from_endpoints(monkeypatch):
    """不传 base 时用 endpoints.base_of()。"""
    seen = {}

    def fake_request_json(url, **_kw):
        seen["url"] = url
        return {"data": {}}

    monkeypatch.setattr(client, "request_json", fake_request_json)
    monkeypatch.setattr(endpoints, "base_of", lambda: "https://default.example")
    client.fetch_plans("c")
    assert seen["url"] == "https://default.example" + endpoints.PLANS_PATH


def test_catalog_of_falls_back_to_snapshot_when_empty():
    """空目录回落内置快照 —— 这也是空壳 bug 能潜伏那么久的原因。"""
    assert client.catalog_of([]) == endpoints.default_catalog()
    # 空壳实现返回 None 时同样会回落（所以只看这条测不出 bug）
    assert client.catalog_of(None) == endpoints.default_catalog()


def test_catalog_of_marks_default_model(monkeypatch):
    """`default` 标记要与 endpoints.DEFAULT_MODEL 对齐。"""
    models = [{"id": endpoints.DEFAULT_MODEL, "name": "d"},
              {"id": "another", "name": "a"}]
    out = client.catalog_of(models)
    assert out[0]["default"] is True
    assert out[1]["default"] is False
