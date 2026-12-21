"""星驰平台的管理契约实现：账号池 11 项操作 + 任务 + 概览卡片。

## 设计原则

星驰的管理面比其他平台简单得多 —— 没有扫码、没有设备码、没有客户端目录。
一个账号就是「email + refresh_token + sk-key」，所以：

* `scan` / `import_local` / `inject` 一律返回「不支持」，而不是伪造成功；
* `refresh` 用 refresh_token 换新 access_token，顺手读余额与并发；
* `checkin` 打站点签到接口，返回今天领到多少；
* `credits` / `usage` 直接读 key 上的窗口用量字段。
"""
from __future__ import annotations

import json
import logging
import math
import os
import random
import time
import urllib.error
import urllib.request

from admin.db import SessionLocal
from admin.models import Account
from admin.platform.gateway import AccountOps, ClientProbe, Gateway
from admin.platform.xingchi import switch as xswitch
from admin.platform.xingchi.services import accounts as xaccounts

logger = logging.getLogger("admin.platform.xingchi.platform_gateway")

def _lock_for(account_id: int):
    """所有一次性 RT 写入与奖励服务共用同一把账号 RLock。"""
    return xaccounts.account_lock(account_id)

#: provision_fast 的分段超时（秒）。分段而不是一个总超时，是为了让
#: 「签到慢」不至于把「建 key」也一起拖死（实测单号曾卡 7 分钟）。
T_REFRESH = 20.0
T_CHECKIN = 20.0
T_ME = 15.0
T_CREATE_KEY = 30.0


class _RefreshFailed(RuntimeError):
    """只保留安全状态分类，不携带上游响应原文。"""
    def __init__(self, status=None, *, need_login=False):
        self.status = status
        self.need_login = bool(need_login)
        super().__init__("缺少 refresh_token，需要用浏览器重新登录一次" if status is None and need_login
                         else "refresh 失败 %s" % (status if status is not None else "请求异常"))

class _RefreshPaused(RuntimeError):
    """站点闸门挡下了这次刷新（限流退避 / 控制面熔断）。

    与 `_RefreshFailed` 的区别是**责任方**：这种情况下一次上游都没打，
    账号、token、key 全是好的，只是站点现在不让连。把它当失败上报，一整批
    新号就会在控制台上集体变红（2026-12-13 09:54 现场：30 个新号全被打成
    「余额刷新失败」，真实原因只是站点 429 退避）。调用方应当「稍后重试」，
    而不是提示重新登录。
    """
    def __init__(self, retry_after=None, reason="rate_limited"):
        try:
            self.retry_after = max(0, min(int(retry_after or 0), 600))
        except (TypeError, ValueError):
            self.retry_after = 0
        self.reason = str(reason or "rate_limited")[:40]
        super().__init__("站点限流或暂不可达（%s），稍后重试" % self.reason)


def _gate_skipped(payload) -> str:
    """`_req` 被闸门挡下时返回的标记（`skipped=rate_limited` 之类）。"""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("skipped") or "")


def _retry_after_of(payload) -> int:
    try:
        return int((payload or {}).get("retry_after") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


class _CredentialPersistenceFailed(RuntimeError):
    """本地提交失败，不能解释为上游凭据失效。"""

def _confirmed_balance(patch: dict) -> float | None:
    """只投影可转换的有限余额；未确认字段不能阻止凭据保存。"""
    try:
        value = float(patch.get("balance"))
    except (TypeError, ValueError, OverflowError):
        value = None
    if value is None or not math.isfinite(value):
        patch.pop("balance", None)
        return None
    return value

def _persist_account(db, acc) -> None:
    """凭据保存仅暴露固定摘要；rollback 的二次错误也不得泄漏参数。"""
    try:
        db.add(acc)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise _CredentialPersistenceFailed("星驰凭据保存失败：%s" % type(exc).__name__) from None


SITE = "https://xingchiapi.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

#: 结果里**绝不能出现**的凭证字段名。
#:
#: `_Ops.checkin` 曾把 `checkin_account()` 的返回值原样拼进 results，而
#: `last_result` 会被调度器整段落库、前端「上次结果」直接展示 —— 于是
#: 批量签到的结果里躺着 `new_refresh` / `new_access` 的**原文**，等于把
#: 账号续期凭据写进了长期留存的明文列。刷新成功后旧 token 立刻作废，
#: 所以那些值短期可用、长期是噪音；但只要有一条还没轮换，就是真泄露。
#:
#: 规则：**内部落库该拿的 token 照拿，交出去的返回值一律脱敏**。
SECRET_FIELDS = frozenset({
    "new_refresh", "new_access", "refresh_token", "access_token",
    # 裸 `token`：上游/中间层返回里也用过这个名字（`{"token": "..."}`），
    # 按精确字段名匹配，不会误伤 `tokens_available` / `token_updated_at`
    # 之外的业务字段。
    "token",
    "key", "key_full", "password", "authorization", "proxy_authorization",
})


def redact(value):
    """递归剔除凭证字段。用于一切「会被落库/展示/序列化」的结果。

    只按**字段名**判断（不按值猜），因此不会误伤 `key_id`、`round_used`
    这类普通字段；`None`/标量原样返回。
    """
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()
                if str(k).lower() not in SECRET_FIELDS}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


