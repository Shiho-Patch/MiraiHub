"""Visible private login windows: prefill only, with no login capture side effects."""
from __future__ import annotations

import atexit
from dataclasses import dataclass, field
import json
import logging
import os
import platform
import shutil
import socket
import tempfile
import threading
import time
import uuid
from urllib.parse import urlsplit

from admin.platform.xingchi.core.cdp import CDPPage, _Session, _http_json
from admin.platform.xingchi.services.browser import BrowserHost as _BrowserHost

LOGIN_URL = "https://xingchiapi.com/login"
LOGIN_ORIGIN = "https://xingchiapi.com"
FORM_TIMEOUT_S = 30.0
MAX_WINDOWS = 8
WINDOW_LIFETIME_S = 24 * 60 * 60
logger = logging.getLogger("admin.platform.xingchi.open_site")
_LOCK = threading.Lock()
_WINDOWS: dict[str, _Window | None] = {}


class OpenSiteError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class PrivateBrowserHost(_BrowserHost):
    """Launch on a fixed free debug port and prove the endpoint is ours.

    Why not ``--remote-debugging-port=0``: Chromium marks that launch form as
    automation, so the page reports ``navigator.webdriver === true`` and
    Cloudflare Turnstile refuses the login challenge ("验证失败"). The
    register/login capture browser uses a fixed ephemeral port from
    ``_free_port()`` and Turnstile passes there.

    Chrome only writes ``DevToolsActivePort`` for port 0, so ownership is
    proved from the fresh profile instead: our child process must still be
    alive, the endpoint's WebSocket URL must point at exactly this port, and
    every page target must be the single ``about:blank`` startup page. A
    capture/batch/default browser always has a content page, so it can never
    be mistaken for this call's window.
    """

    def __init__(self, *, profile_dir: str, private: bool = True):
        super().__init__(port=_free_port(), profile_dir=profile_dir, private=private)
        self.startup_blank_ids: frozenset[str] = frozenset()
        self._owned_browser_ws = ""

    def ensure(self) -> dict:
        if not self.binary:
            raise OpenSiteError("private_browser_unavailable", "找不到可用的 Chromium 系浏览器")
        self._start_display()
        self._start_browser()
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if self._proc is None or self._proc.poll() is not None:
                break
            try:
                version = _http_json(self.port, "/json/version", timeout=1.0)
                actual = urlsplit(str(version.get("webSocketDebuggerUrl") or ""))
                if not (actual.scheme == "ws"
                        and actual.hostname in ("127.0.0.1", "localhost", "::1")
                        and actual.port == self.port
                        and actual.path.startswith("/devtools/browser/")
                        and not actual.query and not actual.username and not actual.password):
                    raise ValueError("unexpected debug endpoint")
                targets = _http_json(self.port, "/json/list", timeout=1.0)
                pages = ([t for t in targets if isinstance(t, dict) and t.get("type") == "page"]
                         if isinstance(targets, list) else [])
                # Only a profile this call launched shows a lone about:blank
                # startup page; any other browser on this port has content.
                if not pages or any(t.get("url") not in ("", "about:blank") for t in pages):
                    raise ValueError("endpoint is not this call's fresh profile")
                self.startup_blank_ids = frozenset(
                    str(t["id"]) for t in pages if t.get("id"))
                self._owned_browser_ws = str(version["webSocketDebuggerUrl"])
                return self.status()
            except (OSError, ValueError, IndexError, KeyError):
                pass
            time.sleep(0.1)
        raise OpenSiteError("private_browser_unowned", "无法确认独立无痕浏览器的控制连接")


