"""Narrow native module regression; deployment dependencies never execute.

The complete gateway.py is loaded, not AST-extracted or reimplemented. Package
initializers, config/DB/account/client modules are replaced by inert stubs.
This proves the billing-side extraction and its local callers, not an app E2E.
"""
from contextlib import contextmanager
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]

@contextmanager
def isolated_native_gateway():
    previous = {name: module for name, module in sys.modules.items()
                if name == 'admin' or name.startswith('admin.')}
    for name in previous:
        del sys.modules[name]
    created = {}
    def install(name, *, package=False):
        module = ModuleType(name)
        module.__usage_sink_stub__ = True
        if package:
            module.__path__ = []
        sys.modules[name] = module
        created[name] = module
        parent, _, leaf = name.rpartition('.')
        if parent:
            setattr(sys.modules[parent], leaf, module)
        return module
    def forbidden(*args, **kwargs):
        raise AssertionError('DB/account/client/billing service forbidden in this regression')
    try:
        for name in ('admin', 'admin.platform', 'admin.platform.xingchi',
                     'admin.platform.xingchi.core', 'admin.platform.xingchi.services'):
            install(name, package=True)
        install('admin.db').SessionLocal = forbidden
        install('admin.platform.shared').record_usage = forbidden
        install('admin.platform.xingchi.core.client').open_stream = forbidden
        install('admin.platform.xingchi.services.accounts').PLATFORM = 'isolated-stub'
        def load_native(leaf):
            name = 'admin.platform.xingchi.' + leaf
            path = ROOT / 'admin/platform/xingchi' / (leaf + '.py')
            spec = importlib.util.spec_from_file_location(name, path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            setattr(sys.modules['admin.platform.xingchi'], leaf, module)
            spec.loader.exec_module(module)
            return module
        load_native('compaction')
        # observe 现在从 response_stream 取终态判定，先把它载入被存根的同名包
        load_native('response_stream')
        # gateway 现在还会 import stateful（有状态历史垫片），同样先载入
        load_native('stateful')
        load_native('text_cleanup')
        observation = load_native('observe')
        gateway = load_native('gateway')
        assert 'admin.config' not in sys.modules
        assert sys.modules['admin.db'] is created['admin.db']
        assert sys.modules['admin.platform.xingchi.services.accounts'] is created[
            'admin.platform.xingchi.services.accounts']
        yield gateway, observation
    finally:
        for name in list(sys.modules):
            if name == 'admin' or name.startswith('admin.'):
                del sys.modules[name]
        sys.modules.update(previous)

@pytest.fixture(scope='module')
def native():
    with isolated_native_gateway() as modules:
        yield modules

@pytest.mark.parametrize('canonical,alias,target', [
    ('input_tokens', 'prompt_tokens', 'prompt_tokens'),
    ('output_tokens', 'completion_tokens', 'completion_tokens'),
])
def test_canonical_integer_zero_wins_over_conflicting_alias(native, canonical, alias, target):
    gateway, _ = native
    response = {'usage': {canonical: 0, alias: 7, 'total_tokens': 11}}
    before = deepcopy(response)
    actual = gateway._extract_usage(response)
    assert response == before
    assert actual[target] == 0
    assert type(actual[target]) is int

@pytest.mark.parametrize('canonical,alias,target', [
    ('input_tokens', 'prompt_tokens', 'prompt_tokens'),
    ('output_tokens', 'completion_tokens', 'completion_tokens'),
])
def test_positive_canonical_precedence_unchanged(native, canonical, alias, target):
    gateway, _ = native
    assert gateway._extract_usage({'usage': {canonical: 3, alias: 7,
                                             'total_tokens': 11}})[target] == 3

@pytest.mark.parametrize('canonical,alias,target', [
    ('input_tokens', 'prompt_tokens', 'prompt_tokens'),
    ('output_tokens', 'completion_tokens', 'completion_tokens'),
])
def test_missing_canonical_uses_existing_alias(native, canonical, alias, target):
    gateway, _ = native
    assert gateway._extract_usage({'usage': {alias: 7, 'total_tokens': 11}})[target] == 7

@pytest.mark.parametrize('value,expected', [
    (None, 7), (False, 7), ('', 7), (0.0, 7), ('0', '0'), (1.5, 1.5), (-1, -1),
])
def test_other_legacy_input_behavior_is_not_reinterpreted(native, value, expected):
    """Characterization, not a declaration these inputs are valid token counts."""
    gateway, _ = native
    actual = gateway._extract_usage({'usage': {'input_tokens': value,
        'prompt_tokens': 7, 'total_tokens': 11}})['prompt_tokens']
    assert actual == expected and type(actual) is type(expected)

@pytest.mark.parametrize('response,expected', [
    (None, {}), ([], {}), ({}, {}), ({'usage': None}, {}), ({'usage': []}, {}),
    ({'usage': {}}, {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}),
])
def test_missing_and_empty_usage_defaults_unchanged(native, response, expected):
    assert native[0]._extract_usage(response) == expected

@pytest.mark.parametrize('usage,expected', [
    ({'input_tokens': 2, 'output_tokens': 3}, 5),
    ({'prompt_tokens': 7, 'completion_tokens': 8}, 0),
    ({'total_tokens': 0, 'input_tokens': 2, 'output_tokens': 3}, 5),
])
def test_total_fallback_semantics_unchanged(native, usage, expected):
    assert native[0]._extract_usage({'usage': usage})['total_tokens'] == expected

def response_with_conflicting_aliases():
    return {'id': 'synthetic-response', 'object': 'response', 'status': 'completed',
            'usage': {'input_tokens': 0, 'prompt_tokens': 7, 'output_tokens': 0,
                      'completion_tokens': 8, 'total_tokens': 0,
                      'input_tokens_details': {'cached_tokens': 0},
                      'prompt_tokens_details': {'cached_tokens': 4}}, 'output': []}

@pytest.mark.parametrize('encoding', ['json', 'sse'])
def test_native_responses_aggregate_preserves_payload_and_updates_only_sink(native, encoding):
    gateway, _ = native
    response = response_with_conflicting_aliases()
    obj = response if encoding == 'json' else {'type': 'response.completed', 'response': response}
    raw = json.dumps(obj).encode() if encoding == 'json' else gateway._sse(obj)
    sink = {}
    result = gateway._aggregate(raw, {}, 'responses', 'synthetic-model', sink)
    assert json.loads(result.body) == response
    assert sink == {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0,
                    'cached_tokens': 4}

def test_native_chat_shim_billing_sink_keeps_integer_zero(native):
    gateway, _ = native
    response = response_with_conflicting_aliases()
    before = deepcopy(response)
    shim = gateway._ChatStreamShim('synthetic-model')
    shim.feed({'type': 'response.completed', 'response': response})
    assert response == before
    assert shim.usage == {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0,
                          'cached_tokens': 4}

def test_observe_and_billing_agree_on_cache_hit(native):
    """观测侧与记账侧对同一份 usage 必须得出同一个命中数。

    两条链路各自解析：`observe._usage`（观测 jsonl）与 `gateway._extract_usage`
    （`usage_logs.cached_tokens`）。两者不一致时，控制台「命中率」与观测文件
    会互相打脸 —— 星驰命中率恒为 “—” 就是这个分叉的产物。
    """
    gateway, observation = native
    response = response_with_conflicting_aliases()
    assert observation._usage(response['usage']) == {
        'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0, 'cached_tokens': 4}
    assert gateway._extract_usage(response)['cached_tokens'] == 4

#: 星驰 `/v1/responses` 的真实形态（2026-12-08 线上抓包）。
LIVE_USAGE = {'input_tokens': 29377, 'output_tokens': 2164, 'total_tokens': 31541,
              'input_tokens_details': {'cached_tokens': 3712},
              'output_tokens_details': {'reasoning_tokens': 2083}}

@pytest.mark.parametrize('usage,expected', [
    (LIVE_USAGE, 3712),
    ({'input_tokens': 10, 'output_tokens': 1, 'input_tokens_details': {'cached_tokens': 3712}}, 3712),
    ({'input_tokens': 10, 'output_tokens': 1, 'prompt_tokens_details': {'cached_tokens': 3712}}, 3712),
    ({'input_tokens': 10, 'output_tokens': 1, 'cached_tokens': 3712}, 3712),
    ({'input_tokens': 10, 'output_tokens': 1, 'cache_read_input_tokens': 3712}, 3712),
    ({'input_tokens': 10, 'output_tokens': 1, 'prompt_cache_hit_tokens': 3712}, 3712),
    # 两套写法同时出现：以 prompt_tokens_details（OpenAI 权威那套）为准
    ({'input_tokens': 10, 'output_tokens': 1, 'cached_tokens': 7,
      'prompt_tokens_details': {'cached_tokens': 3712}}, 3712),
    # 上游明确回 0 = 真的没命中，要落库成 0，不能当缺失
    ({'input_tokens': 10, 'output_tokens': 1,
      'input_tokens_details': {'cached_tokens': 0}}, 0),
    # 脏值一律当取不到
    ({'input_tokens': 10, 'output_tokens': 1, 'cached_tokens': -1}, None),
    ({'input_tokens': 10, 'output_tokens': 1, 'cached_tokens': True}, None),
    ({'input_tokens': 10, 'output_tokens': 1, 'cached_tokens': 'n/a'}, None),
    ({'input_tokens': 10, 'output_tokens': 1, 'input_tokens_details': None}, None),
])
def test_cache_read_shapes(native, usage, expected):
    gateway, _ = native
    actual = gateway._extract_usage({'usage': usage})
    if expected is None:
        # 缺键 = 库里 NULL = 控制台 “—”；**不许**用 0 顶替
        assert 'cached_tokens' not in actual
    else:
        assert actual['cached_tokens'] == expected
        assert type(actual['cached_tokens']) is int
    assert actual['prompt_tokens'] == usage['input_tokens']
    assert actual['completion_tokens'] == usage['output_tokens']

def test_cache_extraction_does_not_mutate_upstream_payload(native):
    """透传给客户端的响应体必须一个字节都不动 —— 命中数只进记账侧。"""
    gateway, _ = native
    response = {'id': 'x', 'status': 'completed', 'usage': deepcopy(LIVE_USAGE), 'output': []}
    before = deepcopy(response)
    assert gateway._extract_usage(response)['cached_tokens'] == 3712
    assert response == before

def test_chat_usage_exposes_cache_as_prompt_tokens_details(native):
    """chat 协议的客户端只认 `prompt_tokens_details.cached_tokens`。

    ccswitch 这类客户端按 `prompt - cached` 显示「新增输入」，
    少这个字段它就会把 29,377 全算成新增输入、命中恒为 0。
    """
    gateway, _ = native
    sink = gateway._extract_usage({'usage': deepcopy(LIVE_USAGE)})
    chat = gateway._chat_usage(sink)
    assert chat['prompt_tokens'] == 29377
    assert chat['prompt_tokens_details'] == {'cached_tokens': 3712}

def test_chat_usage_omits_cache_details_when_upstream_silent(native):
    gateway, _ = native
    chat = gateway._chat_usage(gateway._extract_usage(
        {'usage': {'input_tokens': 10, 'output_tokens': 2}}))
    assert 'prompt_tokens_details' not in chat
