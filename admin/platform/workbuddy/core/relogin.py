"""用已存的登录 cookie（OneID jar）走纯 HTTP 重登 —— 不需要浏览器、不需要发码。

为什么要有这条路
================
上游会**批量吊销 refreshToken 对应的会话**（issue #296：`invalid_grant:
refresh token revoked`），但 `accessToken` 靠无状态验签还能多撑几天。
结果是号看起来还活着，实际已经"不可续期"。

而**重新走一遍授权链**拿到的是一套全新签发的凭证，不依赖 refreshToken
是否还活着 —— 这是唯一能真正续命的方式。以前只有两种办法：
短信（要手机号要收码）、官方页面接力（要浏览器）。

这条链把第三种办法做出来了：只要这个号**曾经**在网关自己的进程里登录成功过
（那一刻 console 会话 cookie 落在 `sess.client` 里，已被 `oneid_jar` 存下来），
以后每次重登都是 3~6 个 HTTP 请求，1~2 秒。

链路（与 `wb_login.start_login` 第 1~5 步一致，只是不发码）
--------------------------------------------------------
    1  POST /v2/plugin/auth/state           -> plugin_state
    2  GET  /console/auth/login?state=      -> 302 Keycloak
    3  GET  <Keycloak 登录页>               -> 已认证时这里就是 30x 放行
    4  GET  <broker/oneid/login>            -> 303 OneID /v1/authorize?state=S1
    5  GET  <OneID /v1/authorize>           -> 有 OneID 会话时 302 带 code
    6  GET  <broker/oneid/endpoint?code=...> -> 立起 console 会话
    7  GET  /console/auth/login?state=      -> 绑设备 state
    8  GET  /v2/plugin/auth/token?state=    -> 凭证

第 3 步是最常见的成功分支：**jar 里有 `session` 时 Keycloak 直接 301 放行**，
连 OneID 都不用碰。

三条容易踩的坑（都是实测出来的）
--------------------------------
* **不能从 `plugin_auth_url` 起手**。那是
  `www.workbuddy.cn/login?platform=...&state=...`，给浏览器打开的 SPA 页面，
  301 到 `/login/` 返回 23KB HTML 外壳，js 从 localStorage 读 token 自己完成绑定。
  httpx 重放它永远只拿到页面骨架。
* **换 jar 之后必须重铺链**。`oneid_state`(S1) 属于铺链时那个会话，用空 jar
  铺出来的 S1 回调对不上。
* **Keycloak 30x 是成功信号**，不是失败。已有会话时它不渲染登录表单。
"""
from __future__ import annotations

import json
import logging
import re
import urllib.parse

logger = logging.getLogger("admin.relogin")

#: 上游登录页的 host。落在这些 host 上 = OneID 会话已经不认了。
LOGIN_HOSTS = ("account.tencent.com", "oauth2.account.tencent.com",
               "xui.ptlogin2.qq.com", "graph.qq.com")

#: 落点里出现这些片段 = 被送回登录页（同站路径）。
LOGIN_PATHS = ("/login", "/signin", "/passport", "/auth/login")

#: Keycloak 会话 cookie 前缀。这套部署实际用的是 `session` / `session_2`
#: （配合 `cb_login_mode=v2` / `cb_login_realm=copilot`），
#: 老部署是 `KEYCLOAK_SESSION` / `KEYCLOAK_IDENTITY` —— 两种都要认。
KEYCLOAK_PREFIX = "KEYCLOAK"
SESSION_NAMES = frozenset({
    "session", "session_2", "keycloak_session", "keycloak_identity",
    "auth_session", "cb_session",
})


def _mask(uid: str) -> str:
    return uid if len(uid) <= 8 else f"{uid[:8]}…"


def _has_session_cookie(sess) -> list[str]:
    names = {c.name for c in sess.client.cookies.jar}
    hits = sorted(n for n in names
                  if n.upper().startswith(KEYCLOAK_PREFIX)
                  or n.lower() in SESSION_NAMES)
    return hits


