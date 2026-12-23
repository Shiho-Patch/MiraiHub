"""DuMate HTTP 客户端（urllib，只用 stdlib）。

## 两族请求，错误判据完全不同

| 族 | 主机 | 成功判据 |
|---|---|---|
| 网页站 REST | `www.dumate.cn` | **HTTP 200 + 信封 `code ∈ {0,200}` 或 `success !== false`**；HTTP 200 不代表成功 |
| 模型网关 | `dumate-svc.baidu.com` | HTTP 2xx 即可；错误体现在 **HTTP 状态码**上 |

所以 `_envelope()` 与 `_json_or_error()` 是两条独立路径，不要互相复用。

## 错误分类（`kind` 取值固定）

`auth / quota_exceeded / model_access_denied / rate_limited /
signature_invalid / upstream_business / network / bad_request / model_unknown`

分层处置在 `gateway._attempt()`：401 → 刷 token 重试 1 次（连续 3 次才禁用）；
402 → 冻结到次日 04:00；403 `model_access_denied` → (账号,模型) 负缓存；
400 参数类**不换号**；429 读 `guard-retry-after-ms` 且封顶 2h；5xx 熔断。
"""
from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request

from . import catalog, endpoints

logger = logging.getLogger("admin.platform.dumate.client")

#: 默认超时（普通 REST）
DEFAULT_TIMEOUT = endpoints.API_TIMEOUT


