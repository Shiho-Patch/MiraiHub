"""千问办公「设备指纹」：一个账号 = 一台固定设备，账号之间互不共享。

## 为什么要按账号派生（而不是整机一个）

上游把 `refresh_token` 绑在 `machine_id` 上（授权时传进 `selectAccounts` 的那个
值）。如果一台机器上所有账号都用同一个 `machine_id`，在风控眼里它们就是
**同一台设备上的多个账号** —— 同设备多号是典型的关联特征。

参考实现（`qwenwork2api/lib/fingerprint.mjs`）：`machineId = md5(salt:uid)` 再
摆成 UUID v4 的样子，每账号一个盐；换盐 = 换设备，账号之间没有共享值。

## 三条铁律

1. **已绑定的不能换**：`machine_id` 一旦授权成功就绑在 refresh_token 上，
   换掉等于换设备，上游会拒刷新 —— 所以已有值一律保留，只补缺失的。
2. **新授权一个号一个**：`device.DeviceSession` 每次生成独立 UUID，不再用整机值。
3. **导入的号按 uid 派生**：客户端授权导入没有 `machine_id`，用 `uid + salt`
   稳定派生，重启/换机器都不变。
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import uuid

logger = logging.getLogger("admin.platform.qwenwork.identity")


def new_salt() -> str:
    """一次性的盐（换指纹时换它）。"""
    return secrets.token_hex(8)


def derive_machine_id(uid: str, salt: str = "") -> str:
    """`md5(salt:uid)` → 摆成 UUID v4 形状（上游只认带连字符的 UUID）。

    与参考实现逐字节等价：`h[0:12] + '4' + h[13:16] + 'a' + h[17:]`。
    """
    seed = "%s:%s" % (salt or "machine", uid or "anonymous")
    digest = hashlib.md5(seed.encode("utf-8")).hexdigest()
    shaped = digest[:12] + "4" + digest[13:16] + "a" + digest[17:]
    return "%s-%s-%s-%s-%s" % (shaped[:8], shaped[8:12], shaped[12:16],
                               shaped[16:20], shaped[20:32])


def derive_session_id(uid: str) -> str:
    """会话级标识（给 `session_id` 用，与设备标识分开）。"""
    return derive_machine_id(uid, "session")


def new_machine_id() -> str:
    """给「还没有账号身份」的时刻用（授权发起时）。"""
    return str(uuid.uuid4())


def ensure_machine_id(data: dict, uid: str = "") -> str:
    """保证凭证里有**自己的** machine_id，返回它（就地修改）。

    已有值一律保留：它可能已经绑在 refresh_token 上了，换掉会把这个号刷废。
    """
    current = str(data.get("machine_id") or "").strip()
    if current:
        return current
    target_uid = uid or str(data.get("uid") or "")
    derived = derive_machine_id(target_uid, str(data.get("machine_salt") or ""))
    data["machine_id"] = derived
    if not data.get("machine_salt"):
        # 记下盐：以后想「换指纹」就有据可依（换盐 = 换设备，需要重登）
        data["machine_salt"] = "derived"
    logger.info("给账号补独立设备码 uid=%s", target_uid[:8] or "?")
    return derived
