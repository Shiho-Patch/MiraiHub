"""LobsterAI 端点表（拆包 + 实测，2026-12-14）。

## 一个后端，两条链路

LobsterAI 是有道「龙虾」助手（DSH 二开，Electron 2026.12.11）。它的上游只有
**一个主机**，但分成「账号面」与「模型面」两段路径：

| 用途 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| **模型直连** | `POST /api/proxy/v1/chat/completions` | `Bearer <accessToken>` | OpenAI 格式，**恒定 SSE**（`stream:false` 也回 `text/event-stream`） |
| 模型目录 | `GET /api/models/available` | 同上 | 需 query 的 `uuid/userId/version` |
| 价格与能力 | `GET /api/models/pricing-catalog` | 同上 | 含 `contextWindow` / `costMultiplier` / 价格 |
| 余额（积分） | `GET /api/user/profile-summary` | 同上 | `totalCreditsRemaining`，`creditsPerYuan=100` |
| 换票 | `POST /api/auth/exchange` | 无（用一次性 `authCode`） | 登录回调时用 |
| 续期 | `POST /api/auth/refresh` | `{refreshToken}` | accessToken 有效期约 30 天 |

> `/api/proxy/v1/models` **不存在**（404）—— 模型目录只能走 `/api/models/available`。
> 这是最容易走错的一处：照着 OpenAI 习惯去拼 `/api/proxy/v1/models` 会一直 404。

## 主机怎么来的（不是猜的）

`app.asar` 的 `dist-electron/main.js`：

    hr = () => vv() ? "https://lobsterai-server.inner.youdao.com"
                    : "https://lobsterai-server.youdao.com"
    // 可用 LOBSTER_SERVER_BASE_URL 覆盖（仅 development 且非打包时生效）
    ...
    function hR(r) {                    // provider = lobsterai-server
      const n = `${t}/api/proxy/v1`;    // ← 模型 baseURL
      return { providerConfig: { apiKey: e.accessToken, baseUrl: n, ... } };
    }

## 为什么所有请求都要带客户端身份头

有道侧按 `User-Agent` + `version` + `uuid` 做设备归因与风控分桶。缺 `version`
不影响对话，但 `/api/models/available` 会少返回模型、账号面板口径会漂。

## 官方客户端真正发出去的头（2026-12-15 从客户端反查，不是猜的）

真实请求由 `app.asar` 里的 `OpenClawTokenProxy`（`dist-electron/main.js`）
用 `net.fetch` 发出，头是这样拼的（`zJt()`）：

    Authorization: Bearer <accessToken>
    Content-Type: application/json
    Accept: text/event-stream
    X-LobsterAI-Client-Capabilities: virtual-models-v1,kimi-k3-agentic-v1,
        thinking-level-control-v1,upstream-error-details-v1,
        context-window-selection-v1
    X-LobsterAI-Client-Version: 2026.12.11
    traceparent: 00-<32hex traceId>-<16hex spanId>-01
    x-lobster-session-id: <会话>
    x-lobster-turn-id: <traceId>
    x-lobster-user-message: <percent-encoded 用户首问，前 200 字>
    x-lobster-model-preset: <虚拟模型预设，可选>

`User-Agent` 是 **Electron 默认 UA**（`app.userAgentFallback`，客户端没有覆盖），
不是 `LobsterAI/x (Windows NT …)` 这种自制串：

    Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko)
    lobsterai/2026.12.11 Chrome/150.0.7871.250 Electron/43.5.0 Safari/537.36

（模板出自 `LobsterAI.exe` 里的
`Mozilla/5.0 (%s) AppleWebKit/537.36 (KHTML, like Gecko) %s Chrome/%s Electron/%s
Safari/537.36`，`%s/%s` = 包名/版本 = `lobsterai/2026.12.11`。）

对话请求**不带 query**（`uuid/userId/version` 只挂在 `/api/models/*` 与
`/api/user/*` 上）；带上反而是「非客户端」的标记。
"""
from __future__ import annotations

import os
import secrets
import urllib.parse

PLATFORM = "lobsterai"

