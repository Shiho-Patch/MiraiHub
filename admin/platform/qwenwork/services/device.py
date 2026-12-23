"""千问办公设备授权流程（OAuth device flow + PKCE）。

## 为什么只能走设备授权

上游**没有**本机客户端明文凭证（登录态在客户端进程内存里，磁盘上不给），
所以 `scan` / `import_local` 在这条通道上都是死路（见 `platform_gateway`）。
设备授权是唯一「免浏览器回调」的取票方式：服务器生成链接 → 用户在任意设备
打开并确认 → **服务器自己轮询**取票。部署时不需要任何回调地址。

## 流程（recon §3）

    1. verifier（43~128 字符，A-Za-z0-9-._~）+ challenge = base64url(sha256)
    2. 打开 {gateway}/device/selectAccounts?client_id=…&challenge=…&nonce=…
    3. 用户在浏览器里选账号授权
    4. 轮询 {gateway}/api/v1/deviceToken/poll?nonce=…&verifier=…
       - 202/404 → pending（继续等）
       - 200     → token + refresh_token
    5. 落库（`accounts.import_record`）

## 两个实现细节

* **轮询不阻塞事件循环**：`poll()` 是同步 HTTP，路由层用 `asyncio.to_thread`
  调它；否则一次 30 秒超时会把整个服务卡住。
* **nonce / challenge 只在回显时比对**：上游这两个字段是可选的，缺字段硬判
  不等会把正常登录报成失败。
"""
from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid

from admin.platform.qwenwork.core import client, endpoints

logger = logging.getLogger("admin.platform.qwenwork.device")

#: 一次授权会话的有效期（秒）。recon §3.1：整体 5 分钟，过期 nonce 作废；
#: 这里留到 10 分钟，给「打开链接 → 找账号 → 确认」留余量。
SESSION_TTL = 600
#: 前端轮询间隔建议值（毫秒）
POLL_INTERVAL_MS = endpoints.DEVICE_POLL_INTERVAL_MS

#: nonce → 会话。单进程内存即可：授权是一次性交互，重启丢失可接受。
_SESSIONS: dict[str, "DeviceSession"] = {}
_LOCK = threading.Lock()


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def machine_id_of_host() -> str:
    """本机稳定设备标识（服务/容器环境也不会抛异常）。

    设备流把 refresh_token 与 machine_id 绑定，所以这个值必须**跨重启稳定**：
    用 `host_identity.stable_machine_id`（环境变量 > 持久化文件 > 派生 UUID5）。
    """
    from admin.platform import host_identity

    return host_identity.stable_machine_id(
        "qwenwork", "qwenwork_machine_id", env_key="QWENWORK_MACHINE_ID")


#: 授权页探测的超时。
PREFLIGHT_TIMEOUT = 8.0


