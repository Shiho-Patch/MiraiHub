"""DuMate 端点表与请求头构造。

## 三台主机，职责不重叠（recon §1.1）

| 主机 | 用途 | 鉴权载体 |
|---|---|---|
| `www.dumate.cn`（备用 `dumate.baidu.com`） | 网页站 REST：换 token、额度、签到、流水 | **Cookie** |
| `dumate-svc.baidu.com` | 模型网关：对话、模型目录 | **Bearer token** |
| `127.0.0.1:8980` | 桌面后端 | 本包**整节不实现**（纯网页 cookie 链路，见 recon §8.3） |

**不要混用**：`/api/dumate/*` 打在网关主机上 404，`/gateway/apis/v1/*`
打在网页站上也 404。所以本文件把两族 URL 分开构造。

## 两套请求头，缺一整套就失败（这是踩过的坑，不是猜的）

* **对话头（official 形状）**：必须成套带上 `X-Dumate-Prd-Source`、
  `X-Dumate-Account-Id`、`X-Appbuilder-Dumate-Account-Id`、
  `X-Dumate-Device-Id`、`X-Dumate-Session-Id`，以及**每次新的**
  `X-Dumate-Request-Id` / `Traceparent` / `Baggage`。
  旧 web 形状（`X-Dumate-Client-Type: web` + `X-Dumate-Account-Id: global`）
  会把 `ernie-v55-flash-preview` / `doubao-seed-2-1-lite` 打成
  **400 `required headers invalid`**，把 `minimax-m4` / `glm-54` 从 400
  变成 403 —— 真机 A/B 后默认 official，**web 形状禁用**。
* **desktop 头（签到）**：`POST points/loginBonus` 只带 web 头会回
  HTTP 200 + `code 410105`「您当前版本无法参加此活动」。逐个单变量加任一
  都仍 410105，**必须成套**（`X-Dumate-Client-Type: desktop` +
  `dumate-version` + qianfan-desktop UA + `X-Requested-With` +
  `csrftoken` + `X-Dumate-Device-Id`）。
"""
from __future__ import annotations

import os
import time
import uuid

PLATFORM = "dumate"

#: 网页站默认基址（cookie 域）。可用 `DUMATE_WEB_BASE` 覆盖。
#: cookie 族的主机。**默认用 `dumate.baidu.com`**：
#: 2026-12-23 实测 `www.dumate.cn` 对 `/api/dumate/activity/*`、
#: `/points/quota_overview` 一律回 403 forbidden / 空 body，换成这个域才 200。
#: 换域后 token/get 也照常（两边签出同一个 token）。
DEFAULT_WEB_BASE = "https://dumate.baidu.com"
#: 备用网页站：域名被墙 / 证书异常时换它（同一签发服务，签出同一个 token）。
ALTERNATE_WEB_BASES = ("https://www.dumate.cn",)
#: 模型网关默认基址。可用 `DUMATE_GATEWAY_BASE` 覆盖。
DEFAULT_GATEWAY_BASE = "https://dumate-svc.baidu.com"

#: 官方对话 UA（`Go-http-client/1.1 ai-sdk/... DumateApp/1.0.100.585`）。
#: 这不是伪装 —— 上游按 UA 里的 `DumateApp/<版本>` 判客户端能力，
#: 换成浏览器 UA 会掉部分模型的权限。
USER_AGENT_OFFICIAL = (
    "Go-http-client/1.1 ai-sdk/provider-utils/3.0.20 "
    "runtime/bun/1.3.14 DumateApp/1.0.100.585")
#: 桌面客户端 UA（签到 / 活动写动作必须它，配 `dumate-version`）。
USER_AGENT_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) qianfan-desktop-app/1.0.100 Chrome/150.0.7871.114 "
    "Electron/43.1.1 Safari/537.36")
#: 普通网页 UA（只读 REST 用；`X-Dumate-Client-Type: web` 缺失会被当非浏览器来源）。
USER_AGENT_WEB = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
#: `dumate-version` 头的值（桌面头四件套之一）。
DESKTOP_VERSION = "1.0.100"