#: 复用同一个 opener：`_req` 原来每次都 `build_opener(ProxyHandler({}))`，
#: 一建号就是 12 个号 × 3 次请求，每个请求都重新装配一次 opener。
#: 注意这里显式禁用代理（`ProxyHandler({})`）是**故意的** —— 出口必须固定，
#: 不能因为系统代理变成另一个 IP，否则站点按 IP 的风控会乱跳。
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _req(path: str, *, method: str = "GET", token: str = "", body: dict | None = None,
         timeout: float = 45.0) -> tuple[int, dict]:
    # 平台总闸（见 switch.py）：关闭后一个上游请求都不发。这条是**所有**控制面
    # 请求的唯一出口，放在最前面，签到 / 余额 / 健康 / 建号一律本地短路。
    if xswitch.disabled():
        return 0, {"skipped": "platform_disabled"}
    # 站点正在限流时，后台任务（签到 / 余额 / 建号）不要跟着一起撞：
    # 一次都不打，等退避窗口过去。返回 (0, skipped) 而不是抛错 —— 调用方
    # 一律按「这轮没做成」处理，不会把号标坏。
    try:
        from admin.platform.xingchi.services import site_gate
        limited = site_gate.guard()
        if limited is not None:
            return 0, {"skipped": "rate_limited",
                       "retry_after": limited.get("retry_after")}
        paused = site_gate.transport_guard()
        if paused is not None:
            # 控制面连不上已经连续很多次了：别再 47 个号挨个撞，
            # 它们只会继续刷握手超时、占满出口连接槽。
            return 0, {"skipped": "control_api_paused",
                       "retry_after": paused.get("retry_after")}
    except Exception:  # noqa: BLE001 - 闸门本身不能挡住正常请求
        pass
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(SITE + path, data=data, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("Origin", SITE)
    req.add_header("Referer", SITE + "/")
    req.add_header("User-Agent", UA)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            try:
                from admin.platform.xingchi.services import site_gate
                site_gate.note_transport_ok()
            except Exception:  # noqa: BLE001
                pass
            return resp.status, json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        if exc.code == 429:
            try:
                from admin.platform.xingchi.services import site_gate
                site_gate.note_rate_limit("control_api_429")
            except Exception:  # noqa: BLE001
                pass
        try:
            return exc.code, json.loads(raw or "{}")
        except Exception:  # noqa: BLE001
            return exc.code, {"raw": raw}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # 网络层失败（超时 / DNS / 连接被重置）**不往上抛**：provision 是
        # 「能拿多少拿多少」，一步卡死不该把整批建号拖进 job 超时。
        logger.info("星驰上游网络失败 path=%s err=%s", path, exc)
        try:
            from admin.platform.xingchi.services import site_gate
            site_gate.note_transport_failure(path)
        except Exception:  # noqa: BLE001
            pass
        return 0, {"transport_error": str(exc)[:160]}


def refresh_account(acc: Account) -> dict:
    """刷新 token + 余额。返回新的 auth 片段（调用方负责落库）。

    ## refresh_token 是一次性的（实测 2026-12-02）

    `POST /api/v1/auth/refresh` 每成功一次就作废旧 token、发新的。所以：

      · 同一账号的 refresh **必须串行** —— 并发两个请求会一个成功一个 401，
        更糟的是成功那个的新 token 可能被失败那个的旧值覆盖，账号就废了；
      · 刷新成功后要**立刻**写回，不能攒着（调用方 `_Ops.refresh` 已保证）。

    refresh 已失效时退一步用 `access_token` 读余额（它活 24 小时）——
    至少让控制台上的数字是对的，同时在返回值里标记 `degraded` 提示要重新登录。
    """
    info = json.loads(acc.auth_json or "{}")
    rt = info.get("refresh_token")
    if not rt:
        raise _RefreshFailed(need_login=True)

    status, payload = _req("/api/v1/auth/refresh", method="POST", body={"refresh_token": rt})
    if _gate_skipped(payload):
        # 站点在退避窗口里 / 控制面熔断：这次**一次上游都没打**。
        # 号是好的，别记成刷新失败（否则批量建号时 30 个号一起变红）。
        raise _RefreshPaused(_retry_after_of(payload), _gate_skipped(payload))
    if status != 200 or payload.get("code") != 0:
        login_reasons = {"invalid_refresh_token", "refresh_token_expired", "invalid_grant"}
        need_login = status == 401 or any(
            isinstance(payload.get(field), str) and payload[field].strip().lower() in login_reasons
            for field in ("reason", "code"))
        at = info.get("access_token")
        if at:
            try:
                st, me_payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=at)
            except Exception:  # noqa: BLE001 - preserve the original refresh failure
                st, me_payload = 0, {}
            if st == 200 and me_payload.get("code") == 0:
                d = me_payload.get("data") or {}
                return {
                    "balance": d.get("balance"),
                    "concurrency": d.get("concurrency"),
                    "user_id": d.get("id"),
                    "site_status": d.get("status"),
                    "degraded": ("refresh_token 已失效，仅同步余额；需要浏览器重新登录" if need_login
                                 else "刷新暂未完成，仅同步余额；请稍后重试"),
                    "need_login": need_login,
                }
        if status == 429:
            # 没有闸门（`XINGCHI_RATE_BACKOFF=0`）时也会走到这里：
            # 429 是站点对出口的态度，不是这个号的问题，同样按「稍后重试」处理。
            raise _RefreshPaused(_retry_after_of(payload), "rate_limited")
        raise _RefreshFailed(status, need_login=need_login)

    data = payload.get("data") or {}
    out = {
        "refresh_token": data.get("refresh_token") or rt,
        "access_token": data.get("access_token") or None,
        "token_expires_in": data.get("expires_in"),
    }
    access = data.get("access_token")
    if access:
        # The old token is already invalidated. A failed optional balance read
        # must still return the rotated credentials for immediate persistence.
        try:
            st, me_payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=access)
        except Exception as exc:  # noqa: BLE001
            out["degraded"] = "refresh 成功但读取余额失败：%s" % type(exc).__name__
            return out
        if st == 200 and me_payload.get("code") == 0:
            d = me_payload.get("data") or {}
            out["balance"] = d.get("balance")
            out["concurrency"] = d.get("concurrency")
            out["user_id"] = d.get("id")
            out["site_status"] = d.get("status")
    return out


#: 兜底分组。站点 `GET /api/v1/groups/available` 给的是真实列表（2026-12-08 实测：
#: 3 = GPT公益、4 = Astra-专用分组）。写死 3 的话，站点改名/删分组后建 key 直接失败。
DEFAULT_GROUP_ID = 3


#: 分组列表的进程内缓存：`{key: (ts, rows)}`。
#:
#: 为什么要缓存：批量建 10 个号就是 10 次 `/groups/available`，站点按 IP 限频，
#: 第 3 次就 429 —— 实测 `pick_group_id(preferred=99)` 因为第三次请求被限频、
#: 拿到空列表，回落成了一个不存在的 99，建 key 必然失败。分组对同一站点是稳定的，
#: 缓存几分钟完全够。
_GROUPS_CACHE: dict[str, tuple[float, list[dict]]] = {}
_GROUPS_TTL_S = 300.0