class UpstreamError(Exception):
    """上游错误。`kind` 决定上层是冷却、换号还是原样回给客户端。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "",
                 kind: str = "http_error", detail: str = "",
                 retry_after: int = 0):
        super().__init__(message)
        self.message = message
        self.status = int(status or 0)
        self.code = str(code or "")
        self.kind = kind or "http_error"
        self.detail = str(detail or "")
        self.retry_after = int(retry_after or 0)

    def retryable(self) -> bool:
        """能不能换号重试。**4xx（除 401/402/429）不换号** ——
        换号也一样失败，只会把好号一个个打上失败标记。"""
        if self.status in (401, 402, 429, 408):
            return True
        if self.status >= 500:
            return True
        return self.kind == "network"

    def to_dict(self) -> dict:
        return {"message": self.message, "status": self.status,
                "code": self.code, "kind": self.kind,
                "detail": self.detail[:400]}


# ---------------------------------------------------------------------------
# 底层请求
# ---------------------------------------------------------------------------
_OPENER = None


def _opener():
    """进程内复用的 opener（共享 TLS 上下文 + 建连超时）。"""
    global _OPENER
    if _OPENER is None:
        try:
            from admin.upstream_http import build_opener as _build

            _OPENER = _build(True)
        except Exception:  # noqa: BLE001 - 独立脚本里没有 admin 包
            _OPENER = urllib.request.build_opener()
    return _OPENER


def _open(url: str, data: bytes | None, headers: dict, timeout: float,
          method: str, *, account_id: int = 0):
    """发一个请求。`account_id` 非 0 时尝试走按账号的长连接池（默认关）。"""
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        if value is None:
            continue
        req.add_header(str(key), str(value))
    if data:
        req.add_header("Content-Type", "application/json")
    if account_id:
        try:
            from admin import http_keepalive
        except Exception:  # noqa: BLE001
            http_keepalive = None
        if (http_keepalive is not None
                and http_keepalive.enabled(endpoints.PLATFORM)):
            resp = http_keepalive.open_request(
                endpoints.PLATFORM, req, timeout=timeout,
                account=int(account_id), proxy=None, trust_env=True)
            if resp is not None:
                return resp
    return _opener().open(req, timeout=timeout)


def _is_delivery_unknown(exc) -> bool:
    return type(exc).__name__ == "DeliveryUnknown"


def _client_gone() -> "UpstreamError":
    return UpstreamError("客户端已断开，停止读取上游", status=0,
                         kind="client_disconnected")


class _AbortGuard:
    """把上游响应登记到 abort 句柄（客户端断开时用来打断阻塞读）。"""

    __slots__ = ("_abort", "_resp")

    def __init__(self, abort, resp):
        self._abort = abort
        self._resp = resp

    def __enter__(self) -> bool:
        if self._abort is None:
            return True
        try:
            return bool(self._abort.attach(self._resp))
        except Exception:  # noqa: BLE001
            return True

    def __exit__(self, *_exc):
        if self._abort is not None:
            try:
                self._abort.detach()
            except Exception:  # noqa: BLE001
                pass
        return False


def _aborted(abort) -> bool:
    return bool(abort is not None and getattr(abort, "aborted", False))


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------
#: 403 的「无该模型权限」文案（recon §7.1）。命中就是 (账号,模型) 级事实，
#: **不罚账号** —— 换个模型就能用。
_MODEL_DENIED_RE = re.compile(
    r"model_access_denied|无权访问|not available|no permission|not authorized",
    re.IGNORECASE)
#: 402 / 余额耗尽的文案（有些后端 400 带这句，按额度处理更接近事实）
_QUOTA_RE = re.compile(
    r"quota|insufficient|balance|积分不足|额度不足|余额不足|欠费",
    re.IGNORECASE)
#: 400 参数类文案：这些**不该换号**（换号也一样 400）
_BAD_REQUEST_RE = re.compile(
    r"malformed_json|invalid_argument|required headers invalid|"
    r"string_above_max_length|max_tokens|parameters\.type|"
    r"setting 'max_tokens'", re.IGNORECASE)
#: 模型不存在
_MODEL_UNKNOWN_RE = re.compile(
    r"invalid_model|model not found|模型不存在|api not registered|"
    r"unknown model", re.IGNORECASE)


def _retry_after_seconds(headers) -> int:
    """429 的 `guard-retry-after-ms`（**毫秒**）→ 秒，封顶 2h（recon §4.5）。

    实测上游给 1h~14h；照它冷却等于这个号要停一整天。封顶 2 小时
    既尊重了「现在别来」，又能在上游提前恢复时重新用上。
    """
    raw = ""
    try:
        raw = str(headers.get("guard-retry-after-ms") or "").strip()
    except Exception:  # noqa: BLE001
        raw = ""
    seconds = 0
    if raw:
        try:
            seconds = int(float(raw) / 1000.0)
        except (TypeError, ValueError):
            seconds = 0
    if not seconds:
        try:
            seconds = int(float(str(headers.get("Retry-After") or "").strip()))
        except Exception:  # noqa: BLE001
            seconds = 0
    return min(max(seconds, 0), 2 * 3600)


def _classify(status: int, text: str) -> str:
    body = str(text or "")
    if status == 401:
        return "auth"
    if status == 402:
        return "quota_exceeded"
    if status == 403:
        return "model_access_denied" if _MODEL_DENIED_RE.search(body) else "auth"
    if status == 404:
        return "model_unknown"
    if status == 413:
        return "bad_request"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "upstream_error"
    if status == 400:
        if _MODEL_UNKNOWN_RE.search(body):
            return "model_unknown"
        if _BAD_REQUEST_RE.search(body):
            return "bad_request"
        if _QUOTA_RE.search(body):
            return "quota_exceeded"
        return "bad_request"
    return "upstream_business"


def _error_from_payload(status: int, text: str, action: str,
                        headers=None) -> "UpstreamError":
    """错误体 → `UpstreamError`（不抛，由调用方 raise）。"""
    kind = _classify(status, text)
    message = text.strip()[:300]
    code = str(status)
    try:
        if text.strip().startswith("{"):
            data = json.loads(text)
            if isinstance(data, dict):
                error = data.get("error")
                if isinstance(error, dict):
                    message = str(error.get("message") or message)
                    code = str(error.get("code") or error.get("type") or code)
                elif isinstance(error, str):
                    message = error
                else:
                    message = str(data.get("message") or data.get("msg")
                                  or message)
                    code = str(data.get("code") or code)
    except (ValueError, TypeError):
        pass
    retry_after = _retry_after_seconds(headers) if status == 429 else 0
    if status == 429 and not retry_after:
        retry_after = 300      # 无该头时 5min 起（recon §7.3）
    return UpstreamError("%s失败（HTTP %d）：%s" % (action, status, message),
                         status=status, code=code, kind=kind,
                         detail=text[:2000], retry_after=retry_after)


def _http_error(exc: urllib.error.HTTPError, action: str) -> "UpstreamError":
    payload = b""
    try:
        payload = exc.read()
    except Exception:  # noqa: BLE001
        payload = b""
    return _error_from_payload(exc.code, payload.decode("utf-8", "replace"),
                               action, getattr(exc, "headers", None))


def _network_error(exc) -> "UpstreamError":
    return UpstreamError("请求网络失败", status=0, kind="network",
                         detail=str(exc)[:300])


def _json_or_error(resp, action: str) -> dict:
    text = resp.read().decode("utf-8", "replace")
    status = int(getattr(resp, "status", 200) or 200)
    if status >= 400:
        raise _error_from_payload(status, text, action,
                                  getattr(resp, "headers", None))
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise UpstreamError("%s返回非 JSON" % action, status=status,
                            kind="upstream_business",
                            detail=text[:400]) from exc
    return data if isinstance(data, dict) else {"data": data}


# ---------------------------------------------------------------------------
# 网页站信封
# ---------------------------------------------------------------------------
#: 成功码集合（recon §7.2）。
_ENVELOPE_OK_CODES = frozenset({"0", "200"})
#: 登录态失效码
_ENVELOPE_AUTH_CODES = frozenset({"10001", "10006"})
#: 签到缺 desktop 头
ENVELOPE_DESKTOP_REQUIRED = "410105"


def _envelope(data: dict, action: str, *, allow_empty: bool = False) -> dict:
    """网页站响应解信封：**HTTP 200 也可能失败**（recon §7.2）。

    成功判据：`code ∈ {0, 200}` 或 `success !== false`，且不是「GET 空 200」。
    特别注意 `message:"系统繁忙"` 且 `code` 是 `null` 的情况 —— 不能因为
    `Number(null) === 0` 就当成功。
    """
    if not isinstance(data, dict) or not data:
        if allow_empty:
            return {}
        raise UpstreamError("%s返回空响应" % action, status=502,
                            kind="upstream_business")
    code = data.get("code")
    if isinstance(code, bool):
        code = None
    code_text = "" if code is None else str(code).strip()
    if code_text and code_text not in _ENVELOPE_OK_CODES:
        message = str(data.get("message") or data.get("msg")
                      or data.get("msgInfo") or "业务失败")
        if code_text in _ENVELOPE_AUTH_CODES:
            raise UpstreamError("%s失败：登录态已失效（%s）" % (action, message),
                                status=401, code=code_text, kind="auth",
                                detail=json.dumps(data, ensure_ascii=False)[:800])
        if code_text == ENVELOPE_DESKTOP_REQUIRED:
            raise UpstreamError("%s失败：%s（需 desktop 头）" % (action, message),
                                status=403, code=code_text,
                                kind="signature_invalid",
                                detail=json.dumps(data, ensure_ascii=False)[:800])
        raise UpstreamError("%s失败（code %s）：%s" % (action, code_text, message),
                            status=400, code=code_text,
                            kind="upstream_business",
                            detail=json.dumps(data, ensure_ascii=False)[:800])
    if code is None and data.get("success") is False:
        message = str(data.get("message") or "业务失败")
        raise UpstreamError("%s失败：%s" % (action, message), status=400,
                            kind="upstream_business",
                            detail=json.dumps(data, ensure_ascii=False)[:800])
    return data


def _pick(data: dict) -> dict:
    """`result` / `data` / 顶层三者兼容（recon §6.1 注释）。"""
    for key in ("result", "data"):
        value = data.get(key)
        if isinstance(value, dict):
            return value
    return data


# ---------------------------------------------------------------------------
# 网页站 REST
# ---------------------------------------------------------------------------
def _rest(url: str, action: str, *, headers: dict, method: str = "GET",
          body: dict | None = None, timeout: float = DEFAULT_TIMEOUT,
          allow_empty: bool = False) -> dict:
    data = None if body is None else json.dumps(
        body, ensure_ascii=False).encode("utf-8")
    try:
        with _open(url, data, headers, timeout, method) as resp:
            return _envelope(_json_or_error(resp, action), action,
                             allow_empty=allow_empty)
    except UpstreamError:
        raise
    except urllib.error.HTTPError as exc:
        raise _http_error(exc, action) from exc
    except Exception as exc:  # noqa: BLE001
        if _is_delivery_unknown(exc):
            raise UpstreamError("%s交付状态未知" % action, status=0,
                                kind="network", detail=str(exc)[:200]) from exc
        raise _network_error(exc) from exc


def _iso_to_epoch(value) -> int:
    """`expired_at`（ISO 8601）→ epoch 秒；解析失败按 **50 分钟**兜底。

    为什么是 50 分钟而不是 60：token 有效期约 1h，兜底值必须比真值短，
    否则一旦解析失败，本地会认为它还能用，直到上游 401 才发现。
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return int(number / 1000.0) if number > 1e11 else int(number)
    text = str(value or "").strip()
    if text.isdigit():
        return _iso_to_epoch(int(text))
    if text:
        try:
            from datetime import datetime

            return int(datetime.fromisoformat(
                text.replace("Z", "+00:00")).timestamp())
        except (TypeError, ValueError):
            pass
    import time as _t

    return int(_t.time()) + 50 * 60


