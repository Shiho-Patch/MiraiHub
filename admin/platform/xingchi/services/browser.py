"""星驰批量建号的浏览器侧。

## 为什么非得用浏览器

站点的注册/登录都要过 Cloudflare Turnstile。实测：任何由 Playwright
`launch()` 出来的实例都带 `navigator.webdriver = true`，点完复选框会一直
转圈再重置，永远拿不到 token。**只有「正常启动」的浏览器 + CDP 附加**才过。

所以这里的工作流是：

    找可执行文件 → 起 Xvfb（仅 Linux 无 DISPLAY）→ 起 Chromium（带调试端口）
    → Playwright `connect_over_cdp` 附加 → 点 Turnstile → 填表 → 提交

## 跨平台

可执行文件按以下顺序探测，任何一步命中就用：

    XINGCHI_BROWSER 环境变量
    chromium / chromium-browser / google-chrome / google-chrome-stable
    Windows: msedge.exe / chrome.exe（Program Files 两个位宽都查）

Linux 上如果没有 `DISPLAY`，会自己起一个 Xvfb 虚拟显示 —— headless 模式
过不了 Turnstile，必须有「真实窗口」。
"""
from __future__ import annotations

import json
import logging
import os
import platform
import random
import shutil
import socket
import subprocess
import threading
import time
import urllib.request

logger = logging.getLogger("admin.platform.xingchi.browser")

#: 建号时等的上限（秒）。Turnstile 正常 1-3 秒出 token；拿不到就重新点，
#: 不要一次死等 25 秒 —— 实测「3 次 × 25 秒」最坏要 75 秒，而真正成功多半在第 1 次。
TURNSTILE_WAIT_S = 5.0
#: 单次点击后最多重试几次（3 × 5 秒 = 最坏 15 秒，正常 1-3 秒就出）。
#: 原来 5 次 × 8 秒最坏 40 秒/号，而命中几乎都在第 1 次。
TURNSTILE_CLICKS = 3
#: 轮询 token 的间隔（秒）。1 秒粒度会让「1 秒就出」的情况白等半秒以上。
TURNSTILE_POLL_S = 0.25
#: 单个账号从打开页面到提交完成的硬上限
REGISTER_TIMEOUT_S = 120.0

_UA_LINUX = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _which(*names: str) -> str:
    for name in names:
        hit = shutil.which(name)
        if hit:
            return hit
    return ""


def find_browser() -> str:
    """按优先级找一个 Chromium 系可执行文件。找不到返回空串。"""
    env = (os.environ.get("XINGCHI_BROWSER") or "").strip()
    if env and os.path.exists(env):
        return env
    if env:
        hit = shutil.which(env)
        if hit:
            return hit

    names = ["chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome"]
    hit = _which(*names)
    if hit:
        return hit

    if platform.system() == "Windows":
        for base in (os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if not base:
                continue
            for rel in (r"Microsoft\Edge\Application\msedge.exe",
                        r"Google\Chrome\Application\chrome.exe"):
                path = os.path.join(base, rel)
                if os.path.exists(path):
                    return path
    return ""


def has_visible_desktop() -> bool:
    """Linux 上没有 DISPLAY 就是无头环境。

    `BrowserHost._start_display()` 会自动拉起 Xvfb，但那块屏幕只存在于服务端
    进程里、用户看不到也点不到 —— 自动化建号能用，人工登录窗口不能用。
    Windows / macOS 默认有桌面，返回 True。
    """
    return platform.system() != "Linux" or bool(os.environ.get("DISPLAY"))


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.6):
            return True
    except OSError:
        return False