def available_groups(access_token: str, *, timeout: float = 20.0,
                     use_cache: bool = True) -> list[dict]:
    """当前号能绑的分组（`id` / `name` / 倍率）。失败返回空列表，不抛。"""
    now = time.time()
    if use_cache:
        cached = _GROUPS_CACHE.get("default")
        if cached is not None and now - cached[0] < _GROUPS_TTL_S:
            return list(cached[1])
    try:
        status, payload = _req("/api/v1/groups/available", token=access_token, timeout=timeout)
    except Exception:  # noqa: BLE001 - 纯查询，失败就回落默认值
        return []
    if status != 200 or payload.get("code") != 0:
        return []
    rows = payload.get("data")
    if not isinstance(rows, list):
        return []
    groups = [row for row in rows if isinstance(row, dict)]
    if groups:
        _GROUPS_CACHE["default"] = (now, groups)
    return groups


def pick_group_id(access_token: str, *, preferred: int | None = None,
                  timeout: float = 20.0) -> int:
    """选一个能绑的分组 id。

    规则：调用方/配置给了值且**它确实在可用列表里**就用它；否则取列表第一个；
    连列表都拿不到就回落 `DEFAULT_GROUP_ID` —— 建 key 这一跳不能因为多一次
    查询而失败，更不能用调用方随手写的、站点上并不存在的 id。
    """
    ids: list[int] = []
    for row in available_groups(access_token, timeout=timeout):
        try:
            ids.append(int(row.get("id")))
        except (TypeError, ValueError):
            continue
    if ids:
        return preferred if preferred in ids else ids[0]
    return DEFAULT_GROUP_ID


def _create_key(access_token: str, *, name: str = "miraihub-auto",
                group_id: int = DEFAULT_GROUP_ID,
                timeout: float = 45.0) -> dict:
    """在站点上建一个 API Key，并绑定分组（`group_id` 决定能看到哪些模型）。

    失败抛 `RuntimeError`：调用方（`provision_fast` / `login_capture`）各自决定
    是降级落库还是记一条警告 —— 这里不吞异常，否则「没 key」会被当成成功。
    """
    status, payload = _req("/api/v1/keys", method="POST", token=access_token,
                           body={"name": name, "group_id": group_id}, timeout=timeout)
    if status != 200 or payload.get("code") != 0:
        raise RuntimeError(f"建 key 失败 HTTP {status}")
    return payload.get("data") or {}


#: `_req` 被**本地闸门**拦下时回填的 `skipped` 原因（见 `site_gate`）。
#:
#: 这类 `status == 0` **不是失败**：一次上游都没打。重试只会白等 0.6 秒，
#: 再记一条「重试 N 次仍失败」，把日志刷成每秒两条 —— 2026-12-09 13:51
#: 控制面熔断那 10 分钟里，47 个号 × 2 次尝试堆出来的就是这堆噪音。
_GATE_SKIPS = ("rate_limited", "control_api_paused", "platform_disabled")


def _gate_skipped(payload) -> str:
    """这次 `status == 0` 是不是本地闸门跳过；是则返回原因，否则空串（纯函数）。"""
    if not isinstance(payload, dict):
        return ""
    reason = str(payload.get("skipped") or "")
    return reason if reason in _GATE_SKIPS else ""


def _req_with_retry(path: str, *, attempts: int = 3, backoff: float = 0.6, **kwargs):
    """连接层失败（`status == 0`）重试。

    实测（12 号 / provision 并发 4）：12 个号里有 4 个 `签到失败 HTTP 0` /
    `刷新失败 HTTP 0`。`HTTP 0` 是**请求根本没拿到响应**（连接被 RST），不是站点
    返回的错误 —— 多线程同时打 `/auth/refresh` 时最容易撞上。这种抖动重试就过，
    比让号「进了池但没 key」划算得多。

    ⚠️ `_req` **不会抛异常**：网络层失败它返回 `(0, {...})`（见上面的注释，
    那是为了不把整批建号拖进 job 超时）。所以这里必须按 `status == 0` 判重试，
    不能 `except` —— 第一版写成 except 时一次都没重试过。

    ⚠️ 闸门跳过要**单独判**：见 `_GATE_SKIPS`。这类返回同样 `status == 0`，
    但重试毫无意义（下一次一样被拦），只会在熔断窗口里持续空转。
    """
    status, payload = _req(path, **kwargs)
    skipped = _gate_skipped(payload)
    if skipped:
        logger.debug("星驰上游请求被本地闸门跳过 path=%s reason=%s", path, skipped)
        return status, payload
    tries = 1
    while status == 0 and tries < attempts:
        time.sleep(backoff * tries)
        status, payload = _req(path, **kwargs)
        if _gate_skipped(payload):
            logger.debug("星驰上游请求被本地闸门跳过 path=%s", path)
            return status, payload
        tries += 1
    if status == 0:
        logger.info("星驰上游重试 %d 次仍失败 path=%s", tries, path)
    return status, payload


