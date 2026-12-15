"""按上游定价表把一次调用折算成积分（**分项计费**，不是「总token×倍率」）。

## 为什么必须分项

上游 `pricing-catalog` 给的是三类单价（积分 / 百万 token，实测 deepseek-flash）：

    inputCredits      = 100    未缓存输入
    outputCredits     = 400    输出
    cacheInputCredits =   2    缓存命中输入

缓存输入比输出便宜 **200 倍**。把三者压成「总 token × 一个倍率」，
在缓存命中 99% 的场景下会把消耗算高一个数量级 —— 实测差距 4.6 vs 0.25。

## 两步价格

1. **标价**：上面三个单价直接算，不含时段折扣；
2. **实扣**：标价 × `costMultiplier`（平峰 0.05 / 高峰另算，见 `timeBasedPricing`）。

`estimate()` 默认返回**标价**（和上游 `creditsUsed` 的展示口径一致），
同时给出 `charged`（乘过时段倍率的值），两个都记进账里，对账时能选口径。

## 缓存策略

定价表按账号缓存 10 分钟。`pricing-catalog` 是低频变化的配置，
每请求拉一次会让热路径多一次上游 RT。
"""
from __future__ import annotations

import logging
import threading
import time

from . import client

logger = logging.getLogger("admin.platform.lobsterai.pricing")

#: 定价表缓存：`account_id -> (fetched_at, {model_id: {...}})`
_CACHE: dict[int, tuple[float, dict]] = {}
#: 缓存有效期（秒）
TTL = 600.0
#: 同一账号只让一个线程去拉，避免并发请求各拉一遍
_LOCKS: dict[int, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def invalidate(account_id: int = 0) -> None:
    if account_id:
        _CACHE.pop(int(account_id), None)
    else:
        _CACHE.clear()


def _lock_of(account_id: int) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(account_id)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[account_id] = lock
        return lock


def table_of(identity: dict, *, account_id: int = 0,
             force: bool = False) -> dict:
    """取该账号的定价表（`{model_id: {...}}`），带缓存。"""
    key = int(account_id or 0)
    now = time.time()
    hit = _CACHE.get(key)
    if hit and not force and now - hit[0] < TTL:
        return hit[1]
    with _lock_of(key):
        hit = _CACHE.get(key)
        if hit and not force and time.time() - hit[0] < TTL:
            return hit[1]
        try:
            payload = client.fetch_pricing(identity, account_id=key)
        except client.UpstreamError as exc:
            logger.info("拉取定价表失败，沿用旧缓存：%s", exc.message[:120])
            return hit[1] if hit else {}
        models = payload.get("models") or {}
        _CACHE[key] = (time.time(), models)
        return models


def estimate(identity: dict, model: str, usage: dict, *,
             account_id: int = 0, apply_discount: bool = False) -> dict | None:
    """把 usage 折算成积分。返回 `{credits, charged, ...}`，拿不到定价时返回 None。

    参数：
        usage   上游返回的 usage（`prompt_tokens` / `completion_tokens` /
                `prompt_cache_hit_tokens` 或 `prompt_tokens_details.cached_tokens`）
        apply_discount
                True  → `credits` 用「标价 × costMultiplier」
                False → `credits` 用标价（默认，和客户端展示口径一致）
    """
    if not isinstance(usage, dict):
        return None
    model_id = str(model or "")
    if not model_id:
        return None
    table = table_of(identity, account_id=account_id)
    row = table.get(model_id)
    if row is None:
        # 模型名可能带平台后缀（`deepseek-flash-lobsterai`）
        bare = model_id
        for suffix in ("-lobsterai",):
            if bare.endswith(suffix):
                bare = bare[: -len(suffix)]
        row = table.get(bare)
    if not row:
        return None

    prompt = _int(usage.get("prompt_tokens") or usage.get("input_tokens"))
    completion = _int(usage.get("completion_tokens")
                      or usage.get("output_tokens"))
    cached = _int(usage.get("prompt_cache_hit_tokens")
                  or usage.get("cached_tokens")
                  or (usage.get("prompt_tokens_details") or {}).get(
                      "cached_tokens"))
    if prompt <= 0 and completion <= 0:
        return None
    cached = max(0, min(cached, prompt))
    uncached = prompt - cached

    in_price = float(row.get("input_credits") or 0)
    out_price = float(row.get("output_credits") or 0)
    cache_price = float(row.get("cache_input_credits") or 0)
    if in_price <= 0 and out_price <= 0:
        return None

    list_credits = (uncached * in_price
                    + cached * cache_price
                    + completion * out_price) / 1_000_000.0
    multiplier = float(row.get("cost_multiplier") or 0)
    charged = list_credits * multiplier if multiplier > 0 else list_credits
    return {
        "credits": round(charged if apply_discount else list_credits, 6),
        "charged": round(charged, 6),
        "list": round(list_credits, 6),
        "multiplier": multiplier,
        "uncached_input": uncached,
        "cache_read": cached,
        "output": completion,
        "unit": "credits",
    }


def _int(value) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0
