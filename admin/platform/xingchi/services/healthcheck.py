"""星驰上游健康检查：分层探针 + 进程内熔断 + 可回看的历史。

## 为什么需要它

2026-12-09 早上的真实故障：网关本身活着，`/v1/models` 也回 200，
但 `POST /v1/responses` 被上游用 502 `Upstream service temporarily unavailable`
打回。表现是「发出去半天没反应」——请求在网关里挂着，直到上游终态失败
（日志里 09:35:09 发出、09:38:24 才落 `upstream_error`）。

只看数据库字段（`status=active`、余额 600、号有 key）永远发现不了这种事：
**号是好的，上游是坏的**。所以这里做的是真正的上游探测，分四段：

    dns      api.xingchiapi.com 解析
    tls      443 握手（含证书）
    models   GET  /v1/models      —— 控制面：鉴权、分组、号状态
    generate POST /v1/responses   —— 数据面：真正的生成链路

分段是为了「指出断在哪一层」：models 通而 generate 挂，就是上游生成侧故障，
不是号的问题、不是网关的问题。

## 三个消费方

1. `GET /api/xingchi/health`         —— 控制台看现状（读缓存，不打上游）
2. `xingchi_health` 定时任务          —— 每 5 分钟一轮，异常时写 WARNING
3. `gateway._forward` 的快速失败      —— 熔断期内直接 503，不让请求挂 3 分钟

## 成本

`generate` 探针是**真实计费请求**：`max_output_tokens=16`、prompt 只有
`ping`，单次开销可以忽略，但也不是零。所以默认节奏是「浅探针 120 秒一轮，
深探针 600 秒一轮」，两个都能用环境变量关掉：

    XINGCHI_HEALTH_ENABLED=0            整体关闭（关掉后熔断永远不触发）
    XINGCHI_HEALTH_INTERVAL=120         浅探针间隔（秒）
    XINGCHI_HEALTH_DEEP_INTERVAL=600    深探针间隔（秒）
    XINGCHI_HEALTH_TIMEOUT=8            单次 HTTP 超时（秒）
    XINGCHI_HEALTH_GEN_TIMEOUT=45       生成探针总超时（秒）
    XINGCHI_HEALTH_BREAKER=0            关闭快速失败（只观测不拦）
"""
from __future__ import annotations

import json
import logging
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone

from admin.platform.xingchi.core import client
from admin.platform.xingchi import switch as xswitch

logger = logging.getLogger("admin.platform.xingchi.health")

PLATFORM = "xingchi"
HOST = "api.xingchiapi.com"
BASE = client.BASE

#: 历史样本保留条数（内存里，重启即弃；跨重启的「最近一次」落在 system_settings）
HISTORY_MAX = 240
#: 熔断窗口：判坏之后这段时间内新请求直接 503（而不是挂到上游超时）
BREAKER_SECONDS = 90.0
#: 连续多少轮判坏才熔断（一轮网络抖动不值得拦流量）
BREAKER_TRIP_AFTER = 2
#: 落库的键（只存最近一次结论，供重启后展示）
SETTING_KEY = "xingchi:health"

_lock = threading.Lock()
_probe_lock = threading.Lock()
_state: dict = {
    "checked_at": 0.0,
    "sample": None,
}
_history: deque = deque(maxlen=HISTORY_MAX)
_breaker: dict = {"until": 0.0, "reason": "", "since": 0.0, "streak": 0, "scope": ""}
_worker: dict = {"thread": None, "cancel": None}
_lifecycle_note: dict = {"note": ""}


# ---------------------------------------------------------------------------
# 配置（坏值一律退回默认：配置写错不能把探针变成秒断）
# ---------------------------------------------------------------------------
def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if low <= value <= high else default


def enabled() -> bool:
    return (os.environ.get("XINGCHI_HEALTH_ENABLED") or "1").strip().lower() not in (
        "0", "false", "off", "no")


def breaker_enabled() -> bool:
    return (os.environ.get("XINGCHI_HEALTH_BREAKER") or "1").strip().lower() not in (
        "0", "false", "off", "no")