def provision_fast(acc: Account, *, group_id: int | None = None,
                   key_name: str = "miraihub-auto") -> dict:
    """新建账号的三件套（refresh → checkin → create_key），**尽量少的往返**。

    走一次 refresh 拿 access_token，后续 me / checkin / create_key 全复用它：

        refresh → (已签到时才 me) → checkin → create_key

    ## 失败降级（2026-12-05）

    以前任何一步抛异常都会让整批建号卡在 job 里（实测单号卡 7 分钟）。
    现在每一步独立计时、独立容错：

      · refresh 失败 → 立刻返回（没 access_token 后面做不了），但**不抛异常**
      · checkin 失败 → 记进 result，继续建 key（签到只影响额度，不影响可用性）
      · 建 key 失败 → 记进 result，号照样落库；没 key 的号 `usable()` 会跳过

    返回 `{"patch": 落库片段, "result": 摘要}`；`result["provision"]` 是
    `ok` / `partial` / `refresh_failed` / `skipped:no_refresh_token`，
    `result["errors"]` 给出逐项失败原因。
    """
    info = json.loads(acc.auth_json or "{}")
    rt = info.get("refresh_token")
    patch: dict = {}
    result: dict = {}
    errors: dict = {}

    if not rt:
        result["provision"] = "skipped:no_refresh_token"
        result["need_login"] = True
        result["error"] = "缺少 refresh_token，需要用浏览器重新登录一次"
        return {"patch": patch, "result": result}

    # ---- 1) refresh：唯一的前置步骤，超时给最短
    try:
        st, payload = _req_with_retry("/api/v1/auth/refresh", method="POST",
                                      body={"refresh_token": rt}, timeout=T_REFRESH)
    except Exception as exc:  # noqa: BLE001 - 返回安全摘要，不中断批量处理
        errors["refresh"] = "刷新请求异常：%s" % type(exc).__name__
        st, payload = 0, {}
    if st != 200 or payload.get("code") != 0:
        login_reasons = {"invalid_refresh_token", "refresh_token_expired", "invalid_grant"}
        result["need_login"] = st == 401 or any(
            isinstance(payload.get(field), str) and payload[field].strip().lower() in login_reasons
            for field in ("reason", "code"))
        errors.setdefault("refresh", f"刷新失败 HTTP {st}")
        result["provision"] = "refresh_failed"
        result["errors"] = errors
        result["error"] = errors["refresh"]
        logger.info("星驰 provision：refresh 失败 %s", errors["refresh"])
        return {"patch": patch, "result": result}

    data = payload.get("data") or {}
    access = data.get("access_token") or ""
    patch["refresh_token"] = data.get("refresh_token") or rt
    if access:
        patch["access_token"] = access
    if not access:
        result["error"] = "refresh 未返回 access_token"
        result["provision"] = "refresh_failed:no_access_token"
        return {"patch": patch, "result": result}

    # ---- 2) 签到：失败不阻塞后面的建 key
    amount = None
    balance = None
    try:
        st2, ci = _req_with_retry("/api/v1/user/checkin", method="POST", token=access,
                                  timeout=T_CHECKIN)
    except Exception as exc:  # noqa: BLE001 - 轮换后的 patch 仍交由调用方保存
        errors["checkin"] = "签到请求异常：%s" % type(exc).__name__
        st2, ci = 0, {}
    body = ci.get("data") or {}
    if st2 == 200 and ci.get("code") == 0:
        amount = body.get("amount")
        balance = body.get("new_balance")
        result["checkin"] = "ok"
    elif ci.get("reason") == "CHECKIN_ALREADY_CLAIMED":
        result["checkin"] = "already"
        # 今天已签过：这时才多花一次 me 把余额读回来
        try:
            st3, me_payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai",
                                   token=access, timeout=T_ME)
        except Exception as exc:  # noqa: BLE001 - 余额补读失败不丢弃已轮换凭据
            errors["me"] = "读取余额异常：%s" % type(exc).__name__
            st3, me_payload = 0, {}
        if st3 == 200 and me_payload.get("code") == 0:
            d = me_payload.get("data") or {}
            balance = d.get("balance")
            patch["concurrency"] = d.get("concurrency")
            patch["user_id"] = d.get("id")
        else:
            errors.setdefault("me", f"读取余额失败 HTTP {st3}")
    else:
        result["checkin"] = f"failed:{st2}"
        errors.setdefault("checkin", f"签到失败 HTTP {st2}")

    if balance is not None:
        patch["balance"] = balance
        result["balance"] = balance
    if amount is not None:
        result["amount"] = amount

    # ---- 3) 建 key：失败不阻塞，号照样落库
    if not info.get("key"):
        # 分组不写死：先问站点有哪些（`/groups/available`），再挑一个能绑的。
        # 站点加/改分组时这里自动跟上，不用改代码。
        resolved_group = pick_group_id(access, preferred=group_id, timeout=T_ME)
        try:
            key = _create_key(access, name=key_name, group_id=resolved_group,
                              timeout=T_CREATE_KEY)
        except Exception as exc:  # noqa: BLE001 - 建 key 失败只影响可用性，不该丢号
            key = {}
            errors["key"] = "建 key 异常：%s" % type(exc).__name__
        if key:
            patch.update({
                "key": key.get("key"),
                "key_id": key.get("id"),
                "group": (key.get("group") or {}).get("name"),
                "group_id": key.get("group_id") or resolved_group,
            })
            result["key"] = "created"
        else:
            result["key"] = "failed"
            errors.setdefault("key", "建 key 未返回数据")

    result["provision"] = "ok" if not errors else "partial"
    if errors:
        result["errors"] = errors
        result["error"] = next(iter(errors.values()))
        logger.info("星驰 provision 部分失败：%s", errors)
    return {"patch": patch, "result": result}


def refresh_balance_only(acc: Account) -> dict:
    """只读余额，**不轮换 refresh_token**。

    ## 为什么不直接调 refresh_account

    `refresh_token` 是一次性的：调一次换来新的，旧的立刻作废。如果余额刷新
    走这条路，它会和正在跑的推理请求抢同一个 token —— 谁先谁后都可能把对方
    踢成 401。余额是**只读观测**，不该有这种副作用。

    所以优先用 `access_token` 打 `/auth/me`（它活 24 小时，多个请求共用没问题）；
    只有它过期（401）时才回退到完整刷新，并且那时才写回新 token。
    """
    info = json.loads(acc.auth_json or "{}")
    access = info.get("access_token") or ""
    if access:
        st, payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=access)
        if st == 200 and payload.get("code") == 0:
            d = payload.get("data") or {}
            return {
                "balance": d.get("balance"),
                "concurrency": d.get("concurrency"),
                "user_id": d.get("id"),
                "site_status": d.get("status"),
            }
        if st not in (401, 403):
            raise RuntimeError(f"读余额失败 {st} {str(payload)[:120]}")
    # access_token 缺失或过期 —— 这时才走完整刷新（会轮换 refresh_token）
    return refresh_account(acc)


