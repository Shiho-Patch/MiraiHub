"""MiniMax Code 每账号设备身份（一号一身份）。

## 为什么需要它

`device.py` 里的身份原来是**全局单份**：uuid 取常量兜底、device_id 取本机
客户端配置、user_id 取本机登录用户。池子里 N 个号签到，每次带的是同一串
uuid + device_id + user_id —— 上游拿一次 group by 就能把整池串成一个人，
一个号被风控，剩下的按簇连坐。

## 派生口径（形态对齐官方客户端 3.1.24）

    device_uuid  UUIDv4 形态（客户端 localStorage 里那串）
    device_id    18 位纯十进制（实测客户端 sharedUser.deviceID =
                 585078152464961539，realUserID 同形 —— 就是这个量级的数）
    user_id      账号**自己的** uid（与 Bearer 同源）

三个值都由 uid 的 sha256 派生：同一账号永远同一身份（换机器、重装、重新
导入都不变），不同账号在 9e17 的空间里不撞（撞了仍加盐重派生，见 `of()`）。

## user_id 为什么必须是本号的

query 里的 user_id 是网页端「当前登录用户」的口径。原来填本机客户端的
realUserID：对池子里除那一个号以外的所有号都是「票与人不对应」，既是连坐
信号，也是显式穿帮。这里改成账号自己的 uid（官方 profile 的数字 user_id）——
uid 不是纯数字时**直接不发**这个参数，缺一个比发一个对不上的好。

## 免客户端

`of()` / `ensure()` 不读任何客户端文件：不读
`%APPDATA%\\MiniMax\\minimax-agent-cn-config.json`，不解 `app.asar`，也不要求
客户端在跑。版本号走常量默认（22201 / 3.1.24），可在 auth_json 里按号覆盖。
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid as _uuid

logger = logging.getLogger("admin.platform.minimax.identity")

PLATFORM = "minimax"

#: 派生盐：换这个值等于给全池换一批身份。别随便换 —— 换一次全池重新绑定。
SEED = "mirai-minimax-device/1"

#: 落进 auth_json 的键（`_upsert` 重新导入时会原样保留）
KEYS = ("device_uuid", "device_id")

#: 版本号默认值（客户端 3.1.24 实测），不读本机安装包
VERSION_CODE = 22201
DESKTOP_VERSION = "3.1.24"

#: device_id 的取值带：[10^17, 10^18) —— 18 位纯数字，与客户端同量级
_FLOOR = 10 ** 17
_SPAN = 9 * 10 ** 17
#: 撞号时最多加盐几次
_MAX_SALT = 32


def _digest(uid: str, salt: int = 0) -> bytes:
    return hashlib.sha256(("%s|%d|%s" % (SEED, salt, uid)).encode("utf-8")).digest()


def derive(uid: str, salt: int = 0) -> dict:
    """uid -> 一对稳定、唯一的设备身份（纯函数，同输入同输出）。"""
    raw = _digest(str(uid or ""), salt)
    return {
        "device_uuid": str(_uuid.UUID(bytes=raw[:16], version=4)),
        # 18 位纯数字：形态与客户端设备号一致，上游看到的是一台正常机器
        "device_id": str(_FLOOR + int.from_bytes(raw[16:24], "big") % _SPAN),
    }


def valid_uuid(value) -> bool:
    """UUIDv4 形态校验（36 位、可解析）。"""
    text = str(value or "").strip()
    if len(text) != 36:
        return False
    try:
        _uuid.UUID(text)
    except (ValueError, AttributeError):
        return False
    return True


def valid_device_id(value) -> bool:
    """纯十进制设备号（客户端实测 18 位；兼容历史 8 位值，8~19 位都认）。"""
    text = str(value or "").strip()
    return 8 <= len(text) <= 19 and text.isdigit()


def uid_of(account) -> str:
    """账号的权威 uid（官方 profile 的 user_id；历史行可能带 `account_key\\0uid`）。"""
    text = str(getattr(account, "uid", "") or "").split("\0", 1)[-1].strip()
    if text:
        return text
    return "account:%s" % int(getattr(account, "id", 0) or 0)


def _user_id_param(uid: str) -> str:
    """user_id query 只认纯数字 uid；不是数字就返回空（宁可不发）。"""
    text = str(uid or "").strip().split("\0", 1)[-1]
    return text if text.isdigit() else ""


def of(uid: str, stored: dict | None = None, taken=None) -> dict:
    """签到时用的身份字典：已落盘的复用，缺失的派生。

    `taken` 是**别号**已占用的 device_id 集合：撞了就加盐重派生，最多
    `_MAX_SALT` 次。两个号共用一个设备号等于没拆，所以这层必须做。
    """
    data = dict(stored or {})
    ident = {
        "device_uuid": str(data.get("device_uuid") or ""),
        "device_id": str(data.get("device_id") or ""),
        "version_code": int(data.get("version_code") or VERSION_CODE),
        "desktop_version": str(data.get("desktop_version") or DESKTOP_VERSION),
        "user_id": _user_id_param(uid),
    }
    if not (valid_uuid(ident["device_uuid"]) and valid_device_id(ident["device_id"])):
        pool = {str(item) for item in (taken or ()) if item}
        chosen = None
        for salt in range(_MAX_SALT):
            trial = derive(uid, salt)
            if trial["device_id"] not in pool:
                chosen = trial
                break
        if chosen is None:
            logger.warning("MiniMax 设备号空间接近饱和：%s 无法唯一化（%d 次加盐）",
                           uid, _MAX_SALT)
            chosen = derive(uid, _MAX_SALT)
        ident["device_uuid"] = chosen["device_uuid"]
        ident["device_id"] = chosen["device_id"]
    ident["uuid"] = ident["device_uuid"]  # 给 signin_query 用的别名
    return ident


def taken_ids(db, exclude_id: int = 0) -> set:
    """库里**其它**账号已经占用的 device_id（撞号检测用）。"""
    from admin.models import Account

    rows = (db.query(Account.id, Account.auth_json)
            .filter(Account.platform == PLATFORM).all())
    out = set()
    for row_id, raw in rows:
        if exclude_id and int(row_id or 0) == int(exclude_id):
            continue
        try:
            data = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        value = str((data or {}).get("device_id") or "").strip()
        if value:
            out.add(value)
    return out


def stamp(data: dict, uid: str, taken=None) -> tuple:
    """把身份写进凭证字典；返回 (新字典, 是否变化)。"""
    ident = of(uid, data, taken)
    out = dict(data or {})
    changed = False
    for key in KEYS:
        if out.get(key) != ident[key]:
            out[key] = ident[key]
            changed = True
    return out, changed


def ensure(db, account) -> dict:
    """取/补某个账号的设备身份：缺的当场派生并落库（幂等）。

    已落盘的**一律不动** —— 换推导公式、换机器都不该让一个号换一次身份，
    那本身就是风控信号。
    """
    try:
        data = json.loads(getattr(account, "auth_json", "") or "{}")
        if not isinstance(data, dict):
            data = {}
    except (TypeError, ValueError):
        data = {}
    uid = uid_of(account)
    if valid_uuid(data.get("device_uuid")) and valid_device_id(data.get("device_id")):
        return of(uid, data)
    fresh, changed = stamp(data, uid, taken_ids(db, int(getattr(account, "id", 0) or 0)))
    if changed:
        account.auth_json = json.dumps(fresh, ensure_ascii=False)
        db.commit()
        try:
            db.refresh(account)
        except Exception:  # noqa: BLE001 - 刷新失败不影响本次身份
            pass
        logger.info("MiniMax 账号 %s 已绑定设备身份（device_id=%s）",
                    getattr(account, "id", "-"), fresh["device_id"])
    return of(uid, fresh)


def masked(ident: dict) -> dict:
    """给面板/日志用的脱敏形态。"""
    ident = ident or {}
    device_id = str(ident.get("device_id") or "")
    device_uuid = str(ident.get("device_uuid") or "")
    return {"device_id": (device_id[:4] + "****") if device_id else "",
            "device_uuid": (device_uuid[:8] + "…") if device_uuid else "",
            "user_id": str(ident.get("user_id") or "")}
