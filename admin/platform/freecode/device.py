"""FreeCode 的「设备号」：机器身份（x-freecode-machine-identity）。

上游按**机器身份**归因设备（`freecode:machine-fingerprint:v1` 指纹 +
MachineGuid / BIOS 序列号等组件哈希），不按账号。客户端把这份身份编成
`base64url(JSON {v,f,q,c})` 填进 `x-freecode-machine-identity`；网关用同一
算法（`core/protocol.machine_identity`）复算，所以控制台直接显示凭证里
存的那一份 —— **只读、不联网、不分配**。

没有安装标识的号（手工粘 refresh_token 进来）显示为空，不编造。
"""
from __future__ import annotations

import base64
import json
import logging

from admin.device_identity import EMPTY, row

logger = logging.getLogger("admin.platform.freecode.device")


def decode_identity(value: str) -> dict:
    """拆开 `x-freecode-machine-identity` → `{fingerprint, strength}`。

    解不开就当没有（上游改了版本号也不该让账号列表 500）。
    """
    raw = str(value or "").strip()
    if not raw:
        return {}
    try:
        pad = "=" * (-len(raw) % 4)
        payload = json.loads(base64.urlsafe_b64decode(raw + pad).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(payload, dict):
        return {}
    return {"fingerprint": str(payload.get("f") or ""),
            "strength": str(payload.get("q") or "")}


def _row_of(account) -> dict:
    from admin.platform.freecode.services import accounts as fa

    try:
        data = fa.load(account)
    except Exception:  # noqa: BLE001 - 凭证坏了也不能让账号列表 500
        return dict(EMPTY)
    installation = str(data.get("installation_id") or "").strip()
    ident = decode_identity(data.get("identity") or "")
    if not installation and not ident:
        return dict(EMPTY)
    strength = ident.get("strength") or ""
    source = "机器身份" + ("(%s)" % strength if strength else "")
    return row(installation, source)


def describe(accounts) -> dict:
    out: dict = {}
    for acc in accounts or []:
        if getattr(acc, "id", None) is None:
            continue
        out[acc.id] = _row_of(acc)
    return out


def describe_one(acc) -> dict:
    return _row_of(acc)