def interval() -> float:
    return _env_float("XINGCHI_HEALTH_INTERVAL", 120.0, 15.0, 3600.0)


def deep_interval() -> float:
    return _env_float("XINGCHI_HEALTH_DEEP_INTERVAL", 600.0, 60.0, 86400.0)


def http_timeout() -> float:
    return _env_float("XINGCHI_HEALTH_TIMEOUT", 8.0, 2.0, 60.0)


def gen_timeout() -> float:
    return _env_float("XINGCHI_HEALTH_GEN_TIMEOUT", 45.0, 5.0, 180.0)


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 四段探针
# ---------------------------------------------------------------------------
def _opener() -> urllib.request.OpenerDirector:
    # 与 core.client 同口径：显式空 ProxyHandler，别让容器里的 http_proxy 绕丢。
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_dns(timeout: float = 5.0) -> dict:
    started = time.monotonic()
    try:
        infos = socket.getaddrinfo(HOST, 443, proto=socket.IPPROTO_TCP)
        return {"ok": True, "addrs": sorted({item[4][0] for item in infos}),
                "ms": round((time.monotonic() - started) * 1000, 1)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "kind": "dns", "error": f"{type(exc).__name__}: {exc}",
                "ms": round((time.monotonic() - started) * 1000, 1)}


def probe_tls(timeout: float = 8.0) -> dict:
    started = time.monotonic()
    try:
        with socket.create_connection((HOST, 443), timeout=timeout) as raw:
            with ssl.create_default_context().wrap_socket(raw, server_hostname=HOST) as tls:
                cert = tls.getpeercert() or {}
                return {"ok": True, "tls_version": tls.version(),
                        "expires": cert.get("notAfter", ""),
                        "ms": round((time.monotonic() - started) * 1000, 1)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "kind": "tls", "error": f"{type(exc).__name__}: {exc}",
                "ms": round((time.monotonic() - started) * 1000, 1)}


def _classify(exc: Exception) -> tuple[str, str]:
    """异常 → (稳定分类, 明细)。分类是给熔断与界面判据用的，必须稳定。"""
    if isinstance(exc, urllib.error.HTTPError):
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        text = body.lower()
        if "user_inactive" in text:
            return "user_inactive", body[:300]
        if exc.code in (401, 403):
            return f"auth_{exc.code}", body[:300]
        if exc.code == 402:
            return "quota_exhausted", body[:300]
        if exc.code == 429:
            return "rate_limited", body[:300]
        if exc.code >= 500:
            return f"upstream_{exc.code}", body[:300]
        return f"http_{exc.code}", body[:300]
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
            return "timeout", str(reason)
        if isinstance(reason, ssl.SSLError):
            return "tls_error", str(reason)
        return "network_error", f"{type(reason).__name__}: {reason}"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout", str(exc)
    return "error", f"{type(exc).__name__}: {exc}"


def _headers(*, accept: str) -> dict:
    headers = {"Accept": accept}
    headers.update(client.CODEX_HEADERS)
    return headers


