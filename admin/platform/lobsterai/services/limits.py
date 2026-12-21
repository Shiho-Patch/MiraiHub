"""每号量级闸：日 token / 日请求。

## 为什么这是第一优先级

风控看的是**画像**，画像里最重的一项就是量级。2026-12-15 这个号一天跑了
157.7M token（单小时 46M），12-18 解禁后 12 小时又灌了 96.8M —— 两次都远高于
「个人套餐 + 一个人在用」的合理上限，第二次直接落成 `DISABLED`（永久）。

补头、补 TLS 只是把「像不像客户端」补齐；**量级不压，补齐了也只是封得更快地
被识别出来**。

## 口径

* `LOBSTERAI_DAILY_TOKENS`：单号单日 token 上限，默认 6,000,000（≈ 个人日常用量的
  10 倍余量）；
* `LOBSTERAI_DAILY_REQUESTS`：单号单日请求数上限，默认 300；
* 超限的号当天不再进候选（写 `degrade_until` 到次日 00:05），次日自动回来。

计数是**进程内 + 每日从 usage_logs 回填一次**：重启不会把当天已用量清零，
也不会为每次请求查一次库。
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta

logger = logging.getLogger("admin.platform.lobsterai.limits")

#: 进程内计数：{account_id: {"day": date, "tokens": int, "requests": int}}
_STATE: dict[int, dict] = {}


def _int_env(name: str, fallback: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return fallback
    try:
        value = int(float(raw))
    except ValueError:
        return fallback
    return value if value > 0 else fallback


def daily_tokens() -> int:
    return _int_env("LOBSTERAI_DAILY_TOKENS", 6_000_000)


def daily_requests() -> int:
    return _int_env("LOBSTERAI_DAILY_REQUESTS", 300)


def _today() -> date:
    return datetime.now().date()


def _seed(db, account_id: int) -> dict:
    """当天第一次用到这个号：从 usage_logs 把已用量捞回来。"""
    state = {"day": _today(), "tokens": 0, "requests": 0}
    try:
        from sqlalchemy import text

        row = db.execute(text(
            "SELECT COUNT(*), COALESCE(SUM(total_tokens), 0) FROM usage_logs "
            "WHERE account_id = :aid AND platform = 'lobsterai' "
            "AND created_at >= :start"), {
            "aid": int(account_id),
            "start": datetime.combine(_today(), datetime.min.time()),
        }).first()
        if row:
            state["requests"] = int(row[0] or 0)
            state["tokens"] = int(row[1] or 0)
    except Exception:  # noqa: BLE001 - 回填失败就当天从 0 算，不影响可用性
        logger.debug("量级闸回填失败 account=%s", account_id, exc_info=True)
    _STATE[int(account_id)] = state
    return state


def _state_of(db, account_id: int) -> dict:
    state = _STATE.get(int(account_id))
    if state is None or state.get("day") != _today():
        state = _seed(db, account_id)
    return state


def snapshot(db, account_id: int) -> dict:
    """当前用量（给控制台/日志看）。"""
    state = _state_of(db, account_id)
    return {
        "day": str(state.get("day")),
        "tokens": int(state.get("tokens") or 0),
        "requests": int(state.get("requests") or 0),
        "token_limit": daily_tokens(),
        "request_limit": daily_requests(),
    }


def allow(db, account) -> bool:
    """这个号今天还能不能再打。超限时顺手把它挪出候选集。"""
    account_id = int(getattr(account, "id", 0) or 0)
    if not account_id:
        return True
    state = _state_of(db, account_id)
    tokens_over = int(state.get("tokens") or 0) >= daily_tokens()
    requests_over = int(state.get("requests") or 0) >= daily_requests()
    if not (tokens_over or requests_over):
        return True

    try:
        tomorrow = datetime.combine(_today() + timedelta(days=1),
                                    datetime.min.time()) + timedelta(minutes=5)
        if account.degrade_until is None or account.degrade_until < tomorrow:
            account.degrade_until = tomorrow
            db.commit()
        logger.warning(
            "LobsterAI 量级闸拦住 acc=%s tokens=%s/%s requests=%s/%s day=%s",
            account_id, state.get("tokens"), daily_tokens(),
            state.get("requests"), daily_requests(), state.get("day"))
    except Exception:  # noqa: BLE001 - 闸门异常不能挡住回错
        logger.debug("量级闸写回失败 acc=%s", account_id, exc_info=True)
    return False


def record(account_id: int, tokens: int = 0, requests: int = 1) -> None:
    """记一笔用量（记账完成后调用，不查库）。"""
    account_id = int(account_id or 0)
    if not account_id:
        return
    state = _STATE.get(account_id)
    if state is None or state.get("day") != _today():
        state = {"day": _today(), "tokens": 0, "requests": 0}
        _STATE[account_id] = state
    state["tokens"] = int(state.get("tokens") or 0) + max(0, int(tokens or 0))
    state["requests"] = int(state.get("requests") or 0) + max(0, int(requests or 0))