def _close_startup_blank_targets(page, *, keep: str, allowed: frozenset[str]) -> None:
    """Close only the browser's own startup ``about:blank`` window.

    Runs right after the CDP page is created and *before* navigation, so the
    user never sees the extra empty window (the same fix the capture flow uses
    in ``login_capture._close_blank_targets``). Only ids snapshotted at startup
    are eligible and only while they are still blank, so a tab the user opens
    later is never closed.
    """
    try:
        targets = page._browser.send("Target.getTargets").get("targetInfos", [])
        for target in targets:
            if (target.get("type") == "page" and target.get("targetId") != keep
                    and target.get("targetId") in allowed
                    and target.get("url") in ("", "about:blank")):
                try:
                    page._browser.send("Target.closeTarget", {"targetId": target["targetId"]})
                except Exception:  # noqa: BLE001 - the login window stays usable
                    logger.debug("关闭启动空白页失败", exc_info=True)
    except Exception:  # noqa: BLE001 - do not lose the login window over cleanup
        logger.debug("读取启动空白页失败", exc_info=True)


def _visible_desktop_available() -> bool:
    return platform.system() != "Linux" or bool(os.environ.get("DISPLAY"))


def capability() -> dict:
    """登录类入口依赖的浏览器能力，供控制台提前禁用并给出原因。

    返回三件事：`browser`（Chromium 可执行文件）、`desktop`（可见桌面 / DISPLAY）、
    `login_in_browser`（人工登录抓取、预填登录页是否可用）。`batch_register` 只要求
    `browser`：它可以在 Xvfb 虚拟显示里自动过 Turnstile，不需要用户看到窗口。
    """
    binary = ""
    try:
        binary = _BrowserHost().binary
    except Exception:  # noqa: BLE001 - 能力探测失败按不可用上报
        binary = ""
    desktop = _visible_desktop_available()
    reason = ""
    if not desktop:
        reason = ("当前是没有可见桌面的 Linux 服务端（VPS / 容器常见），"
                  "无法打开人工登录窗口；请在本机浏览器登录后导入凭据 JSON")
    elif not binary:
        reason = ("服务器未找到 Chromium / Chrome，无法打开登录窗口；"
                  "请安装 chromium 并设置 XINGCHI_BROWSER，或改用导入凭据")
    return {
        "browser": binary,
        "desktop": desktop,
        "login_in_browser": bool(binary and desktop),
        "batch_register": bool(binary),
        "reason": reason,
    }


def _form_script(email: str | None, password: str | None) -> str:
    # Run only in a CDP-created isolated world after trusted frame validation.
    # Its native globals are separate from the page's main-world globals.
    # Recheck the actual document and set values in the SAME synchronous task.
    # Return fixed status codes only; no input value enters a CDP result.
    return r"""(() => {
      const href = location.href;
      if (href === 'about:blank') return 'loading';
      if (window !== window.top || self.origin !== 'https://xingchiapi.com' ||
          href !== 'https://xingchiapi.com/login')
        return 'wrong_page';
      if (document.readyState === 'loading') return 'loading';
      const [emailValue, passwordValue] = CREDENTIAL_VALUES;
      if (emailValue === null && passwordValue === null) return 'opened';
      const visible = el => !el.disabled && !el.readOnly && el.getClientRects().length > 0;
      const emails = [...document.querySelectorAll('input[type=email],input[name*=email i],input[name*=account i],input[placeholder*=邮箱],input[placeholder*=邮件]')].filter(visible);
      const passwords = [...document.querySelectorAll('input[type=password]')].filter(visible);
      if (!emails.length || !passwords.length) return 'waiting';
      if (emails.length !== 1 || passwords.length !== 1) return 'ambiguous_form';
      const email = emails[0], pw = passwords[0];
      if (email.form !== pw.form) return 'ambiguous_form';
      if (email.form && new URL(email.form.action, href).origin !== 'https://xingchiapi.com')
        return 'wrong_page';
      // Never overwrite input the user (or the page) has already supplied.
      if ((email.value && email.value !== emailValue) || (pw.value && pw.value !== passwordValue))
        return 'input_present';
      const set = (el, value) => {
        if (el.value === value) return;
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, value);
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
      };
      set(email, emailValue);
      if (location.href !== href) return 'wrong_page';
      set(pw, passwordValue);
      return location.href === href && email.isConnected && pw.isConnected &&
        email.value === emailValue && pw.value === passwordValue ? 'filled' : 'verify_failed';
    })()""".replace("CREDENTIAL_VALUES", json.dumps([email, password]))


