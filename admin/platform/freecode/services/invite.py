"""FreeCode 的邀请码 / 邀请链接（平台级设置，存 `SystemSetting`）。

## 上游的邀请入口

网页端（`freecode.sh`）在任意页面带 `?ref=<12 位码>` 时会调用：

    POST https://auth.freecode.sh/api/auth/freecode/referrals/intake
    Origin: https://freecode.sh
    {"code": "<12 位码>"}

成功会种 `freecode_referral` cookie，注册时由 auth 服务读取。设备码授权页
（`/activate`）同样会跑这段逻辑，所以新号授权时把 `ref` 拼到
`verification_uri` 上就能走邀请；这里只负责存/取设置。

两个键：

    freecode:invite_code   邀请码（选填，2–64 位字母数字_-）
    freecode:invite_link   邀请链接（选填，https 或 / 开头站内路径）
"""
from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

from admin.db import SessionLocal
from admin.models import SystemSetting

logger = logging.getLogger("admin.platform.freecode.invite")

CODE_KEY = "freecode:invite_code"
LINK_KEY = "freecode:invite_link"

_CODE_RE = re.compile(r"^[A-Za-z0-9_\-]{2,64}$")
#: 上游 referral intake 只认 12 位码（网页端 zod 校验同样是 {12}）。
_REFERRAL_RE = re.compile(r"^[A-Za-z0-9_\-]{12}$")


def normalize_code(value: str) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    if not _CODE_RE.fullmatch(value):
        raise ValueError("邀请码只能包含字母、数字、下划线或连字符，长度 2–64")
    return value


def normalize_link(value: str) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    if value.startswith("/"):
        return value[:512]
    try:
        url = urlsplit(value)
    except ValueError as exc:
        raise ValueError("邀请链接不是合法地址") from exc
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("邀请链接必须是 https 地址（也允许以 / 开头的站内路径）")
    return value[:512]


def _get(db, key: str) -> str:
    row = db.get(SystemSetting, key)
    return str(row.value or "") if row is not None else ""


def _put(db, key: str, value: str) -> None:
    row = db.get(SystemSetting, key)
    if row is None:
        row = SystemSetting(key=key)
        db.add(row)
    row.value = value


def current(db=None) -> dict:
    """读当前设置。脏数据（历史手工改库）按空处理，不抛。"""
    own = db is None
    db = SessionLocal() if own else db
    try:
        try:
            code = normalize_code(_get(db, CODE_KEY))
        except ValueError:
            code = ""
        try:
            link = normalize_link(_get(db, LINK_KEY))
        except ValueError:
            link = ""
        return {"invite_code": code, "invite_url": link, "enabled": bool(code or link)}
    finally:
        if own:
            db.close()


def save(code: str, link: str, db) -> dict:
    _put(db, CODE_KEY, normalize_code(code))
    _put(db, LINK_KEY, normalize_link(link))
    db.commit()
    return current(db)


def referral_code(value) -> str:
    """取上游能识别的 12 位 referral code；取不到返回空串。

    `value` 可以是 `current()` 的 dict，也可以直接是码/链接字符串。链接支持
    `?ref=` 与 `/ref-` 两种官方形式；非 12 位的一律忽略 —— 拼进 URL 也
    不会被网页端接受，反而让人以为已经绑定。
    """
    if isinstance(value, dict):
        code = str(value.get("invite_code") or "").strip()
        link = str(value.get("invite_url") or "").strip()
    else:
        code = str(value or "").strip()
        link = ""
    if _REFERRAL_RE.fullmatch(code):
        return code
    if link:
        for pattern in (r"[?&]ref=([A-Za-z0-9_\-]{12})(?:[&#]|$)",
                        r"/ref-([A-Za-z0-9_\-]{12})(?:[/?#]|$)"):
            match = re.search(pattern, link)
            if match:
                return match.group(1)
    return ""


# ---------------------------------------------------------------------------
# 账号级覆盖
#
# 上游奖励页只认网页 cookie，账号 token（DPoP）读不到「这个号自己的邀请码」。
# 所以每个号允许手工填一份；账号列只显示这份账号级值，没填就留空，不回落
# 到平台码（平台码用于新账号授权和公开页）。以前所有号都贴同一个平台码，
# 看起来像「邀请码坏了」，其实只是没有账号级的值。
# ---------------------------------------------------------------------------

ACCOUNT_CODE_KEY = "invite_code"
ACCOUNT_LINK_KEY = "invite_url"


def account_current(account) -> dict:
    """读某个账号的覆盖值（存在它自己的 auth_json 里，不动上游）。"""
    from . import accounts as fa

    data = fa.load(account)
    try:
        code = normalize_code(str(data.get(ACCOUNT_CODE_KEY) or ""))
    except ValueError:
        code = ""
    try:
        link = normalize_link(str(data.get(ACCOUNT_LINK_KEY) or ""))
    except ValueError:
        link = ""
    return {"invite_code": code, "invite_url": link,
            "enabled": bool(code or link)}


def save_account(db, account, code: str, link: str) -> dict:
    """写账号级覆盖；传空串即清除（该账号不再显示邀请码）。"""
    from . import accounts as fa

    data = fa.load(account)
    data[ACCOUNT_CODE_KEY] = normalize_code(code)
    data[ACCOUNT_LINK_KEY] = normalize_link(link)
    fa.save(db, account, data)
    return account_current(account)
