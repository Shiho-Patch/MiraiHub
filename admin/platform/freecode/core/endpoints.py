"""FreeCode 主机、协议常量与模型目录。

## 为什么常量集中在这里

FreeCode 的协议是从客户端 `resources/app/local/runtime.mjs` 里读出来的（2026-12-25），
不是公开文档。集中一处，日后上游改版本只需要改这里；散落在 client / gateway 里
会出现「登录走新路径、推理走旧路径」这种半迁移状态。

实测结论（真机真号，2026-12-25）：

    POST https://auth.freecode.sh/api/auth/oauth2/token      refresh_token 换 access
    POST https://api.freecode.sh/api/workspace/inference/v1/messages   Anthropic 风格

鉴权不是 Bearer：`Authorization: DPoP <access>` + 头 `dpop: <proof>`，
proof 是 ES256 签名、`htu` 只到 pathname、带 access 时还要 `ath`。
"""
from __future__ import annotations

import os

#: 落库平台名（`accounts.platform`）
PLATFORM = "freecode"

DEFAULT_AUTH_ORIGIN = "https://auth.freecode.sh"
DEFAULT_API_ORIGIN = "https://api.freecode.sh"

#: 设备流 / 刷新都认这个 client_id（客户端的硬编码值）
CLIENT_ID = "freecode-cli"
#: 客户端版本：Cloudflare 与上游都会看，写错会被 403 error 1010 拦掉
CLIENT_VERSION = "0.1.0-rc.2035"
CLIENT_UA = "FreeCode/%s" % CLIENT_VERSION

SCOPE = "openid profile email offline_access freecode:inference"

TOKEN_PATH = "/api/auth/oauth2/token"
DEVICE_CODE_PATH = "/api/auth/device/code"
SESSION_PATH = "/api/auth/get-session"
TIME_PATH = "/api/auth/freecode/time"
REVOKE_PATH = "/api/auth/oauth2/revoke"

#: 推理入口：Anthropic Messages 协议（就是 opencode 的 /v1/messages）
MESSAGES_PATH = "/api/workspace/inference/v1/messages"
#: 会话槽位 / 额度口径（展示与探测用）
SLOTS_PATH = "/api/workspace/account-slots/status"
#: 每日额度（usedRatio + resetsAt）
USAGE_PATH = "/api/workspace/usage"
FUNDED_MODELS_PATH = "/api/workspace/funded-models"
#: 账号 bootstrap：套餐（tier）、邮箱、套餐到期时间。`/account/rewards` 的码取不到，
#: 但套餐信息走 DPoP 可以拿。
BOOTSTRAP_PATH = "/api/workspace/bootstrap"
PROFILE_PATH = "/api/workspace/profile"

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
REFRESH_GRANT = "refresh_token"

#: 服务端时钟头：DPoP 的 iat 只容忍 2 秒偏差，客户端靠它校准
SERVER_TIME_HEADER = "x-freecode-server-time"
DPOP_CLOCK_TOLERANCE_MS = 2000
SERVER_TIME_TIMEOUT_MS = 3000

#: 对外模型目录。上游的模型 id 就是 `free`（客户端 opencode.json 里写死）
MODELS = (
    {
        "id": "free",
        "name": "DeepSeek 4.1 Flash 12-14",
        "context": 200_000,
        "max_output": 32_768,
        "capabilities": ["text", "image", "tools"],
    },
    {
        "id": "muse-ember",
        "name": "Muse Ember 1.1",
        # 官方规格：1M 上下文 / 512K 输出（上游实测 max_tokens=600000 也接受；
        # endpoints.MODELS 只做兜底，正常走 live_models 的 funded-models）。
        "context": 1_000_000,
        "max_output": 512_000,
        "capabilities": ["text", "image", "tools"],
    },
)

#: 客户端自己用的别名 → 上游 id
MODEL_ALIASES = {
    "freecode/free": "free",
    "freecode-free": "free",
    "deepseek-4.1-flash": "free",
}


def auth_origin() -> str:
    """账号主机（可用 FREECODE_AUTH_URL 覆盖，客户端也认这个变量）。"""
    return (os.environ.get("FREECODE_AUTH_URL") or DEFAULT_AUTH_ORIGIN).rstrip("/")


def api_origin() -> str:
    """推理主机（可用 FREECODE_API_URL 覆盖）。"""
    return (os.environ.get("FREECODE_API_URL") or DEFAULT_API_ORIGIN).rstrip("/")


def canonical_model(name: str) -> str:
    """把客户端传来的模型名归一成上游 id；未知名字原样返回。

    为什么原样返回：上游对未知模型会回 400 并给出可用清单，
    比我们在本地编一个「模型不存在」更接近事实。
    """
    text = str(name or "").strip()
    if not text:
        return "free"
    return MODEL_ALIASES.get(text.lower(), text)


def model_ids() -> list[str]:
    return [item["id"] for item in MODELS]