def fetch_token(cookie: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """`GET {web}/api/dumate/app/token/get` → `{token, expires_at}`。

    成功判据是 **`status==200 && json.result.token`**，不是看 `code`
    （recon §2.3 契约）。回 401 = cookie 已死，**不换域** —— 401 不是
    域健康问题，换域只会多一次白撞。
    """
    data = _rest(endpoints.token_url(), "换取网关 token",
                 headers=endpoints.token_headers(cookie), timeout=timeout)
    result = _pick(data)
    token = str(result.get("token") or "").strip()
    if not token:
        raise UpstreamError("换取网关 token 失败：响应里没有 token",
                            status=502, kind="auth",
                            detail=json.dumps(data, ensure_ascii=False)[:600])
    return {"token": token,
            "expires_at": _iso_to_epoch(result.get("expired_at")
                                        or result.get("expiredAt")),
            "raw": result}


def fetch_user_info(cookie: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """`GET {web}/api/dumate/user/info` → `{uid, name, account_id}`。

    `bceAccountId` 与 cookie 的 `bce-login-accountid` 同值，是
    `X-Dumate-Account-Id` 头的权威来源。
    """
    data = _rest(endpoints.user_info_url(), "账号信息查询",
                 headers=endpoints.base_headers(cookie=cookie), timeout=timeout)
    result = _pick(data)
    return {
        "uid": str(result.get("uid") or result.get("id") or ""),
        "name": str(result.get("nickname") or result.get("name")
                    or result.get("userName") or ""),
        "account_id": str(result.get("bceAccountId")
                          or result.get("bce_account_id") or ""),
        "raw": result,
    }


def fetch_quota(cookie: str, *, csrf: str = "", device_id: str = "",
                timeout: float = DEFAULT_TIMEOUT) -> dict:
    """额度总览（余额 = `totalPoints - usedPoints`，单位积分整数）。

    **字段缺失一律 `None`，绝不回填 0** —— 0 会被下游读成「额度用完」。
    `subscription[].startDate/expireDate` 是 **Unix 秒**。
    """
    try:
        data = _rest(endpoints.quota_url(), "额度查询",
                     headers=endpoints.desktop_headers(cookie=cookie, csrf=csrf,
                                                       device_id=device_id),
                     timeout=timeout)
        result = _pick(data)
    except UpstreamError as exc:
        # 空响应（接口在、内容搬走）走兜底；其它错误照常抛，别把 401/402 吞掉。
        if "空响应" not in str(exc.message):
            raise
        result = {}
    if not isinstance(result, dict) or not result:
        # 走到这里说明额度接口还是空的。**不要再拿签到信息顶替余额**：
        # `loginBonusInfo.totalPoints` 与钱包总额无关（实测 200 vs 真实 8298），
        # 早先那样兜底等于对用户撒谎。如实报「未知」，面板显示 —。
        return {"remain": None, "total": None, "used": None,
                "subscription": [], "expires_at": None,
                "_source": "额度接口空响应（确认 DUMATE_QUOTA_BASE 指向 "
                           "dumate.baidu.com）"}

    def _num(key):
        value = result.get(key)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    total = _num("totalPoints")
    used = _num("usedPoints")
    remain = None if (total is None or used is None) else total - used
    subs = result.get("subscription")
    subscription = []
    for item in subs if isinstance(subs, list) else []:
        if not isinstance(item, dict):
            continue
        subscription.append({
            "total": item.get("totalPoints"),
            "used": item.get("usedPoints"),
            "package_type": str(item.get("packageType") or ""),
            "source": str(item.get("source") or ""),
            "product": str(item.get("product") or ""),
            "status": str(item.get("status") or ""),
            # Unix 秒，原样给（不要自己换算成字符串，前端化不动）
            "start_at": item.get("startDate"),
            "expire_at": item.get("expireDate"),
            "points_expire_at": item.get("pointsExpireDate"),
        })
    throttle = result.get("modelThrottleInfo")
    return {
        "total": total,
        "used": used,
        "remain": remain,
        "unit": "points",
        "is_subscribed": bool(result.get("isSubscribed")),
        "throttled": bool((throttle or {}).get("throttled"))
        if isinstance(throttle, dict) else None,
        "subscription": subscription,
        "incremental": result.get("incremental") or [],
        "raw": result,
    }


def fetch_login_bonus_info(cookie: str, *, csrf: str = "",
                           device_id: str = "",
                           timeout: float = DEFAULT_TIMEOUT) -> dict:
    """签到状态。字段两种大小写都读（上游真实大小写未确认，recon §6.2）。"""
    data = _rest(endpoints.login_bonus_info_url(), "签到状态查询",
                 headers=endpoints.base_headers(cookie=cookie, csrf=csrf),
                 timeout=timeout)
    result = _pick(data)

    def _first(*keys):
        for key in keys:
            if key in result:
                return result[key]
        return None

    days = _first("signInDays", "sign_in_days")
    return {
        "has_issued": bool(_first("hasIssued", "has_issued")),
        "total_points": _first("totalPoints", "total_points"),
        "total_times": _first("totalTimes", "total_times"),
        "sign_in_days": days if isinstance(days, list) else [],
        "month_points": _first("monthPoints", "month_points"),
        "raw": result,
    }


def claim_login_bonus(cookie: str, *, csrf: str = "", device_id: str = "",
                      timeout: float = DEFAULT_TIMEOUT) -> dict:
    """`POST {web}/api/dumate/points/loginBonus`（**无 body**）。

    必须整套 desktop 头，否则 HTTP 200 + `code 410105`。
    """
    headers = endpoints.desktop_headers(cookie=cookie, csrf=csrf,
                                        device_id=device_id)
    # 无 body：不要带 Content-Type（上游按「无 body」判 desktop 形态）
    headers.pop("Content-Type", None)
    data = _rest(endpoints.login_bonus_url(), "每日签到",
                 headers=headers, method="POST", body=None, timeout=timeout)
    return {"ok": True, "raw": _pick(data)}


def fetch_records(cookie: str, start_at: int, end_at: int, *, csrf: str = "",
                  page: int = 1, limit: int = 20,
                  timeout: float = DEFAULT_TIMEOUT) -> dict:
    """消耗流水（`startAt` / `endAt` **Unix 秒且必填**）。"""
    data = _rest(endpoints.records_usage_url(start_at, end_at, page=page,
                                             limit=limit),
                 "消耗流水查询",
                 headers=endpoints.base_headers(cookie=cookie, csrf=csrf),
                 timeout=timeout)
    result = _pick(data)
    rows = result.get("list")
    return {"consumed": result.get("consumedPoints"),
            "total_count": result.get("totalCount"),
            "items": rows if isinstance(rows, list) else [],
            "raw": result}


def fetch_rate_limit(cookie: str, *, csrf: str = "",
                     timeout: float = DEFAULT_TIMEOUT) -> dict:
    """模型降级诊断（只读；**不是**用户级交互窗口，recon §6.4）。"""
    data = _rest(endpoints.rate_limit_url(), "限流诊断",
                 headers=endpoints.base_headers(cookie=cookie, csrf=csrf),
                 timeout=timeout)
    result = _pick(data)
    throttle = result.get("modelThrottleInfo")
    return {"throttled": bool((throttle or {}).get("throttled"))
            if isinstance(throttle, dict) else None, "raw": result}


# ---------------------------------------------------------------------------
# 模型网关
# ---------------------------------------------------------------------------
def fetch_models(token: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """`GET {gw}/gateway/apis/v1/models`（网页 token 可直接拉）。"""
    try:
        with _open(endpoints.models_url(), None,
                   endpoints.models_headers(token), timeout, "GET") as resp:
            return _json_or_error(resp, "模型目录查询")
    except UpstreamError:
        raise
    except urllib.error.HTTPError as exc:
        raise _http_error(exc, "模型目录查询") from exc
    except Exception as exc:  # noqa: BLE001
        raise _network_error(exc) from exc


def fetch_models_all(token: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """`GET {gw}/gateway/apis/v1/models/all` —— 全量清单（按账号裁剪较少）。

    2026-12-23 实测：裸请求回 401（不是 404），说明路由存在。
    `/models` 只回 3 条档位的窄号，靠这条才能把 deepseek / glm 的名字拿全。
    """
    try:
        with _open(endpoints.models_all_url(), None,
                   endpoints.models_headers(token), timeout, "GET") as resp:
            return _json_or_error(resp, "全量模型清单查询")
    except UpstreamError:
        raise
    except urllib.error.HTTPError as exc:
        raise _http_error(exc, "全量模型清单查询") from exc
    except Exception as exc:  # noqa: BLE001
        raise _network_error(exc) from exc


def iter_chat_stream(token: str, *, account_id: str = "", device_id: str = "",
                     session_id: str = "", body: dict,
                     timeout: float = endpoints.STREAM_TIMEOUT,
                     db_account_id: int = 0, abort=None):
    """对话流：上游**就是标准 OpenAI SSE**，这里只做解码与错误分类。

    产出 `protocol.iter_events` 的事件 dict（`kind` / `activity` / `payload`）。
    非 2xx 时上游回的是 **JSON 错误体**（不是 SSE），必须在建连阶段分类，
    否则会把「400 参数错」当成「空流」渲染成空回答。
    """
    from . import protocol

    stream = bool(body.get("stream"))
    url = endpoints.chat_url()
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = endpoints.chat_headers(
        token, account_id=account_id, device_id=device_id,
        session_id=session_id, stream=stream)
    try:
        resp = _open(url, encoded, headers, timeout, "POST",
                     account_id=db_account_id)
    except urllib.error.HTTPError as exc:
        payload = b""
        try:
            payload = exc.read()
        except Exception:  # noqa: BLE001
            payload = b""
        text = payload.decode("utf-8", "replace")
        # 400 的预算越界错误体是**唯一的**上限真值来源 → 顺手自学
        if exc.code == 400:
            cap = catalog.learn_from_error(body.get("model"), text)
            if cap:
                logger.info("DuMate 从 400 错误体学到模型 %s 的输出上限 %s",
                            body.get("model"), cap)
        raise _error_from_payload(exc.code, text, "对话请求",
                                  getattr(exc, "headers", None)) from exc
    except Exception as exc:  # noqa: BLE001
        if _is_delivery_unknown(exc):
            raise UpstreamError("对话请求交付状态未知（请求已发出，连接在收到"
                                "响应前中断）", status=0, kind="network",
                                detail=str(exc)[:200]) from exc
        raise _network_error(exc) from exc

    with resp, _AbortGuard(abort, resp) as attached:
        if not attached:
            raise _client_gone()
        try:
            for event in protocol.iter_events(resp):
                if event.get("error"):
                    # 上游在流里回业务错误：换成带状态的异常，让上层换号/冷却
                    raise _stream_error(event.get("payload") or {},
                                        event.get("raw") or "")
                yield event
        except UpstreamError:
            raise
        except Exception:
            if _aborted(abort):
                raise _client_gone() from None
            raise
    if _aborted(abort):
        raise _client_gone()


def _stream_error(payload: dict, raw: str) -> "UpstreamError":
    error = payload.get("error") if isinstance(payload, dict) else None
    message = ""
    code = ""
    if isinstance(error, dict):
        message = str(error.get("message") or "")
        code = str(error.get("code") or error.get("type") or "")
    elif isinstance(error, str):
        message = error
    if not message and isinstance(payload, dict):
        message = str(payload.get("message") or "")
    status = 0
    for key in ("status", "status_code", "http_status"):
        value = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(value, int) and 400 <= value <= 599:
            status = value
            break
    text = "%s %s" % (code, message)
    kind = _classify(status or 400, text)
    if not status:
        status = 400 if kind in ("bad_request", "model_unknown",
                                 "model_access_denied") else 502
    return UpstreamError("对话失败：%s" % (message or "上游业务错误"),
                         status=status, code=code, kind=kind,
                         detail=raw[:2000])