def checkin_account(acc: Account) -> dict:
    """签到。内部要 refresh 拿 access_token —— 同样受刷新锁保护。

    refresh 成功后旧 refresh_token 已作废；无论签到/网络是否成功，都必须把
    新 token 交回调用方落库，否则账号会失去自动续期凭据。
    """
    with _lock_for(acc.id):
        info = json.loads(acc.auth_json or "{}")
        rt = info.get("refresh_token")
        if not rt:
            return {"supported": True, "ok": False, "need_login": True,
                    "error": "缺少 refresh_token"}
        st, payload = _req("/api/v1/auth/refresh", method="POST", body={"refresh_token": rt})
        if st != 200 or payload.get("code") != 0:
            login_reasons = {"invalid_refresh_token", "refresh_token_expired", "invalid_grant"}
            need_login = st == 401 or any(
                isinstance(payload.get(field), str) and payload[field].strip().lower() in login_reasons
                for field in ("reason", "code"))
            return {"supported": True, "ok": False, "need_login": need_login,
                    "error": f"refresh {st}"}
        data = payload.get("data") or {}
        token = data.get("access_token")
        new_rt = data.get("refresh_token") or rt
        if not token:
            return {"supported": True, "ok": False, "new_refresh": new_rt,
                    "error": "refresh 未返回 access_token"}
        try:
            st2, res = _req("/api/v1/user/checkin", method="POST", token=token)
        except Exception as exc:  # noqa: BLE001 - 已轮换，必须交回新凭据
            return {"supported": True, "ok": False, "new_refresh": new_rt,
                    "new_access": token,
                    "error": "签到请求异常：%s" % type(exc).__name__}
        body = res.get("data") or {}
        if st2 == 200 and res.get("code") == 0:
            return {"supported": True, "ok": True, "amount": body.get("amount"),
                    "balance": body.get("new_balance"), "new_refresh": new_rt,
                    "new_access": token}
        if res.get("reason") == "CHECKIN_ALREADY_CLAIMED":
            return {"supported": True, "ok": True, "already": True,
                    "new_refresh": new_rt, "new_access": token}
        return {"supported": True, "ok": False, "new_refresh": new_rt,
                "new_access": token, "error": f"checkin {st2}"}


def checkin_gap() -> float:
    """签到号间隔秒数（默认 2.5）；`XINGCHI_CHECKIN_GAP` 可覆盖，设 0 关掉限速。"""
    try:
        return max(0.0, float(os.environ.get("XINGCHI_CHECKIN_GAP") or 2.5))
    except (TypeError, ValueError):
        return 2.5


def save_rotated(acc: Account, r: dict, db) -> None:
    """轮换凭据与已确认余额在同一锁内一次提交，保留其它 auth 字段。"""
    has_balance = "balance" in r
    balance = _confirmed_balance(r)
    if has_balance and balance is None and not r.get("degraded"):
        r["degraded"] = "余额未确认"
    if not (r.get("new_refresh") or r.get("new_access") or balance is not None):
        return
    info = json.loads(acc.auth_json or "{}")
    if r.get("new_refresh"):
        info["refresh_token"] = r["new_refresh"]
        info["token_updated_at"] = int(time.time() * 1000)
    if r.get("new_access"):
        info["access_token"] = r["new_access"]
    if balance is not None:
        info["balance"] = r["balance"]
        acc.balance_remain = int(round(balance))
        acc.balance_total = acc.balance_remain
    acc.auth_json = json.dumps(info, ensure_ascii=False)
    _persist_account(db, acc)


def checkin_with_retry(acc: Account, db=None) -> dict:
    """签到一次；撞 429 退避 12 秒重试一次。

    定时任务和控制台「全部签到」都走这里 —— 两条入口都是「号池一次性连打」，
    限速与退避必须同一套，否则换个按钮点就又撞频控。
    """
    r = checkin_account(acc)
    if not r.get("ok") and db is not None:
        save_rotated(acc, r, db)  # 先保 token，再决定要不要重试
    if not r.get("ok") and "429" in str(r.get("error") or ""):
        time.sleep(12)
        r = checkin_account(acc)
        if db is not None:
            save_rotated(acc, r, db)  # 重试这一跳也换了 token，同样立刻落库
    return r


