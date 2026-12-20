"""Issue #200: Xingchi login entries on a headless VPS / container honour runtime browser capabilities.

All tests are offline: fake browser hosts / fake CDP, no network, no real Chromium.
Covers:
  * `open_site.capability()` truth table (desktop x binary);
  * `/api/xingchi/login-capture` rejects before creating a job when the window is unusable;
  * `login_capture.capture()` pre-check fails fast with a structured CaptureError;
  * `/api/xingchi/browser/start` reports a missing browser as 503 (deployment condition);
  * `/api/platforms` exposes `capabilities.xingchi_login` for the console.
"""
from __future__ import annotations

import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _install_browser_facts(monkeypatch, *, binary="", desktop=True, job_events=None):
    """Stub only the two facts `open_site.capability()` reads."""
    from admin.platform.xingchi.routers import accounts as xrouter

    class FakeHost:
        def __init__(self, *args, **kwargs):
            self.binary = binary

        def status(self):
            return {"binary": binary or "未找到", "cdp_ready": False}

    monkeypatch.setattr(xrouter.xopen, "_BrowserHost", FakeHost)
    monkeypatch.setattr(xrouter.xbrowser, "BrowserHost", FakeHost)
    monkeypatch.setattr(xrouter.xopen, "_visible_desktop_available", lambda: desktop)
    if job_events is not None:
        def fake_start(*args, **kwargs):
            job_events.append(args)
            raise AssertionError("login-capture must not start a job when pre-check fails")
        monkeypatch.setattr(xrouter.jobrunner.RUNNER, "start", fake_start)
    return xrouter


def _client(xrouter):
    app = FastAPI()
    app.include_router(xrouter.router)
    app.dependency_overrides[xrouter.require_admin] = lambda: True
    return TestClient(app)


@pytest.mark.parametrize("binary,desktop,expect_login,expect_reason", [
    ("/usr/bin/chromium", True, True, False),
    ("/usr/bin/chromium", False, False, True),
    ("", True, False, True),
    ("", False, False, True),
])
def test_capability_truth_table(monkeypatch, binary, desktop, expect_login, expect_reason):
    from admin.platform.xingchi.services import open_site as op

    class FakeHost:
        def __init__(self):
            self.binary = binary

    monkeypatch.setattr(op, "_BrowserHost", FakeHost)
    monkeypatch.setattr(op, "_visible_desktop_available", lambda: desktop)
    cap = op.capability()
    assert cap["login_in_browser"] is expect_login, cap
    assert cap["browser"] == binary
    assert bool(cap["reason"]) is expect_reason, cap
    # 批量注册只要求 Chromium（可在 Xvfb 里自动跑），人工登录还要求可见桌面。
    assert cap["batch_register"] is bool(binary)


@pytest.mark.parametrize("mode", ["login", "register"])
def test_login_capture_route_rejects_headless_before_job(monkeypatch, mode):
    events = []
    xrouter = _install_browser_facts(monkeypatch, binary="/usr/bin/chromium", desktop=False,
                                     job_events=events)
    r = _client(xrouter).post("/api/xingchi/login-capture", json={"mode": mode}).json()
    assert r["ok"] is False and r["code"] == "desktop_required", r
    assert "导入" in r["error"]
    assert events == []


def test_login_capture_route_rejects_missing_browser_before_job(monkeypatch):
    events = []
    xrouter = _install_browser_facts(monkeypatch, binary="", desktop=True, job_events=events)
    r = _client(xrouter).post("/api/xingchi/login-capture", json={}).json()
    assert r["ok"] is False and r["code"] == "browser_unavailable", r
    assert "Chromium" in r["error"]
    assert events == []


def test_login_capture_route_still_starts_job_when_capable(monkeypatch):
    xrouter = _install_browser_facts(monkeypatch, binary="/usr/bin/chromium", desktop=True)
    captured = {}

    class FakeJob:
        id = "job-1"

    def fake_start(*args, **kwargs):
        captured["started"] = True
        return FakeJob()

    monkeypatch.setattr(xrouter.jobrunner.RUNNER, "start", fake_start)
    r = _client(xrouter).post("/api/xingchi/login-capture", json={}).json()
    assert r["ok"] is True and r["job_id"] == "job-1" and captured.get("started")


