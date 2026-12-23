"""千问办公端点表与请求头构造器。

## 为什么把主机/路径集中在这一处

recon §13.1 把「版本门」列为第一风险：`cosy-version` 与 `X-QwenWork-*` 是上游
灰度/版本门最先卡的地方，升级只有改一处才不会出现「头里新、payload 里旧」。
同理，pathSig 是**每个端点各自一条**（recon §13.2：模型表曾经复用对话的签名
路径，上游回 `Signature invalid` 之后**静默回落静态表**，看起来「一直是好的」），
所以路径和它的签名路径必须成对写在同一个常量旁边。

## 两台主机不可互换

| 主机 | 用途 |
|---|---|
| `gateway.qwenwork.cn` | 数据面：对话、模型表、account-context、device flow、刷新、探活 |
| `qwenwork.cn` | 钱包面：`/user/wallets` 只有站点域有；换到网关域是 404/401 |

积分只认站点域，uid/额度权威值只认网关域 —— 这个分工是上游写死的，不是选择。
"""
from __future__ import annotations

import urllib.parse
import uuid

PLATFORM = "qwenwork"

# ---------------------------------------------------------------------------
# 主机
# ---------------------------------------------------------------------------
#: 数据面（对话 / 目录 / 凭证 / device flow）
GATEWAY = "https://gateway.qwenwork.cn"
#: 站点面（积分钱包）。**不要**用网关域替换它。
SITE_ORIGIN = "https://qwenwork.cn"

# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
#: 对话（SSE）。`Encode=1` 表示请求体要走自定义 base64（见 `cosy.encode_body`）
CHAT_PATH = "/algo/api/v2/service/pro/sse/agent_chat_generation"
#: 对话的固定 query：`FetchKeys` / `AgentId` 是上游读的，缺了按 auto 走
CHAT_QUERY = "?FetchKeys=llm_model_result&AgentId=agent_common&Encode=1"
#: 模型目录。**query 不带 `Encode=1`**（recon §4.2 末行：千问与 Qoder 在这点上不同，
#: 这里照千问的写法，已真机拉通）
MODEL_LIST_PATH = "/algo/api/v2/model/list"
#: 探活：裸 Bearer 即可，返回纯文本 `pong`，不消耗额度。
#: 用途是区分「凭证被整体拒」与「额度耗尽（对话 402 但探活 200）」
PING_PATH = "/algo/api/v1/ping"
#: 用户/套餐/额度权威值，也是 uid 的唯一来源（COSY 身份 JSON 必需）
ACCOUNT_CONTEXT_PATH = "/api/v1/adapter/user/account-context"
ACCOUNT_CONTEXT_QUERY = "?include=user,plan,quota,page,data_sharing"
#: 设备流轮询（无 Authorization，凭 nonce+verifier 取票）
DEVICE_POLL_PATH = "/api/v1/deviceToken/poll"
#: 设备流刷新（body 带 refresh_token，无 COSY）
DEVICE_REFRESH_PATH = "/api/v1/deviceToken/refresh"
#: 设备授权页（浏览器打开，302 到站点域 oauth2/auth）
DEVICE_LOGIN_PATH = "/device/selectAccounts"
#: 登录事务（站点面 BFF）：建事务 → 发码 → 提交验证码 → 轮询结果。
#: 2026-12-23 实测：这是官方网页登录**当前**用的那一套，旧的 /device/selectAccounts
#: 在网关域对任何 query 都回 `INVALID_DEVICE_FLOW`（见 docs/qwenwork-auth-live.md）。
QR_LOGIN_CREATE_PATH = "/auth/qr-login/transactions"
QR_LOGIN_POLL_PATH = "/auth/qr-login/transactions/{transaction_id}/poll"
QR_LOGIN_PHONE_REMAINING_PATH = "/auth/qr-login/v1/transactions/{transaction_id}/phone/remaining-time"
QR_LOGIN_PHONE_COMPLETE_PATH = "/auth/qr-login/transactions/{transaction_id}/phone/complete"
#: 发短信验证码（站点面 BFF；body 是 `purpose/transaction_id/country_code/phone_number/token`）
PHONE_SEND_CODE_PATH = "/user/phone/send-code"
#: 登录态自检（站点面 BFF，凭 Cookie 或 Bearer）
USER_INFO_PATH = "/user/info"
#: 积分三池（站点域）
WALLETS_PATH = "/user/wallets"
#: 兑换码（网关域 adapter 下，2026-12-23 实测路由存在：空码回字段校验 400）
REDEEM_PATH = "/api/v1/adapter/user/redeem"
#: 每日免费积分领取（2026-12-23 实测 prod 网关 404；daily 子域要会话 Cookie）
DAILY_CLAIM_PATH = "/api/v1/adapter/user/daily-credit-notice/claim"

