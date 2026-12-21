"""AStudio 本地授权网关：`127.0.0.1` + 动态端口 + 一次性令牌。

## 为什么需要「本地起一个网关」

AStudio 的登录态是**网页会话 Cookie**（`token` + `account_id` + `ssoSessionId`），
它只存在于 `agent.xfyun.cn` 这个源上，官方也没有给第三方留 OAuth / 设备码端点。
过去的做法是把 Cookie 从浏览器里复制出来粘贴进控制台 —— 麻烦，而且很容易
只复制到一半（少了 `account_id` 换票必失败）。

所以授权流程改成「本地起」：

    管理台点「授权登录」
      → 本模块在本机起一个 127.0.0.1 上的只读小服务（端口由内核分配）
        并生成一个一次性令牌
      → 同一次操作里由 `browser_auth` 起一个独立 profile 的浏览器打开登录页
      → 用户在那扇窗口里正常登录（密码 / 扫码 / 手机号都由官方页面自己处理）
      → 服务端通过 CDP 读回该会话的 Cookie，换发 modelBearerToken 后入库
      → 这一页显示「已导入」，浏览器窗口自动关掉

**用户全程不用碰 Cookie**，也看不到任何令牌。

## 这个 HTTP 服务具体干什么

只干三件事，且全是 GET：

    GET /<令牌>/            状态页（浏览器里打开的那一页）
    GET /<令牌>/status      上面那页自己轮询的 JSON
    其它路径                 404（不回任何信息）

没有 POST、没有上传、不落盘、不读数据库。它的价值是「让用户在自己浏览器里
看到进度」，而不是承载凭据 —— 凭据走 CDP，从不经过这个端口。

## 令牌与端口

* 端口：`bind(("127.0.0.1", 0))`，由内核分配，写完即用，不和用户的 8790
  或别的工具抢；
* 令牌：`secrets.token_urlsafe(24)`，写在路径第一段里。同机其它进程就算扫到
  了端口，没有令牌也只能拿到 404 —— 这一页会显示「授权给谁了」，不设防就是
  一条本地信息泄露；
* 生命周期：默认 5 分钟（`ttl`），到点自动收摊；一次授权一个实例，
  新的开始会先把上一个关掉。
"""
from __future__ import annotations

import hmac
import html
import json
import logging
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logger = logging.getLogger("admin.platform.astudio.local_gateway")

#: 一次授权网关的存活时间（秒）。
DEFAULT_TTL_S = 300

#: 状态页轮询节奏（毫秒）。1.5 秒足够「登录完立刻看见成功」，又不刷屏。
_PAGE_POLL_MS = 1500

_STATE_TEXT = {
    "pending": "等待在浏览器里完成登录…",
    "done": "已导入账号，可以关掉这一页了",
    "failed": "授权失败",
    "canceled": "授权已取消",
    "expired": "授权已超时",
}


