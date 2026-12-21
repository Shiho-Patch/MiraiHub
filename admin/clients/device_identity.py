"""账号池里显示「这个号现在顶的是哪台设备」—— 跨平台统一入口。

## 为什么不能只认一个平台

上游按**设备**做风控归因，不按账号。而各平台的设备标识是三种完全不同的东西：

| 平台 | 标识 | 权威来源 | 形态 |
|---|---|---|---|
| `wps-lingxi` | `x-kso-device-id` | `core/device_pool.json` 台账 | 网卡 MAC（`aa-bb-cc-dd-ee-ff`） |
| `marvis` | `qimei36` | `core/qimei_table.json` 真值表 + `qimei_pool.json` 台账 | 36 位 hex（`24hex` + `3000` + `8hex`） |
| 默认平台 | `qimei36` | 凭证里的显式值 > uid 派生 | 同上 |
| 其余平台 | 按账号鉴权，没有设备概念 | — | — |

## 分派规则（本文件里不出现任何平台名）

具体哪种标识由**平台自己**实现：`admin/platform/<平台>/device.py`，导出
`describe(accounts) -> {account_id: row}` 与 `describe_one(acc) -> row`。
本文件只按 `account.platform` 的 slug 去找那个模块 —— 没实现的平台回空字典，
控制台那一列自然就是空的，不会平白多一列假数据。

这样做的原因见 `tests/test_gateway_contract.py` 的「admin 平台无关性」：
共享模块一旦写 `if platform == "xxx"`，说明该平台的知识没下沉到平台模块。

## 两条纪律

1. **只读，绝不分配。** 列表页翻一页不应该给一个号凭空造出设备来 ——
   分配发生在入库口（`wps_lingxi._ensure_device`）和各平台自己的 assign。
2. **任何异常都不能让账号列表 500。** 设备是附加信息，台账坏了也得能看到号。
"""
from __future__ import annotations

import importlib
import logging
import sys

logger = logging.getLogger("admin.device_identity")

#: 空值形状：前端按这套字段渲染，缺字段会让列渲染成 `undefined`。
EMPTY = {"device_id": "", "device_source": "",
         "device_bound_at": None, "device_rotated_at": None}


def row(device_id, source="", bound_at=None, rotated_at=None) -> dict:
    """平台模块构造返回值时的统一形状（字段名改动只在这里改）。"""
    return {"device_id": str(device_id or ""), "device_source": str(source or ""),
            "device_bound_at": bound_at, "device_rotated_at": rotated_at}


#: 老名字，平台模块与历史调用方都用它。
_row = row


# ---------------------------------------------------------------------------
# 按平台找实现
# ---------------------------------------------------------------------------
def _slug(platform: str) -> str:
    """`wps-lingxi` → `wps_lingxi`；空串 → 默认平台。"""
    raw = str(platform or "").strip().lower()
    if not raw:
        try:
            from admin.platform.registry import DEFAULT_PLATFORM

            raw = str(DEFAULT_PLATFORM or "").strip().lower()
        except Exception:  # noqa: BLE001 - 注册表读不到就当没有平台
            raw = ""
    return raw.replace("-", "_")


def handler_of(platform: str):
    """取平台自己的设备描述模块；没有就返回 None（调用方回 EMPTY）。"""
    slug = _slug(platform)
    if not slug or not slug.replace("_", "").isalnum():
        return None
    name = "admin.platform.%s.device" % slug
    module = sys.modules.get(name)
    if module is None:
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError:
            # 该平台确实没有设备概念（大多数平台都是这样），不是错误。
            return None
        except Exception:  # noqa: BLE001 - 平台模块自身炸了也不能影响列表
            logger.warning("加载 %s 的设备描述失败", name, exc_info=True)
            return None
    return module if hasattr(module, "describe") else None


# ---------------------------------------------------------------------------
# 对外
# ---------------------------------------------------------------------------
def describe_one(acc) -> dict:
    """单个账号的设备信息（详情页用）。"""
    handler = handler_of(getattr(acc, "platform", ""))
    if handler is None:
        return dict(EMPTY)
    try:
        if hasattr(handler, "describe_one"):
            return dict(handler.describe_one(acc) or EMPTY)
        return dict((handler.describe([acc]) or {}).get(acc.id) or EMPTY)
    except Exception:  # noqa: BLE001 - 设备只是附加信息，绝不让它冒泡
        logger.warning("解析账号 %s 的设备号失败", getattr(acc, "id", "?"),
                       exc_info=True)
        return dict(EMPTY)


def describe(accounts) -> dict:
    """批量：`{account_id: {device_id, device_source, ...}}`。

    按平台分组后交给平台模块一次算完 —— marvis 那种要读真值表的实现
    不能按行读文件。
    """
    rows = [a for a in (accounts or []) if getattr(a, "id", None)]
    out: dict = {}
    grouped: dict[str, list] = {}
    for acc in rows:
        grouped.setdefault(str(getattr(acc, "platform", "") or "").lower(),
                           []).append(acc)

    for platform, group in grouped.items():
        handler = handler_of(platform)
        if handler is None:
            continue
        try:
            out.update(handler.describe(group) or {})
        except Exception:  # noqa: BLE001
            logger.warning("解析 %s 设备号失败，本批跳过", platform or "(default)",
                           exc_info=True)

    for acc in rows:
        out.setdefault(acc.id, dict(EMPTY))
    return out