def _frame_status(frame: dict) -> str:
    """Validate browser-owned frame metadata before sending credential code."""
    if frame.get("url") == "about:blank" and not frame.get("urlFragment"):
        return "loading"
    if (frame.get("parentId") or frame.get("url") != LOGIN_URL
            or frame.get("urlFragment") or frame.get("securityOrigin") != LOGIN_ORIGIN):
        return "wrong_page"
    if not frame.get("id") or not frame.get("loaderId"):
        return "loading"
    return "trusted"


def _prepare_page(page, *, email: str | None, password: str | None, cancelled=None) -> bool:
    script = _form_script(email, password)
    world_name = "miraihub-open-site-" + uuid.uuid4().hex
    deadline = time.monotonic() + FORM_TIMEOUT_S
    while time.monotonic() < deadline:
        if cancelled is not None and cancelled.is_set():
            raise OpenSiteError("private_window_cancelled", "无痕窗口已取消，未确认预填完成")
        try:
            frame = page.send("Page.getFrameTree", timeout=5.0).get("frameTree", {}).get("frame", {})
            status = _frame_status(frame)
            if status == "trusted":
                world = page.send("Page.createIsolatedWorld", {
                    "frameId": frame["id"], "worldName": world_name,
                }, timeout=5.0)
                context_id = world.get("executionContextId")
                if type(context_id) is not int or context_id <= 0:
                    raise ValueError("isolated execution context unavailable")
                current = page.send("Page.getFrameTree", timeout=5.0).get("frameTree", {}).get("frame", {})
                status = _frame_status(current)
                if status == "trusted":
                    # Navigation replaces the loader/context. Retry without
                    # sending credentials if it changed while creating a world.
                    if any(current.get(k) != frame.get(k) for k in ("id", "loaderId")):
                        status = "loading"
                    else:
                        status = page.evaluate(script, timeout=5.0, execution_context_id=context_id)
        except Exception:
            # A navigation can replace the execution context while loading.
            time.sleep(0.1)
            continue
        if status in ("opened", "filled"):
            return status == "filled"
        if status == "wrong_page":
            raise OpenSiteError("unexpected_login_page", "页面不是可信的星驰登录页，未填入凭据")
        if status == "input_present":
            raise OpenSiteError("login_input_present", "登录表单已有不同输入，未覆盖原输入")
        if status not in ("loading", "waiting"):
            raise OpenSiteError("login_form_unverified", "无法确认登录表单或预填结果")
        time.sleep(0.1)
    raise OpenSiteError("login_form_timeout", "登录页面未就绪或未找到可预填的表单")


@dataclass
class _Window:
    key: str
    host: PrivateBrowserHost
    profile: str
    target_id: str = ""
    stop: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    close_lock: threading.Lock = field(default_factory=threading.Lock)

    def close(self) -> None:
        self.stop.set()
        with self.close_lock:
            if self.finished.is_set():
                return
            processes = [getattr(self.host, name, None) for name in ("_proc", "_xvfb")]
            try:
                proc = getattr(self.host, "_proc", None)
                owned_ws = getattr(self.host, "_owned_browser_ws", "")
                if proc is not None and proc.poll() is None and owned_ws:
                    session = None
                    try:
                        # Reuse only the endpoint validated during startup. An
                        # unverified/replaced port must never receive close.
                        session = _Session(owned_ws, timeout=2.0)
                        session.send("Browser.close", timeout=2.0)
                        proc.wait(timeout=3)
                    except Exception:
                        pass  # Fall back to terminating this call's own process.
                    finally:
                        if session is not None:
                            session.close()
                self.host.shutdown()
                for proc in processes:
                    if proc is None:
                        continue
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=5)
                        except Exception:
                            pass
                for attempt in range(80):
                    try:
                        shutil.rmtree(self.profile)
                        break
                    except OSError:
                        # Python 3.11 rmtree may raise FileNotFoundError for an
                        # INNER file concurrently removed by exiting Chromium.
                        # Only an absent root proves the profile was removed.
                        if not os.path.lexists(self.profile):
                            break
                        if attempt == 79:
                            logger.warning("星驰无痕窗口临时目录清理失败")
                        else:
                            time.sleep(0.1)
            finally:
                if not os.path.lexists(self.profile):
                    with _LOCK:
                        _WINDOWS.pop(self.key, None)
                    self.finished.set()
                # A persistent cleanup failure retains its bounded slot and
                # can be retried at shutdown, rather than claiming completion.

    def watch(self) -> None:
        deadline = time.monotonic() + WINDOW_LIFETIME_S
        try:
            while not self.stop.wait(1.0) and time.monotonic() < deadline:
                proc = getattr(self.host, "_proc", None)
                if proc is None or proc.poll() is not None:
                    break
                try:
                    targets = _http_json(self.host.port, "/json/list", timeout=2.0)
                except Exception:
                    continue  # A transient probe failure is not tab closure.
                if isinstance(targets, list) and not any(
                        isinstance(t, dict) and t.get("type") == "page" for t in targets):
                    break
        finally:
            self.close()


