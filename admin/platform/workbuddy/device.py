"""默认平台（WorkBuddy）的设备身份展示：`device_id` + `qimei36`。

一个号一台设备、一套值，绑在该号的凭证里（`core/device_id.py`）：
    `deviceId`（= `X-Device-Id` / `X-Channel-Device-Id`，小写 GUID）
    `qimei36` （= `X-Device-Id-List`）
    `deviceName`（= `X-Device-Name`）
    `umid`（本地统一指纹位，**不发送**）

来源优先级：凭证里的档案（真机导入 = `imported`，本系统生成 = `generated`）
> 老数据的平铺字段 > 空。**这里只读，绝不生成** —— 列表页翻一页不该给一个号
凭空造出设备来，分配发生在登录收尾与 `AccountSession` 构造时。
"""
from __future__ import annotations

import json
import logging

from admin.device_identity import EMPTY, row

logger = logging.getLogger("admin.platform.workbuddy.device")


def _profile_of(acc) -> dict:
    from admin.platform.workbuddy.core import device_id

    raw = getattr(acc, "auth_json", "") or ""
    if not raw:
        return {}
    try:
        return device_id.profile_of(json.loads(raw)) or {}
    except Exception:                                          # noqa: BLE001
        return {}


def describe_one(acc) -> dict:
    prof = _profile_of(acc)
    if prof.get("deviceId"):
        out = row(prof["deviceId"], str(prof.get("source") or "generated"))
        # 附加字段（前端按需渲染，缺了不影响列表）
        out.update({
            "device_name": str(prof.get("deviceName") or ""),
            "qimei36": str(prof.get("qimei36") or ""),
            "umid": str(prof.get("umid") or ""),
            "device_fingerprint": str(prof.get("fingerprint") or ""),
        })
        return out
    # 老数据：只有 qimei36 时至少把「这台设备」显示出来。
    try:
        from admin.platform.workbuddy.core import qimei

        legacy = qimei.from_credential(getattr(acc, "auth_json", "") or "")
    except Exception:                                          # noqa: BLE001
        legacy = ""
    return row(legacy, "credential") if legacy else dict(EMPTY)


def describe(accounts) -> dict:
    out: dict = {}
    for acc in accounts or []:
        if getattr(acc, "id", None) is None:
            continue
        out[acc.id] = describe_one(acc)
    return out


__all__ = ["describe", "describe_one", "EMPTY"]
