"""本地 Chromium + 极简 CDP：浏览器授权类流程共用的「起浏览器 / 读 Cookie」。

## 这个模块解决什么

有两条完全不同的业务都要「在本机起一个真浏览器、让用户自己登录、再把登录态
取回来」：

  * 星驰（`admin/platform/xingchi`）—— 注册要过 Cloudflare Turnstile，
    只有正常启动的浏览器 + CDP 附加才过；
  * AStudio（`admin/platform/astudio`）—— 登录态是网页会话 Cookie，
    只存在于浏览器的 cookie store 里，用 HTTP 客户端怎么登都拿不到。

这两件事的**前半段完全一样**：找浏览器、挑一个动态调试端口、开独立临时
profile、等 CDP 就绪、读 Cookie。原来这段第一次写在星驰目录里，AStudio 再
抄一份就会变成两份启动参数、两份 profile 清理 —— 任何一处漂移都会表现成
「星驰能登、AStudio 不能」，而且很难看出原因。

所以公共层只放与业务无关的四件事，登录流程、换票、入库仍留在各平台自己那边：

    1. `find_browser()`      找 Chromium 系可执行文件（Windows Edge/Chrome、Linux PATH、macOS app 包）
    2. `LocalBrowser.start()` 127.0.0.1 + 动态端口 + 独立临时 profile + 隔离 browser context
    3. `LocalBrowser.cookies()` 读该 context 的全部 Cookie（`Storage.getCookies`）
    4. `LocalBrowser.close()` 关进程、拆 profile

## 为什么端口是「动态」的

调试端口由调用方用 `free_port()` 现取，不写死 9222/9333：用户机器上跑着一堆
Chromium 系应用（桌面客户端、Electron 工具、上一次没退干净的抓取窗口），
固定端口轻则抢不到、重则连到**别人**的浏览器上 —— 那就不只是失败，而是把
无关会话的 Cookie 读进来。

## 为什么不发 Origin

`admin/platform/cdp_ws.py` 的握手故意不带 `Origin`：Chromium 的 DevTools 端点
会拿 Origin 做 DNS-rebinding 防护，带了不在 `--remote-allow-origins` 白名单里的
Origin 直接 403。不带 Origin 的连接在回环上是被接受的 —— 这也是 Playwright
与各语言 CDP 客户端的行为。

## 只监听回环

`--remote-debugging-address` 默认 127.0.0.1，本模块不放开；再加上随机端口 +
一次性的临时 profile，外部进程既猜不到也连不上。
"""
from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request

from admin.platform.cdp_ws import WebSocket, WebSocketError

logger = logging.getLogger("admin.platform.browser_cdp")

__all__ = ["BrowserError", "CDPConnection", "CDPError", "LocalBrowser",
           "find_browser", "free_port"]

#: 单条 CDP 命令的默认等待时间。
DEFAULT_TIMEOUT = 30.0
#: 等 CDP 端点就绪的上限（冷启动的 Edge 在机械盘上要 4~6 秒）。
START_TIMEOUT = 30.0

#: 浏览器路径覆盖（按顺序匹配，桌面版可以塞内置 Chromium）。
_BROWSER_ENV = ("MIRAI_CDP_BROWSER", "ASTUDIO_BROWSER", "XINGCHI_BROWSER")

#: PATH 里的候选名（Linux/容器里最常见的就是这几个）。
_PATH_NAMES = ("chromium", "chromium-browser", "google-chrome",
               "google-chrome-stable", "microsoft-edge", "chrome", "msedge")

#: Windows 安装路径候选（相对 `%PROGRAMFILES%` / `%PROGRAMFILES(X86)%` / `%LOCALAPPDATA%`）。
_WIN_RELS = (
    r"Microsoft\Edge\Application\msedge.exe",
    r"Google\Chrome\Application\chrome.exe",
    r"Chromium\Application\chrome.exe",
)

#: macOS 安装路径候选。
_MAC_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


class BrowserError(RuntimeError):
    """起浏览器 / 读 Cookie 失败（消息是给用户看的一句话）。"""


class CDPError(RuntimeError):
    """CDP 命令失败（协议层错误，调用方一般按「浏览器被关了」处理）。"""


def find_browser() -> str:
    """找一个 Chromium 系可执行文件；找不到返回空串（不抛错）。

    顺序：环境变量（绝对路径或命令名）→ PATH → 平台安装路径。Linux 容器里
    通常一个都没有 —— 那是正常情况，由调用方决定「本地模式不可用」并回落到
    粘贴/本机扫描，而不是在这里抛异常把整条授权链打断。
    """
    for name in _BROWSER_ENV:
        value = (os.environ.get(name) or "").strip()
        if not value:
            continue
        if os.path.isfile(value):
            return value
        hit = shutil.which(value)
        if hit:
            return hit

    for name in _PATH_NAMES:
        hit = shutil.which(name)
        if hit:
            return hit

    system = platform.system()
    if system == "Windows":
        bases = (os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                 os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                 os.environ.get("LOCALAPPDATA", ""))
        for base in bases:
            if not base:
                continue
            for rel in _WIN_RELS:
                path = os.path.join(base, rel)
                if os.path.exists(path):
                    return path
    elif system == "Darwin":
        for path in _MAC_PATHS:
            if os.path.exists(path):
                return path
    return ""


