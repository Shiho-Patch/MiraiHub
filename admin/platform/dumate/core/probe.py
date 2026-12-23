# -*- coding: utf-8 -*-
"""DuMate 模型可用性探针（「这个名字到底能不能调用」）。

## 为什么需要它

上游 `/gateway/apis/v1/models` 给的是**账号可见的候选面**，不等于「都能调」：
同一批名字在不同账号上会分别回 200 / 403 `model_access_denied` /
400 `required headers invalid` / 404 `api not registered`。社区仓库对同一模型
给出相反结论就是这个原因（见 dumate2api `src/dumate-availability.js` 的注释）。

所以这里不猜：**逐个发一次最小请求**，把结论记下来。

## 结论分类（与 dumate2api 同口径）

| status | 判据 | 含义 |
|---|---|---|
| `ok` | 2xx 且拿到内容或 usage | 能调用 |
| `dead` | 404 / `invalid_model` / `api not registered` | 这个名字不存在 |
| `required_headers` | 400 且文案含 `required headers invalid` | 请求头形状问题（换官方头可解） |
| `denied` | 403 且文案含 `model_access_denied` | 头对了，账号没这个模型权限 |
| `error` | 其余（429 / 5xx / 网络 / 未知 400） | 说明不了问题，下次再探 |

只有 `dead` 会被 `/v1/models` 隐藏：`denied` 换号/换套餐可能就能用，
`required_headers` 是我们的头问题而不是名字不存在 —— 把它们隐藏等于自断退路。

## 结果落在哪

进程内缓存（7 天 TTL），**不写盘**：探针结果绑定「当时的账号 + 请求头形状」，
换账号就该重探；落盘反而会让一份过期结论长期生效。要复核就再跑一次。
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor

from admin.platform.dumate.core import client
from admin.platform.dumate.services import chat as dm_chat

logger = logging.getLogger("admin.platform.dumate.probe")

#: 探针结论的 TTL（秒）。超过就当没探过（不改 `/v1/models` 的暴露面）。
TTL_S = 7 * 24 * 3600
#: 默认并发：上游对单账号有在途上限（4），探针只取 2，别把号打爆。
DEFAULT_WORKERS = 2
#: 探针请求用的最小预算：只验证「能不能进流水线」，不需要生成多少字。
PROBE_MAX_TOKENS = 8

_RESULTS: dict[str, dict] = {}
_PROBE_LOCK = None


def _lock():
    global _PROBE_LOCK
    if _PROBE_LOCK is None:
        import threading

        _PROBE_LOCK = threading.Lock()
    return _PROBE_LOCK


def _classify(exc: client.UpstreamError | None, *, ok: bool) -> str:
    """一次探针结果 → 五档状态。"""
    if ok:
        return "ok"
    if exc is None:
        return "error"
    message = str(getattr(exc, "message", "") or "") + " " + str(
        getattr(exc, "detail", "") or "")
    lowered = message.lower()
    status = int(getattr(exc, "status", 0) or 0)
    if "required headers invalid" in lowered:
        return "required_headers"
    if status == 403 and "model_access_denied" in lowered:
        return "denied"
    if status == 404 or "invalid_model" in lowered or "api not registered" in lowered:
        return "dead"
    if str(getattr(exc, "kind", "")) in ("model_unknown",):
        return "dead"
    return "error"


def _one(account, model: str, *, db=None,
         max_tokens: int = PROBE_MAX_TOKENS) -> dict:
    """探一个模型：走与真实对话完全相同的组包链路，只把预算压到最小。"""
    started = time.perf_counter()
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": max_tokens,
        "stream": True,
    }
    try:
        plan = dm_chat.prepare(db, account, body)
    except client.UpstreamError as exc:
        return {"model": model, "status": _classify(exc, ok=False),
                "http": int(getattr(exc, "status", 0) or 0),
                "message": str(getattr(exc, "message", ""))[:160],
                "ms": int((time.perf_counter() - started) * 1000)}
    try:
        result = dm_chat.collect_openai(plan)
    except client.UpstreamError as exc:
        return {"model": model, "status": _classify(exc, ok=False),
                "http": int(getattr(exc, "status", 0) or 0),
                "message": str(getattr(exc, "message", ""))[:160],
                "upstream_model": plan.get("upstream_model", ""),
                "ms": int((time.perf_counter() - started) * 1000)}
    except Exception as exc:  # noqa: BLE001
        return {"model": model, "status": "error", "http": 0,
                "message": "%s: %s" % (type(exc).__name__, str(exc)[:120]),
                "ms": int((time.perf_counter() - started) * 1000)}
    choices = result.get("choices") or []
    got = bool(choices) or bool(result.get("usage"))
    return {
        "model": model,
        "status": "ok" if got else "error",
        "http": 200,
        "message": "" if got else "空响应",
        "upstream_model": plan.get("upstream_model", ""),
        "usage": (result.get("usage") or {}).get("total_tokens", 0),
        "ms": int((time.perf_counter() - started) * 1000),
    }


def probe(account, models: list[str], *, db=None, workers: int = DEFAULT_WORKERS,
          max_tokens: int = PROBE_MAX_TOKENS) -> dict:
    """批量探（并发受控），结果写进进程内缓存并返回本次结论。"""
    wanted = [str(m) for m in (models or []) if str(m or "").strip()]
    started = time.perf_counter()
    rows: list[dict] = []
    if wanted:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(wanted)))) as pool:
            rows = list(pool.map(lambda m: _one(account, m, db=db,
                                                max_tokens=max_tokens),
                                 wanted))
    now = time.time()
    with _lock():
        for row in rows:
            row["at"] = now
            _RESULTS[row["model"]] = row
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {
        "account": int(getattr(account, "id", 0) or 0),
        "count": len(rows),
        "counts": counts,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "items": rows,
        "ttl_s": TTL_S,
    }


def results() -> dict:
    """当前缓存里的结论（过期的顺手清掉）。"""
    now = time.time()
    out = {}
    with _lock():
        for model, row in list(_RESULTS.items()):
            if now - float(row.get("at") or 0) > TTL_S:
                _RESULTS.pop(model, None)
                continue
            out[model] = row
    return out


def dead_models() -> set[str]:
    """被探针判死（名字不存在）的模型 —— 只有这一档允许从 `/v1/models` 隐藏。"""
    return {model for model, row in results().items()
            if str(row.get("status") or "") == "dead"}


def reset() -> None:
    """清空缓存（测试与「重新探一遍」用）。"""
    with _lock():
        _RESULTS.clear()
