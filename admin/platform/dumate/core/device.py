"""设备 ID 派生：`1|windows.<hex(HMAC-SHA256(seed, "qianfan"))>`。

## 为什么可以完全离线复刻

上游没有下发设备指纹的接口，`X-Dumate-Device-Id` 是客户端**本地算出来**的：

    deviceId = "1|windows." + hex( HMAC-SHA256(key = <每账号随机 GUID>,
                                              msg = "qianfan") )

所以不需要读真实 `MachineGuid`（recon 明确写「不用真实 MachineGuid」），
每账号随机一个 GUID 当 key、落库保存、之后**永久复用**即可。

## 为什么必须落库复用

上游按「账号 + 设备」判风控。每次请求换一个 device_id 等于「同一个号在
无数台机器上登录」，是最典型的脚本特征。所以取值顺序是：
库里已有 → 直接返回；没有 → 生成 seed 与 id，**由调用方负责写回 auth_json**。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import uuid

#: 上游格式：`1|windows.` + 64 位小写 hex。
DEVICE_ID_PREFIX = "1|windows."
DEVICE_ID_RE = re.compile(r"^1\|windows\.[0-9a-f]{64}$")

#: HMAC 的固定消息（客户端的常量，改了就与官方不一致）。
_HMAC_MESSAGE = b"qianfan"


def new_seed() -> str:
    """新的设备种子（随机 GUID 字符串，能直接塞进 HMAC 的 key）。"""
    return str(uuid.uuid4())


def derive_device_id(seed: str) -> str:
    """种子 → 设备 ID。**确定性**：同一 seed 永远同一个结果。"""
    key = str(seed or "").encode("utf-8")
    digest = hmac.new(key, _HMAC_MESSAGE, hashlib.sha256).hexdigest()
    return DEVICE_ID_PREFIX + digest


def is_valid_device_id(value) -> bool:
    return bool(DEVICE_ID_RE.match(str(value or "")))


def ensure_device_id(data: dict) -> tuple[str, str]:
    """从凭证里取设备身份，返回 `(device_id, seed)`。

    * 有 `device_id` 且格式对 → 连 seed 一起返回（原样复用）
    * `device_id` 格式不对 / 缺失 → 用已有 `machine_seed` 重算，
      没 seed 就新建一个
    * **写回 `data`**：调用方拿到后负责 `account.auth_json = json.dumps(data)`，
      本函数不碰数据库（core 层不依赖 admin）。
    """
    seed = str(data.get("machine_seed") or "").strip()
    device_id = str(data.get("device_id") or "").strip()
    if is_valid_device_id(device_id) and seed:
        return device_id, seed
    if not seed:
        seed = new_seed()
    device_id = derive_device_id(seed)
    data["machine_seed"] = seed
    data["device_id"] = device_id
    return device_id, seed


def mask_device_id(device_id: str) -> str:
    """日志/前端展示用：只留前 16 位（**不要在日志里打完整设备 ID**）。"""
    text = str(device_id or "")
    if len(text) <= 16:
        return text
    return text[:16] + "…"
