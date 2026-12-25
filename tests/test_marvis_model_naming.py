#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模型名改写回归：可读名不该被改写成槽位名（2026-11-15 线上 404）。

## 事故

线上 `deepseek-v4.1-flash-marvis` 一直 404，日志：

    dispatch 分叉 | raw_model='main-auto' -> platform='marvis'
    dispatch 模型不属于目标平台 model=main-auto platform=marvis

链路：`alias_to_upstream()` 把 `deepseek-v4.1-flash` 改写成槽位名
`main-auto`，紧接着 `_model_for_platform()` 按 `model_configs` 校验归属 ——
而同步后的清单里存的是**可读名**，`main-auto` 不在其中 → 判「不属于该平台」。

修法：平台已把可读名当作自己的 `model_configs.model_id` 时，**不**再做别名改写
（`is_native_model_id`）。Qoder 的 `deepseek-flash` 不是原生 id，照旧改写，
所以别的平台不受影响。

运行：
  python tests/test_marvis_model_naming.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(ROOT))

from admin.platform import model_suffix  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [ok] {name}")
    else:
        FAIL += 1
        print(f"  [!!] {name}  {detail}")


def test_marvis_no_rewrite() -> None:
    """Marvis 的可读名 / 槽位名不再被**跨平台改名**，但仍会回平台归属。

    ## 2026-11-20 跟着 PR #59 改了

        旧断言：`alias_to_upstream(name) == ("", "")` —— 表示「完全不改写」。

        PR #59 加了「裸模型名按平台归属路由」之后，带 marvis 后缀的模型名
        会返回 `("marvis", "<槽位名>")`：这里的第二个元素不是给上游的**改名**，
        而是该模型在 marvis 平台上的槽位 —— 路由用它决定打到哪个平台。

        所以要区分两件事：
          · **跨平台改名**（把 `xxx-marvis` 改成别家平台的模型 id）→ 仍然不许
          · **平台归属解析**（认出这是 marvis 的哪个槽位）→ PR #59 之后正常

    下面同时锁这两条：平台必须是 marvis，槽位必须落在合法表里。
    """
    print("\n== Marvis：可读名/wiki 槽位名不再被跨平台改写，但要正确归属 ==")
    expected = {
        "deepseek-v4.1-flash-marvis": "main-auto",
        "deepseek-v4-pro-marvis": "deepseek-v4-pro-external",
        "hy3-marvis": "hy3-preview-agent-real",
    }
    for name in ("deepseek-v4.1-flash-marvis", "deepseek-v4.1-flash",
                 "deepseek-v4-pro-marvis", "hy3-marvis"):
        got = model_suffix.alias_to_upstream(name)
        if name in expected:
            check(f"{name} 归属 marvis 且槽位正确",
                  got == ("marvis", expected[name]), got)
        else:
            # 不带后缀的裸名：不在 merivs 后缀表里，保持原样
            check(f"{name} 不改写", got == ("", ""), got)


def test_marvis_suffix() -> None:
    print("\n== Marvis：后缀照常剥离 ==")
    pid, bare, matched = model_suffix.resolve("deepseek-v4.1-flash-marvis")
    check("后缀识别为 marvis", pid == "marvis" and matched, pid)
    check("裸名正确", bare == "deepseek-v4.1-flash", bare)


def test_other_platforms_intact() -> None:
    print("\n== 其它平台的别名改写不受影响 ==")
    # Qoder 的配置 id 是缩写，必须继续改写，否则上游 400
    check("deepseek-flash-qoder -> dfmodel",
          model_suffix.alias_to_upstream("deepseek-flash-qoder") == ("qoder", "dfmodel"),
          model_suffix.alias_to_upstream("deepseek-flash-qoder"))
    check("deepseek-v4-pro-qoder -> dmodel",
          model_suffix.alias_to_upstream("deepseek-v4-pro-qoder") == ("qoder", "dmodel"),
          model_suffix.alias_to_upstream("deepseek-v4-pro-qoder"))
    # 已经是原生 id 的不动
    for name in ("dfmodel-qoder", "kmodel-qoder", "spark-x2.6-loomy",
                 "glm-5.3-trae-cn", "auto-qoder"):
        got = model_suffix.alias_to_upstream(name)
        check(f"{name} 原生 id 不改写", got == ("", ""), got)


