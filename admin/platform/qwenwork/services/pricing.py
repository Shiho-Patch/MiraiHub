"""千问办公的积分倍率：**运行时从上游模型目录同步，不写死任何值**。

## 两个必须说清的事实（2026-12-23 实测）

1. **结束帧不给积分**。上游统计帧只有这些键：

       usage:      {prompt_tokens, completion_tokens, total_tokens, *_details}
       raw_usage:  {data: {同上}, provider_model, ttft, account_discount,
                    model_level, target, task_mode, model_context}
       sub_usages: []

   没有 credits / cost / points 任何一个字段。所以「读上游返回的积分」不存在，
   积分只能由**倍率 × token** 估算，或由**钱包余额差**实测。

2. **`rate` 与实扣对不上**。同一账号跑一次 `pro`（total=19 token）：

       钱包 1993.0503 → 1993.0476，实扣 0.0027
       按 rate=1.0 推算：19 × 1.0 / 1000 = 0.0190        ← 差约 7 倍

   所以 `rate` 只能当**相对倍率**（哪个档更贵），不能当积分单价。
   精确消耗以 `credits_meter`（钱包差值）为准。

`sync_rates` 的用途是：把上游 `rate` 同步进 `ModelConfig.credit_multiplier`，
让 `credits_for()` 至少能给出**相对量级**的估算（日志标注「估算」），
真实值由请求前后的钱包差补齐（`services/credits_meter.py`）。
"""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

logger = logging.getLogger("admin.platform.qwenwork.pricing")

PLATFORM = "qwenwork"


def sync_rates(db: Session, models: list[dict]) -> dict:
    """把上游目录里的 `rate` 写进 `ModelConfig.credit_multiplier`（幂等）。

    只动 `platform='qwenwork'` 的行；上游没给 `rate` 的模型跳过（不猜）。
    """
    from admin.models import ModelConfig

    updated, created, skipped = 0, 0, 0
    for item in models or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        rate = item.get("rate")
        if not key or not isinstance(rate, (int, float)) or isinstance(rate, bool):
            skipped += 1
            continue
        rate = float(rate)
        if rate < 0:
            skipped += 1
            continue
        row = (db.query(ModelConfig)
               .filter(ModelConfig.model_id == key,
                       ModelConfig.platform == PLATFORM).first())
        if row is None:
            row = ModelConfig(model_id=key, platform=PLATFORM, enabled=1,
                              credit_multiplier=rate,
                              display_name=str(item.get("display_name") or ""))
            db.add(row)
            created += 1
        else:
            if abs(float(row.credit_multiplier or 0) - rate) > 1e-9:
                row.credit_multiplier = rate
                updated += 1
            if not getattr(row, "display_name", ""):
                row.display_name = str(item.get("display_name") or "")
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("同步积分倍率失败")
        return {"ok": False, "updated": 0, "created": 0, "skipped": skipped}
    if updated or created:
        logger.info("千问办公积分倍率已同步：更新 %d / 新增 %d（跳过 %d）",
                    updated, created, skipped)
    return {"ok": True, "updated": updated, "created": created, "skipped": skipped}


def multiplier_of(db: Session, model_id: str) -> float:
    """查一个模型的本平台倍率（给排障 / 单测用）。"""
    from admin.models import ModelConfig

    row = (db.query(ModelConfig)
           .filter(ModelConfig.model_id == model_id,
                   ModelConfig.platform == PLATFORM).first())
    return float(row.credit_multiplier or 0) if row is not None else 0.0