def free_port() -> int:
    """取一个当前空闲的本地端口（只保证「此刻没有被占」，不预留）。

    拿到端口到浏览器真正 bind 之间有毫秒级窗口；真被抢了会表现为 CDP 起不来，
    由 `start()` 报错让用户重试 —— 比写死端口后连到别人的浏览器安全得多。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(port: int, path: str, *, method: str = "GET",
               timeout: float = 10.0) -> dict:
    """打 DevTools 的 HTTP 端点（`/json/version`、`/json/list`）。

    必须绕过系统代理：`ProxyHandler({})`。仓库里配了出口代理时，`urllib` 会把
    `http://127.0.0.1:<port>` 也丢给代理，结果是「CDP 未就绪」但浏览器明明是活的。
    """
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                 method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        payload = json.loads(raw or "{}")
    except ValueError as exc:
        raise CDPError("%s 返回的不是 JSON：%s" % (path, raw[:160])) from exc
    return payload if isinstance(payload, dict) else {}


def _cdp_ready(port: int) -> bool:
    try:
        version = _http_json(port, "/json/version", timeout=2.0)
    except Exception:  # noqa: BLE001 - 还没起来就是 False
        return False
    return bool(version.get("webSocketDebuggerUrl"))


class CDPConnection:
    """一条 CDP WebSocket 会话：发命令、按 id 等响应，中间的事件帧直接丢。"""

    def __init__(self, ws_url: str, *, timeout: float = DEFAULT_TIMEOUT):
        self._ws = WebSocket(ws_url, timeout=timeout)
        self._next_id = 0
        self._timeout = timeout
        self.closed = False

    def send(self, method: str, params: dict | None = None, *,
             timeout: float | None = None) -> dict:
        if self.closed:
            raise CDPError("CDP 会话已关闭")
        self._next_id += 1
        msg_id = self._next_id
        payload: dict = {"id": msg_id, "method": method}
        if params:
            payload["params"] = params
        self._ws.send(json.dumps(payload, ensure_ascii=False))
        deadline = time.time() + (timeout or self._timeout)
        while True:
            if time.time() > deadline:
                raise CDPError("%s 超时" % method)
            try:
                item = json.loads(self._ws.recv())
            except WebSocketError as exc:
                raise CDPError("%s 期间连接断开：%s" % (method, exc)) from exc
            if not isinstance(item, dict) or item.get("id") != msg_id:
                continue
            if "error" in item:
                err = item.get("error") or {}
                raise CDPError("%s 失败：%s" % (method, err.get("message") or err))
            return item.get("result") or {}

    def close(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:  # noqa: BLE001
                pass
            self._ws = None
        self.closed = True


class LocalBrowser:
    """一个只在回环上暴露 CDP 的独立浏览器进程。

    用法：

        browser = LocalBrowser().start()
        target = browser.open_page("https://example.com/login")
        ...用户自己登录...
        cookies = browser.cookies()      # 该隔离 context 的全部 Cookie
        browser.close()

    `close()` 会关进程、删临时 profile；**必须**放在 finally 里 —— 抓不到登录态
    也要把窗口和目录收掉，否则用户机器上会攒一堆登录窗口。
    """

    def __init__(self, *, window_size: str = "1280,900",
                 binary: str = "", extra_args: tuple[str, ...] = ()):
        self.binary = binary or find_browser()
        self.window_size = window_size
        self.extra_args = tuple(extra_args)
        self.port = 0
        self.profile_dir = ""
        self.context_id = ""
        self.proc: subprocess.Popen | None = None
        self._browser: CDPConnection | None = None
        self._pages: dict[str, CDPConnection] = {}

    # ---- 状态 ----
    @property
    def alive(self) -> bool:
        """浏览器进程还在不在（用户手动关窗口时立刻变 False）。"""
        return self.proc is not None and self.proc.poll() is None

    def describe(self) -> dict:
        return {"binary": self.binary or "未找到", "port": self.port,
                "profile_dir": self.profile_dir, "alive": self.alive}

    # ---- 生命周期 ----
    def start(self, *, timeout: float = START_TIMEOUT) -> "LocalBrowser":
        """起浏览器并等 CDP 就绪。任何一步失败都先把进程/目录收干净再抛错。"""
        if not self.binary:
            raise BrowserError("本机没有 Chromium 系浏览器（Edge / Chrome），"
                               "本地授权网关起不来")
        try:
            self.profile_dir = tempfile.mkdtemp(prefix="miraihub-auth-")
            self.port = free_port()
            self._spawn()
            self._wait_ready(timeout)
            version = _http_json(self.port, "/json/version")
            ws_url = str(version.get("webSocketDebuggerUrl") or "")
            if not ws_url:
                raise BrowserError("CDP 端点没有 webSocketDebuggerUrl")
            self._browser = CDPConnection(ws_url)
            # 隔离 context：不碰 temp profile 之外任何登录态，关闭时连 Cookie 一起扔。
            created = self._browser.send("Target.createBrowserContext",
                                         {"disposeOnDetach": False})
            self.context_id = str(created.get("browserContextId") or "")
        except Exception:
            self.close()
            raise
        logger.info("本地浏览器已就绪：%s pid=%s CDP=127.0.0.1:%d",
                    os.path.basename(self.binary),
                    getattr(self.proc, "pid", "?"), self.port)
        return self

    def _wait_ready(self, timeout: float) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if _cdp_ready(self.port):
                return
            if not self.alive:
                raise BrowserError(
                    "浏览器启动后立刻退出（%s），检查是否被安全软件拦截"
                    % os.path.basename(self.binary))
            time.sleep(0.3)
        raise BrowserError("浏览器已启动但 %d 端口的 CDP 没就绪" % self.port)

    def _spawn(self) -> None:
        args = [
            self.binary,
            "--remote-debugging-port=%d" % self.port,
            "--user-data-dir=%s" % self.profile_dir,
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            # Edge 首次启动会弹「推荐设置 / 登录以同步」，挡在登录页前面。
            "--disable-features=msEdgeFirstRunExperience,msEdgeIdentity",
            "--window-size=%s" % self.window_size,
            "about:blank",
        ]
        args.extend(self.extra_args)
        if platform.system() == "Linux":
            # 容器里没有 CAP_SYS_ADMIN，沙箱起不来；/dev/shm 常只有 64MB。
            args[1:1] = ["--no-sandbox", "--disable-dev-shm-usage"]
        env = dict(os.environ)
        env.setdefault("MIRAI_AUTH_BROWSER", "1")
        # 输出丢掉：浏览器自己的日志和我们的故障无关，留着只会撑大 logs/。
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL,
                                     env=env,
                                     creationflags=getattr(
                                         subprocess, "CREATE_NO_WINDOW", 0)
                                     if platform.system() == "Windows" else 0)

    def close(self) -> None:
        for conn in list(self._pages.values()):
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        self._pages.clear()
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:  # noqa: BLE001
                pass
            self._browser = None
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.wait(timeout=8)
            except Exception:  # noqa: BLE001 - 退不掉就让它自生自灭
                pass
        profile, self.profile_dir = self.profile_dir, ""
        if profile:
            shutil.rmtree(profile, ignore_errors=True)

    # ---- 页面 ----
    def open_page(self, url: str, *, timeout: float = DEFAULT_TIMEOUT) -> str:
        """在隔离 context 里开一个标签页，返回 targetId。"""
        if self._browser is None:
            raise BrowserError("浏览器还没启动")
        target = self._browser.send("Target.createTarget", {
            "url": url,
            "browserContextId": self.context_id,
        }, timeout=timeout)
        target_id = str(target.get("targetId") or "")
        if not target_id:
            raise BrowserError("创建标签页失败：%s" % (target or "无 targetId"))
        return target_id

    def _page(self, target_id: str) -> CDPConnection:
        conn = self._pages.get(target_id)
        if conn is not None and not conn.closed:
            return conn
        conn = CDPConnection(
            "ws://127.0.0.1:%d/devtools/page/%s" % (self.port, target_id))
        self._pages[target_id] = conn
        return conn

    def evaluate(self, target_id: str, expression: str, *,
                 timeout: float = 15.0):
        """在指定标签页上跑一段 JS，返回可 JSON 序列化的结果。"""
        result = self._page(target_id).send("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        }, timeout=timeout)
        if result.get("exceptionDetails"):
            detail = result["exceptionDetails"]
            text = (detail.get("exception") or {}).get("description") \
                or detail.get("text")
            raise CDPError("页面 JS 出错：%s" % text)
        return (result.get("result") or {}).get("value")

    # ---- Cookie ----
    def cookies(self) -> list[dict]:
        """读本 context 的全部 Cookie（含 httpOnly）。

        先走浏览器级 `Storage.getCookies`（带 contextId，最准）；老版本浏览器
        没有这条命令时回落到页面级 `Network.getAllCookies`，并按 context 过滤。
        """
        if self._browser is not None:
            try:
                result = self._browser.send("Storage.getCookies", {
                    "browserContextId": self.context_id} if self.context_id else {})
                rows = result.get("cookies")
                if isinstance(rows, list):
                    return [row for row in rows if isinstance(row, dict)]
            except CDPError as exc:
                logger.debug("Storage.getCookies 不可用，回落页面级：%s", exc)
        rows = []
        for target_id in list(self._pages):
            try:
                result = self._page(target_id).send("Network.getAllCookies")
            except CDPError:
                continue
            items = result.get("cookies")
            if isinstance(items, list):
                rows.extend(row for row in items if isinstance(row, dict))
        return rows