# ---------------------------------------------------------------------------
# 网页站（Cookie 族）
# ---------------------------------------------------------------------------
TOKEN_GET_PATH = "/api/dumate/app/token/get"
USER_INFO_PATH = "/api/dumate/user/info"
LOGIN_BONUS_INFO_PATH = "/api/dumate/points/loginBonusInfo"
LOGIN_BONUS_PATH = "/api/dumate/points/loginBonus"
QUOTA_OVERVIEW_PATH = "/api/dumate/points/quota_overview"
RECORDS_USAGE_PATH = "/api/dumate/points/records/usage"
RATE_LIMIT_CHECK_PATH = "/api/dumate/user/rate_limit/check"

#: 额度接口的固定 query：`clientType=desktop` 是实测可用的那一个口径，
#: `timezone` 必须 URL 编码（`Asia%2FShanghai`），否则上游按 UTC 跨日算错。
QUOTA_QUERY = "?clientType=desktop&timezone=Asia%2FShanghai"
RATE_LIMIT_QUERY = "?clientType=desktop&enableTimer=true"

# ---------------------------------------------------------------------------
# 模型网关（Bearer 族）
# ---------------------------------------------------------------------------
CHAT_PATH = "/gateway/apis/v1/chat/completions"
MODELS_PATH = "/gateway/apis/v1/models"
#: 同一个接口的「全量」变体（2026-12-23 实测存在：裸请求回 401 而不是 404）。
#: 上游按账号裁剪 `/models`，有的号只回 3 个档位；`/models/all` 是它准备
#: 的完整清单，两个都问一遍再合并，才能把 deepseek / glm 这些名字列出来。
MODELS_ALL_PATH = "/gateway/apis/v1/models/all"

#: 对流式请求给的总超时（秒）。recon §4.5：流式 600s / 非流式 300s。
STREAM_TIMEOUT = 600.0
REQUEST_TIMEOUT = 300.0
#: 普通 REST（换 token / 额度 / 签到）的超时：这些接口都是秒级返回，
#: 给 30 秒已经远超实测，再长只会让面板卡住。
API_TIMEOUT = 30.0


def web_base() -> str:
    """网页站基址（cookie 族的主机）。"""
    return (os.environ.get("DUMATE_WEB_BASE") or DEFAULT_WEB_BASE).strip().rstrip("/")


def gateway_base() -> str:
    """模型网关基址（Bearer 族的主机）。"""
    return (os.environ.get("DUMATE_GATEWAY_BASE")
            or DEFAULT_GATEWAY_BASE).strip().rstrip("/")


def token_url() -> str:
    return web_base() + TOKEN_GET_PATH


def user_info_url() -> str:
    return web_base() + USER_INFO_PATH


#: 额度接口在**另一台主机**上：`www.dumate.cn` 对 `/points/quota_overview`
#: 一律回 200 + 空 body（老域名只服务部分接口），`dumate.baidu.com` 才返
#: 真实钱包（`totalPoints` / `usedPoints` / `subscription[]`）。
#: 2026-12-23 实测：同一套 cookie，前者空、后者 8300 - 1.72 = 8298.28。
#: 这就是「面板只显示 200 积分」的根因 —— 当时我拿签到信息里的 200 顶替了它。
QUOTA_BASE_ENV = "DUMATE_QUOTA_BASE"
DEFAULT_QUOTA_BASE = "https://dumate.baidu.com"


def quota_base() -> str:
    """额度接口的主机（可用 `DUMATE_QUOTA_BASE` 覆盖）。"""
    return (os.environ.get(QUOTA_BASE_ENV) or DEFAULT_QUOTA_BASE).strip().rstrip("/")


def quota_url() -> str:
    return quota_base() + QUOTA_OVERVIEW_PATH + QUOTA_QUERY


def rate_limit_url() -> str:
    return web_base() + RATE_LIMIT_CHECK_PATH + RATE_LIMIT_QUERY


def login_bonus_info_url() -> str:
    return web_base() + LOGIN_BONUS_INFO_PATH


def login_bonus_url() -> str:
    return web_base() + LOGIN_BONUS_PATH


def records_usage_url(start_at: int, end_at: int, *,
                      page: int = 1, limit: int = 20) -> str:
    """消耗流水。**`startAt` / `endAt` 必须是 Unix 秒且必填** ——
    缺了上游回 `参数错误:StartAt`（recon §6.5）。
    """
    return "%s%s?startAt=%d&endAt=%d&page=%d&limit=%d" % (
        web_base(), RECORDS_USAGE_PATH, int(start_at), int(end_at),
        max(1, int(page)), max(1, int(limit)))