#: 生产主机（`testMode` 打开时客户端会切到 `.inner.` 域名，网关不支持切区）
SERVER_BASE = "https://lobsterai-server.youdao.com"
#: 模型直连前缀（OpenAI 兼容）
PROXY_PREFIX = "/api/proxy/v1"

#: 客户端默认版本。`2026.12.11` 是本次实测的构建号；会被本机客户端的
#: `lod/` 版本或环境变量 `LOBSTERAI_CLIENT_VERSION` 覆盖。
DEFAULT_CLIENT_VERSION = "2026.12.11"
#: 来源归因参数（客户端默认走百度分发）
DEFAULT_KEYFROM = "baidu"

#: 客户端 Chromium 构建号（`LobsterAI.exe` 内 `Chrome/… Electron/…` 字面量）
CHROME_VERSION = "150.0.7871.250"
ELECTRON_VERSION = "43.5.0"

#: `X-LobsterAI-Client-Capabilities` 的取值，客户端按构建写死（`JXe`）
CLIENT_CAPABILITIES = ",".join((
    "virtual-models-v1",
    "kimi-k3-agentic-v1",
    "thinking-level-control-v1",
    "upstream-error-details-v1",
    "context-window-selection-v1",
))

#: 请求体里的客户端选项信封（`applyLobsterAIRequestOptions`，v1）
REQUEST_OPTIONS_FIELD = "lobsterai_options"
REQUEST_OPTIONS_VERSION = 1
#: 客户端认的思考档位（`zDt`）
THINKING_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")


def client_version() -> str:
    """客户端版本：环境变量 > 本机 Electron 包的 version > 默认值。"""
    override = os.environ.get("LOBSTERAI_CLIENT_VERSION", "").strip()
    if override:
        return override
    try:
        from admin.platform.lobsterai.core import paths

        value = paths.client_version()
        if value:
            return value
    except Exception:  # noqa: BLE001 - 版本只影响头，读不到就用默认
        pass
    return DEFAULT_CLIENT_VERSION


def user_agent() -> str:
    """客户端 UA —— **Electron 默认串，一个字都不能改**。

    早期版本发的是 `LobsterAI/2026.12.11 (Windows NT 10.0; Win64; x64)`：那是
    自己编的，官方客户端从来不发这种串（真实串是 Chromium UA 里嵌
    `lobsterai/<version>`）。上游只要看 UA 是不是 Chromium 形态，一眼就能分出
    「客户端」和「脚本」—— 这是最廉价的一条风控特征。
    """
    return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) lobsterai/%s Chrome/%s Electron/%s Safari/537.36"
            % (client_version(), CHROME_VERSION, ELECTRON_VERSION))


def new_trace() -> tuple[str, str]:
    """一次模型调用一组 `(traceId, spanId)`：32 hex / 16 hex。"""
    return secrets.token_hex(16), secrets.token_hex(8)


def traceparent(trace_id: str, span_id: str) -> str:
    """W3C traceparent，版本位与 flag 位固定 `00` / `01`（同 `BWt`）。"""
    return "00-%s-%s-01" % (trace_id, span_id)


def session_id_of(identity: dict) -> str:
    """`x-lobster-session-id`：客户端用「dsh:<dshSessionId>」，这里用设备号派生。

    只要**同一个号每次都稳定**即可（它代表一条会话亲和链），不要每次随机 ——
    每次随机会让上游看到「一台设备开出无数条会话」。
    """
    base = str(identity.get("installation_uuid") or "").strip()
    if not base:
        return ""
    return ("dsh:%s" % base)[:128]


# ---------------------------------------------------------------------------
# 模型面（/api/proxy/v1）
# ---------------------------------------------------------------------------
CHAT_PATH = "/chat/completions"
#: 上游没有 Anthropic / Responses 入口，这两个协议由网关侧翻译
MESSAGES_PATH = ""      # 空 = 必须走本地转换
RESPONSES_PATH = ""     # 同上


def proxy_url(path: str) -> str:
    return SERVER_BASE.rstrip("/") + PROXY_PREFIX + path


