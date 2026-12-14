"""星驰客户端指纹：UA 的版本号必须跟目录版本同源。

## 为什么这条要有单测（2026-12-13 事故）

站点把入口规则改成「只认最新版官方编程客户端」。当时 `core/client.py` 里
写死 `codex_cli_rs/0.60.0`，而目录请求带的是 `client_version=0.171.0`：
站点判定为「伪装旧版」→ 403 `client_not_allowed` → 熔断把整池 61 个号冷却
→ 对外 503「星驰号池无可用账号」。

故障现场最容易被误判成「号全被封了」，于是去批量删号建号 —— 号一个都没事。
所以这里把两条不变量钉住：

1. UA 里的版本号 == `CODEX_CLIENT_VERSION`（同一个旋钮，不允许再出现第二份）；
2. 想整体换 UA 时 `XINGCHI_CODEX_UA` 能覆盖，且覆盖后不残留旧版本号。
"""
from __future__ import annotations

import importlib

import pytest

from admin.platform.xingchi.core import client


def _reload():
    return importlib.reload(client)


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    yield
    monkeypatch.undo()
    _reload()


def test_ua_version_matches_catalog_version():
    assert client.CODEX_UA.startswith("codex_cli_rs/")
    declared = client.CODEX_UA.split("/", 1)[1].split(" ", 1)[0]
    assert declared == client.CODEX_CLIENT_VERSION


def test_headers_carry_the_same_ua():
    assert client.CODEX_HEADERS["User-Agent"] == client.CODEX_UA
    assert client.CODEX_HEADERS["originator"] == "codex_cli_rs"


def test_catalog_version_env_moves_ua_too(monkeypatch):
    """改目录版本就够了：UA 不许留在旧值上（这正是事故的形态）。"""
    monkeypatch.setenv("XINGCHI_CODEX_CLIENT_VERSION", "9.9.9")
    monkeypatch.delenv("XINGCHI_CODEX_UA", raising=False)
    mod = _reload()
    assert mod.CODEX_CLIENT_VERSION == "9.9.9"
    assert mod.CODEX_UA.startswith("codex_cli_rs/9.9.9 ")
    assert mod.CODEX_HEADERS["User-Agent"] == mod.CODEX_UA


def test_explicit_ua_override_wins(monkeypatch):
    monkeypatch.setenv("XINGCHI_CODEX_CLIENT_VERSION", "9.9.9")
    monkeypatch.setenv("XINGCHI_CODEX_UA", "codex_cli_rs/8.8.8 (Linux 6.1; x86_64) vscode")
    mod = _reload()
    assert mod.CODEX_UA == "codex_cli_rs/8.8.8 (Linux 6.1; x86_64) vscode"
    assert mod.CODEX_HEADERS["User-Agent"] == mod.CODEX_UA