def chat_url() -> str:
    return gateway_base() + CHAT_PATH


def models_url() -> str:
    return gateway_base() + MODELS_PATH


def models_all_url() -> str:
    """全量模型清单（账号维度裁剪较少的那个）。"""
    return gateway_base() + MODELS_ALL_PATH


# ---------------------------------------------------------------------------
# 头构造
# ---------------------------------------------------------------------------
def _uuid() -> str:
    return str(uuid.uuid4())


def traceparent() -> str:
    """W3C traceparent：`00-<32hex trace-id>-<16hex parent-id>-01`。

    上游只做透传与日志，不校验 —— 但缺了它 `Baggage` 就对不上，
    部分模型会判「非官方客户端」。
    """
    return "00-%s-%s-01" % (uuid.uuid4().hex, uuid.uuid4().hex[:16])


def baggage(request_id: str, session_id: str, account_id: str) -> str:
    return "dumate.request_id=%s,dumate.session_id=%s,dumate.uid=%s" % (
        request_id, session_id, account_id)


def base_headers(*, csrf: str = "", cookie: str = "", referer: str = "") -> dict:
    """网页站只读请求头（`X-Dumate-Client-Type: web` 必带）。

    缺这个头上游会把请求当非浏览器来源（recon §2.5 实测）。
    `Content-Type` 由客户端在带 body 时补。
    """
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "X-Dumate-Client-Type": "web",
        "User-Agent": USER_AGENT_WEB,
        "Referer": referer or (web_base() + "/app"),
        "Origin": web_base(),
    }
    if cookie:
        headers["Cookie"] = cookie
    if csrf:
        headers["csrftoken"] = csrf
    return headers


def desktop_headers(*, csrf: str = "", cookie: str = "", device_id: str = "") -> dict:
    """桌面头（签到等**写动作**必须成套，缺一个就 410105）。

    recon §2.6：只有签到做了对照实验，draw / claimPrize / completeTask
    保持 web 头 —— 所以这个函数**只在签到路径上调用**，不要在只读端点上用。
    """
    headers = base_headers(csrf=csrf, cookie=cookie)
    headers.update({
        "X-Dumate-Client-Type": "desktop",
        "dumate-version": DESKTOP_VERSION,
        "User-Agent": USER_AGENT_DESKTOP,
        "X-Requested-With": "XMLHttpRequest",
    })
    if device_id:
        headers["X-Dumate-Device-Id"] = device_id
    return headers


def token_headers(cookie: str) -> dict:
    """换 token 的请求头（只认 Cookie，不看 csrftoken）。"""
    return base_headers(cookie=cookie)


def chat_headers(token: str, *, account_id: str, device_id: str,
                 session_id: str, stream: bool = True) -> dict:
    """对话头（official 形状，**每次尝试都要重新生成 request-id**）。

    `account_id` 来自 cookie 的 `bce-login-accountid`，两个头必须同值：
    上游用它校验「这个 token 是不是这个号的」。
    """
    request_id = _uuid()
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": USER_AGENT_OFFICIAL,
        "X-Dumate-Prd-Source": "personal",
        "X-Dumate-Request-Id": request_id,
        "Traceparent": traceparent(),
        "X-Dumate-Account-Id": str(account_id or ""),
        "X-Appbuilder-Dumate-Account-Id": str(account_id or ""),
        "X-Dumate-Device-Id": str(device_id or ""),
        "X-Dumate-Session-Id": str(session_id or ""),
        "Baggage": baggage(request_id, str(session_id or ""), str(account_id or "")),
    }
    return headers


def models_headers(token: str) -> dict:
    """模型目录请求头（Bearer + web 形状即可，recon §5.1）。"""
    return {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "X-Dumate-Client-Type": "web",
        "User-Agent": USER_AGENT_OFFICIAL,
    }


def session_id_for(seed: str) -> str:
    """会话 ID：`m:<20 位>`（recon §2.4 的客户端形态）。

    **只用于进站归并**，不影响上游语义（body 里没有会话字段）。
    非法或超过 64 字符时退化成 `sha256(x)[:24]`。
    """
    import hashlib

    raw = str(seed or "")
    if not raw:
        return "m:" + uuid.uuid4().hex[:20]
    if len(raw) <= 64 and raw.startswith("m:"):
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return "m:" + digest[:20]


def now_ms() -> int:
    return int(time.time() * 1000)
