"""FreeCode 公开注册入口（设备码授权，免客户端）。

流程与控制台「添加账号 → 授权登录」同源
（`services.accounts.start_device_login` / `poll_device_login`）：

    begin  → 上游设备码：auth_url + user_code，手机/浏览器点开授权
    poll   → 授权完成即建号（refresh_token + DPoP 私钥 + 机器身份一起落库）
    cancel → 丢掉本地 pending（上游没有撤销接口）

上游对推理与设备码都要求 `x-freecode-machine-identity`（本机算出的指纹），
这条路由服务端用本机真实指纹代填 —— 与官方客户端同源，不是编的。
"""
from __future__ import annotations

import logging
import time

from admin.models import Account
from admin.platform.freecode.services import accounts as fa
from admin.platform.freecode.services import invite as invite_service

logger = logging.getLogger("admin.public_auth.freecode")

spec = {"platform": "freecode", "label": "FreeCode", "modes": ["auth_url"], "order": 55}


def _mask(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return s[:1] + "**"
    return s[:2] + "***" + s[-2:]


def begin(mode: str, db, ip: str) -> dict:
    from fastapi import HTTPException

    from admin import public_auth

    try:
        invite = invite_service.current(db)
    except Exception:  # noqa: BLE001 - 邀请信息只是附加参数
        invite = {"invite_code": "", "invite_url": "", "enabled": False}
    try:
        started = fa.start_device_login(invite)
    except Exception as exc:  # noqa: BLE001 - 上游抖动一律 502，细节不外泄
        logger.warning("FreeCode 公开入口发起设备码失败：%s", exc, exc_info=True)
        raise HTTPException(502, detail="发起 FreeCode 授权失败，请稍后重试") from exc

    device_code = str(started.get("device_code") or "")
    sid = public_auth.register_session("freecode", "device", ip, {
        "device_code": device_code,
        "user_code": str(started.get("user_code") or ""),
        "started": time.time(),
    })
    return {
        "session": sid,
        "auth_url": str(started.get("verification_uri") or ""),
        "user_code": str(started.get("user_code") or ""),
        "expires_in": int(started.get("expires_in") or 600),
        "interval": int(started.get("interval") or 5),
        "invite_code": invite.get("invite_code", ""),
        "invite_url": invite.get("invite_url", ""),
    }


def poll(session_id: str, db, info: dict) -> dict:
    data = (info or {}).get("data") or {}
    device_code = str(data.get("device_code") or "")
    if not device_code:
        return {"status": "failed", "message": "授权会话已失效，请重新开始"}

    from admin.platform.shared import PlatformRejected

    try:
        result = fa.poll_device_login(db, device_code)
    except PlatformRejected as exc:
        if str(getattr(exc, "code", "")) in ("freecode_no_pending",
                                             "freecode_pending_expired"):
            return {"status": "failed",
                    "message": str(getattr(exc, "message", "") or "设备码已过期，请重新发起授权")}
        return {"status": "pending"}
    except Exception:  # noqa: BLE001 - 上游抖动还能再等一拍
        logger.warning("FreeCode 公开入口轮询失败", exc_info=True)
        return {"status": "pending"}

    if not result.get("ok"):
        return {"status": "pending"}

    account = None
    try:
        account = db.query(Account).filter(
            Account.id == int(result.get("account_id") or 0)).first()
    except Exception:  # noqa: BLE001
        account = None
    try:
        from admin import public_auth

        public_auth.refresh_account_quota(db, "freecode", account)
    except Exception:  # noqa: BLE001 - 额度后置同步失败不影响入库
        logger.debug("FreeCode 公开入口刷新额度失败", exc_info=True)
    name = str(getattr(account, "name", "") or "")
    return {"status": "done", "account": {"name": _mask(name)}}


def cancel(session_id: str, info: dict) -> None:
    data = (info or {}).get("data") or {}
    fa.cancel_device_login(str(data.get("device_code") or ""))