def _cdp_ready(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def _wait(predicate, timeout: float, step: float = 0.5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


class BrowserHost:
    """托管一个常驻的 Chromium（+ Linux 下的 Xvfb），对外暴露 CDP 端点。"""

    #: `ensure()` 的全局锁：并发建号时 N 个 worker 会同时调到它，
    #: 不加锁就是各起各的浏览器、抢同一个 profile，实测这一步会从 5s 变 42s。
    _ENSURE_LOCK = threading.Lock()

    def __init__(self, *, port: int | None = None, profile_dir: str | None = None,
                 private: bool = False):
        self.port = int(port or os.environ.get("XINGCHI_CDP_PORT") or 9333)
        self.profile_dir = profile_dir or os.environ.get("XINGCHI_PROFILE_DIR") or "/tmp/xingchi-chromium-profile"
        self.binary = find_browser()
        self.private = bool(private)
        self._proc: subprocess.Popen | None = None
        self._xvfb: subprocess.Popen | None = None
        self._display: str | None = None

    # ---- 状态 ----
    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def status(self) -> dict:
        return {
            "binary": self.binary or "未找到",
            "platform": platform.system(),
            "cdp_port": self.port,
            "cdp_ready": _cdp_ready(self.port),
            "display": self._display or os.environ.get("DISPLAY") or "",
            "profile_dir": self.profile_dir,
        }

    # ---- 生命周期 ----
    def ensure(self) -> dict:
        """确保 CDP 端点可用；必要时拉起 Xvfb 与 Chromium。

        **必须串行**：并发建号时 N 个 worker 线程会同时进来，都看到 CDP 没就绪
        就各自 `_start_browser()` —— 抢同一个 profile 目录和调试端口，结果是
        浏览器互相踢，实测「启动浏览器」这一步从 5s 涨到 **42.6s**，还顺手把
        `SingletonLock` 清成残局。加了锁之后第一个线程负责起，其余直接看到 ready。
        """
        with BrowserHost._ENSURE_LOCK:
            if _cdp_ready(self.port):
                return self.status()
            if not self.binary:
                raise RuntimeError(
                    "找不到 Chromium 系浏览器。VPS / 容器部署请安装 chromium 与 xvfb，"
                    "或设置环境变量 XINGCHI_BROWSER 指向可执行文件。")

            self._start_display()
            self._start_browser()
            if not _wait(lambda: _cdp_ready(self.port), 30):
                raise RuntimeError(
                    f"Chromium 已启动但 {self.port} 端口的 CDP 未就绪，"
                    f"检查 DISPLAY={self._display or os.environ.get('DISPLAY')} 与 --no-sandbox")
            return self.status()

    def _start_display(self) -> None:
        """Linux 无 DISPLAY 时起一个 Xvfb —— headless 过不了 Turnstile。"""
        if os.environ.get("DISPLAY") or platform.system() != "Linux":
            return
        xvfb = shutil.which("Xvfb")
        if not xvfb:
            raise RuntimeError("Linux 上没有 Xvfb：Turnstile 需要真实窗口。"
                               "请安装 xvfb，或设置 DISPLAY 指向已有的 X 服务。")
        for num in range(99, 110):
            if os.path.exists(f"/tmp/.X{num}-lock"):
                continue
            proc = subprocess.Popen(
                [xvfb, f":{num}", "-screen", "0", "1366x900x24", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.5)
            if proc.poll() is None:
                self._xvfb = proc
                self._display = f":{num}"
                os.environ["DISPLAY"] = self._display
                logger.info("星驰建号：已启动 Xvfb %s", self._display)
                return
        raise RuntimeError("Xvfb 启动失败（:99~:109 都不可用）")

    def _start_browser(self) -> None:
        os.makedirs(self.profile_dir, exist_ok=True)
        # 上次进程被 kill 后 Singleton* 会留在 profile 里，新实例会直接退出、
        # 表现为「Chromium 已启动但 CDP 未就绪」。启动前清掉。
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            stale = os.path.join(self.profile_dir, name)
            try:
                if os.path.islink(stale) or os.path.exists(stale):
                    os.unlink(stale)
            except OSError:
                pass
        args = [
            self.binary,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1366,900",
        ]
        if platform.system() == "Linux":
            # 容器里没 CAP_SYS_ADMIN，沙箱起不来；/dev/shm 通常只有 64MB
            args += ["--no-sandbox", "--disable-dev-shm-usage"]
        if self.private:
            # 独立 profile 已经是隔离会话；再加一层浏览器隐私窗口，
            # 避免用户默认 profile 的登录态串进抓取页。
            args.append("--inprivate" if "msedge" in self.binary.lower() else "--incognito")
        args.append("about:blank")
        env = dict(os.environ)
        if self._display:
            env["DISPLAY"] = self._display
        # 输出落到文件：起不来时（profile 锁、缺库、DISPLAY 错）才有据可查，
        # 丢 DEVNULL 的话只能看到「CDP 未就绪」这一句。
        log_path = os.environ.get("XINGCHI_CHROMIUM_LOG") or "/tmp/xingchi-chromium.log"
        try:
            log = open(log_path, "ab", buffering=0)
        except OSError:
            log = subprocess.DEVNULL  # type: ignore[assignment]
        self._proc = subprocess.Popen(args, stdout=log, stderr=log, env=env)
        logger.info("星驰建号：已启动浏览器 %s（CDP %s，日志 %s）", self.binary, self.port, log_path)

    def shutdown(self) -> None:
        for proc in (self._proc, self._xvfb):
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
        self._proc = self._xvfb = None


# ---------------------------------------------------------------------------
# 建号动作
# ---------------------------------------------------------------------------
_TOKEN_JS = (
    "(() => { const el = document.querySelector('input[name=\"cf-turnstile-response\"]');"
    " return el ? el.value : null; })()"
)


def _pass_turnstile(page, *, clicks: int = TURNSTILE_CLICKS) -> str:
    """点人机验证直到拿到 token。

    必须用 `Input.dispatchMouseEvent` 发真实鼠标事件 —— `element.click()` 造出来的是
    合成事件，Turnstile 的行为分析一眼就能看出来，会一直不给 token。
    """
    box = page.box_of('[data-testid="registration-turnstile"]')
    if not box:
        raise RuntimeError("页面上没有 Turnstile 容器（站点改版？）")
    got = page.evaluate(_TOKEN_JS)
    if got:
        return str(got)

    cx = float(box["x"]) + 28.0
    cy = float(box["y"]) + float(box["height"]) / 2.0
    for _ in range(clicks):
        # 从左上斜着滑到复选框，再点 —— 落点固定但轨迹每次不同
        page.mouse_glide(cx - 40.0, cy - 20.0, cx, cy, steps=10)
        time.sleep(0.2 + random.random() * 0.2)
        page.mouse_click(cx, cy)
        deadline = time.time() + TURNSTILE_WAIT_S
        while time.time() < deadline:
            got = page.evaluate(_TOKEN_JS)
            if got:
                return str(got)
            time.sleep(TURNSTILE_POLL_S)
    raise RuntimeError(f"Turnstile {clicks} 次点击都没拿到 token")


#: QQ 号真实形态：**首位 1~9**（0 开头不是 QQ 号，一眼假），长度 8~11。
#: 用户给的「8~12 位」里 12 位不存在 —— 老号 5~8 位、近年的号 10~11 位，
#: 站方不校验号段归属，取 8~11 最像真人。
QQ_DIGITS_MIN = 8
QQ_DIGITS_MAX = 11

#: 可用的邮箱域名。站方注册**不校验域名归属**，混着用更接近真人形态，
#: 也不会让同一批号在域名上一眼看出一模一样。
EMAIL_DOMAINS = ("@qq.com", "@163.com", "@gmail.com")

_NAME_LETTERS = "abcdefghijklmnopqrstuvwxyz"

#: 真实手机号段（移动 / 联通 / 电信 / 广电）。用 `1[3-9]` 那种简化正则会造出
#: 140~144、160~164、194 这些**不存在**的号段，一眼假。
_MOBILE_PREFIXES = (
    "130", "131", "132", "133", "134", "135", "136", "137", "138", "139",
    "145", "146", "147", "148", "149",
    "150", "151", "152", "153", "155", "156", "157", "158", "159",
    "162", "165", "166", "167",
    "170", "171", "172", "173", "175", "176", "177", "178",
    "180", "181", "182", "183", "184", "185", "186", "187", "188", "189",
    "190", "191", "192", "193", "195", "196", "197", "198", "199",
)


def _random_local_part(domain: str) -> str:
    """按域名生成像真人的 local part。

    QQ：纯数字号，首位非 0（`0455660076` 这种 0 开头的是假号）。
    163：网易真人多是「拼音 / 英文名 + 数字」，如 `zhangwei1988`。
    gmail：常见「名.姓 + 数字」，如 `chen.wei88`。
    """
    if domain == "@qq.com":
        n = random.randint(QQ_DIGITS_MIN, QQ_DIGITS_MAX)
        return str(random.randint(1, 9)) + "".join(
            random.choice("0123456789") for _ in range(n - 1))
    if domain == "@163.com":
        # 163 真人最常见的是**手机号**：11 位、1 开头、第二位 3~9。
        # 但只用 `1[3-9]` 会造出 140~144 / 160~164 / 194 这些**根本不存在的号段**，
        # 所以按真实号段表取前三位。
        return random.choice(_MOBILE_PREFIXES) + "".join(
            random.choice("0123456789") for _ in range(8))
    if domain == "@gmail.com":
        head = "".join(random.choice(_NAME_LETTERS) for _ in range(random.randint(3, 6)))
        tail = "".join(random.choice(_NAME_LETTERS) for _ in range(random.randint(3, 5)))
        digits = "".join(random.choice("0123456789")
                         for _ in range(random.randint(0, 3)))
        return f"{head}.{tail}{digits}"
    # 自定义域名：字母 + 数字
    letters = "".join(random.choice(_NAME_LETTERS) for _ in range(random.randint(6, 9)))
    return letters + "".join(random.choice("0123456789") for _ in range(random.randint(1, 3)))


def _random_email(digits: int = 0, suffix: str = "",
                  avoid: set[str] | None = None) -> str:
    """生成注册邮箱。

    * `digits > 0`：显式指定号段位数，沿用老的纯数字行为（域名取 `suffix`，空则 @qq.com）
    * 否则：域名在 `EMAIL_DOMAINS` 里随机，local part 按域名拟真
    * `avoid`：已存在的邮箱集合（小写）。命中就重生成 —— 撞上已有号时
      `upsert` 会**更新那一行**而不是新建，表现就是「建了 N 个，池子不涨」。
      这是除了 Turnstile 之外第二条会让批量建号白跑的路径。

    旧实现是「7~10 位纯数字 + @qq.com」，会生成 `0455660076@qq.com` 这种
    0 开头的号 —— QQ 根本没有 0 开头的号，人工一看就知道是脚本批量注的。
    """
    domain = (suffix or "").strip()
    if domain and not domain.startswith("@"):
        domain = "@" + domain
    taken = {str(item).strip().lower() for item in (avoid or ()) if str(item).strip()}
    for _ in range(50):
        if digits and digits > 0:
            email = ("".join(random.choice("0123456789") for _ in range(digits))
                     + (domain or "@qq.com"))
        else:
            picked = domain or random.choice(EMAIL_DOMAINS)
            email = _random_local_part(picked) + picked
        if email.lower() not in taken:
            return email
    # 极端情况（号池里几乎占满该域）：加时间戳后缀保证唯一
    picked = domain or random.choice(EMAIL_DOMAINS)
    return _random_local_part(picked) + str(int(time.time() * 1000) % 10000) + picked


def _random_password() -> str:
    body = "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))
    return f"Xc{body}!{random.randint(10, 99)}"


def _wait_turnstile(page, timeout_s: float = 20.0) -> bool:
    """等 Turnstile 容器出现。容器不在 = 页面没真正加载（被 CF 拦 / 白屏 / 超时）。"""
    return page.wait_for(
        "document.querySelector('[data-testid=\"registration-turnstile\"]')",
        timeout=timeout_s,
    )


def _fill_form_js(email: str, password: str) -> str:
    """填邮箱 / 密码 / 确认密码。

    直接 `el.value = x` 不会被 Vue 的 v-model 感知 —— 必须走原生 setter 再派发
    `input` 事件（v-model 监听的就是这个）。
    """
    return (
        "(() => {"
        " const set = (el, v) => {"
        "  const d = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');"
        "  d.set.call(el, v);"
        "  el.dispatchEvent(new Event('input', { bubbles: true }));"
        "  el.dispatchEvent(new Event('change', { bubbles: true }));"
        " };"
        " const inputs = document.querySelectorAll('input');"
        " if (inputs.length < 3) return 'too-few-inputs:' + inputs.length;"
        " set(inputs[0], %s); set(inputs[1], %s); set(inputs[2], %s);"
        " return 'ok';"
        "})()"
    ) % (json.dumps(email), json.dumps(password), json.dumps(password))


_SUBMIT_JS = (
    "(() => {"
    " const btn = Array.from(document.querySelectorAll('button'))"
    "  .find(b => /创建账户|创建帐户|Create Account|Create account|Sign up|注册/"
    "    .test(b.textContent || ''));"
    " if (!btn) return false;"
    " btn.click(); return true;"
    "})()"
)

_READ_STORAGE_JS = (
    "(() => { const o = {}; for (let i = 0; i < localStorage.length; i++)"
    " { const k = localStorage.key(i); o[k] = localStorage.getItem(k); } return o; })()"
)


def register_one(page, *, email: str | None = None, password: str | None = None,
                 timeout_s: float = REGISTER_TIMEOUT_S) -> dict:
    """在给定的 CDP 标签页上注册一个账号，返回 email / password / token。"""
    email = email or _random_email()
    password = password or _random_password()

    # 打开注册页并等 Turnstile 容器真的渲染出来。容器等不到说明这一跳没成，
    # 大概率是 CF 挑战页 / 白屏 —— 重载一次再试，比硬等超时要快。
    loaded = False
    for attempt in range(3):
        page.navigate("https://xingchiapi.com/register")
        # 首屏要下载 SPA bundle + 过 CF 挑战，15s 偶尔不够（实测有个号卡了 40s：
        # 三次 navigate 全超时重来）。给到 20s，后续重试给 12s。
        if _wait_turnstile(page, 20.0 if attempt == 0 else 12.0):
            loaded = True
            break
        time.sleep(0.8)
        logger.info("星驰建号：第 %d 次打开注册页没看到 Turnstile 容器，重试", attempt + 1)
    if not loaded:
        raise RuntimeError(f"注册页没有渲染出 Turnstile（当前标题：{page.title() or '未知'}）")

    _pass_turnstile(page)

    filled = page.evaluate(_fill_form_js(email, password))
    if filled != "ok":
        raise RuntimeError(f"填表单失败：{filled}")
    if not page.evaluate(_SUBMIT_JS):
        raise RuntimeError("找不到注册提交按钮")

    # 先读一次再等：命中时省掉一整轮 sleep。
    deadline = time.time() + 12
    ls: dict = {}
    while time.time() < deadline:
        got = page.evaluate(_READ_STORAGE_JS)
        ls = got if isinstance(got, dict) else {}
        if ls.get("auth_token"):
            break
        time.sleep(0.25)

    if not ls.get("auth_token"):
        body = page.evaluate("document.body.innerText.slice(0, 300)")
        raise RuntimeError(f"注册未成功：{str(body)[:160]}")

    user: dict = {}
    try:
        user = json.loads(ls.get("auth_user") or "{}")
    except Exception:  # noqa: BLE001
        pass
    return {
        "email": email,
        "password": password,
        "auth_token": ls.get("auth_token"),
        "refresh_token": ls.get("refresh_token"),
        "user_id": user.get("id"),
        "balance": user.get("balance"),
    }