def _restage(sess, wb_login, result: dict) -> None:
    """第 2~5 步：在**当前 jar** 上把授权链重铺一遍。

    复用 `start_login` 每一步的规则，不自己手写重定向 —— 手写 `_follow`
    会停在 Keycloak 的 200 HTML 处，永远走不到 broker 入口。
    """
    host = wb_login.HOST
    domain = urllib.parse.urlparse(host).netloc

    r = sess.client.get(
        f"{host}/console/auth/login",
        params={"platform": "workbuddy", "state": sess.plugin_state,
                "domain": domain},
        headers=sess._headers({"X-Domain": domain}))
    kc = r.headers.get("location")
    if not kc:
        raise RuntimeError(f"未取得 Keycloak 授权地址（HTTP {r.status_code}）")
    sess.kc_url = urllib.parse.urljoin(host, kc)

    r = sess.client.get(sess.kc_url,
                        headers=sess._headers({"Accept": "text/html,*/*"}))
    result["keycloak_page"] = r.status_code

    # 关键分支：已有 console 会话时 Keycloak 不渲染登录表单，直接 30x 放行。
    loc = r.headers.get("location")
    if loc:
        result["keycloak_says"] = "已认证（30x 放行，不需要 OneID）"
        sess._follow(urllib.parse.urljoin(host, loc), referer=sess.kc_url)
        result["needs_oneid"] = False
        return

    m = re.search(r'data-idp="oneid"[^>]*href="([^"]+)"', r.text)
    if not m:
        raise RuntimeError(
            f"Keycloak 既没放行也没给 OneID 入口（HTTP {r.status_code}）——"
            f"登录页结构可能变了")
    sess.broker_url = urllib.parse.urljoin(host, m.group(1).replace("&amp;", "&"))

    r = sess.client.get(sess.broker_url,
                        headers=sess._headers({"Accept": "text/html,*/*"},
                                              referer=sess.kc_url))
    authorize = r.headers.get("location")
    if not authorize:
        raise RuntimeError(f"OneID 未返回授权地址（HTTP {r.status_code}）")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(authorize).query)
    sess.oneid_state = (q.get("state") or [""])[0]
    if not sess.oneid_state:
        raise RuntimeError("OneID 授权地址缺少 state")
    sess.oneid_authorize_url = authorize
    result["oneid_state"] = sess.oneid_state[:8] + "…"
    result["needs_oneid"] = True


def _finish_without_sms(sess, wb_login, result: dict) -> dict | None:
    """第 5~8 步：OneID 会话在的话，不发码就能拿到凭证。"""
    authorize = getattr(sess, "oneid_authorize_url", "")
    if not authorize:
        return None

    r = sess.client.get(authorize,
                        headers=sess._headers({"Accept": "text/html,*/*"}))
    loc = r.headers.get("location") or ""
    result["authorize_status"] = r.status_code
    if loc:
        u = urllib.parse.urlparse(loc)
        result["authorize_landed"] = (u.netloc + u.path)[:90]
    else:
        result["authorize_landed"] = f"HTTP {r.status_code}（无跳转）"

    if "code=" not in loc:
        return None

    callback = urllib.parse.urljoin(wb_login.HOST, loc)
    sess._follow(callback, referer=authorize)
    result["keycloak_cookies"] = _has_session_cookie(sess)
    if not result["keycloak_cookies"]:
        result["hint"] = ("拿到 code 但没立起 console 会话 —— "
                          "broker 回调被拒，把 authorize_landed 贴出来。")
        return None

    wb_login._bind_device_state(sess)
    return wb_login.fetch_credential_by_state(sess.plugin_state)