def test_browser_start_missing_chromium_is_503_not_500(monkeypatch):
    xrouter = _install_browser_facts(monkeypatch, binary="")
    class FailingHost:
        def __init__(self, *a, **k):
            pass

        def ensure(self):
            raise RuntimeError(
                "找不到 Chromium 系浏览器。VPS / 容器部署请安装 chromium 与 xvfb，"
                "或设置环境变量 XINGCHI_BROWSER 指向可执行文件。")

    monkeypatch.setattr(xrouter.xbrowser, "BrowserHost", FailingHost)
    resp = _client(xrouter).post("/api/xingchi/browser/start")
    assert resp.status_code == 503
    assert "chromium" in resp.text


def test_status_route_reports_login_capability(monkeypatch):
    xrouter = _install_browser_facts(monkeypatch, binary="/usr/bin/chromium", desktop=False)

    class FakeDB:
        def close(self):
            pass

    monkeypatch.setattr(xrouter, "SessionLocal", lambda: FakeDB())
    monkeypatch.setattr(xrouter.xaccounts, "list_accounts", lambda db: [])
    monkeypatch.setattr(xrouter.xaccounts, "usable", lambda db: [])
    monkeypatch.setattr(xrouter.xaccounts, "configured_inflight", lambda: 3)
    monkeypatch.setattr(xrouter.xaccounts, "sticky_count", lambda: 0)
    monkeypatch.setattr(xrouter.xaccounts, "round_limit", lambda: 100)
    payload = _client(xrouter).get("/api/xingchi/status").json()
    assert payload["login_capability"]["login_in_browser"] is False
    assert payload["login_capability"]["reason"]


def test_capture_precheck_fails_fast_without_profile_or_browser(monkeypatch):
    from admin.platform.xingchi.services import login_capture as lc

    monkeypatch.setattr(lc, "_LOGIN_LOCK", threading.Lock())
    monkeypatch.setattr(lc.xbrowser, "find_browser", lambda: "")
    monkeypatch.setattr(lc.tempfile, "mkdtemp",
                        lambda **kw: pytest.fail("must not create profile before capability check"))

    with pytest.raises(lc.CaptureError) as caught:
        lc.capture(mode="register")
    assert caught.value.code == "browser_unavailable"
    assert lc._LOGIN_LOCK.acquire(blocking=False)
    lc._LOGIN_LOCK.release()


def test_capture_precheck_desktop_required_before_profile(monkeypatch):
    from admin.platform.xingchi.services import login_capture as lc

    monkeypatch.setattr(lc, "_LOGIN_LOCK", threading.Lock())
    monkeypatch.setattr(lc.xbrowser, "find_browser", lambda: "/usr/bin/chromium")
    monkeypatch.setattr(lc.xbrowser, "has_visible_desktop", lambda: False)
    monkeypatch.setattr(lc.tempfile, "mkdtemp",
                        lambda **kw: pytest.fail("no profile in headless"))
    with pytest.raises(lc.CaptureError) as caught:
        lc.capture(mode="login")
    assert caught.value.code == "desktop_required"
    assert "导入" in caught.value.message
    assert lc._LOGIN_LOCK.acquire(blocking=False)
    lc._LOGIN_LOCK.release()


def test_platforms_meta_declares_xingchi_login_capability(monkeypatch):
    from admin.platform import router as pr
    from admin.platform.xingchi.services import open_site

    monkeypatch.setattr(open_site, "capability", lambda: {
        "browser": "/usr/bin/chromium", "desktop": False, "login_in_browser": False,
        "batch_register": True, "reason": "无桌面"})
    caps = pr._xingchi_login_capability()
    assert caps == {"available": False, "browser": True, "desktop": False, "reason": "无桌面"}
    monkeypatch.setattr(open_site, "capability", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert pr._xingchi_login_capability()["available"] is False


def test_docker_images_install_browser_and_xvfb():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    for rel in ("Dockerfile", "deploy/Dockerfile.prod"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "apt-get install" in text, rel
        assert "chromium" in text and "xvfb" in text, rel