class _Ops(AccountOps):
    def list(self, db):
        out = []
        for acc in xaccounts.list_accounts(db):
            rec = xaccounts.export_record(acc)
            out.append({
                "id": acc.id,
                "name": acc.name or rec["email"],
                "uid": acc.uid,
                "platform": xaccounts.PLATFORM,
                "status": acc.status,
                "balance": _float_balance(acc),
                "round_used": rec.get("round_used"),
                "round_limit": xaccounts.round_limit(),
                "key": (rec.get("key") or "")[:12] + "..." if rec.get("key") else "",
                "group": rec.get("group"),
                "concurrency": json.loads(acc.auth_json or "{}").get("concurrency"),
                "cool_until": acc.cool_until.isoformat() if acc.cool_until else None,
                "last_picked_at": acc.last_picked_at.isoformat() if acc.last_picked_at else None,
            })
        return out

    def scan(self):
        return {"supported": False, "reason": "星驰没有可扫描的桌面客户端登录态"}

    def import_local(self, db):
        return {"supported": False, "reason": "同上：请用 /api/accounts/import 或 batch 工具导入"}

    def import_record(self, db, record: dict):
        return xaccounts.import_record(db, record)

    def refresh(self, db, account_id: int, *, force: bool = False):
        # 同号 refresh 必须串行：并发会互相作废 token（refresh_token 一次性）
        with _lock_for(account_id):
            acc = db.get(Account, account_id)
            if not acc or acc.platform != xaccounts.PLATFORM:
                raise RuntimeError("账号不存在")
            acc = xaccounts._fresh(db, acc)
            try:
                patch = refresh_account(acc)
            except _RefreshPaused as exc:
                # 站点限流 / 控制面熔断：换个时间再刷就好，别动凭据、别提示登录。
                return {"ok": False, "retryable": True, "retry_after": exc.retry_after,
                        "skipped": exc.reason,
                        "error": "站点限流或暂不可达，稍后自动重试（不需要重新登录）"}
            except Exception as exc:  # no upstream payload in a public task result
                need_login = isinstance(exc, _RefreshFailed) and exc.need_login
                return {"ok": False, "need_login": need_login,
                        "error": ("登录凭据缺失或已失效，请使用浏览器重新登录" if need_login
                                  else "刷新暂未完成，请稍后重试（%s）" % type(exc).__name__)}
            patch = dict(patch)
            has_balance = "balance" in patch
            balance = _confirmed_balance(patch)
            balance_note = ({"degraded": "余额未确认"}
                            if has_balance and balance is None and not patch.get("degraded") else {})
            if patch.get("refresh_token") is None:
                # 降级分支（refresh_token 已失效，只读到余额）：**绝不能碰 token**，
                # 否则会把还能用的 access_token 也写坏
                if balance is not None:
                    info = json.loads(acc.auth_json or "{}")
                    info["balance"] = patch["balance"]
                    acc.auth_json = json.dumps(info, ensure_ascii=False)
                    acc.balance_remain = int(round(balance))
                    acc.balance_total = acc.balance_remain
                _persist_account(db, acc)
                return {"ok": False, "retryable": not patch.get("need_login"),
                        "need_login": bool(patch.get("need_login")),
                        **patch, **balance_note,
                        "error": patch.get("degraded") or "刷新暂未完成，请稍后重试"}
            info = json.loads(acc.auth_json or "{}")
            info.update({k: v for k, v in patch.items() if v is not None})
            # 时间戳：本机号池文件也用同一语义（毫秒），同步时靠它判谁更新
            info["token_updated_at"] = int(__import__("time").time() * 1000)
            acc.auth_json = json.dumps(info, ensure_ascii=False)
            if balance is not None:
                # balance 是浮点（298.4338611），而 balance_remain 是 Integer 列。
                # 整数列只用于「粗略筛选/排序」，精确值留在 auth_json.balance 里，
                # 控制台的额度展示读后者（见 overview_cards / _Ops.list）。
                acc.balance_remain = int(balance)
                acc.balance_total = acc.balance_remain
                import datetime

                acc.balance_synced_at = datetime.datetime.utcnow()
            # 记一次「这个号的资源已经同步过」。
            #
            # `post_login.resume()` 用 `last_sync_at is None` 判断要不要在启动时
            # 把账号重新排进资源队列。星驰这条路径以前**只**写 `balance_synced_at`，
            # 于是 40 多个号每次重启都被重新排队刷新一轮 —— 那串 429 退避和
            # 「新增账号余额刷新失败」正是这么刷出来的（2026-12-13 09:54 现场）。
            acc.last_sync_at = datetime.datetime.utcnow()
            _persist_account(db, acc)
            return {"ok": True, **patch, **balance_note}

    def keepalive(self, db):
        ok = 0
        fail = 0
        for acc in xaccounts.list_accounts(db):
            try:
                result = self.refresh(db, acc.id)
                if result.get("ok"):
                    ok += 1
                else:
                    fail += 1
            except Exception as exc:  # noqa: BLE001
                fail += 1
                logger.info("星驰保活失败 %s：%s", acc.uid, type(exc).__name__)
        return {"ok": ok, "fail": fail}

    def checkin_account(self, db, account):
        """Single-account task delegates to the existing checkin-only reward flow."""
        if account is None or str(getattr(account, "platform", "")) != xaccounts.PLATFORM:
            return {"supported": False, "ok": False, "reason": "wrong_platform",
                    "summary": "账号不存在或平台不匹配"}
        from admin.platform.xingchi.services import rewards as xrewards

        try:
            result = xrewards.run_account(account.id, "checkin", checkin_only=True) or {}
        except Exception:  # noqa: BLE001 - never expose provider/DB exception text
            result = {}
        result = result if isinstance(result, dict) else {}
        checkin = result.get("checkin")
        status = str(checkin.get("status") or "") if isinstance(checkin, dict) else ""
        ok = bool(result.get("ok")) and status in ("ok", "already")
        reason = ("already" if status == "already" else "ok") if ok else str(result.get("skipped") or "")
        if not ok and reason not in ("busy", "need_login", "budget_exceeded"):
            reason = "missing" if result.get("missing") else "checkin_failed"
        summary = {
            "ok": "签到完成", "already": "今日已签到", "busy": "该账号奖励检查正在进行",
            "need_login": "需要重新登录", "budget_exceeded": "本轮奖励检查已超时",
            "missing": "账号不存在", "checkin_failed": "签到未完成",
        }[reason]
        return {"supported": True, "ok": ok, "reason": reason, "summary": summary}


    def checkin(self, db):
        results = []
        ok = 0
        accs = xaccounts.list_accounts(db)
        # 上游对 /auth/refresh 按出口 IP 限频：39 个号连着打，尾部必然 429。
        # 2026-12-03 实测：39 个号全量跑，前 30 个正常，最后 9 个全是 refresh 429。
        # 所以每个号之间留 2.5~3.5 秒，撞到 429 再退避 12 秒重试一次。
        gap = checkin_gap()
        for index, acc in enumerate(accs):
            with _lock_for(acc.id):
                acc = xaccounts._fresh(db, acc)
                try:
                    r = checkin_with_retry(acc, db)
                except _CredentialPersistenceFailed:
                    raise
                except Exception as exc:  # noqa: BLE001 - 单号上游失败不打断其余账号
                    r = {"supported": True, "ok": False,
                         "error": "签到请求异常：%s" % type(exc).__name__}
                if r.get("ok"):
                    save_rotated(acc, r, db)
                    ok += 1
            # 这个 dict 会被 `_run_checkin_all()` 原样返回给调度器、整段写进
            # `schedules.last_result`（落库 + 前端「上次结果」展示）。而
            # `checkin_account()` 在 refresh 成功时会带 `new_refresh` /
            # `new_access` —— 不脱敏等于把轮换后的凭证原文写进明文列。
            results.append({"account": acc.uid, **redact(r)})
            if index < len(accs) - 1:
                time.sleep(gap + random.random())
        return {"ok": ok, "total": len(results), "results": results}

    def diagnose_bans(self, db):
        """逐个号打 /auth/me，把站点回 `USER_INACTIVE` 的标记为 disabled。

        ## 为什么要单独一步

        被站点禁用的号在 refresh 时只会拿到一个干巴巴的 `401`，和「token 被轮换掉」
        长得一模一样，肉眼分不出来。只有拿 access_token 打 /auth/me 才会看到
        `{"code":"USER_INACTIVE","message":"User account is not active"}` —— 这是
        「账号被封」的唯一可靠信号。

        标记后用 `usable()` 会把它们排除在候选之外（要求 status == active），
        调度不会再挑到死号上。
        """
        out = {"checked": 0, "banned": [], "healthy": 0, "unknown": []}
        for acc in xaccounts.list_accounts(db):
            info = json.loads(acc.auth_json or "{}")
            token = info.get("access_token")
            if not token:
                out["unknown"].append(acc.uid)
                continue
            out["checked"] += 1
            # `_req` 只吃 `HTTPError`；域名解析失败、连接被重置、超时都会以
            # `URLError`/`OSError` 抛上来。不接住的话，号池里只要有一个号连不上，
            # 整批就 500 中断，后面的号一个都不诊断 —— 归 unknown 继续下一个。
            try:
                status, payload = _req("/api/v1/auth/me?timezone=Asia%2FShanghai", token=token)
            except Exception:  # noqa: BLE001
                out["unknown"].append(acc.uid)
                continue
            text = json.dumps(payload or {}, ensure_ascii=False)
            low = text.lower()
            if "user_inactive" in low or "not active" in low:
                acc.status = "disabled"
                acc.last_err_msg = "USER_INACTIVE 站点已禁用该账号"
                info["site_status"] = "banned"
                acc.auth_json = json.dumps(info, ensure_ascii=False)
                db.add(acc)
                out["banned"].append({"id": acc.id, "email": acc.uid})
            elif status == 200 and (payload or {}).get("code") == 0:
                info["site_status"] = "active"
                acc.auth_json = json.dumps(info, ensure_ascii=False)
                db.add(acc)
                out["healthy"] += 1
            else:
                out["unknown"].append(acc.uid)
        db.commit()
        return out

    def purge_banned(self, db):
        """删掉所有被站点禁用的号（status=disabled 且 site_status=banned）。

        只删「站点明确回 USER_INACTIVE」的那批，不碰手动停用的号 ——
        手动停用的 `site_status` 不是 banned。
        """
        removed = []
        for acc in xaccounts.list_accounts(db):
            info = json.loads(acc.auth_json or "{}")
            if info.get("site_status") == "banned" and acc.status == "disabled":
                removed.append({"id": acc.id, "email": acc.uid})
                db.delete(acc)
        db.commit()
        return {"removed": len(removed), "accounts": removed, "left": len(xaccounts.list_accounts(db))}

    def credits(self, db):
        total = sum(a.balance_remain or 0 for a in xaccounts.list_accounts(db))
        return {"unit": "额度", "total": total,
                "accounts": len(xaccounts.list_accounts(db))}

    def usage(self, db, **filters):
        rows = []
        for acc in xaccounts.list_accounts(db):
            rec = xaccounts.export_record(acc)
            rows.append({"account": rec["email"], "round_used": rec.get("round_used"),
                         "round_limit": xaccounts.round_limit()})
        return {"rows": rows}

    def health(self, db, account_id: int):
        acc = db.get(Account, account_id)
        if not acc or acc.platform != xaccounts.PLATFORM:
            return {"ok": False, "error": "账号不存在"}
        rec = xaccounts.export_record(acc)
        return {
            "ok": bool(rec.get("key")),
            "segments": [
                {"name": "key", "ok": bool(rec.get("key"))},
                {"name": "refresh_token", "ok": bool(rec.get("refresh_token"))},
                {"name": "status", "ok": acc.status == "active"},
            ],
        }

    def inject(self, db, account_id: int):
        return {"supported": False, "reason": "星驰没有客户端登录态可写"}

    def export(self, db, ids: list[int] | None = None):
        rows = []
        for acc in xaccounts.list_accounts(db):
            if ids and acc.id not in ids:
                continue
            rows.append(xaccounts.export_record(acc))
        return {"platform": xaccounts.PLATFORM, "accounts": rows}