def _apply_device_hint(sess, uid: str, db=None) -> str:
    """把该号**自己的那套设备身份**塞回登录会话。

    为什么必须换回来：设备身份是「一个号一台机器」，绑在凭证里。重登如果
    带着登录器现造的那套新值上去，等于告诉上游「这个号换机器了」—— 比不重登
    更糟。所以重登**先**把库里这套读出来覆盖掉会话的新档案。

    取值顺序：
        1 库里该 uid 的凭证档案（`auth.device` / 平铺 deviceId+qimei36）
        2 老数据只有 qimei36（更早的版本）→ 至少把 qimei36 换回去
        3 什么都没有 → 保留会话现造的那套（新号第一次进来就是这样）

    取不到也**不抛异常**：设备身份是附加项，不能挡住重登。
    """
    from admin.platform.workbuddy.core import device_id

    prof: dict = {}
    if db is not None and uid:
        try:
            from admin.models import Account

            account = (db.query(Account)
                       .filter(Account.platform == "workbuddy")
                       .filter(Account.uid == uid).first())
            if account is not None:
                data = json.loads(account.auth_json or "{}")
                prof = device_id.profile_of(data)
        except Exception:                                      # noqa: BLE001
            prof = {}
    if prof.get("deviceId"):
        sess.device_profile = prof
        sess.device_auth = {device_id.PROFILE_KEY: prof}
        sess.device_uid = uid
        sess.qimei_hint = str(prof.get("qimei36") or sess.qimei_hint or "")
        return str(prof.get("deviceId") or "")

    # 老数据：只有 qimei36，没有完整档案。把它换成该号历史值，别用新造的。
    try:
        from admin.platform.workbuddy.core import qimei

        hint = qimei.for_account(uid)
    except Exception:                                          # noqa: BLE001
        return ""
    if hint:
        sess.qimei_hint = hint
    return ""


def _persist_jar(db, uid: str, sess, result: dict) -> int:
    """把当前会话的 cookie 回存（**失败吞掉**，只记日志与 result）。

    为什么这一步不能省
    ----------------
    授权链每跑一次，console / Keycloak 的会话 cookie 都会被服务端滚一遍。
    原实现只在「短信登录成功」那一刻存过 jar，之后**所有**重登都把新会话丢掉
    （`finally: sess.close()`）—— 库里永远是第一次导入的副本。

    后果是链式的：只要上游在重建会话时作废旧的 `session`，下一次重登必然
    `NO-ONEID-SESSION`，而且**永远不会自愈**；`jar_age_days` 无限增长，
    面板还会一直提示「jar 已 N 天未更新，补一次导入就好」—— 补了也没用，
    因为下一次重登还是把新的丢掉。issue #296 里「jar 保活不可靠」就是这个。

    存不下也不能让重登结论失效：jar 是**加速器**，凭证才是结果。
    """
    if db is None or not uid:
        return 0
    try:
        from admin.platform.workbuddy.core import oneid_jar

        count = oneid_jar.save(db, uid, sess.client)
        result["jar_saved"] = count
        return count
    except Exception as exc:                                   # noqa: BLE001
        logger.warning("jar 回存失败 uid=%s: %s", _mask(uid), exc)
        result["jar_save_error"] = f"{type(exc).__name__}: {exc}"[:120]
        return 0