# ---------------------------------------------------------------------------
# 签名路径（**去掉 `/algo` 前缀、不含 query**）
#
# 这条规则写错的表现是 `{"code":"101","message":"Signature invalid"}` ——
# 错误信息里完全看不出是路径的问题，所以两个常量紧挨着各自的 PATH 定义。
# ---------------------------------------------------------------------------
CHAT_SIG_PATH = "/api/v2/service/pro/sse/agent_chat_generation"
MODEL_LIST_SIG_PATH = "/api/v2/model/list"

# ---------------------------------------------------------------------------
# OAuth device flow 常量
# ---------------------------------------------------------------------------
#: 客户端内置 client_id（官方客户端内部名 `QWENWORK_CN_CLIENT_ID`）
OAUTH_CLIENT_ID = "e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb"
REDIRECT_URI = "qwenwork-cn://"
CHALLENGE_METHOD = "S256"
#: 轮询间隔 / 整体超时（recon §3.1：1000ms / 5 分钟，过期 nonce 作废）
DEVICE_POLL_INTERVAL_MS = 1000
DEVICE_FLOW_TIMEOUT_MS = 300000

#: 刷新请求的 `target` 固定值（重新实现里唯一出现过的字面量，漏了上游不认）
REFRESH_TARGET = "c"


# ---------------------------------------------------------------------------
# URL
# ---------------------------------------------------------------------------
def chat_url() -> str:
    """对话 URL（含 `Encode=1`）。签名走 `CHAT_SIG_PATH`，不是这条字符串。"""
    return GATEWAY + CHAT_PATH + CHAT_QUERY


def model_list_url() -> str:
    """模型目录 URL（**不带** `Encode=1`，空 body 参与签名）。"""
    return GATEWAY + MODEL_LIST_PATH


def account_context_url() -> str:
    return GATEWAY + ACCOUNT_CONTEXT_PATH + ACCOUNT_CONTEXT_QUERY


def refresh_url() -> str:
    return GATEWAY + DEVICE_REFRESH_PATH


def wallets_url() -> str:
    return SITE_ORIGIN + WALLETS_PATH


def ping_url() -> str:
    return GATEWAY + PING_PATH


def device_poll_url(nonce: str, verifier: str) -> str:
    """轮询 URL：**不带 Authorization**（持有 nonce+verifier 即可取票）。"""
    query = urllib.parse.urlencode({
        "nonce": nonce,
        "verifier": verifier,
        "challenge_method": CHALLENGE_METHOD,
    })
    return GATEWAY + DEVICE_POLL_PATH + "?" + query


def device_login_url(*, challenge: str, nonce: str, machine_id: str) -> str:
    """授权页 URL（用户在任意浏览器打开，凭证由服务端轮询取回）。

    `scope` / `grant_type` 上游客户端都没有发（recon §3.1 标为缺口），
    这里也不编 —— 六个 query 参数就是官方 startDeviceFlow 的全部。
    """
    query = urllib.parse.urlencode({
        "client_id": OAUTH_CLIENT_ID,
        "challenge": challenge,
        "challenge_method": CHALLENGE_METHOD,
        "nonce": nonce,
        "machine_id": machine_id,
        "redirect_uri": REDIRECT_URI,
    })
    return GATEWAY + DEVICE_LOGIN_PATH + "?" + query


def qr_login_create_url() -> str:
    """建登录事务（站点面）。"""
    return SITE_ORIGIN + QR_LOGIN_CREATE_PATH


