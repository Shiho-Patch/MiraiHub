"""AStudio「浏览器授权登录」：本地网关 + 本机浏览器，用户不碰 Cookie。

## 链路

    管理台点「授权登录」
      ↓  POST /api/astudio/auth/begin（后台管理鉴权）
    本模块起两样东西：
      · 本地授权网关（`local_gateway.Gateway`）：127.0.0.1 + 动态端口 + 一次性令牌，
        给用户一个能看的进度页；
      · 独立 profile 的浏览器（`admin/platform/browser_cdp.LocalBrowser`）：
        调试端口同样动态，打开 AStudio 登录页；
      ↓  用户在**那扇窗口**里正常登录（密码 / 扫码 / 手机号都由官方页面自己处理）
    抓取线程每 1 秒通过 CDP 读一次该会话的 Cookie：
      ↓  凑齐 `token` + `account_id`（+ 可选的 `ssoSessionId`）
    `client.exchange_model_token()` 换发 modelBearerToken
      ↓  换到了 → `accounts.import_record()` 入库 → 状态 done
      ↓  换发被拒（会话还没落稳 / 上游报错）→ 继续等，直到 TTL 或连续失败
      ↓
    浏览器窗口关掉，网关页显示「已导入」，前端下一次 poll 判定 authorized

## 为什么不走「官方回调」

AStudio 没有给第三方留 OAuth / 设备码端点，也没有可回调的白名单 —— 它自己的
桌面端也是「打开登录页 → 把 Cookie 和换来的模型凭据写进本机 JSON」。既然登录
只能发生在浏览器里，那「在本机把那次登录的会话取回来」就是唯一干净的路子，
而**取回**不需要用户参与。

## 何时不可用

`available()` 只看一件事：本机有没有 Chromium 系浏览器。没有（典型是 Linux
服务器部署）就返回 `ok=False` + 原因，由路由回落到老路径：本机桌面端登录态
扫描（`webauth.begin`）或粘贴 Cookie（`/auth/cookie`）。**不要**在服务器上
硬起浏览器：那扇窗口用户看不到，登录永远无从谈起。

## 线程与数据库

抓取在独立线程里跑，数据库用 `SessionLocal()` 现开现关 —— 不能把请求线程的
`Session` 带进后台线程（SQLAlchemy 的 Session 不是线程安全的）。状态表是
进程内的 dict，与 `webauth` 的会话表同构（单 worker 部署，够用）。
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import secrets
import threading
import time

from admin.platform.astudio.core import client as astudio_client
from admin.platform.astudio.services import accounts as astudio_accounts
from admin.platform.astudio.services import local_gateway
from admin.platform.astudio.services import webauth

logger = logging.getLogger("admin.platform.astudio.browser_auth")

#: 一次授权最多等多久（与前端 `expires_in` 同一口径）。
TTL_S = webauth.TTL_S
#: 抓取线程轮询间隔（秒）。Cookie 写入是毫秒级的，1 秒足够「登录完立刻成功」。
POLL_S = 1.0
#: 同时存在的授权会话上限（正常只会有一个，多开是误触）。
MAX_SESSIONS = 3
#: 授权成功后，进度页还能显示「已导入」多久（秒）。到点把回环端口一起收掉 ——
#: 一个已经没用的本地监听不该留在机器上。
GATEWAY_LINGER_S = 90

#: 认这些域下的 Cookie：账号面在 `agent.xfyun.cn`，会话 Cookie 同时在
#: `sso.xfyun.cn`（SSO 站）与 `agent.xfyun.cn` 上各有一份；老版本落在
#: `.iflytek.com`。按域名排序取**最贴近页面**的那条，避免同名 Cookie 从
#: 别的域串进来。
_DOMAIN_RANK = (("agent.xfyun.cn", 0), ("xfyun.cn", 1), ("iflytek.com", 2))

#: 登录页（与 `webauth.OFFICIAL_URL` 同一入口，不另立一份）。
LOGIN_URL = webauth.OFFICIAL_URL

_SESSIONS: dict[str, dict] = {}
_LOCK = threading.Lock()


class BrowserAuthError(RuntimeError):
    """本地授权网关起不来（消息是给用户看的一句话，由路由转成 400）。"""


# ---------------------------------------------------------------------------
# 能力探测
# ---------------------------------------------------------------------------
def available() -> dict:
    """本机能不能走「本地起浏览器」这条路。"""
    from admin.platform import browser_cdp

    # 关掉它有实际意义：云上部署不想为了一个可选流程去装 Chromium（镜像会大
    # 一大截、冷启动也慢）。关掉之后 `begin` 会回落到「扫描本机登录态」，
    # 前端仍可用「手机号 + 验证码」那条完全不依赖浏览器的路。
    if str(os.environ.get("ASTUDIO_BROWSER_AUTH", "1")).strip().lower() in (
            "0", "false", "off", "no"):
        return {"ok": False, "browser": "",
                "reason": "已按配置关闭浏览器授权（ASTUDIO_BROWSER_AUTH=0）："
                          "请用「手机号 + 验证码」或「扫描本机登录态」"}
    binary = browser_cdp.find_browser()
    if binary:
        return {"ok": True, "browser": binary,
                "reason": "本机浏览器可独立启动，登录态由 CDP 自动取回"}
    return {
        "ok": False,
        "browser": "",
        "reason": ("本机没有 Chromium 系浏览器（Edge / Chrome），"
                   "本地授权网关起不来：请改用「扫描本机登录态」或粘贴 Cookie"),
    }


# ---------------------------------------------------------------------------
# Cookie → 会话
# ---------------------------------------------------------------------------
def _domain_rank(domain: str) -> int:
    host = str(domain or "").lstrip(".").lower()
    for suffix, rank in _DOMAIN_RANK:
        if host == suffix or host.endswith("." + suffix):
            return rank
    return -1


def _canonical(name: str) -> str:
    """Cookie 名 → 三件套里的键（复用 `webauth.COOKIE_KEYS` 的别名表）。"""
    for target, aliases in webauth.COOKIE_KEYS.items():
        if name in aliases:
            return target
    return ""


def session_from_cookies(cookies) -> dict:
    """从 CDP 返回的 Cookie 列表里取网页会话三件套。

    纯函数：不联网、不写库、**不抛异常**。凑不够一份可用会话时返回空 dict
    —— 调用方据此继续等（用户可能刚打开登录页，Cookie 还没种下来）。
    判定规则见 `_complete`：`account_id` 必需，`token` / `ssoSessionId` 有其一即可。
    """
    best: dict[str, tuple[int, str]] = {}
    for row in cookies or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        value = str(row.get("value") or "")
        if not name or not value:
            continue
        rank = _domain_rank(str(row.get("domain") or ""))
        if rank < 0:
            continue
        key = _canonical(name)
        if not key:
            continue
        prev = best.get(key)
        if prev is None or rank < prev[0]:
            best[key] = (rank, value)
    found = {key: pair[1] for key, pair in best.items()}
    return _complete(found)


def _complete(found: dict) -> dict:
    """够不够组成一份可用会话。

    **`token` 不是必需的**（2026-12-19 实测）：登录后网页上只有
    `ssoSessionId` + `account_id` 两条 Cookie，拿它们直接打
    `points/balance` / `membership/me` / `auth/bearer-token` 全部通过
    （`build_cookie_header` 里 `token` 本来就是「有则带」）。
    旧规则「token + account_id 缺一不可」会把真实登录判成「没登录」。
    """
    if not found.get("account_id"):
        return {}
    if not (found.get("token") or found.get("sso_session_id")):
        return {}
    return found


#: 读页面存储（网页控制台把会话放在这里，见 `session_from_storage`）。
_STORAGE_JS = """(() => {
  const dump = (store) => {
    if (!store) return {};
    const out = {};
    for (let i = 0; i < store.length; i++) {
      const key = store.key(i);
      out[key] = store.getItem(key) || '';
    }
    return out;
  };
  try { return { local: dump(localStorage), session: dump(sessionStorage) }; }
  catch (e) { return { local: {}, session: {} }; }
})()"""


def session_from_storage(local, session=None) -> dict:
    """从 localStorage / sessionStorage 里取会话三件套。

    ## 为什么要有这条路

    换版/换入口之后会话位置会漂：桌面端把 `token` / `ssoSessionId` /
    `accountId` 写进 `astron-session.json`，网页控制台某一版也可能把其中
    几项放进前端存储。多读一处比「因为没读到就说没登录」便宜得多，
    判据仍然是随后的换票。

    （2026-12-19 实测：网页上真正可用的是 Cookie 里的 `ssoSessionId` +
    `account_id`，`token` 根本没有 —— 见 `_complete`。）

    纯函数：不联网、不抛异常；`accountId` 是数字也照收（桌面端写的就是数字）。
    值若是 JSON 串（有些版本把整套会话塞进一个键），会拆开再找一遍。
    """
    found: dict[str, str] = {}

    def _push(blob, depth: int = 0) -> None:
        if not isinstance(blob, dict) or depth > 2:
            return
        for key, value in blob.items():
            canon = _canonical(str(key).strip())
            if canon and canon not in found:
                text = _clean_value(value)
                if text:
                    found[canon] = text
                    continue
            # 嵌套 JSON：{"astron": {"token": …, "accountId": …}}
            text = str(value or "").strip()
            if text[:1] in "{[":
                try:
                    nested = json.loads(text)
                except (TypeError, ValueError):
                    continue
                if isinstance(nested, dict):
                    _push(nested, depth + 1)

    _push(session or {})
    _push(local or {})
    complete = _complete(found)
    if not complete:
        # 精确键名没命中时再兜一层模糊匹配：换版/换入口后键名可能变成
        # `accessToken` / `uid` 之类。**换票那一步才是真正的判据**，
        # 猜错顶多是换票失败（会如实报给用户），不会把别人的号认进来。
        fuzzy: dict[str, str] = {}

        def _collect(blob, depth: int = 0) -> None:
            if not isinstance(blob, dict) or depth > 2:
                return
            for key, value in blob.items():
                text = _clean_value(value)
                if text:
                    fuzzy.setdefault(str(key), text)
                raw = str(value or "").strip()
                if raw[:1] in "{[":
                    try:
                        nested = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(nested, dict):
                        _collect(nested, depth + 1)

        _collect(session or {})
        _collect(local or {})
        guess = _fuzzy_session(fuzzy)
        return guess if guess else {}
    return complete


#: 模糊匹配用的键名（归一后：小写、去下划线和连字符）。
_TOKEN_KEY_HINTS = ("token", "accesstoken", "authtoken", "bearer", "idtoken")
_ACCOUNT_KEY_HINTS = ("accountid", "account", "uid", "userid", "useraccountid")


def _normalize_key(name: str) -> str:
    return "".join(ch for ch in str(name or "").lower() if ch.isalnum())


def _fuzzy_session(blob: dict) -> dict:
    """按键名语义猜会话（仅在精确键名没命中时使用）。"""
    token = ""
    account = ""
    for key, value in (blob or {}).items():
        norm = _normalize_key(key)
        text = str(value or "").strip()
        if not norm or not text or text[:1] in "{[":
            continue
        if not token and norm in _TOKEN_KEY_HINTS:
            # token 不像数字/布尔：太短的也先排除（`loginMethod=3` 这种）
            if len(text) >= 8 and not text.isdigit():
                token = text
        if not account and norm in _ACCOUNT_KEY_HINTS:
            # 账号标识只可能是纯数字或短标识串，不能是别的 JSON/句子
            if text.isdigit() or (6 <= len(text) <= 64 and all(
                    ch.isalnum() or ch in "-_" for ch in text)):
                account = text
    if not token or not account:
        return {}
    return {"token": token, "account_id": account}


def _clean_value(value) -> str:
    """存储值 → 干净字符串（去 JSON 引号、去空白；数字照收）。"""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    text = str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def session_from_page(cookies, storage) -> tuple[dict, str]:
    """合并两种来源，返回 `(会话, 来源说明)`。

    优先级：**前端存储 > Cookie**。存储里的是应用自己认的那份（也是桌面端
    落盘的那份）；Cookie 只在前端存储读不到时兜底（老版本页面 / 其它入口）。
    """
    blob = storage if isinstance(storage, dict) else {}
    from_store = session_from_storage(blob.get("local"), blob.get("session"))
    if from_store:
        return from_store, "storage"
    from_cookie = session_from_cookies(cookies)
    if from_cookie:
        return from_cookie, "cookie"
    return {}, ""


# ---------------------------------------------------------------------------
# 会话表
# ---------------------------------------------------------------------------
def owns(auth_id: str) -> bool:
    """这个 auth_id 是不是本地网关发起的（否则路由交给 `webauth`）。"""
    with _LOCK:
        return str(auth_id or "") in _SESSIONS


def _public(session: dict) -> dict:
    remaining = max(0, int(TTL_S - (time.time() - session["created"])))
    return {
        "auth_id": session["auth_id"],
        "mode": "local-gateway",
        "status": session["status"],
        "account_id": int(session.get("account_id") or 0),
        "account": session.get("account") or "",
        "message": session.get("message") or "",
        "error": session.get("error") or "",
        "expires_in": remaining,
        "poll_interval": 2,
    }


def _drop(session: dict) -> None:
    """收掉一次授权的所有资源（浏览器进程 / 临时 profile / 回环端口）。"""
    _close_browser(session)
    _close_gateway(session)


def _sweep() -> None:
    """把过期 / 已收尾的会话从表里摘掉（它们自己会把资源关掉）。"""
    now = time.time()
    stale: list[dict] = []
    with _LOCK:
        for auth_id, session in list(_SESSIONS.items()):
            finished = session["status"] != "pending"
            expired = now - session["created"] > TTL_S
            if expired and session["status"] == "pending":
                session["status"] = "failed"
                session["message"] = "授权超时（%d 分钟），请重新发起" % (TTL_S // 60)
            if expired or (finished and now - session["created"] > TTL_S * 2):
                stale.append(_SESSIONS.pop(auth_id))
    for session in stale:
        _drop(session)


# ---------------------------------------------------------------------------
# 发起
# ---------------------------------------------------------------------------
def begin() -> dict:
    """起本地授权网关，返回给前端的第一步回执。

    **不在这一步起浏览器**：用户点开「授权登录」可能只是想看看，直接弹一个
    浏览器窗口太粗暴。回执里给的是本地网关地址，用户在那个页面上点一下
    「打开 AStudio 登录窗口」才真正起浏览器（`local_gateway` 的 `launcher`）。

    失败一律抛 `BrowserAuthError`（路由会转成 400 并回落老路径）。
    """
    from admin.platform import browser_cdp

    _sweep()
    with _LOCK:
        over_cap = len([s for s in _SESSIONS.values() if s["status"] == "pending"]) >= MAX_SESSIONS
    if over_cap:
        raise BrowserAuthError("已经有多条授权在等登录，请先完成或取消其中一条")

    info = available()
    if not info["ok"]:
        raise BrowserAuthError(str(info["reason"]))

    auth_id = secrets.token_urlsafe(18)
    session: dict = {
        "auth_id": auth_id,
        "created": time.time(),
        "status": "pending",
        "account_id": 0,
        "account": "",
        "message": "",
        "error": "",
        "browser": None,
        "gateway": None,
        "thread": None,
        "target": "",
        "stop": threading.Event(),
    }

    gateway = local_gateway.Gateway(ttl=TTL_S)
    try:
        gateway.start()
    except RuntimeError as exc:
        raise BrowserAuthError(str(exc)) from exc
    session["gateway"] = gateway
    gateway.launcher = lambda: _launch(session)
    gateway.touch(message="点下面的按钮，在本机打开 AStudio 登录窗口")

    with _LOCK:
        _SESSIONS[auth_id] = session
    thread = threading.Thread(target=_watch, args=(session,),
                              name="astudio-auth-%s" % auth_id[:8],
                              daemon=True)
    session["thread"] = thread
    thread.start()

    logger.info("AStudio 本地授权已开始：%s（网关 %s，浏览器 %s 待用户点开）",
                auth_id, gateway.url, os.path.basename(info["browser"]))
    return {
        "ok": True,
        "auth_id": auth_id,
        "mode": "local-gateway",
        "status": "pending",
        # 这一步只有本地网关页，浏览器窗口要用户在那页上点一下才起。
        "opened": False,
        "url": gateway.url,
        "port": gateway.port,
        "browser": os.path.basename(info["browser"]),
        "expires_in": TTL_S,
        "poll_interval": 2,
        "hint": ("在本机打开这个地址 → 点「打开 AStudio 登录窗口」→ 在那扇窗口里"
                 "登录。登录完自动导入，不用复制 Cookie（AStudio 的登录在 "
                 "sso.xfyun.cn，普通网页拿不到它的会话，只能由本机浏览器完成）"),
    }


# ---------------------------------------------------------------------------
# 抓取线程
# ---------------------------------------------------------------------------
def _launch(session: dict) -> None:
    """进度页上点了「开始登录」：起本机浏览器并打开 AStudio 登录页。

    幂等（重复点不会起第二台）；失败向上抛，由 `Gateway.launch` 写回状态。
    """
    from admin.platform import browser_cdp

    if session.get("browser") is not None:
        return
    info = available()
    if not info["ok"]:
        raise BrowserAuthError(str(info["reason"]))
    browser = browser_cdp.LocalBrowser(binary=info["browser"])
    try:
        browser.start()
        target = browser.open_page(LOGIN_URL, timeout=25.0)
    except Exception as exc:  # noqa: BLE001 - 起不来别留半台进程
        try:
            browser.close()
        except Exception:  # noqa: BLE001
            pass
        raise BrowserAuthError("本机浏览器启动失败：%s" % str(exc)[:200]) from exc
    session["browser"] = browser
    session["target"] = target
    gateway = session.get("gateway")
    if gateway is not None:
        gateway.touch(message="已在浏览器窗口里打开 AStudio 登录页，请在那里登录")
    logger.info("AStudio 授权：本地浏览器已就绪 auth=%s（%s）",
                session["auth_id"], os.path.basename(info["browser"]))


def _finish(session: dict, status: str, *, message: str = "",
            account_id: int = 0, account: str = "") -> None:
    """收尾：写状态、停抓取线程、关浏览器；网关留一会儿让进度页说明原因。

    立刻关网关的话，用户看到的永远只是「本地网关已关闭」，而不是
    「浏览器窗口被关了，请再点一次」这种能照做的提示。15 秒够看一眼。
    """
    session["status"] = status
    if message:
        session["message"] = message
    if account_id:
        session["account_id"] = account_id
    if account:
        session["account"] = account
    session["stop"].set()
    _close_browser(session)
    gateway = session.get("gateway")
    if gateway is not None:
        try:
            gateway.touch(state="failed" if status != "done" else "done",
                          message=message or "")
        except Exception:  # noqa: BLE001
            pass
    _later(GATEWAY_LINGER_S, lambda: _close_gateway(session))


def _later(seconds: float, fn) -> None:
    """延时执行（守护线程）：不能挡住进程退出，也不能拖住测试。"""
    timer = threading.Timer(seconds, fn)
    timer.daemon = True
    timer.start()


def _close_browser(session: dict) -> None:
    browser, session["browser"] = session.get("browser"), None
    if browser is None:
        return
    try:
        browser.close()
    except Exception:  # noqa: BLE001 - 清理失败不影响结论
        logger.debug("收浏览器失败", exc_info=True)


def _close_gateway(session: dict) -> None:
    gateway, session["gateway"] = session.get("gateway"), None
    if gateway is None:
        return
    try:
        gateway.stop()
    except Exception:  # noqa: BLE001
        logger.debug("收授权网关失败", exc_info=True)


def _watch(session: dict) -> None:
    """抓取循环：读前端存储 / Cookie → 换票 → 入库。整段异常都不许把线程炸掉。

    两条来源都读，是因为 AStudio 网页控制台把会话放在 localStorage
    （`token` / `ssoSessionId` / `accountId`），Cookie 里只有 WAF 那些无关项；
    换到别的入口时又可能反过来。两样都拿不到就继续等，不误判成功。
    """
    stop: threading.Event = session["stop"]
    deadline = session["created"] + TTL_S
    attempts = 0
    inspected = False
    try:
        while not stop.wait(POLL_S):
            if time.time() > deadline:
                logger.info("AStudio 授权超时：最近一次现场 %s",
                            session.get("last_seen") or "（页面没打开）")
                _finish(session, "failed",
                        message="授权超时（%d 分钟），请重新发起" % (TTL_S // 60))
                return
            browser = session.get("browser")
            if browser is None:
                # 用户还没在进度页上点「打开 AStudio 登录窗口」，继续等（受 TTL 约束）。
                continue
            if not browser.alive:
                _finish(session, "failed",
                        message="浏览器窗口已关闭；要重新授权请再点一次「授权登录」")
                return
            try:
                cookies = browser.cookies()
            except Exception as exc:  # noqa: BLE001 - 页面还在跳转时正常
                logger.debug("读 Cookie 失败（继续等）：%s", exc)
                cookies = []
            storage = _read_storage(browser, session.get("target") or "")
            web_session, origin = session_from_page(cookies, storage)
            if not web_session:
                seen = _inspect(cookies, storage)
                session["last_seen"] = seen
                if not inspected:
                    inspected = True
                    logger.info("AStudio 授权：等待登录中（%s）", seen)
                continue
            attempts += 1
            gateway = session.get("gateway")
            if gateway is not None and attempts == 1:
                gateway.touch(message="已拿到登录态（%s），正在换发模型凭据…"
                              % ("前端存储" if origin == "storage" else "Cookie"))
                logger.info("AStudio 授权：从前端存储/页面里拿到会话（来源=%s，"
                            "account_id 长度=%d）", origin,
                            len(str(web_session.get("account_id") or "")))
            try:
                key = astudio_client.exchange_model_token(web_session)
            except Exception as exc:  # noqa: BLE001 - 会话可能还没落稳
                message = getattr(exc, "message", None) or str(exc)
                logger.info("AStudio 换发凭据未成功（第 %d 次）：%s", attempts, message)
                if attempts >= 3:
                    _finish(session, "failed",
                            message="换发模型凭据失败：%s" % str(message)[:200])
                    return
                # 前两次失败继续等：用户可能刚登录、Cookie 已种下但服务端还没认。
                if gateway is not None:
                    gateway.touch(message="换发模型凭据重试中：%s" % str(message)[:120])
                stop.wait(1.5)
                continue
            _import(session, web_session, key)
            return
    except Exception as exc:  # noqa: BLE001 - 线程顶层必须兜住
        logger.exception("AStudio 授权抓取线程异常")
        _finish(session, "failed", message="授权抓取异常：%s" % str(exc)[:200])


def _read_storage(browser, target: str) -> dict:
    """读页面 localStorage / sessionStorage（页面还没加载完时返回空）。"""
    if not target:
        return {}
    try:
        data = browser.evaluate(target, _STORAGE_JS)
    except Exception as exc:  # noqa: BLE001 - 导航中/页面已关都算正常
        logger.debug("读页面存储失败（继续等）：%s", exc)
        return {}
    return data if isinstance(data, dict) else {}


def _inspect(cookies, storage) -> dict:
    """当前页面的「现场」：存储键名 + Cookie 域名（**不含任何值**）。

    「登录了却没反应」的第一现场就是它：能直接看出会话在 localStorage
    还是 Cookie、键名对不对、域名是不是被白名单挡了。
    """
    local = (storage or {}).get("local") or {}
    sess = (storage or {}).get("session") or {}
    keys = sorted(str(name) for name in list(local) + list(sess))
    domains = sorted({str(row.get("domain") or "") for row in (cookies or [])
                      if isinstance(row, dict)})
    return {"storage_keys": keys[:20], "cookie_domains": domains[:8]}


def _import(session: dict, web_session: dict, key: str) -> None:
    """换到模型凭据 → 入库 → 收尾。"""
    account_id = str(web_session.get("account_id") or "")
    record = {
        "key": key,
        "session_token": str(web_session.get("token") or ""),
        "account_id": account_id,
        "sso_session_id": str(web_session.get("sso_session_id") or ""),
        "uid": account_id,
        "source": "browser",
    }
    from admin.db import SessionLocal

    db = SessionLocal()
    try:
        account, created = astudio_accounts.import_record(db, record)
        name = account.name or ""
        row_id = int(account.id or 0)
    except Exception as exc:  # noqa: BLE001 - 入库失败要如实报，不要装作成功
        logger.exception("AStudio 授权入库失败")
        _finish(session, "failed", message="账号入库失败：%s" % str(exc)[:200])
        return
    finally:
        db.close()

    gateway = session.get("gateway")
    if gateway is not None:
        gateway.touch(state="done", account_id=row_id, account=name,
                      message="已导入账号")
    session["account_id"] = row_id
    session["account"] = name
    session["status"] = "done"
    session["message"] = "已导入账号"
    session["stop"].set()
    # 先关浏览器（窗口留着会挡住「已导入」的结果），再留一段时间关网关：
    # 进度页还要靠它把「成功」显示给用户，立刻关掉就成了一片报错。
    _later(1.5, lambda: _close_browser(session))
    _later(GATEWAY_LINGER_S, lambda: _close_gateway(session))
    logger.info("AStudio 授权完成：auth=%s account=%s（%s）", session["auth_id"],
                row_id, "新建" if created else "更新")


# ---------------------------------------------------------------------------
# 轮询 / 取消
# ---------------------------------------------------------------------------
def poll(auth_id: str) -> dict:
    """前端轮询：pending / done / failed / canceled。"""
    _sweep()
    with _LOCK:
        session = _SESSIONS.get(str(auth_id or ""))
    if session is None:
        # 与 `webauth` 同口径：认不出的 auth_id 一律按过期（前端判 failed）。
        return {"status": "expired", "auth_id": str(auth_id or ""),
                "mode": "local-gateway",
                "message": "授权会话不存在或已过期（服务重启会中断进行中的授权，"
                           "重新点一次「授权登录」即可）"}
    return _public(session)


def cancel(auth_id: str) -> dict:
    """取消：关浏览器、关网关、标记 canceled。"""
    with _LOCK:
        session = _SESSIONS.get(str(auth_id or ""))
    if session is None:
        return {"status": "expired", "auth_id": str(auth_id or ""),
                "mode": "local-gateway"}
    if session["status"] == "pending":
        session["status"] = "canceled"
        session["message"] = "授权已取消"
        session["stop"].set()
        _drop(session)
    return _public(session)


def shutdown() -> None:
    """进程退出时收摊：别把浏览器和回环端口留在机器上。"""
    with _LOCK:
        sessions = list(_SESSIONS.values())
        _SESSIONS.clear()
    for session in sessions:
        session["stop"].set()
        _drop(session)


atexit.register(shutdown)


def active() -> dict:
    """调试/诊断用：当前还活着的授权（不含任何凭据）。"""
    with _LOCK:
        return {
            "count": len(_SESSIONS),
            "items": [{"auth_id": s["auth_id"], "status": s["status"],
                       "opened": time.strftime("%H:%M:%S", time.localtime(s["created"])),
                       "account": s.get("account") or ""}
                      for s in _SESSIONS.values()],
        }