def probe_models(key: str, *, timeout: float | None = None) -> dict:
    """控制面：`GET /v1/models`。200 说明 key 有效、分组能看模型。"""
    if not key:
        return {"ok": False, "kind": "no_key", "error": "账号没有 key"}
    timeout = timeout or http_timeout()
    req = urllib.request.Request(BASE + "/v1/models", method="GET")
    req.add_header("Authorization", "Bearer " + key)
    for name, value in _headers(accept="application/json").items():
        req.add_header(name, value)
    started = time.monotonic()
    try:
        with _opener().open(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        rows = payload.get("models") or payload.get("data") or []
        models = [str((m or {}).get("slug") or (m or {}).get("id") or "")
                  for m in rows if isinstance(m, dict)]
        models = [m for m in models if m]
        return {"ok": True, "status": resp.status, "models": models,
                "model_count": len(models),
                "ms": round((time.monotonic() - started) * 1000, 1)}
    except Exception as exc:  # noqa: BLE001
        kind, detail = _classify(exc)
        return {"ok": False, "kind": kind, "error": detail,
                "ms": round((time.monotonic() - started) * 1000, 1)}


def probe_generate(key: str, model: str, *, timeout: float | None = None) -> dict:
    """数据面：一次真实生成（SSE，`max_output_tokens=16`）。

    为什么用流式：非流式要等整段生成完，上游堵在排队时看到的只是「超时」；
    流式能分开「连上了但一个 delta 都没有」（上游生成侧坏了）和
    「有 delta 但很慢」（只是慢）。
    """
    if not key:
        return {"ok": False, "kind": "no_key", "error": "账号没有 key"}
    if not model:
        return {"ok": False, "kind": "no_model", "error": "目录里没有可用模型"}
    timeout = timeout or gen_timeout()
    body = {"model": model, "stream": True, "max_output_tokens": 16, "tools": [],
            "input": [{"type": "message", "role": "user",
                       "content": [{"type": "input_text", "text": "ping"}]}]}
    req = urllib.request.Request(BASE + "/v1/responses",
                                 data=json.dumps(body).encode("utf-8"), method="POST")
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Content-Type", "application/json")
    for name, value in _headers(accept="text/event-stream").items():
        req.add_header(name, value)
    started = time.monotonic()
    try:
        resp = _opener().open(req, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        kind, detail = _classify(exc)
        return {"ok": False, "kind": kind, "error": detail,
                "ms": round((time.monotonic() - started) * 1000, 1),
                "ttfb_ms": None, "deltas": 0, "terminal": ""}
    ttfb = None
    first_delta = None
    deltas = 0
    text = ""
    terminal = ""
    error: dict = {}
    try:
        for raw in resp:
            if ttfb is None:
                ttfb = round((time.monotonic() - started) * 1000, 1)
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except Exception:  # noqa: BLE001
                continue
            etype = str(event.get("type") or "")
            if etype.endswith("output_text.delta"):
                deltas += 1
                if first_delta is None:
                    first_delta = round((time.monotonic() - started) * 1000, 1)
                text += str(event.get("delta") or "")
            if etype in ("response.completed", "response.failed",
                         "response.incomplete", "error"):
                terminal = etype
                error = ((event.get("response") or {}).get("error")
                         or event.get("error") or {})
                break
    except Exception as exc:  # noqa: BLE001
        kind, detail = _classify(exc)
        return {"ok": False, "kind": kind, "error": detail, "ttfb_ms": ttfb,
                "first_delta_ms": first_delta, "deltas": deltas,
                "terminal": terminal or "no_terminal",
                "ms": round((time.monotonic() - started) * 1000, 1)}
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
    ms = round((time.monotonic() - started) * 1000, 1)
    ok = terminal == "response.completed" or (deltas > 0 and not error)
    code = str(error.get("code") or "")
    return {"ok": ok, "kind": "" if ok else (code or "terminal_failed"),
            "terminal": terminal or "no_terminal", "deltas": deltas,
            "ttfb_ms": ttfb, "first_delta_ms": first_delta,
            "text": text[:40], "code": code,
            "message": str(error.get("message") or "")[:300], "ms": ms}


# ---------------------------------------------------------------------------
# 取样：挑号 + 汇总
# ---------------------------------------------------------------------------
def _pick_keys(db, limit: int = 2) -> list[dict]:
    """挑几个还活着的号来测：余额高的优先，跳过正忙的号。"""
    import json as _json

    from admin.platform.xingchi.services import accounts as xaccounts

    rows = []
    for acc in xaccounts.list_accounts(db):
        if (acc.status or "") != "active":
            continue
        try:
            info = _json.loads(acc.auth_json or "{}")
        except Exception:  # noqa: BLE001
            info = {}
        key = str(info.get("key") or "")
        if not key:
            continue
        if info.get("site_status") == "banned":
            continue
        try:
            busy = xaccounts.inflight_of(acc.id) > 0
        except Exception:  # noqa: BLE001
            busy = False
        rows.append({"id": acc.id, "email": acc.uid, "key": key,
                     "balance": acc.balance_remain or 0,
                     "busy": busy, "round_used": info.get("round_used")})
    rows.sort(key=lambda r: (r["busy"], -(r["balance"] or 0)))
    return rows[:max(1, limit)]


def _usage_mix(db, minutes: int = 15) -> dict:
    """近 N 分钟网关侧的真实成败分布（来自 UsageLog，不额外打上游）。"""
    from admin.models import UsageLog

    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes)
    try:
        rows = (db.query(UsageLog.error_kind, UsageLog.created_at)
                .filter(UsageLog.platform == PLATFORM, UsageLog.created_at >= since)
                .all())
    except Exception:  # noqa: BLE001 - 统计失败不能拖垮健康检查
        return {"minutes": minutes, "requests": 0, "by_kind": {}, "error": "query_failed"}
    by_kind: dict[str, int] = {}
    last_error = ""
    for kind, created in rows:
        tag = kind or "success"
        by_kind[tag] = by_kind.get(tag, 0) + 1
        if tag not in ("success", "") and created:
            last_error = max(last_error, created.isoformat() + "Z")
    return {"minutes": minutes, "requests": len(rows), "by_kind": by_kind,
            "last_error_at": last_error}


def _verdict(network: dict, models: list[dict], generation: dict | None) -> tuple[str, list[str]]:
    """把分层结果压成一个结论 + 原因列表。

    `down`   上游不可用（再打也是白等）
    `degraded` 控制面通、数据面坏 —— 号没问题，生成侧有问题
    `partial` 部分号坏（鉴权/额度），但还有号能用
    `up`     全通
    """
    reasons: list[str] = []
    if not network["dns"]["ok"]:
        return "down", ["dns"]
    if not network["tls"]["ok"]:
        return "down", ["tls"]
    ok_models = [m for m in models if m.get("ok")]
    if not models:
        return "down", ["no_accounts"]
    if not ok_models:
        kinds = sorted({str(m.get("kind") or "error") for m in models})
        # 号全废（鉴权/额度）不叫「上游挂了」，但对调度来说同样是不可用。
        return "down", ["accounts:" + ",".join(kinds)]
    if generation is None:
        return ("partial" if len(ok_models) < len(models) else "up"), reasons
    if generation.get("ok"):
        return ("partial" if len(ok_models) < len(models) else "up"), reasons
    reasons.append("generate:" + str(generation.get("kind") or "failed"))
    if len(ok_models) < len(models):
        reasons.append("models_partial")
    return "degraded", reasons


def run_probe(db=None, *, deep: bool | None = None, limit: int = 2,
              include_generation: bool | None = None) -> dict:
    """跑一轮探针并更新缓存/熔断。返回完整样本。

    `db` 为空时自己开一个 Session（定时任务与 API 都会用到）。
    """
    if deep is None:
        deep = include_generation if include_generation is not None else True
    own_db = db is None
    if own_db:
        from admin.db import SessionLocal
        db = SessionLocal()
    try:
        network = {"dns": probe_dns(), "tls": None}
        network["tls"] = probe_tls() if network["dns"]["ok"] else {
            "ok": False, "kind": "skipped", "error": "dns 失败，跳过 TLS"}
        keys = _pick_keys(db, limit=limit)
        models: list[dict] = []
        for item in keys:
            probe = probe_models(item["key"])
            probe["account_id"] = item["id"]
            models.append(probe)
        model_hint = next((p["models"][0] for p in models
                           if p.get("ok") and p.get("models")), "")
        generation = None
        if deep and model_hint and keys:
            target = next((k for k, p in zip(keys, models) if p.get("ok")), keys[0])
            generation = probe_generate(target["key"], model_hint)
            generation["account_id"] = target["id"]
            generation["model"] = model_hint
        verdict, reasons = _verdict(network, models, generation)
        sample = {
            "platform": PLATFORM,
            "host": HOST,
            "checked_at": _now(),
            "checked_at_iso": _iso(_now()),
            "verdict": verdict,
            "ok": verdict in ("up", "partial"),
            "reasons": reasons,
            "deep": bool(deep),
            "network": network,
            "control_plane": {"ok": any(p.get("ok") for p in models),
                              "accounts": models,
                              "model": model_hint},
            "generation": generation,
            "accounts_probed": len(keys),
            "usage_15m": _usage_mix(db, 15),
            "usage_60m": _usage_mix(db, 60),
        }
        _apply_breaker(sample)
        _remember(sample)
        return sample
    finally:
        if own_db:
            db.close()


def _apply_breaker(sample: dict) -> None:
    """连续判坏就进熔断窗口；一旦判好立刻解除。

    作用域分两种，别让一次生成失败把 `/v1/models` 也拦掉：

        down     → scope=all       网络/控制面/号全废，什么都没法答
        degraded → scope=generate  控制面通、生成挂；只拦生成路径
    """
    verdict = sample["verdict"]
    bad = verdict in ("down", "degraded")
    scope = "all" if verdict == "down" else "generate"
    with _lock:
        if not bad:
            if _breaker["until"]:
                logger.info("星驰上游恢复：%s", sample.get("reasons"))
            _breaker.update(until=0.0, reason="", since=0.0, streak=0, scope="")
            sample["breaker"] = _breaker_view_locked()
            return
        _breaker["streak"] += 1
        if _breaker["until"] and _now() >= _breaker["until"]:
            # 窗口已过：清掉旧作用域，这次按当前样本重新判
            _breaker.update(until=0.0, reason="", since=0.0, scope="")
        if _breaker["streak"] >= BREAKER_TRIP_AFTER and not _breaker["until"]:
            _breaker.update(until=_now() + BREAKER_SECONDS,
                            reason=",".join(sample.get("reasons") or []) or verdict,
                            since=_now(), scope=scope)
            logger.warning("星驰上游熔断 %ds（连续 %d 轮判坏，作用域 %s：%s）",
                           int(BREAKER_SECONDS), _breaker["streak"], scope,
                           _breaker["reason"])
        elif _breaker["until"] and scope == "all":
            # 降级中的熔断被更严重的判据升级成全域
            _breaker["scope"] = "all"
        sample["breaker"] = _breaker_view_locked()


def _breaker_view_locked() -> dict:
    remaining = max(0.0, _breaker["until"] - _now())
    return {"active": bool(remaining), "remaining": round(remaining, 1),
            "reason": _breaker["reason"], "since": _iso(_breaker["since"]),
            "streak": _breaker["streak"], "scope": _breaker["scope"]}


def _breaker_view() -> dict:
    return _breaker_view_locked()


def breaker_state() -> dict:
    with _lock:
        return _breaker_view_locked()


def clear_breaker() -> dict:
    """手动清熔断（判错了 / 已确认上游恢复时用）。"""
    with _lock:
        was = _breaker_view_locked()
        _breaker.update(until=0.0, reason="", since=0.0, streak=0)
    logger.info("星驰上游熔断已手动清除（原状态 %s）", was.get("reason"))
    return {"ok": True, "previous": was, "breaker": breaker_state()}


def guard(scope: str = "generate") -> dict | None:
    """调度侧快速失败判据：熔断中返回 `{retry_after, reason, scope}`，否则 None。

    `scope` 是**本次请求要用的路径**：`generate`（/v1/responses、chat 转换）
    或 `models`。只按 degraded 熔断时 `models` 仍放行 —— 控制面是好的，
    没理由连模型列表都不给。
    """
    if not (enabled() and breaker_enabled()):
        return None
    state = breaker_state()
    if not state["active"]:
        return None
    if state.get("scope") == "generate" and scope == "models":
        return None
    return {"retry_after": int(state["remaining"]) + 1, "reason": state["reason"],
            "scope": state.get("scope") or "all"}


def _remember(sample: dict) -> None:
    row = {k: sample.get(k) for k in
           ("checked_at", "checked_at_iso", "verdict", "ok", "reasons", "deep")}
    row["network"] = {"dns": sample["network"]["dns"]["ok"],
                      "tls": bool(sample["network"]["tls"] and sample["network"]["tls"].get("ok"))}
    row["models_ok"] = sample["control_plane"]["ok"]
    gen = sample.get("generation") or {}
    row["generate_ok"] = bool(gen.get("ok")) if gen else None
    row["generate_kind"] = gen.get("kind") or ""
    row["model"] = sample["control_plane"].get("model") or ""
    row["usage_15m"] = sample["usage_15m"].get("by_kind") or {}
    with _lock:
        _state["checked_at"] = sample["checked_at"]
        _state["sample"] = sample
        _history.append(row)
    _persist(row)


def _persist(row: dict) -> None:
    """把「最近一次结论」写进 system_settings，重启后界面仍有东西可看。"""
    try:
        from admin.db import SessionLocal
        from admin.models import SystemSetting

        payload = json.dumps(row, ensure_ascii=False)
        with SessionLocal() as db:
            setting = db.get(SystemSetting, SETTING_KEY)
            if setting is None:
                db.add(SystemSetting(key=SETTING_KEY, value=payload))
            else:
                setting.value = payload
            db.commit()
    except Exception:  # noqa: BLE001 - 落库只是锦上添花
        logger.debug("星驰健康快照落库失败", exc_info=True)


def _load_persisted() -> dict | None:
    try:
        from admin.db import SessionLocal
        from admin.models import SystemSetting

        with SessionLocal() as db:
            setting = db.get(SystemSetting, SETTING_KEY)
            if setting and setting.value:
                return json.loads(setting.value)
    except Exception:  # noqa: BLE001
        return None
    return None


def latest() -> dict:
    """最近一次样本（内存优先，其次库里存的）。没有就返回空骨架。"""
    with _lock:
        sample = _state["sample"]
        if sample is not None:
            return sample
    stored = _load_persisted()
    if stored:
        return {"platform": PLATFORM, "host": HOST, "restored": True,
                **{k: stored.get(k) for k in
                   ("checked_at", "checked_at_iso", "verdict", "ok", "reasons")}}
    return {"platform": PLATFORM, "host": HOST, "checked_at": 0,
            "checked_at_iso": "", "verdict": "unknown", "ok": None,
            "reasons": ["never_probed"]}


def history(limit: int = 60) -> list[dict]:
    with _lock:
        rows = list(_history)
    return rows[-max(1, limit):][::-1]


def snapshot(db) -> dict:
    """控制台读的完整快照：缓存样本 + 号池现状 + 实时使用分布。

    **不打上游**：页面刷新不该变成一次探测风暴。想立刻测一把走
    `POST /api/xingchi/health/probe`。
    """
    from admin.platform.xingchi.services import accounts as xaccounts

    sample = latest()
    accounts = xaccounts.list_accounts(db)
    active = [a for a in accounts if (a.status or "") == "active"]
    with_key = 0
    for acc in active:
        try:
            info = json.loads(acc.auth_json or "{}")
        except Exception:  # noqa: BLE001
            info = {}
        if info.get("key"):
            with_key += 1
    age = round(_now() - float(sample.get("checked_at") or 0), 1)
    usage = sample.get("usage_15m") or _usage_mix(db, 15)
    failure_kinds = {k: v for k, v in (usage.get("by_kind") or {}).items()
                     if k not in ("success", "")}
    inflight = xaccounts.inflight_snapshot().get("counts") or {}
    return {
        "platform": PLATFORM,
        "host": HOST,
        "ok": sample.get("ok"),
        "verdict": sample.get("verdict"),
        "reasons": sample.get("reasons") or [],
        "checked_at": sample.get("checked_at_iso") or "",
        "age_seconds": age if sample.get("checked_at") else None,
        "stale": age > max(interval() * 3, 300.0) if sample.get("checked_at") else True,
        "network": sample.get("network") if "network" in sample else None,
        "control_plane": sample.get("control_plane"),
        "generation": sample.get("generation"),
        "breaker": breaker_state(),
        "watchdog": {"enabled": enabled(), "interval_s": interval(),
                     "deep_interval_s": deep_interval(),
                     "running": bool(_worker["thread"] and _worker["thread"].is_alive())},
        "pool": {"accounts": len(accounts), "active": len(active),
                 "active_with_key": with_key,
                 "inflight": sum(int(v or 0) for v in inflight.values())},
        "usage": {"window_minutes": usage.get("minutes", 15),
                  "requests": usage.get("requests", 0),
                  "by_kind": usage.get("by_kind") or {},
                  "failure_kinds": failure_kinds,
                  "last_error_at": usage.get("last_error_at", "")},
    }


def probe_now(db=None, *, deep: bool = True, limit: int = 2) -> dict:
    """按需探测（API / 定时任务用）。同一时刻只跑一轮，避免探测风暴。"""
    if not _probe_lock.acquire(timeout=max(1.0, gen_timeout() + 5)):
        return {"ok": False, "verdict": "busy", "reasons": ["probe_busy"]}
    try:
        return run_probe(db, deep=deep, limit=limit)
    finally:
        _probe_lock.release()


# ---------------------------------------------------------------------------
# 后台看门狗
# ---------------------------------------------------------------------------
def _loop(cancel: threading.Event) -> None:
    last_deep = 0.0
    logger.info("星驰上游健康看门狗启动：浅 %.0fs / 深 %.0fs",
                interval(), deep_interval())
    while not cancel.is_set():
        try:
            due_deep = (_now() - last_deep) >= deep_interval()
            sample = probe_now(deep=due_deep)
            if due_deep:
                last_deep = _now()
            if sample.get("verdict") in ("down", "degraded"):
                logger.warning("星驰上游探针判坏：%s（%s）",
                               sample.get("verdict"), ",".join(sample.get("reasons") or []))
        except Exception:  # noqa: BLE001 - 探针自己绝不能把线程搞死
            logger.warning("星驰上游探针异常", exc_info=True)
        if cancel.wait(interval()):
            return
    logger.info("星驰上游健康看门狗退出")


def start() -> bool:
    """启动看门狗（幂等）。返回 True 表示本次真的起了线程。"""
    if xswitch.disabled():
        _lifecycle_note["note"] = "platform_disabled"
        logger.info("星驰上游健康看门狗未启动：平台已关闭（switch）")
        return False
    if not enabled():
        _lifecycle_note["note"] = "disabled"
        return False
    with _lock:
        thread = _worker.get("thread")
        if thread is not None and thread.is_alive():
            return False
        cancel = threading.Event()
        thread = threading.Thread(target=_loop, args=(cancel,),
                                  name="xingchi-health", daemon=True)
        _worker.update(thread=thread, cancel=cancel)
        try:
            thread.start()
        except Exception:  # noqa: BLE001
            _worker.update(thread=None, cancel=None)
            raise
    return True


def stop(timeout_seconds: float = 2.0) -> bool:
    with _lock:
        cancel, thread = _worker.get("cancel"), _worker.get("thread")
        if cancel is not None:
            cancel.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(max(0.0, min(10.0, float(timeout_seconds))))
    alive = bool(thread and thread.is_alive())
    if not alive:
        with _lock:
            _worker.update(thread=None, cancel=None)
    return not alive


def task_health_probe(db=None) -> dict:
    """定时任务入口：跑一轮（深探针），返回可展示的摘要。"""
    if xswitch.disabled():
        return {"ok": True, "skipped": "platform_disabled",
                "summary": "星驰平台已关闭，健康检查跳过"}
    if not enabled():
        return {"ok": True, "skipped": "disabled", "summary": "健康检查已关闭"}
    sample = probe_now(db, deep=True, limit=2)
    verdict = sample.get("verdict") or "unknown"
    reasons = ",".join(sample.get("reasons") or [])
    gen = sample.get("generation") or {}
    return {
        "ok": verdict in ("up", "partial"),
        "verdict": verdict,
        "reasons": reasons,
        "summary": "星驰上游 %s%s" % (verdict, ("（" + reasons + "）") if reasons else ""),
        "generation_ms": gen.get("ms"),
        "deltas": gen.get("deltas"),
    }