def _shutdown_windows() -> None:
    with _LOCK:
        windows = list(_WINDOWS.values())
    for window in windows:
        if window is not None:
            window.close()


atexit.register(_shutdown_windows)


def open_window(*, email: str | None = None, password: str | None = None) -> dict:
    """Open a fresh private window, optionally prefill, and leave it to the user."""
    if (email is None) != (password is None) or (email is not None and (not email or not password)):
        raise OpenSiteError("saved_credentials_missing", "该账号没有完整的已存邮箱和密码，无法预填")
    if not _visible_desktop_available():
        raise OpenSiteError("desktop_required", "服务端没有可见桌面环境，无法打开无痕窗口")
    key = uuid.uuid4().hex
    with _LOCK:
        if len(_WINDOWS) >= MAX_WINDOWS:
            raise OpenSiteError("private_windows_full", "无痕窗口过多，请先关闭之前打开的星驰窗口")
        _WINDOWS[key] = None
    window = None
    profile = ""
    page = None
    try:
        profile = tempfile.mkdtemp(prefix="miraihub-open-site-")
        host = PrivateBrowserHost(profile_dir=profile, private=True)
        window = _Window(key, host, profile)
        with _LOCK:
            _WINDOWS[key] = window
        with window.close_lock:
            if window.stop.is_set():
                raise OpenSiteError("private_window_cancelled", "无痕窗口已取消")
            # Unlike automated capture, this action requires a user-visible
            # desktop and must not create a hidden Xvfb or mutate DISPLAY.
            host.ensure()
            if window.stop.is_set():
                raise OpenSiteError("private_window_cancelled", "无痕窗口已取消")
            # ensure() can reuse an already listening port. Never attach or send
            # credentials unless this call actually launched the owning process.
            if host._proc is None or host._proc.poll() is not None:
                raise OpenSiteError("private_browser_unowned", "无法确认独立无痕浏览器已启动")
            page = CDPPage(host.port)
            window.target_id = page.target_id
            # Close the browser's startup blank window before the login page
            # starts loading: otherwise the user sees "两个窗口，一个空白" for as
            # long as the prefill/CF handshake takes. The capture flow closes
            # it at exactly this point and only ever shows one window.
            _close_startup_blank_targets(page, keep=page.target_id,
                                         allowed=host.startup_blank_ids)
            page.navigate(LOGIN_URL)
            prefilled = _prepare_page(page, email=email, password=password, cancelled=window.stop)
            page.disconnect()
            page = None
            threading.Thread(target=window.watch, name="xingchi-private-window", daemon=True).start()
            return {"ok": True, "url": LOGIN_URL, "private": True, "prefilled": prefilled}
    except Exception:
        if page is not None:
            page.close()
        if window is not None:
            window.close()
        else:
            if profile:
                shutil.rmtree(profile, ignore_errors=True)
            with _LOCK:
                _WINDOWS.pop(key, None)
        raise