def qr_login_poll_url(transaction_id: str) -> str:
    return SITE_ORIGIN + QR_LOGIN_POLL_PATH.format(
        transaction_id=urllib.parse.quote(str(transaction_id), safe=""))


def qr_login_remaining_url(transaction_id: str) -> str:
    return SITE_ORIGIN + QR_LOGIN_PHONE_REMAINING_PATH.format(
        transaction_id=urllib.parse.quote(str(transaction_id), safe=""))


def qr_login_complete_url(transaction_id: str) -> str:
    return SITE_ORIGIN + QR_LOGIN_PHONE_COMPLETE_PATH.format(
        transaction_id=urllib.parse.quote(str(transaction_id), safe=""))


def phone_send_code_url() -> str:
    return SITE_ORIGIN + PHONE_SEND_CODE_PATH


def user_info_url() -> str:
    return SITE_ORIGIN + USER_INFO_PATH


def signin_url(return_to: str = "/app") -> str:
    """网页登录页（手机号 + 短信验证码就在这一页上，风控令牌由页面自己生成）。"""
    query = urllib.parse.urlencode({"return_to": return_to})
    return SITE_ORIGIN + "/biz/signin?" + query


# ---------------------------------------------------------------------------
# 请求头构造器
# ---------------------------------------------------------------------------
def _request_id(value: str = "") -> str:
    return str(value or uuid.uuid4())


def headers_bearer(token: str, *, accept: str = "application/json",
                   request_id: str = "", extra: dict | None = None) -> dict:
    """裸 Bearer 一族（account-context / wallets / ping / 身份查询）。

    这些端点**不需要 COSY 签名**，但 UA 要自称 `qoderwork/1.1.0`：上游对
    未知 UA 的请求会走另一条（更严的）风控分支，实测偶发 401。

    刻意**不加**任何自称的 `X-QwenWork-*` 头：这组头的取值有明确字面量
    （见 `cosy.build_auth_headers`），在这里随手补一个（例如 uid）会让灰度
    校验看到一个它不认识的字段。
    """
    from .cosy import USER_AGENT

    headers = {
        "Authorization": "Bearer " + token,
        "Accept": accept,
        "User-Agent": USER_AGENT,
        "X-Request-Id": _request_id(request_id),
    }
    if extra:
        headers.update(extra)
    return headers


#: 设备流专用的客户端自述（2026-12-23 实测：**少了这组头，网关一律回
#: `400 INVALID_DEVICE_FLOW`**，页面与轮询都是）。取值来自 qwenwork2api 的
#: `constants.mjs::clientHeaders`，`User-Agent` 必须是 `QwenWork/<version>`，
#: 不是对话链路的 `qoderwork/…`。
DEVICE_UA_VERSION = "2.1.0"
DEVICE_RELEASE_VERSION = "2.1.0-26111315"
DEVICE_BUILD = DEVICE_RELEASE_VERSION.split("-")[-1]


def headers_device(*, request_id: str = "") -> dict:
    """设备流（`selectAccounts` / `deviceToken/poll` / `refresh`）的头。

    **不要带 Authorization**：这条链路凭 `nonce + verifier` 取票。
    """
    return {
        "Accept": "application/json",
        "User-Agent": "QwenWork/%s" % DEVICE_UA_VERSION,
        "X-QwenWork-Version": DEVICE_UA_VERSION,
        "X-QwenWork-Release-Version": DEVICE_RELEASE_VERSION,
        "X-QwenWork-Build": DEVICE_BUILD,
        "X-QwenWork-Platform": "win32",
        "X-QwenWork-Arch": "x64",
        "X-QwenWork-Channel": "stable",
        "X-QwenWork-App-Mode": "standard",
        "X-Request-Id": _request_id(request_id),
    }


def headers_refresh(*, request_id: str = "") -> dict:
    """刷新的头：`Login-Version: v2` 是这条端点的必需件，漏了会被判成旧客户端。"""
    from .cosy import LOGIN_VERSION, USER_AGENT

    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "X-Request-Id": _request_id(request_id),
        "Login-Version": LOGIN_VERSION,
    }
