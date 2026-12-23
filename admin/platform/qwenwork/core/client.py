"""千问办公 HTTP 客户端（stdlib urllib，与其它平台一致）。

## 三层错误观（recon §9）

上游几乎**恒回 HTTP 200**，真错误藏在信封的 `statusCodeValue` 里。所以：

    HTTP 层   → 状态码错误（401/403/…），走 `_error_from_payload`
    SSE 帧层  → 信封错误，走 `protocol.payload_error`（已在 protocol 里）
    传输层    → 网络失败 / 客户端断开，`kind="network"` / `client_disconnected`

把这三层混在一起，就会出现「额度耗尽被渲染成空回复」这种最难查的故障。

## SSE 为什么要逐行增量解码

按 TCP chunk 直接 `decode("utf-8")` 会把跨块的汉字切成 `�`（Node 侧用
`StringDecoder`、这里用 `codecs.getincrementaldecoder`）。另外**最后一帧常不带
换行**，流结束时必须把残留缓冲冲一遍，否则收尾帧（finish + usage）整条丢失。

## 可打断

`abort` 是 `admin.http_keepalive.AbortHandle`：客户端断开时网关调 `abort()`，
`shutdown` 上游 socket → 阻塞的 `read()` 立刻返回，账号才能在下一秒被释放。
"""
from __future__ import annotations

import codecs
import json
import logging
import re
import urllib.error
import urllib.request
import uuid

from . import cosy, endpoints, protocol

logger = logging.getLogger("admin.platform.qwenwork.client")

#: 普通请求超时
DEFAULT_TIMEOUT = 30.0
#: 对话流超时（**帧间隔上限**，不是总时长）：思考静默期不能掐
STREAM_TIMEOUT = 600.0
#: 每片读多少字节（增量解码的窗口）
READ_SIZE = 8192

#: 哪些 kind 要上报哨兵。判据是「这个账号/这个平台还能不能用」：
#: 输错模型名（model_unknown）与排队（queued）不该进 —— 那是调用方/容量问题。
SENTINEL_KINDS = frozenset({
    "auth", "quota_exceeded", "signature_invalid",
    "upstream_business", "network",
})

#: 长连接池里的平台名（开关 `ADMIN_URLLIB_KEEPALIVE_QWENWORK` / 总开关）
KEEPALIVE_PLATFORM = "qwenwork"