class _Probe(ClientProbe):
    def dirs(self):
        return []

    def probe(self):
        return {"platform": xaccounts.PLATFORM, "has_client": False}

    def schema(self):
        return []

    def read(self, key: str):
        return None

    def write(self, key: str, value):
        raise RuntimeError("星驰没有可写客户端参数")


class XingchiGateway(Gateway):
    platform_id = xaccounts.PLATFORM

    def chat_completions(self, request, body: dict):
        from admin.platform.xingchi import gateway as _gw
        return _gw.dispatch(request, "/v1/chat/completions")

    def responses(self, request, body: dict):
        from admin.platform.xingchi import gateway as _gw
        return _gw.dispatch(request, "/v1/responses")

    def messages(self, request, body: dict):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=400, content={
            "error": {"message": "星驰平台不支持 Anthropic /v1/messages，请用 /v1/responses",
                      "type": "invalid_request_error"}})

    def count_tokens(self, request, body: dict):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=400, content={
            "error": {"message": "星驰平台不支持 count_tokens", "type": "invalid_request_error"}})

    def list_models(self, request):
        from admin.platform.xingchi import gateway as _gw
        return _gw.dispatch(request, "/v1/models")

    def balance(self, request):
        from admin.platform.xingchi import gateway as _gw
        return _gw.dispatch(request, "/v1/balance")

    def account_ops(self):
        return _Ops()

    def task_runners(self):
        # 延迟 import：routers 反过来依赖本模块，顶层 import 会成环。
        from admin.platform.xingchi.routers import accounts as _routes

        return {
            "xingchi_autofill": _routes._run_autofill,
            "xingchi_reset_rounds": _run_reset_rounds,
            "xingchi_checkin": _run_checkin_all,
            # 签到 / 转盘 / 盲盒的合并任务（30 分钟一轮，取代旧的纯签到任务）。
            # `xingchi_checkin` 保留为手动/兼容入口。
            "xingchi_rewards": _run_rewards_all,
            "xingchi_refresh_balance": _run_refresh_balance,
        }

    def rewards(self, db, account_id=None):
        """奖励统一入口：签到 + 转盘 + 盲盒。

        `account_id` 为空表示全量（`run_all`），否则只跑一个号（`run_account`）。
        `db` 只是为了和其它账号池动作保持同一签名 —— 奖励流程**自己开会话**：
        一次流程要发十几到几十个上游请求、可能跑几十秒，复用调用方的事务会
        把一个长事务压在号池上，反而拖慢选号。
        """
        if xswitch.disabled():
            return {"ok": True, "skipped": "platform_disabled",
                    "summary": "星驰平台已关闭，未执行"}
        from admin.platform.xingchi.services import rewards as xrewards

        if account_id:
            return xrewards.run_account(int(account_id), "manual")
        return xrewards.run_all("manual")

    def client_probe(self):
        return _Probe()

    def overview_cards(self, db):
        try:
            accounts = xaccounts.list_accounts(db)
            total = len(accounts)
            active = sum(1 for a in accounts if a.status == "active")
            usable = len(xaccounts.usable(db))
            rounds = sum(int(json.loads(a.auth_json or "{}").get("round_used") or 0) for a in accounts)
            # 用 auth_json.balance（浮点）求和：Integer 列会把 298.43 截成 298，
            # 9 个号累积下来误差能到个位数，看起来就是「余额不更新 / 对不上」。
            balance = 0.0
            for a in accounts:
                info = json.loads(a.auth_json or "{}")
                raw = info.get("balance")
                balance += float(raw) if raw is not None else float(a.balance_remain or 0)
            balance = round(balance, 4)
            af = xaccounts.get_autofill_config(db)
            af_usable = len(xaccounts.usable(db))
            af_gap = max(0, int(af["target"]) - af_usable)
            return [
                {"key": "accounts", "label": "账号总数", "value": total,
                 "sub": f"启用 {active} · 本轮可调度 {usable}", "icon": "fa-users", "tone": ""},
                {"key": "rounds", "label": "本轮已用轮次", "value": rounds,
                 "sub": f"单号上限 {xaccounts.round_limit()}", "icon": "fa-rotate",
                 "tone": "warn" if usable == 0 else ""},
                {"key": "balance", "label": "站点额度", "value": balance,
                 "sub": "签到 + 返利累计", "icon": "fa-wallet", "tone": "brand"},
                {
                    "key": "autofill",
                    "label": "边封边蹬",
                    "value": af_usable,
                    "sub": (f"目标 {af['target']}"
                            + (" · 已启用" if af["enabled"] else " · 未启用")
                            + (f" · 缺 {af_gap}" if af_gap else "")),
                    "icon": "fa-recycle",
                    "tone": ("danger" if (af["enabled"] and af_gap)
                             else ("warn" if af_gap else "ok")),
                },
            ]
        except Exception as exc:  # noqa: BLE001
            logger.exception("星驰概览卡片失败")
            return [{"key": "error", "label": "星驰", "value": 0,
                     "sub": f"统计失败：{exc}", "icon": "fa-circle", "tone": "danger"}]


