"""LobsterAI 浏览器授权接口：`/api/lobsterai/auth/*`。

    POST /api/lobsterai/auth/start      生成授权链接（前端 window.open 打开）
    GET  /api/lobsterai/auth/status     轮询状态（pending / done / error）
    GET  /api/lobsterai/auth/callback   浏览器回调（**不要求后台登录**，靠 state 验签）
    POST /api/lobsterai/auth/exchange   手动粘贴授权码（远程部署兜底）

## 为什么 callback 不做登录校验

它是**浏览器跳转**过来的，凭证是 `state` 的 HMAC 签名（10 分钟窗口）。
要求后台 session 会把「用户在自己浏览器里授权」这件事搞成「必须在后台同浏览器」——
而这两件事没有关系。签名 + 时间窗已经足够：攻击者拿不到 secret 就伪造不了 state，
没有有效 state 就没法把 code 塞进你的号池。

## 为什么 start 返回 URL 而不是服务端直接开浏览器

必须在**用户自己的浏览器**里完成 —— 有道登录态是浏览器的 cookie。
服务端 `webbrowser.open` 打开的是服务器那台机器的浏览器（或根本没有），
拿不到用户的 cookie，等于白开。所以由前端 `window.open` 打开。

## 内存会话

`state -> {status, account_id, error}`。单进程内存即可：授权是一次性交互，
重启丢了重来就行。多 worker 下每个 worker 各存一份，前端轮询可能打不到
同一进程 —— 所以 `status` 在查不到时**回落去数据库看有没有新号**
（`_fallback_new_account`），避免「授权成功了但前端一直转圈」。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account
from admin.platform.lobsterai.core import client, endpoints, oauth
from admin.platform.lobsterai.services import accounts as la
from admin.security import require_admin

logger = logging.getLogger("admin.platform.lobsterai.oauth_router")
router = APIRouter(prefix="/api/lobsterai/auth", tags=["lobsterai"])
#: 浏览器回调的**根路径**路由。
#:
#: 门户前端把 `redirect_uri` 校验死成 `http://127.0.0.1:<port>/auth/callback`
#: （见 `core/oauth.CALLBACK_PATH` 的注释），所以必须额外挂一条无前缀路径 ——
#: 挂在 `/api/lobsterai/auth/callback` 上永远收不到 code。
root_router = APIRouter(tags=["lobsterai"])

#: state -> 会话状态（单进程内存，见模块 docstring）
_SESSIONS: dict = {}
SESSION_TTL = 900


def _prune() -> None:
    now = time.time()
    for key in [k for k, v in _SESSIONS.items()
                if now - float(v.get("at") or 0) > SESSION_TTL]:
        _SESSIONS.pop(key, None)


def _request_base(request: Request) -> str:
    """回调用的公网/本机根地址。

    优先 `X-Forwarded-*`，其次 Host。**不要**用 `request.base_url` ——
    nginx 后面它会是 `http://127.0.0.1:8790/`，远程用户拿到的回调地址打不开。
    """
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme
             or "http").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host")
            or request.headers.get("host") or "").split(",")[0].strip()
    if not host:
        host = "%s:%s" % (request.url.hostname or "127.0.0.1",
                          request.url.port or 8790)
    return "%s://%s" % (proto, host)


# ---------------------------------------------------------------------------
# 发起授权
# ---------------------------------------------------------------------------
class StartIn(BaseModel):
    #: 覆盖回调根地址（远程部署 / 反代域名不一致时用）
    redirect_base: str = ""
    #: 覆盖登录页地址（默认取 overmind 远程配置）
    login_base: str = ""
    #: 自动打开浏览器的提示：`window.open` 在部分浏览器会被拦，
    #: 前端据此决定「直接开」还是「显示可点链接」
    auto: bool = True
    #: 授权成功后**顺手把凭证写回本机客户端** —— 客户端下次启动就是登录态，
    #: 不用在客户端里再登一次。客户端正在运行时跳过（会记一条说明），
    #: 不影响授权本身。
    auto_inject: bool = True


@router.post("/start")
def auth_start(body: StartIn | None = None,
               request: Request = None,  # type: ignore[assignment]
               _: bool = Depends(require_admin)):
    """生成浏览器授权链接。前端 `window.open(authorize_url)` 即可。"""
    payload = body or StartIn()
    base = str(payload.redirect_base or "").strip() or _request_base(request)
    callback = oauth.callback_url(base)
    state = oauth.make_state()
    built = oauth.build_authorize_url(callback=callback, state=state,
                                      base=str(payload.login_base or "").strip())
    _prune()
    _SESSIONS[state] = {"at": time.time(), "status": "pending",
                        "created_at": datetime.utcnow().isoformat(),
                        "callback_url": callback,
                        "auto_inject": bool(payload.auto_inject)}
    logger.info("LobsterAI 授权已发起 state=%s… callback=%s",
                state[:12], callback)
    return {
        "ok": True,
        # `authStateOf()` 用 `status` / `state` 归一步骤条，这里显式给 `status`
        # 免得它把下面那个「会话 id」当成状态（会话 id 是随机串，不在它的枚举里）。
        "status": "pending",
        # 控制台「添加账号 → 浏览器授权」读 `auth_url`（pickString 的第一个候选），
        # 保留 `authorize_url` 给直接调 API 的脚本。
        "auth_url": built["authorize_url"],
        "state": state,
        "session": state,
        "authorize_url": built["authorize_url"],
        "callback_url": callback,
        "login_base": built["login_base"],
        "expires_in": oauth.STATE_TTL,
        "auto": bool(payload.auto),
        "auto_inject": bool(payload.auto_inject),
        "summary": ("在浏览器里完成有道登录后会自动回到本页"
                    "（已登录过则无需再输密码），"
                    "成功后自动写回本机客户端"),
        "hint": ("浏览器没弹出时，把 authorize_url 手动粘到地址栏；"
                 "若回调打不回来（网关不在本机），"
                 "把浏览器地址栏里的 code 用 /auth/exchange 提交"),
    }


@router.get("/status")
def auth_status(state: str, _: bool = Depends(require_admin),
                db: Session = Depends(get_db)):
    """轮询授权状态。"""
    _prune()
    session = _SESSIONS.get(str(state or "").strip())
    if session is None:
        # 多 worker / 重启后内存里没有：看数据库里最近 5 分钟内有没有新号
        fallback = _fallback_new_account(db)
        return {"state": state, "status": "done" if fallback else "unknown",
                "account": fallback,
                "note": "" if fallback else "会话已过期（重新发起授权即可）"}
    return {"state": state, **{k: v for k, v in session.items() if k != "at"}}


def _fallback_new_account(db: Session) -> dict | None:
    row = (db.query(Account)
           .filter(Account.platform == endpoints.PLATFORM)
           .order_by(Account.id.desc()).first())
    if row is None:
        return None
    if row.last_sync_at is None:
        return None
    if (datetime.utcnow() - row.last_sync_at).total_seconds() > 300:
        return None
    return {"id": row.id, "name": row.name, "uid": row.uid}


# ---------------------------------------------------------------------------
# 浏览器回调
# ---------------------------------------------------------------------------
@router.get("/callback")
def auth_callback(code: str = "", state: str = "", error: str = "",
                  error_description: str = "", db: Session = Depends(get_db)):
    """浏览器授权回调。**不要求后台登录**（靠 state 验签）。"""
    if error:
        return _page(False, "登录被取消",
                     str(error_description or error)[:200])
    ok, reason = oauth.check_state(state)
    if not ok:
        logger.warning("LobsterAI 回调被拒：%s", reason)
        return _page(False, "授权校验失败", reason)
    if not str(code or "").strip():
        return _page(False, "缺少授权码", "浏览器没有带回 code，请重新发起授权")

    session = _SESSIONS.setdefault(str(state).strip(),
                                   {"at": time.time(), "status": "pending"})
    try:
        exchanged = oauth.exchange(code)
    except client.UpstreamError as exc:
        logger.warning("LobsterAI 授权码换票失败：%s", exc.message[:200])
        session.update({"status": "error", "error": exc.message[:200]})
        return _page(False, "授权码兑换失败", exc.message[:200])

    record = oauth.account_record(exchanged, source="browser")
    try:
        account, created = la.import_record(db, record)
        quota = la.sync_quota(db, account)
    except Exception as exc:  # noqa: BLE001
        logger.exception("LobsterAI 授权入库失败")
        session.update({"status": "error", "error": str(exc)[:200]})
        return _page(False, "写入账号失败", str(exc)[:200])

    credits = int(round(float((quota.get("billing") or {}).get("credits") or 0))) \
        if quota.get("ok") else 0
    injected = None
    if session.get("auto_inject", True):
        injected = _auto_inject(db, account)
    session.update({
        "status": "done",
        "account": {"id": account.id, "name": account.name,
                    "uid": account.uid, "credits": credits,
                    "injected": injected},
        "created": bool(created),
    })
    logger.info("LobsterAI 授权成功 acc=%s created=%s credits=%s inject=%s",
                account.id, created, credits, (injected or {}).get("ok"))
    tail = ""
    if injected:
        tail = (" 已写回本机客户端，LobsterAI 启动即登录态。"
                if injected.get("ok")
                else " 未写回客户端：%s。" % str(injected.get("reason") or "")[:120])
    return _page(True, "授权成功",
                 "账号 %s 已入库（%s），剩余 %d 积分。%s可以关闭这个页面了。"
                 % (account.name, "新建" if created else "更新", credits, tail),
                 account={"id": account.id, "name": account.name})


def _auto_inject(db: Session, account) -> dict:
    """授权后把凭证写回本机客户端（失败不影响授权结果）。"""
    try:
        from admin.platform.lobsterai.services import inject as lb_inject

        return lb_inject.inject_account(db, account)
    except Exception as exc:  # noqa: BLE001 - 注入是加分项，不能把授权搞挂
        logger.info("LobsterAI 自动注入失败：%s", str(exc)[:160])
        return {"ok": False, "reason": str(exc)[:160]}


@root_router.get("/auth/callback")
def root_auth_callback(code: str = "", state: str = "",
                       error: str = "", error_description: str = "",
                       db: Session = Depends(get_db)):
    """裸 `/auth/callback` —— 门户实际会跳这里（路径被写死，见 CALLBACK_PATH）。"""
    return auth_callback(code=code, state=state, error=error,
                         error_description=error_description, db=db)


# ---------------------------------------------------------------------------
# 手动授权码（远程部署兜底）
# ---------------------------------------------------------------------------
class ExchangeIn(BaseModel):
    #: 浏览器地址栏里的 `code=...`，也接受整段回调 URL
    code: str = ""


@router.post("/exchange")
def auth_exchange(body: ExchangeIn, _: bool = Depends(require_admin),
                  db: Session = Depends(get_db)):
    """粘贴授权码换号（回调打不回来时用）。

    传整段 URL 也行 —— 自动从里面取 `code`。
    """
    raw = str(body.code or "").strip()
    if not raw:
        raise HTTPException(400, detail="需要 code 或整段回调 URL")
    code = raw
    if "code=" in raw:
        import urllib.parse

        query = urllib.parse.urlsplit(raw).query or raw.split("?", 1)[-1]
        values = urllib.parse.parse_qs(query).get("code") or []
        if values:
            code = values[0]
    try:
        exchanged = oauth.exchange(code)
    except client.UpstreamError as exc:
        raise HTTPException(
            400 if exc.kind in ("bad_request", "upstream_business") else 502,
            detail="换票失败：%s" % exc.message[:160]) from exc
    record = oauth.account_record(exchanged, source="manual")
    account, created = la.import_record(db, record)
    quota = la.sync_quota(db, account)
    credits = int(round(float((quota.get("billing") or {}).get("credits") or 0))) \
        if quota.get("ok") else 0
    return {"ok": True, "id": account.id, "name": account.name,
            "uid": account.uid, "created": created, "credits": credits,
            "summary": "授权成功：%s（%s）"
                       % (account.name, "新建" if created else "更新")}


# ---------------------------------------------------------------------------
# 回调结果页
# ---------------------------------------------------------------------------
def _page(ok: bool, title: str, detail: str,
          account: dict | None = None) -> HTMLResponse:
    """极简结果页：不依赖控制台前端，手机/浏览器都能看。"""
    color = "#16a34a" if ok else "#dc2626"
    icon = "✓" if ok else "✕"
    lines = "".join(
        "<div class=\"row\"><span>%s</span><b>%s</b></div>"
        % (key, val) for key, val in (account or {}).items())
    html = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>LobsterAI 授权</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
 body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
      background:#0f1115;color:#e6e8ee;font:15px/1.6 -apple-system,"Segoe UI",sans-serif}
 .card{max-width:520px;padding:36px 40px;border-radius:16px;background:#171a21;
       border:1px solid #262b36;box-shadow:0 18px 50px rgba(0,0,0,.45)}
 .icon{width:56px;height:56px;border-radius:50%%;display:flex;align-items:center;
       justify-content:center;font-size:30px;font-weight:700;color:#fff;
       background:%(color)s;margin-bottom:18px}
 h1{margin:0 0 10px;font-size:20px}
 p{margin:0;color:#9aa3b2;word-break:break-all}
 .row{display:flex;justify-content:space-between;gap:16px;padding:8px 0;
      border-bottom:1px solid #232833;font-size:14px}
 .row b{color:#e6e8ee;font-weight:600}
 .hint{margin-top:22px;font-size:13px;color:#6b7484}
</style></head><body><div class="card">
<div class="icon">%(icon)s</div><h1>%(title)s</h1><p>%(detail)s</p>
%(lines)s
<div class="hint">这个页面可以直接关闭。返回 MiraiHub 控制台刷新账号列表即可。</div>
</div>
<script>setTimeout(function(){try{window.close()}catch(e){}},2500)</script>
</body></html>""" % {"color": color, "icon": icon, "title": _esc(title),
                    "detail": _esc(detail), "lines": lines}
    return HTMLResponse(html)


def _esc(text: str) -> str:
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))
