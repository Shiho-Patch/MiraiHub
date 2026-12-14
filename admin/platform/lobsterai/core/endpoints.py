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
"""
from __future__ import annotations

import os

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
    """客户端 UA。**必须伪装**：默认 `Python-urllib` 会被上游当脚本流量。"""
    return "LobsterAI/%s (Windows NT 10.0; Win64; x64)" % client_version()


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


def auth_headers(token: str, *, accept: str = "application/json") -> dict:
    """统一鉴权头。

    `Authorization: Bearer <accessToken>`（JWT，不是 `sk-…`）。
    别加 `x-api-key`：这个上游只认 Bearer，多发的头会被风控当异常客户端。
    """
    return {
        "Authorization": "Bearer " + str(token or ""),
        "Accept": accept,
        "Content-Type": "application/json",
        "User-Agent": user_agent(),
    }


def stream_headers(token: str) -> dict:
    headers = auth_headers(token, accept="text/event-stream")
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
