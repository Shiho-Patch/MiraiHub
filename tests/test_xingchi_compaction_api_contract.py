"""Compaction API coverage belongs in tests, not the deployment import path."""
from __future__ import annotations

import ast
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
import sys

import pytest

from admin.platform.xingchi import compaction as c
from admin.platform.xingchi import gateway as g


API_CONTRACT = {
    "GATEWAY_CALL_LIMIT": False,
    "count_model_turns": True,
    "count_model_runs": True,
    "count_tool_calls": True,
    "env_mode": True,
    "env_turns": True,
    "env_digest_chars": True,
    "env_block_calls": True,
    "env_step_turns": True,
    "env_tail_calls": True,
    "env_line_chars": True,
    "normalize_native_history": True,
    "is_compaction_request": True,
    "fold_settings": True,
    "fold_items": True,
    "fold_rich_items": True,
    "parse_upstream_reported_turns": True,
    "validate": True,
    "archive_oldest_segments": True,
    "conservative_turn_load": True,
}


def test_explicit_contract_covers_every_gateway_compaction_reference():
    tree = ast.parse(Path(g.__file__).read_text(encoding="utf-8"))
    references, calls = set(), set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id == "compaction"):
            references.add(node.attr)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func
            if isinstance(attr.value, ast.Name) and attr.value.id == "compaction":
                calls.add(attr.attr)
    assert g._COMPACTION_API_CONTRACT == API_CONTRACT
    assert references == set(API_CONTRACT)
    assert calls == {name for name, required in API_CONTRACT.items() if required}
    assert g.validate_compaction_api() == tuple(sorted(references))


@pytest.mark.parametrize("name", sorted(API_CONTRACT))
def test_contract_rejects_missing_api(monkeypatch, name):
    monkeypatch.delattr(c, name)
    with pytest.raises(RuntimeError, match="API missing/noncallable: " + name):
        g.validate_compaction_api()


@pytest.mark.parametrize("name", sorted(name for name, required in API_CONTRACT.items() if required))
def test_contract_rejects_noncallable_api(monkeypatch, name):
    monkeypatch.setattr(c, name, object())
    with pytest.raises(RuntimeError, match="API missing/noncallable: " + name):
        g.validate_compaction_api()


@pytest.mark.parametrize("item, expected", [
    ({"role": "user"}, 1), ({"type": "agent_message"}, 1),
    ({"type": "function_call"}, 1), ({"type": "custom_tool_call"}, 1),
    ({"role": "developer"}, 0), ({"role": "assistant"}, 0),
    ({"type": "reasoning"}, 0), ({"type": "function_call_output"}, 0),
])
def test_contract_rejects_incompatible_turn_semantics(monkeypatch, item, expected):
    original = c.count_model_turns
    def incompatible(items, *, mode):
        return 1 - expected if items == [item] else original(items, mode=mode)
    monkeypatch.setattr(c, "count_model_turns", incompatible)
    with pytest.raises(RuntimeError, match="turns contract is incomplete"):
        g.validate_compaction_api()


@pytest.mark.parametrize("source_layout", ["missing", "zip"])
def test_actual_gateway_import_does_not_read_its_source(monkeypatch, tmp_path, source_layout):
    source = str(Path(g.__file__).resolve())
    alias = "admin.platform.xingchi._no_source_api_contract_probe"
    loader = SourceFileLoader(alias, source)
    spec = spec_from_loader(alias, loader)
    assert spec is not None
    module = module_from_spec(spec)
    unavailable_file = (tmp_path / ("deployment.zip" if source_layout == "zip" else "missing")
                        / "admin/platform/xingchi/gateway.py")
    assert not unavailable_file.exists()
    module.__file__ = str(unavailable_file)
    monkeypatch.setitem(sys.modules, alias, module)
    def unreadable(*_args, **_kwargs):
        raise AssertionError("runtime source reads are unavailable")
    monkeypatch.setattr(Path, "read_text", unreadable)
    loader.exec_module(module)
    assert module.__file__ == str(unavailable_file)
    assert module.validate_compaction_api() == tuple(sorted(API_CONTRACT))
