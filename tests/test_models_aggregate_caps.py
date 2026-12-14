# PERSISTENT REGRESSION TESTS — keep this file in the repo.
# -*- coding: utf-8 -*-
"""`/v1/models` 跨平台聚合的能力来源选择（issue #195）。

## 线上症状

`MiniMax-M3.1-Flash` 在三个平台各有一份配置：

| 平台 | model_id | upstream_metadata | 单行能力解析 |
|---|---|---|---|
| workbuddy | `minimax-m3.1-flash` | 显式 1M/128K + 图片 + 推理 + 三档档位 | 真实值 |
| trae | `minimax-m3.1-flash` | 只有 name/vendor | 品牌兜底 |
| qoder | `mmodel` | 只有 name/vendor | 通用兜底 128K/16K |

聚合查询按 `platform` 升序（qoder < trae < workbuddy），旧实现取
「第一条 `caps` 非空的记录」—— 但 `_capabilities_of()` 末尾有两层兜底，
**`caps` 永远非空**，于是 qoder 的 128K/16K/纯文本 盖掉了 workbuddy 的显式
声明，客户端据此触发「上下文容量错误」。

## 本文件锁定的行为

1. 显式声明优先于兜底推断（数值取最小、布尔取与、档位取交集）；
2. 全组都没有声明时仍能稳定兜底，不会变空；
3. 展示名不泄漏内部槽位别名（`mmodel`），也不能因为是官方字段就照抄；
4. 单平台视图（`aggregate_only=False`）行为不变。

运行：
  python tests/test_models_aggregate_caps.py
  pytest tests/test_models_aggregate_caps.py -q
"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(ROOT))

_TMP_ROOT = Path(tempfile.mkdtemp(prefix="miraihub-caps-195-"))
atexit.register(shutil.rmtree, _TMP_ROOT, True)
os.environ["ADMIN_DATABASE_URL"] = "sqlite:///" + (_TMP_ROOT / "unused.db").as_posix()

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from admin.db import Base  # noqa: E402
from admin.models import ModelConfig  # noqa: E402
from admin.platform import models_router as mr  # noqa: E402

#: 现场 WorkBuddy 的显式元数据（1M 输入 / 128K 输出 / 图片 / 推理 / 三档）。
WORKBUDDY = {
    "name": "MiniMax-M3.1-Flash",
    "maxInputTokens": 1000000,
    "maxOutputTokens": 128000,
    "supportsImages": True,
    "supportsReasoning": True,
    "reasoning": {"supportedEfforts": ["low", "medium", "high"],
                  "defaultEffort": "medium"},
}
#: Trae 现场只有 name/vendor。
TRAE = {"name": "MiniMax-M3.1-Flash", "vendor": "minimax"}
#: Qoder 现场给的是内部槽位别名。
QODER = {"name": "mmodel", "vendor": "minimax"}


def _new_db(name: str):
    engine = create_engine("sqlite:///" + (_TMP_ROOT / ("%s.db" % name)).as_posix(),
                           future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return Session(), engine


def _seed(db, rows) -> None:
    for platform, model_id, metadata in rows:
        db.add(ModelConfig(platform=platform, model_id=model_id, enabled=1, note="",
                           upstream_metadata=json.dumps(metadata, ensure_ascii=False)))
    db.commit()
    db.expire_all()


def _aggregate(db) -> dict:
    mr.invalidate()
    data = mr.build_payload(db, aggregate_only=True)["data"]
    hits = [item for item in data if "minimax" in str(item.get("id") or "")]
    assert len(hits) == 1, "期望聚合成一条，实际 %r" % ([i.get("id") for i in data],)
    return hits[0]


def test_explicit_caps_win_over_fallback() -> None:
    """核心复现：显式 1M/128K 不能被字母序靠前的槽位兜底盖掉。"""
    mr.invalidate()
    db, engine = _new_db("explicit")
    try:
        _seed(db, [("workbuddy", "minimax-m3.1-flash", WORKBUDDY),
                   ("trae", "minimax-m3.1-flash", TRAE),
                   ("qoder", "mmodel", QODER)])
        item = _aggregate(db)
        assert item["contextWindow"] == 1000000, item
        assert item["maxTokens"] == 128000, item
        assert item["inputModalities"] == ["text", "image"], item
        assert item["reasoningEfforts"] == ["low", "medium", "high"], item
        assert item["caps"]["context_window"] == 1000000, item["caps"]
        # 展示名不能是槽位别名，也不能是上游 name 里的别名
        assert item["name"] == "MiniMax-M3.1-Flash", item
        assert item["base_model"] == "minimax-m3.1-flash", item
    finally:
        db.close()
        engine.dispose()


def test_all_fallback_still_works() -> None:
    """全组都没有显式能力时仍要给出可用的兜底值（不能因为拿掉声明就变空）。"""
    mr.invalidate()
    db, engine = _new_db("fallback")
    try:
        _seed(db, [("workbuddy", "minimax-m3.1-flash", {"name": "MiniMax-M3.1-Flash"}),
                   ("trae", "minimax-m3.1-flash", TRAE),
                   ("qoder", "mmodel", QODER)])
        item = _aggregate(db)
        assert isinstance(item["contextWindow"], int) and item["contextWindow"] > 0, item
        assert isinstance(item["maxTokens"], int) and item["maxTokens"] > 0, item
    finally:
        db.close()
        engine.dispose()


def test_conflicting_declarations_take_conservative_value() -> None:
    """两个平台都声明时：数值取小、布尔取与、档位取交集。"""
    mr.invalidate()
    db, engine = _new_db("conflict")
    try:
        _seed(db, [("workbuddy", "minimax-m3.1-flash", WORKBUDDY),
                   ("trae", "minimax-m3.1-flash",
                    {"name": "MiniMax-M3.1-Flash", "maxInputTokens": 512000,
                     "maxOutputTokens": 64000, "supportsImages": False,
                     "reasoning": {"supportedEfforts": ["low", "high"]}}),
                   ("qoder", "mmodel", QODER)])
        item = _aggregate(db)
        # 按最大值公布会让只有 512K 的后端承接超限请求 -> 取较小值
        assert item["contextWindow"] == 512000, item
        assert item["maxTokens"] == 64000, item
        # 有一个声明行不支持看图 -> 对外不提 image
        assert item["inputModalities"] == ["text"], item
        assert item["reasoningEfforts"] == ["low", "high"], item
    finally:
        db.close()
        engine.dispose()


def test_display_name_never_leaks_slot_alias() -> None:
    """所有平台的官方 name 都是槽位别名时，展示名退回可读模型名。"""
    mr.invalidate()
    db, engine = _new_db("alias")
    try:
        _seed(db, [("workbuddy", "minimax-m3.1-flash", {"name": "mmodel"}),
                   ("trae", "minimax-m3.1-flash", {"name": "mmodel"}),
                   ("qoder", "mmodel", QODER)])
        item = _aggregate(db)
        assert item["name"] == "minimax-m3.1-flash", item
        assert item["display_name"] == "minimax-m3.1-flash", item
    finally:
        db.close()
        engine.dispose()


def test_single_platform_view_unchanged() -> None:
    """单平台视图仍然按各自的 metadata 输出，不受聚合规则影响。"""
    mr.invalidate()
    db, engine = _new_db("single")
    try:
        _seed(db, [("workbuddy", "minimax-m3.1-flash", WORKBUDDY),
                   ("qoder", "mmodel", QODER)])
        mr.invalidate()
        data = mr.build_payload(db, aggregate_only=False)["data"]
        by_platform = {item["platform"]: item for item in data}
        assert by_platform["workbuddy"]["contextWindow"] == 1000000, by_platform
        assert by_platform["workbuddy"]["inputModalities"] == ["text", "image"]
        # qoder 只有兜底值：128K / 纯文本（没有被 workbuddy 的声明污染）
        qoder = [item for pid, item in by_platform.items() if pid.startswith("qoder")]
        assert qoder, by_platform
        assert qoder[0]["contextWindow"] == 128000, qoder[0]
        assert qoder[0]["inputModalities"] == ["text"], qoder[0]
    finally:
        db.close()
        engine.dispose()
