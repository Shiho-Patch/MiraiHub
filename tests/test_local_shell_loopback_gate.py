# -*- coding: utf-8 -*-
"""本机壳免登与后台控制台下发的回环边界回归。

桌面 / 安卓运行时会监听 0.0.0.0，但 `local_shell` 令牌和控制台下发只能
服务真实来自 127.0.0.1 / ::1 的请求。否则局域网或公网的 IP:port 访客也会
拿到 console HTML，前端 API 401 后不停 location.replace('/admin')（闪烁）。
"""
import os
import sys

import jwt
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import admin.server as server  # noqa: E402
from admin import env_guard  # noqa: E402
from admin.config import settings  # noqa: E402

SECRET = "offline-secret-with-at-least-thirty-two-bytes"
INDEX_HTML = '<!doctype html><html><head><title>控制台首页</title></head><body>CONSOLE INDEX</body></html>'
LOGIN_HTML = '<!doctype html><html><head><title>登录</title></head><body>LOGIN PAGE</body></html>'


@pytest.fixture()
def ui_dist(tmp_path, monkeypatch):
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    (root / "login.html").write_text(LOGIN_HTML, encoding="utf-8")
    monkeypatch.setattr(server, "UI_DIST", root)
    return root


@pytest.fixture()
def local_runtime(monkeypatch):
    monkeypatch.setattr(server, "_local_runtime", lambda: True)
    monkeypatch.setattr(env_guard, "local_runtime", lambda: True)
    monkeypatch.setattr(env_guard, "IS_PROD", False)
    for name, value in (
        ("JWT_SECRET", SECRET),
        ("ADMIN_USERNAME", "desktop"),
        ("LOCAL_SHELL_COOKIE_DAYS", 30),
        ("JWT_EXPIRE_HOURS", 4),
        ("TRUSTED_PROXY_IPS", "127.0.0.1,::1"),
    ):
        monkeypatch.setattr(settings, name, value)
    return True


def _client(host: str = "127.0.0.1", port: int = 50000) -> TestClient:
    from admin.lifecycle import get_lifecycle

    state = get_lifecycle()
    state.reset()
    state.mark_ready()
    return TestClient(server.app, raise_server_exceptions=False, client=(host, port))


def _shell_token() -> str:
    return jwt.encode({"sub": "desktop", "local_shell": True}, SECRET, algorithm="HS256")


def test_loopback_console_entry_still_serves_index(ui_dist, local_runtime):
    r = _client().get("/admin", follow_redirects=False)
    assert r.status_code == 200
    assert "CONSOLE INDEX" in r.text
    assert "LOGIN PAGE" not in r.text


def test_remote_console_entry_serves_login_not_index(ui_dist, local_runtime):
    remote = _client("192.0.2.10", 51000)
    r = remote.get("/admin", follow_redirects=False)
    assert r.status_code == 200
    assert "LOGIN PAGE" in r.text
    assert "CONSOLE INDEX" not in r.text
    assert "set-cookie" not in r.headers


def test_trusted_proxy_remote_real_ip_is_not_local(ui_dist, local_runtime):
    proxy = _client()
    headers = {"X-Real-IP": "203.0.113.9"}
    r = proxy.get("/admin", headers=headers, follow_redirects=False)
    assert r.status_code == 200
    assert "LOGIN PAGE" in r.text
    assert "CONSOLE INDEX" not in r.text


def test_loopback_token_url_redirects_and_remote_does_not(ui_dist, local_runtime):
    token = _shell_token()
    remote = _client("192.0.2.10", 51000)
    r = remote.get("/admin", params={"token": token}, follow_redirects=False)
    assert r.status_code == 200
    assert "LOGIN PAGE" in r.text
    assert "set-cookie" not in r.headers

    local = _client()
    r = local.get("/admin", params={"token": token}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/admin?desktop=1"
    assert "admin_session=" in r.headers.get("set-cookie", "")


def test_shell_token_session_exchange_only_from_loopback(local_runtime):
    token = _shell_token()
    headers = {"X-Admin-Token": token}

    remote = _client("192.0.2.10", 51000)
    assert remote.get("/api/login/session", headers=headers).status_code == 401

    proxy_remote = _client().get(
        "/api/login/session", headers={**headers, "X-Real-IP": "203.0.113.9"})
    assert proxy_remote.status_code == 401

    local = _client()
    r = local.get("/api/login/session", headers=headers)
    assert r.status_code == 200
    assert r.json().get("ok") is True
    assert "admin_session=" in r.headers.get("set-cookie", "")


def test_remote_shell_cookie_is_rejected_by_admin_api(local_runtime):
    remote = _client("192.0.2.10", 51000)
    remote.cookies.set("admin_session", _shell_token())
    assert remote.get("/api/login/session").status_code == 401