class Gateway:
    """一个只监听回环的授权状态网关。

    线程安全：`touch()` 可能来自抓取线程，`snapshot()` 来自 HTTP 线程。
    """

    def __init__(self, *, ttl: int = DEFAULT_TTL_S):
        self.token = secrets.token_urlsafe(24)
        self.ttl = max(30, int(ttl))
        self.created = time.time()
        self.port = 0
        #: 进度页上那个「开始登录」按钮点下去要干的事（由调用方注入）。
        #: 为什么不在 `begin` 里直接起浏览器：那样用户点开抽屉就莫名多一个窗口，
        #: 而他没准只是想看看有哪些登录方式。让他自己点那一下。
        self.launcher = None
        self.started = False
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self._state = {
            "state": "pending",
            "account_id": 0,
            "account": "",
            "message": "",
            "error": "",
        }

    # ---- 生命周期 ----
    def start(self) -> "Gateway":
        handler = _make_handler(self)
        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        except OSError as exc:
            raise RuntimeError("本地授权网关端口分配失败：%s" % exc) from exc
        server.daemon_threads = True
        server.allow_reuse_address = True
        self._server = server
        self.port = int(server.server_address[1])
        self._thread = threading.Thread(target=server.serve_forever,
                                        kwargs={"poll_interval": 0.2},
                                        name="astudio-auth-gateway",
                                        daemon=True)
        self._thread.start()
        logger.info("AStudio 本地授权网关已启动：%s（TTL %ds）", self.url, self.ttl)
        return self

    def stop(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        server, self._server = self._server, None
        thread, self._thread = self._thread, None
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001 - 已经关了
                pass
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None:
            try:
                thread.join(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass

    # ---- 状态 ----
    @property
    def url(self) -> str:
        """给用户/前端看的地址（带令牌）。"""
        return "http://127.0.0.1:%d/%s/" % (self.port, self.token)

    @property
    def expired(self) -> bool:
        return time.time() - self.created > self.ttl

    def touch(self, **fields) -> None:
        """更新状态（只认已知键，别把任意字段塞进对外结构）。"""
        with self._lock:
            for key, value in fields.items():
                if key in self._state:
                    self._state[key] = value

    def snapshot(self) -> dict:
        with self._lock:
            data = dict(self._state)
        remaining = max(0, int(self.ttl - (time.time() - self.created)))
        state = str(data.get("state") or "pending")
        started = bool(self.started)
        # 到点了但抓取线程还没收尾：对页面而言就是超时，别让它一直转圈。
        if state == "pending" and remaining <= 0:
            state = "expired"
        # `message` 是本次授权自己写的进度文案（「已在浏览器窗口里打开…」），
        # 比 `_STATE_TEXT` 的粗粒度状态词有用；没写才退回状态词。
        text = str(data.get("message") or "").strip() or _STATE_TEXT.get(state, "")
        if state == "pending" and not started:
            text = "点下面的按钮，在本机打开 AStudio 登录窗口"
        data.update({
            "state": state,
            "text": text,
            "expires_in": remaining,
            "started": started,
            "can_start": bool(self.launcher) and not started and remaining > 0,
        })
        return data

    def launch(self) -> dict:
        """执行「开始登录」（幂等）。返回最新快照。"""
        launcher = self.launcher
        if launcher is None:
            return self.snapshot()
        with self._lock:
            if self.started:
                return self.snapshot()
            self.started = True
        try:
            launcher()
        except Exception as exc:  # noqa: BLE001 - 起不来要把原因写回页面
            logger.warning("AStudio 授权浏览器启动失败：%s", exc)
            self.touch(state="failed", error=str(exc)[:200],
                       message="本机浏览器启动失败：%s" % str(exc)[:160])
        return self.snapshot()

    def check_token(self, value: str) -> bool:
        return bool(value) and hmac.compare_digest(str(value), self.token)


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------
def _make_handler(gateway: Gateway):
    """把一个 handler 类绑到这个实例上（`BaseHTTPRequestHandler` 是按实例化的）。"""

    class _Handler(BaseHTTPRequestHandler):
        server_version = "astudio-auth/1"
        sys_version = ""

        # ---- 路由 ----
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
            path = self.path.split("?", 1)[0]
            if path == "/favicon.ico":
                self._send(204, b"", "text/plain; charset=utf-8")
                return
            parts = [part for part in path.split("/") if part]
            if not parts or not gateway.check_token(parts[0]):
                # 令牌不对就当作不存在：不回任何「你差点对了」的信息。
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            rest = parts[1:]
            if not rest:
                self._send(200, _page_html(gateway).encode("utf-8"),
                           "text/html; charset=utf-8")
                return
            if rest == ["status"]:
                body = json.dumps(gateway.snapshot(), ensure_ascii=False)
                self._send(200, body.encode("utf-8"),
                           "application/json; charset=utf-8")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
            """唯一一个写操作：`POST /<令牌>/start` —— 在本机打开授权浏览器。

            仍然只认回环 + 令牌，没有入参、不落盘。用 POST 是为了让浏览器
            的同源策略把「别的页面顺手 GET 一下就把窗口弹出来」这条路堵住。
            """
            path = self.path.split("?", 1)[0]
            parts = [part for part in path.split("/") if part]
            if len(parts) != 2 or not gateway.check_token(parts[0]) \
                    or parts[1] != "start":
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            body = json.dumps(gateway.launch(), ensure_ascii=False)
            self._send(200, body.encode("utf-8"),
                       "application/json; charset=utf-8")

        # ---- 工具 ----
        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if body:
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # 用户关了页面，正常

        def log_message(self, fmt: str, *args) -> None:  # noqa: D401 - 基类签名
            # 默认实现往 stderr 打日志；这里降到 debug，别刷屏（页面 1.5s 一刷）。
            logger.debug("授权网关 %s - %s", self.address_string(), fmt % args)

    return _Handler


def _page_html(gateway: Gateway) -> str:
    """状态页：纯内联、无外链、无第三方脚本。

    `account` 之类的字段一律用 `textContent` 落进 DOM —— 账号名来自上游，
    拼进 HTML 就是一次 stored XSS。令牌通过 `<script type="application/json">`
    交给脚本（`JSON.parse(textContent)`），不拼进可执行代码里。

    占位替换用 `str.replace` 而不是 `%` 格式化：这一页里有 `width: min(520px, 100%)`
    这种 `%`，用 `%` 格式化会直接把 `)` 当转换符炸掉。
    """
    token = html.escape(gateway.token, quote=True).replace("</", "<\\/")
    return _PAGE_TEMPLATE \
        .replace("__MH_TOKEN__", token) \
        .replace("__MH_POLL_MS__", str(_PAGE_POLL_MS))


_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AStudio 授权 · 本地网关</title>
<style>
  :root { color-scheme: dark light; }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center;
         font: 15px/1.6 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
         background: #0f1115; color: #e6e8ee; padding: 24px; }
  .card { width: min(520px, 100%); background: #171a21; border: 1px solid #262b36;
          border-radius: 16px; padding: 28px 26px; box-shadow: 0 18px 50px rgba(0,0,0,.35); }
  h1 { margin: 0 0 6px; font-size: 18px; letter-spacing: .2px; }
  .sub { margin: 0 0 20px; color: #8b93a7; font-size: 13px; }
  .row { display: flex; align-items: center; gap: 10px; margin: 14px 0; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: #d0a02a;
         box-shadow: 0 0 0 4px rgba(208,160,42,.15); flex: none; }
  .dot.ok { background: #37c07a; box-shadow: 0 0 0 4px rgba(55,192,122,.15); }
  .dot.bad { background: #ef5b5b; box-shadow: 0 0 0 4px rgba(239,91,91,.15); }
  .state { font-weight: 600; }
  .account { color: #8b93a7; font-size: 13px; word-break: break-all; }
  .go { margin: 6px 0 2px; width: 100%; padding: 12px 16px; border: 0;
        border-radius: 10px; background: #3b7de0; color: #fff; font-size: 14.5px;
        font-weight: 600; cursor: pointer; }
  .go:hover { background: #4a8bec; }
  .go[disabled] { opacity: .6; cursor: default; }
  .hint { margin: 18px 0 0; color: #6f778a; font-size: 12.5px; border-top: 1px solid #232833;
          padding-top: 14px; }
  code { background: #21262f; border-radius: 6px; padding: 1px 6px; font-size: 12px; }
</style>
</head><body>
<div class="card">
  <h1>AStudio 浏览器授权</h1>
  <p class="sub">本地授权网关 · 只监听 <code>127.0.0.1</code>，端口与令牌都是本次一次性的</p>
  <div class="row"><span class="dot" id="dot"></span><span class="state" id="state">正在检查…</span></div>
  <div class="account" id="account"></div>
  <button class="go" id="start" hidden>打开 AStudio 登录窗口</button>
  <p class="hint">登录在另一个浏览器窗口里完成。登录成功后这里会自动变绿、
  账号直接进池子，不需要复制任何 Cookie。本页可以随时关掉。</p>
  <p class="hint">为什么是独立窗口：AStudio 的登录会跳到
  <code>sso.xfyun.cn</code>，第三方页面（包括本页）读不到它的会话，
  所以那一步必须由本机受控的浏览器来做。</p>
</div>
<script type="application/json" id="boot">{"token": "__MH_TOKEN__"}</script>
<script>
(() => {
  const boot = JSON.parse(document.getElementById('boot').textContent || '{}');
  const dot = document.getElementById('dot');
  const stateEl = document.getElementById('state');
  const accountEl = document.getElementById('account');
  const startBtn = document.getElementById('start');
  const endpoint = '/' + encodeURIComponent(boot.token) + '/status';
  let timer = null;
  const tick = async () => {
    let data = {};
    try {
      const resp = await fetch(endpoint, { cache: 'no-store' });
      data = await resp.json();
    } catch (e) {
      stateEl.textContent = '本地网关已关闭';
      dot.className = 'dot bad';
      if (timer) clearInterval(timer);
      return;
    }
    const state = String(data.state || 'pending');
    dot.className = 'dot' + (state === 'done' ? ' ok'
      : (state === 'pending' ? '' : ' bad'));
    stateEl.textContent = String(data.text || state);
    const who = String(data.account || '');
    accountEl.textContent = who ? ('账号：' + who) : '';
    startBtn.hidden = !data.can_start;
    if (state !== 'pending' && timer) clearInterval(timer);
  };
  startBtn.addEventListener('click', async () => {
    startBtn.disabled = true;
    startBtn.textContent = '正在打开…';
    try {
      await fetch('/' + encodeURIComponent(boot.token) + '/start', { method: 'POST' });
    } catch (e) { /* 下面 tick 会把真实状态显示出来 */ }
    startBtn.hidden = true;
    tick();
  });
  tick();
  timer = setInterval(tick, __MH_POLL_MS__);
})();
</script>
</body></html>
"""