def preflight(auth_url: str, *, timeout: float = PREFLIGHT_TIMEOUT) -> dict:
    """**不要在生产链路上调用**：`/device/selectAccounts` 是一次性的。

    2026-12-23 实测：第一次请求 302 到授权页，**同一组参数再请求一次就是**

        409 {"errorCode":"DEVICE_FLOW_REPLAYED"}

    也就是说「先替用户点一次」会直接把这条链接作废。本函数只留给排障脚本
    显式调用，`/auth/start` 不再调它。
    """
    url = str(auth_url or "").strip()
    if not url:
        return {"ok": False, "status": 0, "error_code": "bad_request",
                "message": "授权链接为空", "body": ""}

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):  # noqa: D401 - 只要那一条 302
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, headers={
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        "User-Agent": "Mozilla/5.0 (compatible; miraihub-auth-preflight)",
    })
    try:
        with opener.open(request, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read(2048).decode("utf-8", "replace")
            location = resp.headers.get("Location", "")
    except urllib.error.HTTPError as exc:
        status = int(exc.code or 0)
        body = exc.read(2048).decode("utf-8", "replace")
        location = exc.headers.get("Location", "")
    except Exception as exc:  # noqa: BLE001 - 探测失败不拦人
        logger.info("授权页探测失败（按可用处理）：%s", exc)
        return {"ok": True, "status": 0, "error_code": "",
                "message": "授权页探测超时，未确认上游状态", "body": ""}

    code, message = "", ""
    try:
        payload = __import__("json").loads(body or "{}")
        if isinstance(payload, dict):
            code = str(payload.get("errorCode") or payload.get("code") or "")
            message = str(payload.get("errorMessage") or payload.get("msg") or "")
    except Exception:  # noqa: BLE001 - HTML 页面解析不了就是「正常页面」
        payload = {}

    ok = status in (200, 302)
    if status == 409:
        message = message or "这条链接已被用过（一次性），重新生成一条"
    logger.info("授权页探测：HTTP %s%s", status, (" " + code) if code else "")
    return {"ok": ok, "status": status, "error_code": code, "message": message,
            "body": (body or "")[:300], "location": location}


class DeviceSession:
    """一次设备授权会话。"""

    def __init__(self) -> None:
        #: verifier 48 字节（`token_urlsafe(48)` → 64 字符），与官方实现一致
        self.verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(self.verifier.encode("ascii")).digest()
        self.challenge = _b64url(digest)
        #: nonce 必须是 **UUID 形态**：网关按 UUID 校验，32 位裸 hex 会被判非法
        self.nonce = str(uuid.uuid4())
        #: **每账号一个设备码**：授权前还不知道 uid，所以先随机一个；授权成功
        #: 后它会跟着 refresh_token 一起落库，成为这个号的固定设备标识。
        #: 绝不共用整机值 —— 同设备多号在上游是关联特征（见 services/identity.py）。
        from admin.platform.qwenwork.services import identity

        self.machine_id = identity.new_machine_id()
        self.created_at = int(time.time())
        self.auth_url = endpoints.device_login_url(
            challenge=self.challenge, nonce=self.nonce,
            machine_id=self.machine_id)

    def expired(self, now: int | None = None) -> bool:
        return (int(now or time.time()) - self.created_at) > SESSION_TTL

    def as_dict(self) -> dict:
        return {
            "auth_url": self.auth_url,
            "auth_id": self.nonce,
            "nonce": self.nonce,
            "machine_id": self.machine_id,
            "created_at": self.created_at,
            "expires_in": SESSION_TTL,
            "poll_interval": max(1, POLL_INTERVAL_MS // 1000),
            "redirect_uri": endpoints.REDIRECT_URI,
            "client_id": endpoints.OAUTH_CLIENT_ID,
        }


def prune(now: int | None = None) -> None:
    """清掉过期会话（每次 begin 顺手调一次，不需要后台线程）。"""
    stamp = int(now or time.time())
    with _LOCK:
        for key in [k for k, v in _SESSIONS.items() if v.expired(stamp)]:
            _SESSIONS.pop(key, None)


def begin() -> dict:
    """发起一次授权，返回 `auth_url`（前端渲染成链接/二维码）。"""
    prune()
    session = DeviceSession()
    with _LOCK:
        _SESSIONS[session.nonce] = session
    logger.info("千问办公设备授权已发起 nonce=%s", session.nonce[:8])
    return session.as_dict()


def get(nonce: str) -> "DeviceSession | None":
    return _SESSIONS.get(str(nonce or ""))


def poll(nonce: str, verifier: str = "") -> dict | None:
    """轮询一次。

    返回 None = 还没授权（pending）；返回 dict = 凭证（已含 `machine_id` 与
    `source=device`，可直接喂 `accounts.import_record`）。

    `verifier` 默认取**会话里存的那一份** —— 它是本次授权会话的秘密，不该让
    前端来回传；显式传参只为对齐参考实现的 `poll(nonce, verifier)` 形态与
    排障脚本（传了就以传的为准）。
    """
    key = str(nonce or "")
    session = _SESSIONS.get(key)
    if session is None:
        raise client.UpstreamError(
            "授权会话不存在或已过期，请重新发起", status=404, kind="bad_request")
    if session.expired():
        with _LOCK:
            _SESSIONS.pop(key, None)
        raise client.UpstreamError(
            "授权链接已过期（%d 分钟），请重新发起" % (SESSION_TTL // 60),
            status=410, kind="bad_request")

    ticket = client.device_poll(session.nonce, verifier or session.verifier)
    if ticket is None:
        return None
    echoed = str(ticket.get("code_challenge") or "")
    if echoed and echoed != session.challenge:
        # 回显了才比：两个值不等意味着这条响应不是本次会话的（串会话）
        raise client.UpstreamError(
            "设备授权响应 code_challenge 不匹配（可能串了授权会话）",
            status=0, kind="bad_response")
    return {
        "token": ticket["token"],
        "refresh_token": ticket["refresh_token"],
        "expires_at": ticket.get("expires_at"),
        "refresh_token_expires_at": ticket.get("refresh_token_expires_at"),
        "machine_id": session.machine_id,
        "source": "device",
    }


def finish(nonce: str) -> None:
    """会话用掉/取消后收掉（幂等）。"""
    with _LOCK:
        _SESSIONS.pop(str(nonce or ""), None)


def cancel(nonce: str) -> bool:
    """取消一次授权（关抽屉 / 切方式时前端会调）。"""
    key = str(nonce or "")
    with _LOCK:
        return bool(_SESSIONS.pop(key, None))


def active_count() -> int:
    """进行中的会话数（诊断用）。"""
    return len(_SESSIONS)