# ---------------------------------------------------------------------------
# 定时任务
# ---------------------------------------------------------------------------
def _float_balance(acc: Account) -> float:
    """账号余额（浮点）。优先 auth_json.balance，回落 Integer 列。"""
    try:
        info = json.loads(acc.auth_json or "{}")
        raw = info.get("balance")
        if raw is not None:
            return round(float(raw), 4)
    except Exception:  # noqa: BLE001
        pass
    return float(acc.balance_remain or 0)


def _site_paused() -> dict | None:
    """站点限流 / 控制面连不上时，整轮任务直接跳过。

    为什么要在**任务入口**跳：`_req` 里已经做了单请求跳过，但一轮 47 个号
    仍会各自走一遍冷却检查再空转，日志照样刷 47 行「跳过」。
    入口一刀切，日志干净、也不占调度线程。

    批次内部（每个账号之前）还有第二次检查，见 `site_gate.paused()`：
    一轮跑到一半才熔断的情况只靠入口这一刀挡不住。
    """
    try:
        from admin.platform.xingchi.services import site_gate

        return site_gate.paused()
    except Exception:  # noqa: BLE001
        return None


def _run_refresh_balance() -> dict:
    """Share bounded observations and low-balance maintenance with the worker.

    定时余额刷新由 services/balance.py 统一承载（每账号刷新预留、账号锁内的
    轮换凭据落盘、取消与就绪代次门闩）。这里只做委托，不再保留第二套轮询。
    """
    if xswitch.disabled():
        return {"ok": True, "skipped": "platform_disabled",
                "summary": "星驰平台已关闭，本轮余额刷新跳过"}
    from admin.lifecycle import get_lifecycle
    from admin.platform.xingchi.services import balance

    paused = _site_paused()
    if paused is not None:
        return {"ok": True, "skipped": paused.get("reason"),
                "retry_after": paused.get("retry_after"),
                "summary": "站点限流/不可达，本轮余额刷新跳过"}

    lifecycle = get_lifecycle()
    token = lifecycle._readiness_token()

    def cancelled():
        return (lifecycle.cancel_requested
                or not lifecycle._readiness_matches(token, phase='ready'))

    return balance.run_all(cancelled=cancelled)


def _run_reset_rounds() -> dict:
    db = SessionLocal()
    try:
        n = xaccounts.reset_all_rounds(db)
        return {"ok": True, "reset": n}
    finally:
        db.close()


def _run_checkin_all() -> dict:
    if xswitch.disabled():
        return {"ok": True, "skipped": "platform_disabled",
                "summary": "星驰平台已关闭，本轮签到跳过"}
    db = SessionLocal()
    try:
        return XingchiGateway().account_ops().checkin(db)
    finally:
        db.close()


def _run_rewards_all() -> dict:
    """定时任务：签到 + 转盘 + 盲盒（30 分钟一轮）。

    结果会被调度器整段写进 `schedules.last_result`，所以这里只交出
    **脱敏后的摘要**：逐号只留 账号/签到状态/金额/抽了几次/开了几个/余额/错误。
    """
    if xswitch.disabled():
        return {"ok": True, "skipped": "platform_disabled",
                "summary": "星驰平台已关闭，本轮签到与转盘跳过"}
    from admin.platform.xingchi.services import rewards as xrewards

    paused = _site_paused()
    if paused is not None:
        # 站点在限流/连不上：这一轮整批跳过，别让 47 个号排队去撞
        return {"ok": True, "skipped": paused.get("reason"),
                "retry_after": paused.get("retry_after"),
                "summary": "站点限流/不可达，本轮签到与转盘跳过"}

    # 调度线程是**同步**执行任务的：预算压到 5 分钟，账号很多时也不会把
    # 整个调度循环卡住十分钟（下一轮会接着跑，`deferred` 里有留批）。
    result = xrewards.run_all("schedule",
                              budget_seconds=xrewards.SCHEDULE_BUDGET_SECONDS)
    if result.get("error") == "account_list_failed":
        # Persist a visible failure and ask the scheduler to retry shortly; do
        # not turn an unknown account set into a successful empty batch.
        summary = xrewards.task_summary(result)
        summary["retry_after_seconds"] = 300
        return summary
    return xrewards.task_summary(result)