class UpstreamError(Exception):
    """上游错误。`kind` 决定上层是冷却、禁用还是换号。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "",
                 kind: str = "http_error", detail: str = "",
                 retry_after: int = 0):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.kind = kind
        self.detail = detail
        #: 上游要求的等待秒数（限流），`shared.upstream_error_response` 会转成
        #: `Retry-After` 头
        self.retry_after = retry_after

    def retryable(self) -> bool:
        """这个错误值不值得换号再试（recon §10 的 `retryable`）。

        * 请求本身构造错（400 / 缺 business 的 503）：换号一样错 → 不试
        * 400/404/413/422 这类确定性错误：不试
        * 402 额度耗尽 / 401 凭证 / 429 限流 / 排队：试
        * 403 只有「模型对本账号不可用」才试 —— 它是间歇性的
        * 5xx / 网络（status=0）：试
        """
        if self.kind == "bad_request":
            return False
        if self.kind in ("queued", "quota_exceeded", "auth"):
            return True
        if self.status in (401, 402, 429):
            return True
        if self.status == 403:
            text = ("%s %s" % (self.message, self.detail)).lower()
            return any(mark in text for mark in (
                "not available for this user", "无权限", "无权访问"))
        return self.status >= 500 or self.status == 0

    def to_dict(self) -> dict:
        return {"message": self.message, "status": self.status,
                "code": self.code, "kind": self.kind,
                "detail": self.detail[:400]}


def note_sentinel(account_id: int, kind: str, *, code: str = "", status: int = 0,
                  detail: str = "", model: str = "") -> None:
    """向风控哨兵上报一条信号。**绝不抛异常** —— 哨兵坏了不能反过来影响转发。"""
    if str(kind or "") not in SENTINEL_KINDS:
        return
    try:
        from admin import sentinel

        sentinel.note_failure("qwenwork", int(account_id or 0), kind,
                              code=str(code or ""), status=int(status or 0),
                              detail=str(detail or "")[:200], model=str(model or ""))
    except Exception:  # noqa: BLE001 - 哨兵绝不阻断转发
        logger.debug("千问办公哨兵上报失败 kind=%s", kind, exc_info=True)


# ---------------------------------------------------------------------------
# 传输层
# ---------------------------------------------------------------------------
_OPENER = None


def _upstream_opener():
    """进程内复用的 opener：共享 TLS 上下文 + 建连短超时。

    `upstream_http.build_opener(True)` 不装 `ProxyHandler({})`，urllib 仍会读
    环境变量代理 —— 与裸 `urlopen` 的代理语义一致。
    """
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
    """发请求。`account_id` 非 0 且开关打开时走按账号长连接池。"""
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in headers.items():
        req.add_header(str(key), str(value))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if account_id:
        try:
            from admin import http_keepalive
        except Exception:  # noqa: BLE001
            http_keepalive = None
        if http_keepalive is not None and http_keepalive.enabled(KEEPALIVE_PLATFORM):
            resp = http_keepalive.open_request(
                KEEPALIVE_PLATFORM, req, timeout=timeout, account=int(account_id),
                proxy=None, trust_env=True)
            if resp is not None:
                return resp
    return _upstream_opener().open(req, timeout=timeout)


class _AbortGuard:
    """把上游响应登记到 abort 句柄。

    退出时先 detach（**早于** `with resp` 的 close/归还连接池），保证消费端的
    abort 不会打到别的请求复用的连接上。
    """

    __slots__ = ("_abort", "_resp")

    def __init__(self, abort, resp):
        self._abort = abort
        self._resp = resp

    def __enter__(self) -> bool:
        if self._abort is None:
            return True
        return bool(self._abort.attach(self._resp))

    def __exit__(self, *_exc):
        if self._abort is not None:
            self._abort.detach()
        return False


def _aborted(abort) -> bool:
    return bool(abort is not None and getattr(abort, "aborted", False))


def _client_gone() -> "UpstreamError":
    return UpstreamError("客户端已断开，停止读取上游", status=0,
                         kind="client_disconnected")


def _read_body(exc: urllib.error.HTTPError) -> bytes:
    try:
        return exc.read()
    except Exception:  # noqa: BLE001
        return b""


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------
#: 业务码 / 文案 → kind。`101` 与 `Signature invalid` 是**网关实现**的问题，
#: 一出现就是全平台不可用，归到 `auth` 会误导人去重新登录。
_CODE_KINDS = {
    "101": "signature_invalid",
    "signature invalid": "signature_invalid",
    "10605": "queued",
    "login expired": "auth",
    "invalid_refresh_token": "auth",
    "invalid_grant": "auth",
}

#: 「刷新被明确判死」的文案：access 未过期仍可用，但**不要再撞刷新端点**
RETIRED_MARKS = ("invalid_refresh_token", "invalid_grant", "令牌未激活",
                 "缺少用户id", "refresh token invalid")


def _classify(status: int, code: str, message: str) -> str:
    lowered = ("%s %s" % (code, message)).lower()
    for marker, kind in _CODE_KINDS.items():
        if marker in lowered:
            return kind
    if status in (401, 403):
        return "auth"
    if status == 402:
        return "quota_exceeded"
    if status == 404:
        return "model_unknown"
    if status == 429:
        return "queued"
    if status >= 500:
        return "upstream_business"
    return "upstream_business"


def _error_from_payload(status: int, text: str, action: str,
                        account_id: int = 0) -> "UpstreamError":
    """已读出的错误体 → `UpstreamError`（不抛，由调用方 raise）。"""
    try:
        data = json.loads(text) if text.strip().startswith("{") else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if isinstance(data.get("error"), dict):
        data = dict(data["error"])
    code = str(data.get("code") or data.get("errorCode") or status)
    message = str(data.get("message") or data.get("errorMessage") or text[:200])
    kind = _classify(status, code, message)
    note_sentinel(account_id, kind, code=code, status=status, detail=text)
    return UpstreamError("%s失败（HTTP %d）：%s" % (action, status, message[:160]),
                         status=status, code=code, kind=kind, detail=text)


def request_json(url: str, *, action: str, method: str = "GET",
                 body: dict | None = None, headers: dict | None = None,
                 timeout: float = DEFAULT_TIMEOUT, account_id: int = 0) -> dict:
    """普通 JSON 请求（Bearer / 无签名一族）。"""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    try:
        with _open(url, data, headers or {}, timeout, method) as resp:
            text = resp.read().decode("utf-8", "replace")
            status = int(getattr(resp, "status", 200) or 200)
    except UpstreamError:
        raise
    except urllib.error.HTTPError as exc:
        raise _error_from_payload(exc.code, _read_body(exc).decode("utf-8", "replace"),
                                  action, account_id) from exc
    except Exception as exc:  # noqa: BLE001
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("%s网络失败" % action, status=0, kind="network",
                            detail=str(exc)[:200]) from exc
    if status >= 400:
        raise _error_from_payload(status, text, action, account_id)
    if not text.strip():
        return {}
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise UpstreamError("%s返回非 JSON" % action, status=status,
                            detail=text[:200]) from exc
    return parsed if isinstance(parsed, dict) else {"data": parsed}


# ---------------------------------------------------------------------------
# 认证：device flow
# ---------------------------------------------------------------------------
def device_poll(nonce: str, verifier: str) -> dict | None:
    """轮询一次取票。

    返回 None 表示**还没授权**（pending = 404，等价 202），不是错误。
    """
    url = endpoints.device_poll_url(nonce, verifier)
    try:
        with _open(url, None, endpoints.headers_device(), DEFAULT_TIMEOUT, "GET") as resp:
            status = int(getattr(resp, "status", 200) or 200)
            text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code in (202, 404):
            return None
        raise _error_from_payload(exc.code, _read_body(exc).decode("utf-8", "replace"),
                                  "设备授权轮询") from exc
    except Exception as exc:  # noqa: BLE001
        raise UpstreamError("设备授权轮询网络失败", status=0, kind="network",
                            detail=str(exc)[:200]) from exc
    if status in (202, 404):
        return None
    if status != 200:
        raise UpstreamError("设备授权轮询异常（HTTP %d）" % status, status=status,
                            kind="upstream_business")

    payload = {}
    if text.strip():
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise UpstreamError("设备授权响应非 JSON", status=0,
                                kind="bad_response", detail=text[:200]) from exc
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    # 字段名两种都认：`token` 与 `device_token` 择一出现
    token = str(data.get("token") or data.get("device_token") or "").strip()
    if not token:
        raise UpstreamError("设备授权响应缺少 token", status=0, kind="bad_response",
                            detail=json.dumps(data, ensure_ascii=False)[:300])
    refresh = str(data.get("refresh_token") or "").strip()
    if not refresh:
        # 没有 RT 的号后续无法续期（24h 规则下必然报废）→ 直接判失败，
        # 不要让它以「已导入」的姿态进池子。
        raise UpstreamError(
            "设备授权响应缺少 refresh_token：这个号过期后无法续期，请重新授权",
            status=0, kind="bad_response",
            detail=json.dumps(data, ensure_ascii=False)[:300])
    # nonce 只有**回显时**才比对：缺字段硬判不等会把正常登录报成失败。
    echoed_nonce = str(data.get("nonce") or "").strip()
    if echoed_nonce and echoed_nonce != str(nonce):
        raise UpstreamError("设备授权响应 nonce 不匹配（可能串了授权会话）",
                            status=0, kind="bad_response",
                            detail="echoed=%s" % echoed_nonce[:40])
    return {
        "token": token,
        "refresh_token": refresh,
        "expires_at": data.get("expires_at"),
        "refresh_token_expires_at": data.get("refresh_token_expires_at"),
        "code_challenge": str(data.get("code_challenge") or ""),
        "nonce": echoed_nonce,
    }


def refresh_device_token(refresh_token: str) -> dict:
    """刷新 access token。

    RT 是**轮换**的：每次都回新 RT，调用方必须落盘（不落盘下一次就刷不动）。
    旧 RT 不会立即作废（实测同一 RT 并发 3 次均 200），但不能当保证。
    """
    payload = request_json(
        endpoints.refresh_url(), action="令牌续期", method="POST",
        body={"refresh_token": refresh_token,
              "target": endpoints.REFRESH_TARGET},
        headers=endpoints.headers_refresh())
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    token = str(data.get("token") or data.get("device_token") or "").strip()
    if not token:
        raise UpstreamError("令牌续期响应缺少 token", status=0,
                            kind="bad_response",
                            detail=json.dumps(data, ensure_ascii=False)[:300])
    return {
        "token": token,
        "refresh_token": str(data.get("refresh_token") or "").strip(),
        "expires_at": data.get("expires_at"),
        "refresh_token_expires_at": data.get("refresh_token_expires_at"),
    }


def fetch_account_context(token: str, *, account_id: int = 0) -> dict:
    """用户/套餐/额度权威值。`data.user.id` 就是 COSY 身份 JSON 里的 uid。"""
    return request_json(endpoints.account_context_url(),
                        action="账号信息查询",
                        headers=endpoints.headers_bearer(token),
                        account_id=account_id)


def ping(token: str, *, account_id: int = 0) -> dict:
    """探活：返回纯文本 `pong`，**不消耗额度**。

    用途是区分两种 402：凭证被整体拒（探活 401/403）与额度耗尽
    （对话 402 但探活仍 200）。
    """
    try:
        with _open(endpoints.ping_url(), None,
                   endpoints.headers_bearer(token, accept="*/*"),
                   DEFAULT_TIMEOUT, "GET") as resp:
            text = resp.read().decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as exc:
        err = _error_from_payload(exc.code, _read_body(exc).decode("utf-8", "replace"),
                                  "探活", account_id)
        return {"ok": False, "text": "", "status": err.status, "kind": err.kind,
                "message": err.message}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "text": "", "status": 0, "kind": "network",
                "message": str(exc)[:200]}
    return {"ok": "pong" in text.lower(), "text": text, "status": 200, "kind": ""}


# ---------------------------------------------------------------------------
# 模型目录
# ---------------------------------------------------------------------------
def _model_tiers(item: dict) -> list[dict]:
    """`context_config` → 升序档位表（200K/400K/1M 三档实测）。"""
    config = item.get("context_config")
    tiers: list[dict] = []
    if isinstance(config, dict):
        for name, conf in config.items():
            if not isinstance(conf, dict):
                continue
            tokens = int(conf.get("token_count") or conf.get("tokens") or 0)
            if tokens > 0:
                tiers.append({"tier": str(name), "tokens": tokens})
    elif isinstance(config, list):
        for conf in config:
            if not isinstance(conf, dict):
                continue
            tokens = int(conf.get("token_count") or conf.get("tokens") or 0)
            if tokens > 0:
                tiers.append({"tier": str(conf.get("name") or conf.get("tier") or ""),
                              "tokens": tokens})
    tiers.sort(key=lambda row: row["tokens"])
    return tiers


def normalize_model(item: dict) -> dict | None:
    """目录单条 → 网关内部模型形状。

    `tool_call` / `support_tool` 上游常不返 → 记 `None`（未知），
    **不要编 false**：编了会让「未知能力」被当成「不支持工具」。
    """
    if not isinstance(item, dict):
        return None
    key = str(item.get("key") or item.get("model_key") or item.get("name") or "").strip()
    if not key:
        return None
    if key.lower() in protocol.BLOCKED_MODEL_KEYS:
        return None
    tiers = _model_tiers(item)
    context_window = tiers[-1]["tokens"] if tiers else int(
        item.get("max_input_tokens") or 0)
    tool_flag = item.get("tool_call")
    if tool_flag is None:
        tool_flag = item.get("support_tool")
    provider = str(item.get("provider") or item.get("provider_key") or "")
    try:
        rate = float(item.get("price_factor") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    try:
        rate_original = float(item.get("original_price_factor") or 0)
    except (TypeError, ValueError):
        rate_original = 0.0
    try:
        max_output = int(item.get("max_output_tokens") or 0)
    except (TypeError, ValueError):
        max_output = 0
    return {
        "key": key,
        "display_name": str(item.get("display_name") or item.get("displayName")
                            or item.get("name") or key),
        "rate": rate,
        "rate_original": rate_original,
        "context_window": context_window,
        "context_tiers": tiers,
        "multimodal": bool(item.get("is_vl")),
        "enabled": item.get("enable") is not False,
        "provider": provider,
        "protocol": protocol.PROTOCOL_BY_PROVIDER.get(provider.lower(), "chat"),
        "max_output_tokens": max_output,
        "reasoning": bool(item.get("is_reasoning") or item.get("reasoning")),
        "tool_call": None if tool_flag is None else bool(tool_flag),
        "is_free": key == protocol.FREE_MODEL_KEY,
    }


def normalize_catalog(payload: dict) -> list[dict]:
    """响应外壳 → 模型列表。

    外壳是 `{ "qwork": [...] }` **或** `{ "list": [...] }`（两种都要认），
    偶发还会套一层 `data`。
    """
    root = payload if isinstance(payload, dict) else {}
    if isinstance(root.get("data"), dict):
        root = dict(root["data"])
    rows = None
    for name in ("qwork", "list", "models", "items"):
        if isinstance(root.get(name), list):
            rows = root[name]
            break
    if rows is None:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in rows:
        model = normalize_model(item)
        if model is None or model["key"] in seen:
            continue
        seen.add(model["key"])
        out.append(model)
    return out


def fetch_model_catalog(token: str, *, uid: str, machine_id: str = "",
                        account_id: int = 0) -> dict:
    """模型目录（COSY 签名，**空 body 参与签名**）。

    签名路径必须用它自己的 `MODEL_LIST_SIG_PATH`：复用对话路径会得到
    `Signature invalid`，而客户端会**静默回落静态表** —— 看起来一切正常，
    实际上模型表从来没来自上游。
    """
    payload = request_json(endpoints.model_list_url(), action="模型目录查询",
                           headers=cosy.model_headers(uid=uid, token=token,
                                                      machine_id=machine_id),
                           account_id=account_id)
    return {"models": normalize_catalog(payload), "raw": payload}


# ---------------------------------------------------------------------------
# 积分钱包
# ---------------------------------------------------------------------------
def fetch_wallets(token: str, *, account_id: int = 0) -> dict:
    """积分三池（**站点域**，`/user/wallets`）。

    网关域上也有 `/user/wallets` 但那是另一套 404/401 —— 两台主机不可互换。
    """
    payload = request_json(endpoints.wallets_url(), action="积分查询",
                           headers=endpoints.headers_bearer(token),
                           account_id=account_id)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    return data if isinstance(data, dict) else {}


def redeem_code(token: str, code: str, *, account_id: int = 0) -> dict:
    """兑换码（`POST /api/v1/adapter/user/redeem`）。

    2026-12-23 实测这条**是活的**：空码回
    `400 {"code":"bad-request","msg":"Key: 'redeemRequest.Code' … required"}`
    —— 路由存在、字段名叫 `code`。同期的「每日免费积分」相反：

        POST /api/v1/adapter/user/daily-credit-notice/claim → 404 page not found

    所以千问办公**没有签到**，能赚积分的入口只有兑换码（手动）。客户端里也
    搜不到任务/领奖类 user 端点，所谓「成长任务」是服务端下发的 H5 卡片
    （`creditsGrowthCard`），网关侧遥控不了。
    """
    code = str(code or "").strip()
    if not code:
        raise UpstreamError("兑换码不能为空", status=400, kind="bad_request")
    payload = request_json(endpoints.GATEWAY + endpoints.REDEEM_PATH, action="兑换码",
                           method="POST", body={"code": code},
                           headers=endpoints.headers_bearer(token),
                           account_id=account_id)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    return data if isinstance(data, dict) else {}


def claim_daily_credit(token: str, *, account_id: int = 0) -> dict:
    """每日免费积分领取（`POST /api/v1/adapter/user/daily-credit-notice/claim`）。

    **不要带 body**：上游 `claim accepts no query or request body`，带了会被拒。
    2026-12-23 实测 prod 网关是 `404 page not found` —— 调用方据此把账号标成
    `claim.unsupported` 并停止重试（见 `QwenworkAccountOps.claim_daily`）。
    """
    payload = request_json(endpoints.GATEWAY + endpoints.DAILY_CLAIM_PATH,
                           action="每日积分领取", method="POST",
                           headers=endpoints.headers_bearer(token),
                           account_id=account_id)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return {"credits": None, "message": ""}
    credits = data.get("credits") or data.get("credit") or data.get("amount")
    return {"credits": credits if isinstance(credits, (int, float)) else None,
            "message": str(data.get("message") or data.get("msg") or ""),
            "raw": data}


# ---------------------------------------------------------------------------
# 对话流
# ---------------------------------------------------------------------------
def _read_lines(resp, abort=None):
    """响应体 → 文本行（增量 UTF-8 解码，**可被 abort 打断**）。"""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    buffer = ""
    while True:
        if _aborted(abort):
            raise _client_gone()
        try:
            chunk = resp.read(READ_SIZE)
        except Exception:
            if _aborted(abort):
                raise _client_gone() from None
            raise
        if not chunk:
            break
        buffer += decoder.decode(chunk)
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            yield line
    buffer += decoder.decode(b"", final=True)
    if buffer:
        # 最后一帧常不带换行：不冲这一下，收尾帧（finish + usage）整条丢掉
        yield buffer


def iter_chat_stream(token: str, *, uid: str, machine_id: str, body: dict,
                     timeout: float = STREAM_TIMEOUT, account_id: int = 0,
                     abort=None, model: str = ""):
    """对话流：请求体编码 + COSY 签名 → 内层 OpenAI chunk。

    顺序不能反：**先 `encode_body` 再签名**（签名覆盖编码后的串）。
    """
    url = endpoints.chat_url()
    encoded = cosy.encode_body(json.dumps(body, ensure_ascii=False).encode("utf-8"))
    headers = cosy.build_auth_headers(url, uid=uid, token=token,
                                      machine_id=machine_id, body=encoded)
    try:
        resp = _open(url, encoded, headers, timeout, "POST", account_id=account_id)
    except urllib.error.HTTPError as exc:
        text = _read_body(exc).decode("utf-8", "replace")
        err = _error_from_payload(exc.code, text, "对话请求", account_id)
        if err.status == 400 and "invalid agent chat json body" in text.lower():
            # 最常见的一条：`Encode=1` 漏编码（重写 HTTP 层时最容易丢）
            raise UpstreamError(
                "请求体被上游拒绝（400 Invalid agent chat JSON body）："
                "检查是否漏了 Encode=1 的自定义 base64", status=400,
                code=err.code, kind="bad_request", detail=text[:400]) from exc
        raise err from exc
    except Exception as exc:  # noqa: BLE001
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("对话请求网络失败", status=0, kind="network",
                            detail=str(exc)[:200]) from exc

    with resp, _AbortGuard(abort, resp) as attached:
        if not attached:
            raise _client_gone()
        try:
            for inner in protocol.inner_chunks(_read_lines(resp, abort)):
                yield inner
        except UpstreamError as exc:
            note_sentinel(account_id, exc.kind, code=exc.code, status=exc.status,
                          detail=exc.detail, model=model)
            raise
        except Exception:
            # 消费端 abort 打断了阻塞读（socket 被 shutdown）：按客户端断开收尾
            if _aborted(abort):
                raise _client_gone() from None
            raise
        if _aborted(abort):
            raise _client_gone()


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def new_request_id() -> str:
    return str(uuid.uuid4())


_JWT_SPLIT = re.compile(r"\.")


def jwt_expiry(token: str) -> int:
    """从 access token（JWT）里读 `exp`（秒）。

    recon §3.4：`expires_at` 不可靠时**以 JWT 的 exp 为准**。取不到返回 0
    （令牌不是 JWT，就交给 `expires_at` 字段）。
    """
    text = str(token or "")
    parts = _JWT_SPLIT.split(text)
    if len(parts) < 2:
        return 0
    segment = parts[1]
    padding_needed = (-len(segment)) % 4
    try:
        import base64

        raw = base64.urlsafe_b64decode(segment + "=" * padding_needed)
        payload = json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - 不是 JWT 就当没有
        return 0
    if not isinstance(payload, dict):
        return 0
    try:
        return int(payload.get("exp") or 0)
    except (TypeError, ValueError):
        return 0