def test_disabled_legacy_slot_does_not_shadow_enabled_native() -> None:
    """已禁用的旧槽位不能靠别名归一压过已启用的原生模型。"""
    print("\n== Marvis：已启用的可读名不被已禁用的旧槽位 main-auto 误杀 ==")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from admin.models import Base, ModelConfig
    from admin.platform import dispatch

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        db.add_all([
            ModelConfig(platform="marvis", model_id="deepseek-v4.1-flash", enabled=1),
            ModelConfig(platform="marvis", model_id="main-auto", enabled=0,
                        upstream_metadata='{"name":"DeepSeek-V4.1-Flash"}'),
            ModelConfig(platform="loomy", model_id="spark-x2.6", enabled=0,
                        upstream_metadata='{"name":"Spark-X2.6"}'),
        ])
        db.commit()
        check("可读名 deepseek-v4.1-flash 不被旧槽位误判",
              dispatch._disabled_model_id(db, "marvis", "deepseek-v4.1-flash") == "",
              dispatch._disabled_model_id(db, "marvis", "deepseek-v4.1-flash"))
        mapped, err = dispatch._model_for_platform(db, "marvis", "deepseek-v4.1-flash")
        check("_model_for_platform 返回原生可读名且无禁用错误",
              mapped == "deepseek-v4.1-flash" and err is None, (mapped, err))
        check("显式请求已禁用旧槽位仍被拦截",
              dispatch._disabled_model_id(db, "marvis", "main-auto") == "main-auto",
              dispatch._disabled_model_id(db, "marvis", "main-auto"))
        check("大小写不同的可读名也不被误判",
              dispatch._disabled_model_id(db, "marvis", "DeepSeek-V4.1-Flash") == "",
              dispatch._disabled_model_id(db, "marvis", "DeepSeek-V4.1-Flash"))
        check("只禁用原生模型时按原样拦截",
              dispatch._disabled_model_id(db, "loomy", "spark-x2.6") == "spark-x2.6",
              dispatch._disabled_model_id(db, "loomy", "spark-x2.6"))
        check("只禁用原生模型时按别名拦截",
              dispatch._disabled_model_id(db, "loomy", "Spark-X2.6") == "spark-x2.6",
              dispatch._disabled_model_id(db, "loomy", "Spark-X2.6"))
    finally:
        db.close()
        engine.dispose()


def test_guard_source() -> None:
    print("\n== 防护实现（静态检查）==")
    suffix_src = (ROOT / "admin" / "platform" / "model_suffix.py").read_text(encoding="utf-8")
    check("alias_to_upstream 调用了原生 id 判定",
          "is_native_model_id" in suffix_src)
    check("判定发生在改写之前",
          suffix_src.index("is_native_model_id") <
          suffix_src.index("MODEL_NAME_MAP"), "顺序不对")

    router_src = (ROOT / "admin" / "platform" / "models_router.py").read_text(encoding="utf-8")
    check("is_native_model_id 有定义", "def is_native_model_id" in router_src)
    # 这个函数内部必须自己 import ModelConfig —— 本模块是函数内局部导入的，
    # 少了这一句 NameError 会被 except 吞掉，防护永远返回 False。
    body = router_src[router_src.index("def is_native_model_id"):]
    body = body[:body.index("\ndef ")]
    check("函数内自行导入 ModelConfig",
          "from admin.models import ModelConfig" in body)
    check("异常时记日志而不是静默",
          "logger.warning" in body, body[:200])


if __name__ == "__main__":
    test_marvis_no_rewrite()
    test_marvis_suffix()
    test_other_platforms_intact()
    test_disabled_legacy_slot_does_not_shadow_enabled_native()
    test_guard_source()
    print()
    print(f"通过 {PASS} / {PASS + FAIL}")
    sys.exit(1 if FAIL else 0)
