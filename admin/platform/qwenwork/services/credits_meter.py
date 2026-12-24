"""千问办公真实积分计量：用**钱包余额差**测每次请求的实际消耗。

## 为什么不用「上游返回的积分」

上游结束帧里没有积分字段（实测键集合：`usage / raw_usage / sub_usages`，只有
token 数、`provider_model`、`ttft`、`account_discount`，没有 credits），而模型目录
的 `rate` 与实扣对不上（19 token 按 rate=1.0 应是 0.019，实扣 0.0027）。

所以唯一可信的口径是：**请求前记一次钱包合计，请求后再取一次，差值就是本次消耗**。
和用户自己在控制台看余额变化是同一个数。

## 为什么放后台线程、并且串行

* 钱包是**账号级**的一次 GET（`/user/wallets`，站点域），要额外一次往返 ——
  不能挂在响应路径上，否则每次对话都多 200~400ms；
* 同一账号并发请求时，两次「读-算-写」交叉会互相串账。用**每账号一把锁**
  串成队（正常只有一次读 + 一次写，代价可接受）；
* 取不到（网络抖动 / 上游限流）就跳过，只在日志里记一句，绝不影响业务。

## 和 `usage_logs.credits` 的关系

`record_usage()` 先按倍率写一个**估算**；本模块如果测到真实差值，会把它**覆盖**
成实测值，并在 `usage_logs.diagnostic_json` 里留下 `credits_source=wallet_delta`
与取样区间，便于对账。前端「积分」列看到的就是真实扣减。
"""
from __future__ import annotations

import json
import logging
import threading
import time

logger = logging.getLogger("admin.platform.qwenwork.credits_meter")

#: 每账号一把锁：同一账号的钱包「读-算-写」串行，避免并发串账。
_LOCKS: dict[int, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()

#: 采样窗口：两次请求间隔小于这个值时，后一次复用同一次采样（少打上游）。
DEDUPE_S = 0.8
#: 上游钱包结算有延迟：请求刚结束就查往往还是旧值，先等一拍再采。
SETTLE_S = 2.5
#: 一拍还没变就再等一轮（只重试一次，别把线程挂太久）。
SETTLE_RETRY_S = 4.0
#: 每个账号最近一次采样结果（内存）：`{account_id: {"at": ts, "balance": float}}`
_LAST: dict[int, dict] = {}


def _lock_of(account_id: int) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(account_id)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[account_id] = lock
        return lock


def wallet_balance(account_id: int) -> float | None:
    """读一次该账号的钱包合计（失败返回 None，不抛）。"""
    from admin.db import SessionLocal
    from admin.models import Account
    from admin.platform.qwenwork.core import client
    from admin.platform.qwenwork.services import accounts as qwen_accounts

    db = SessionLocal()
    try:
        account = db.query(Account).filter(Account.id == account_id).first()
        if account is None:
            return None
        data = qwen_accounts.credentials_of(account)
        token = qwen_accounts.token_of(data)
        if not token:
            return None
        payload = client.fetch_wallets(token, account_id=account_id)
        wallets = ((payload.get("active_wallets") or {}).get("wallets") or [])
        if not wallets:
            return None
        return float(sum(float(w.get("balance") or 0) for w in wallets))
    except Exception as exc:  # noqa: BLE001 - 采样失败不影响业务
        logger.debug("读钱包失败 account=%s: %s", account_id, exc)
        return None
    finally:
        db.close()


def measure(account_id: int, usage_log_id: int) -> None:
    """请求结束后测真实消耗，并回写 `usage_logs.credits`。放后台线程调。

    `before` 用的是**该账号上一次采样到的余额**（`_LAST`）：这样在响应路径上
    一次额外请求都不做，串行场景下差值就是本次消耗。第一次（还没有基线）只
    记基线、不算差值 —— 宁可少记一次，也不编一个数。
    """
    if not account_id or not usage_log_id:
        return
    with _lock_of(account_id):
        cached = _LAST.get(account_id)
        before = float(cached["balance"]) if cached else None
        if before is not None:
            time.sleep(SETTLE_S)
        after = wallet_balance(account_id)
        if before is not None and after is not None and after == before:
            time.sleep(SETTLE_RETRY_S)
            after = wallet_balance(account_id)
        if after is None:
            return
        _LAST[account_id] = {"at": time.time(), "balance": after}
        if before is None:
            logger.info("千问办公积分基线已建立 account=%s balance=%.4f（本次不记差值）",
                        account_id, after)
            return
        delta = round(float(before) - after, 4)
        if delta < 0:
            # 余额涨了：要么上游补发/刷新到账，要么期间别的请求先结算。
            # 不当成本次消耗，只记录余额快照。
            delta = 0.0
    try:
        from admin.db import SessionLocal
        from admin.models import UsageLog

        db = SessionLocal()
        try:
            row = db.query(UsageLog).filter(UsageLog.id == usage_log_id).first()
            if row is None:
                return
            # **只在真的测到扣减时才覆盖**：上游结算有延迟，wallet 差为 0 时
            # 覆盖会把 `_credits_of()` 按倍率算好的估算值冲成 0（用户会以为
            # 「这个模型不花积分」）。测到才用实测值，测不到保留估算。
            if delta > 0:
                row.credits = float(delta)
            try:
                diagnostic = json.loads(row.diagnostic_json or "{}")
            except ValueError:
                diagnostic = {}
            if not isinstance(diagnostic, dict):
                diagnostic = {}
            diagnostic["credits_source"] = "wallet_delta"
            diagnostic["wallet_before"] = round(float(before), 4)
            diagnostic["wallet_after"] = round(after, 4)
            row.diagnostic_json = json.dumps(diagnostic, ensure_ascii=False)
            db.commit()
            logger.info("千问办公实测积分 | account=%s usage_log=%s before=%.4f "
                        "after=%.4f 扣减=%.4f",
                        account_id, usage_log_id, before, after, delta)
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        logger.debug("回写实测积分失败 usage_log=%s", usage_log_id, exc_info=True)


def spawn(account_id: int, usage_log_id: int) -> None:
    """后台线程版（调用方不等它）。"""
    if not account_id or not usage_log_id:
        return
    thread = threading.Thread(target=measure, args=(account_id, usage_log_id),
                              name="qwenwork-credits-meter", daemon=True)
    thread.start()