def relogin(uid: str, cookies: list[dict], *, db=None, save_jar: bool = True,
            apply_credential: bool = False, trace: bool = False) -> dict:
    """用给定 cookie 走一遍纯 HTTP 重登，返回结果字典。

    `apply_credential=True` 时把换到的凭证写回账号（真·自动重登）。
    **绝不抛异常** —— 调用方是调度器，一个号的失败不能打断整轮。

    关于 `save_jar`：默认 **True**。每跑一次授权链，服务端都会把会话 cookie
    滚一遍，回存之后下一次重登才拿到「最新的那份」。默认 False 的年代，
    jar 永远停在第一次导入那一刻 —— 详见 `_persist_jar` 的说明。
    """
    from admin.platform.workbuddy.core import oneid_jar, wb_login

    result: dict = {"uid": _mask(uid), "cookies": len(cookies)}
    sess = None
    try:
        sess = wb_login.start_login(prefer_v2=False)
        _apply_device_hint(sess, uid, db)
        sess.client.cookies = oneid_jar.inject(cookies)
        _restage(sess, wb_login, result)
        if trace:
            result["cookie_names"] = sorted({c["n"] for c in cookies})

        if result.get("needs_oneid", True):
            token = _finish_without_sms(sess, wb_login, result)
        else:
            wb_login._bind_device_state(sess)
            token = wb_login.fetch_credential_by_state(sess.plugin_state)
            result["authorize_status"] = "skipped"

        # 先回存再落凭证：`apply_credential_to_account` 里有 commit / rollback，
        # 万一它失败，jar 这一侧的信息不该跟着一起丢。
        if save_jar:
            _persist_jar(db, uid, sess, result)

        if not token:
            result["verdict"] = "NO-ONEID-SESSION"
            result.setdefault(
                "hint",
                "授权链铺通了，但 OneID 侧没有会话 —— 这份 jar 里缺少登录 cookie，"
                "或者它已经过期。请重新导入一次（scripts/grab_cookie.py 或短信登录）。")
            return result

        result["verdict"] = "L1-OK"
        result["access_token_len"] = len(str(token.get("accessToken") or ""))
        result["has_refresh"] = bool(token.get("refreshToken"))
        if apply_credential and db is not None:
            result.update(apply_credential_to_account(db, uid, token))
        return result
    except Exception as exc:                                   # noqa: BLE001
        result["verdict"] = "CHAIN-ERR"
        result["error"] = f"{type(exc).__name__}: {exc}"
        result.setdefault("hint", "链路本身出问题，不是 cookie 的事 —— 把 error 贴出来。")
        # 链路中途失败也可能已经滚过 cookie（比如 Keycloak 放行后 broker 被拒）：
        # 只要走到过 Keycloak，就把当下这份存下来，别让失败把进度一起吞掉。
        if save_jar and sess is not None and result.get("keycloak_page"):
            _persist_jar(db, uid, sess, result)
        logger.warning("relogin 失败 uid=%s: %s", _mask(uid), exc)
        return result
    finally:
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass


def probe(uid: str, cookies: list[dict], *, db=None,
          save_jar: bool = True) -> dict:
    """**只探链、不换凭证**：这份 jar 还能不能把授权链走通。

    为什么需要单独一个动作
    --------------------
    jar 只有被用到才知道死没死。原实现里它只在「refresh 已经死了」那一刻
    被翻出来试一次 —— 那时已经晚了，而且失败信息还会被误读成「补导一次就好」。
    真正该做的是**定期让它跑一遍**：

      * 走的是和重登完全相同的第 2~5 步，所以结论可信；
      * 停在「拿到 code」就收手，**不调 token 接口** —— 不消费凭据、不产生
        新会话、不动 refreshToken，对上游的痕迹等同于「用户打开了控制台」；
      * 顺带把滚动后的 cookie 回存（`_persist_jar`），这才是「jar 保活」
        三个字的实际内容：不是发个心跳，而是**让会话一直被真实使用**。

    判据三态：
        JAR-ALIVE   Keycloak 直接 30x 放行，或 OneID 仍给出 code → 还能自动重登
        NEEDS-SMS   Keycloak 要登录、OneID 也不给 code → 只能人工重新授权
        CHAIN-ERR   链路本身出错（网络 / 页面结构变化），**不代表 jar 死了**

    **绝不抛异常**：调用方是调度器，一个号的失败不能打断整轮。
    """
    from admin.platform.workbuddy.core import oneid_jar, wb_login

    result: dict = {"uid": _mask(uid), "cookies": len(cookies), "probe": True}
    sess = None
    try:
        sess = wb_login.start_login(prefer_v2=False)
        _apply_device_hint(sess, uid, db)
        sess.client.cookies = oneid_jar.inject(cookies)
        _restage(sess, wb_login, result)

        if not result.get("needs_oneid", True):
            result["verdict"] = "JAR-ALIVE"
            result["by"] = "keycloak"
        else:
            r = sess.client.get(
                sess.oneid_authorize_url,
                headers=sess._headers({"Accept": "text/html,*/*"}))
            locate = r.headers.get("location") or ""
            result["oneid_status"] = r.status_code
            if "code=" in locate:
                result["verdict"] = "JAR-ALIVE"
                result["by"] = "oneid"
            else:
                result["verdict"] = "NEEDS-SMS"
                result["by"] = f"HTTP {r.status_code}"

        if save_jar:
            _persist_jar(db, uid, sess, result)
        return result
    except Exception as exc:                                   # noqa: BLE001
        result["verdict"] = "CHAIN-ERR"
        result["error"] = f"{type(exc).__name__}: {exc}"
        if save_jar and sess is not None and result.get("keycloak_page"):
            _persist_jar(db, uid, sess, result)
        logger.info("jar 探活 uid=%s 未完成: %s", _mask(uid), exc)
        return result
    finally:
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass


