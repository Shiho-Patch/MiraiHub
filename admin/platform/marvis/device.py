"""Marvis 的设备身份：`qimei36`。

来源优先级（只读，绝不新建）：

1. `core/qimei_table.json` 真值表（真机登记过的号）；
2. `core/qimei_pool.json` 台账里 `owners` 反查；
3. `uskey.qimei_for(uid)` 派生（没有台账时兜底）。

一次 `describe()` 只读一遍台账 —— 账号列表一页 50 个号，按行读文件会很慢。
"""
from __future__ import annotations

import logging

from admin.device_identity import EMPTY, row

logger = logging.getLogger("admin.platform.marvis.device")


def _ledger() -> tuple[dict[str, str], dict]:
    """读一遍真值表与池台账；读不到就当空（列表照常出）。"""
    from admin.platform.marvis.core import qimei_assign

    try:
        state = qimei_assign.load_state()
    except Exception:  # noqa: BLE001 - 台账坏了就全走派生，不影响列表
        logger.warning("marvis 设备台账不可读，回退到派生值", exc_info=True)
        return {}, {}
    table = {str(k): str(v) for k, v in (state.table or {}).items()
             if isinstance(v, str)}
    return table, (state.pool or {})


def _per_request_mode() -> bool:
    """当前是否「每请求现签一枚设备串」。

    ## 为什么设备列必须知道这件事（2026-12-26）

    打开 `MARVIS_QIMEI_PER_REQUEST=1` 之后，**请求用的设备串是每次现签的**，
    台账里那枚绑定串根本不参与请求。但这一列原来只读台账，于是界面上：

      · 有绑定的号 → 显示一枚**实际上没在用**的旧串（看着像在用）；
      · 没绑定的号 → 显示「—」（看着像没设备，可它照样能调）。

    两种都是「界面在说假话」。所以在每请求模式下把来源标成 `per_request`，
    让前端渲染成「每请求现签」，而不是拿旧台账冒充当前状态。
    """
    try:
        from admin.platform.marvis.core import endpoints

        return bool(endpoints._per_request_device())
    except Exception:  # noqa: BLE001 - 读不到开关就当没开（保持旧行为）
        return False


def describe(accounts) -> dict:
    from admin.platform.marvis.core import qimei_assign, uskey

    table, pool = _ledger()
    per_request = _per_request_mode()
    out: dict = {}
    for acc in accounts or []:
        if getattr(acc, "id", None) is None:
            continue
        uid = str(acc.uid or "").strip()
        key = qimei_assign.normalize_uid(uid)
        value = table.get(key) or ""
        source = "assigned" if value else ""
        if not value and pool:
            # 池台账里 owners 反向查一遍（真值表只登记真机，池里可能有更多）
            for qimei, entry in pool.items():
                owners = {str(o).strip().upper() for o in (entry.get("owners") or [])}
                if key and key in owners:
                    value, source = qimei, "pool"
                    break
        if per_request:
            # 每请求现签：台账里的串**这一条请求不会用**，如实标注。
            # 仍把绑定串带出去（`device_source=per_request_assigned`），
            # 详情页要靠它回答「这台机器登记的是哪枚」。
            out[acc.id] = row(value, "per_request_assigned" if value else "per_request")
            continue
        if not value and uid:
            try:
                value, source = uskey.qimei_for(uid), "derived"
            except Exception:  # noqa: BLE001
                value, source = "", ""
        out[acc.id] = row(value, source)
    return out


def describe_one(acc) -> dict:
    return describe([acc]).get(getattr(acc, "id", None), dict(EMPTY))