# ---------------------------------------------------------------------------
# 账号面（/api/*）
# ---------------------------------------------------------------------------
MODELS_PATH = "/api/models/available"
PRICING_PATH = "/api/models/pricing-catalog"
PROFILE_PATH = "/api/user/profile-summary"
EXCHANGE_PATH = "/api/auth/exchange"
REFRESH_PATH = "/api/auth/refresh"

#: 价格目录里 1 元 = 多少积分（实测 100）
CREDITS_PER_YUAN = 100


def server_url(path: str) -> str:
    return SERVER_BASE.rstrip("/") + path


def query_of(data: dict) -> dict:
    """模型/余额这类只读接口需要的设备身份参数。

    缺 `userId` 时上游按匿名返回（模型列表会只剩 `free` 档），所以四个参数
    要么全带、要么这条账号就是「半残」——`scan` 阶段已经从本机 kv 表取齐。
    """
    return {
        "firstKeyfrom": str(data.get("first_keyfrom") or DEFAULT_KEYFROM),
        "latestKeyfrom": str(data.get("latest_keyfrom") or DEFAULT_KEYFROM),
        "uuid": str(data.get("installation_uuid") or ""),
        "userId": str(data.get("user_id") or ""),
        "version": str(data.get("version") or client_version()),
    }


def client_headers(token: str, *, accept: str = "application/json",
                   trace_id: str = "", span_id: str = "",
                   session_id: str = "", user_message: str = "",
                   model_preset: str = "") -> dict:
    """官方客户端在用的那一套头。

    `Authorization` 只认 Bearer（JWT，不是 `sk-…`），**别加 `x-api-key`**。

    三个 `X-LobsterAI-*` / `x-lobster-*` 家族缺一个都不报错，但它们是客户端
    身份的一部分：真实客户端每次调用都带，反向代理一般一个都不带 —— 这就是
    「被识别成第三方转接」的主要依据之一。
    """
    headers = {
        "Authorization": "Bearer " + str(token or ""),
        "Accept": accept,
        "Content-Type": "application/json",
        "User-Agent": user_agent(),
        "X-LobsterAI-Client-Capabilities": CLIENT_CAPABILITIES,
        "X-LobsterAI-Client-Version": client_version(),
    }
    if trace_id and span_id:
        headers["traceparent"] = traceparent(trace_id, span_id)
    if session_id:
        headers["x-lobster-session-id"] = session_id
    if trace_id:
        headers["x-lobster-turn-id"] = trace_id
    if user_message:
        headers["x-lobster-user-message"] = urllib.parse.quote(
            str(user_message)[:200], safe="")
    if model_preset:
        headers["x-lobster-model-preset"] = model_preset
    return headers


def auth_headers(token: str, *, accept: str = "application/json") -> dict:
    """账号面（`/api/models/*`、`/api/user/*`）的鉴权头。"""
    return client_headers(token, accept=accept)


def stream_headers(token: str, *, trace_id: str = "", span_id: str = "",
                   session_id: str = "", user_message: str = "",
                   model_preset: str = "") -> dict:
    """模型面（`/api/proxy/v1/chat/completions`）的头：多一条 trace 链。"""
    headers = client_headers(token, accept="text/event-stream",
                             trace_id=trace_id, span_id=span_id,
                             session_id=session_id, user_message=user_message,
                             model_preset=model_preset)
    headers["Accept"] = "text/event-stream"
    return headers


#: 兼容 scaffold 生成的代码（区域只有一个）
REGIONS = {"": {"label": "LobsterAI",
                "base_url": SERVER_BASE + PROXY_PREFIX}}
REALM_IDS = {"": "lobsterai"}


def base_of(realm: str) -> str:
    return (REGIONS.get(realm or "") or REGIONS[""])["base_url"]


def llm_headers(token: str, *, anthropic: bool = False) -> dict:  # noqa: ARG001
    """兼容旧签名（scaffold 模板用 `llm_headers`）。"""
    return auth_headers(token)


def llm_url(path: str) -> str:
    return proxy_url(path)


def account_url(path: str) -> str:
    return server_url(path)


def account_headers(access_token: str) -> dict:
    return auth_headers(access_token)