def apply_credential_to_account(db, uid: str, token: dict) -> dict:
    """把换到的凭证写回账号，并清掉失效态。

    沿用它**原本的设备号**（`auth.qimei36` 或 uid 派生）—— 重登换个 qimei36
    等于告诉上游「这台机器换人了」，比不重登更糟。

    两个来源字段都保住：
        login_path        最近一次怎么拿到凭证（会变）
        origin_login_path 第一次怎么进来的（不变，做稳定性对照要用）
    """
    from admin.models import Account
    from admin.platform.workbuddy.core import device_id, qimei, wb_login

    try:
        account = (db.query(Account)
                   .filter(Account.platform == "workbuddy")
                   .filter(Account.uid == uid).first())
        if account is None:
            return {"applied": False, "apply_error": "库里找不到这个 uid 的 workbuddy 账号"}
        if (account.cool_kind or "") == "manual_disabled":
            return {"applied": False, "apply_error": "人工停用的号不动"}

        hint = ""
        origin = ""
        profile: dict = {}
        try:
            data = json.loads(account.auth_json or "{}")
            auth_block = data.get("auth") or {}
            meta = auth_block.get("_meta") or {}
            hint = str(auth_block.get("qimei36") or "")
            profile = device_id.profile_of(data)
            origin = str(meta.get("origin_login_path")
                         or (meta.get("login_path")
                             if meta.get("login_path") != "jar_relogin" else "")
                         or "")
        except Exception:
            pass
        if not hint:
            hint = qimei.for_account(uid)

        credential, _meta = wb_login.build_credential_from_token(
            token, login_path="jar_relogin", qimei_hint=hint,
            device_profile=profile)

        if origin:
            try:
                built = json.loads(credential)
                block = built.get("auth") or {}
                block.setdefault("_meta", {})["origin_login_path"] = origin
                built["auth"] = block
                credential = json.dumps(built, ensure_ascii=False)
            except Exception:
                pass

        account.auth_json = credential
        account.status = "active"
        account.cool_kind = ""
        account.cool_until = None
        account.breaker_until = None
        account.degrade_until = None
        account.session_dead_fails = 0
        account.last_err_msg = ""
        account.last_err_at = None
        account.last_upstream_error = ""
        db.commit()
        return {"applied": True, "applied_account": account.id,
                "qimei_reused": hint[:8] + "…"}
    except Exception as exc:                                   # noqa: BLE001
        db.rollback()
        return {"applied": False, "apply_error": f"{type(exc).__name__}: {exc}"}


def relogin_from_store(db, uid: str, **kwargs) -> dict:
    """从库里已存的 jar 重登（日常 / 调度用的主入口）。"""
    from admin.platform.workbuddy.core import oneid_jar

    cookies, _saved_at = oneid_jar.load(db, uid)
    if not cookies:
        return {"uid": _mask(uid), "verdict": "NO-JAR",
                "hint": "没有已存的登录 cookie：请用 scripts/grab_cookie.py "
                        "或短信登录导一次（每号一辈子一次）"}
    return relogin(uid, cookies, db=db, **kwargs)
