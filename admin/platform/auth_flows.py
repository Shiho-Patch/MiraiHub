# -*- coding: utf-8 -*-
"""账号池「添加账号」授权流程的**唯一声明处**。

## 为什么要有这个文件

改造前，「这个平台支持哪几种授权方式」被写了两遍：

* 平台侧 `PlatformSpec.auth_mode` / `supports_local_scan` —— 控制台的平台卡片按它出按钮；
* 控制台 `admin/ui/src/api/account-add.ts` 里的 `PLATFORM_AUTH_FLOWS` —— 抽屉按它出表单。

两份各写各的，于是同一平台在「卡片」和「抽屉」里给出的方式能对不上
（codar 卡片说只能扫本机、抽屉却给手机号；还有平台抽屉给了二维码，
它其实根本没有扫码入口）。改一处忘另一处，就是「维护两套」。

现在只有这一张表：`/api/platforms` 的 `auth` 字段原样返回它，控制台
`compileFlow()` 把它编译成抽屉用的运行时描述（路径 + 字段映射），
页面本身不再知道任何平台名字。

## 字段语法（前端 `compileFlow` 解析）

| 值 | 含义 |
|---|---|
| `form.phone` / `form.code` / `form.country` / `form.countryDigits` | 表单输入框；`countryDigits` 只留数字 |
| `form.username` / `form.password` / `form.value` / `form.name` | 兜底表单的输入框 |
| `session.sid` | 会话里 `begin/prepare` 返回的字段；用 `\|` 串多个回退键 |
| `index` | 验证码通过后多账号选择的下标 |
| `options.loginType` | 登录方式选择（QQ / 微信） |
| `@captcha` | 人机验证四元组整体展开进请求体 |
| `=cn` | 字面量 |
| `$realm` | 由平台 id 推出的区域：`-intl` → `intl`，否则 `cn` |

键名前缀 `?`：值为空时省略这个键（可选字段）。
"""
from __future__ import annotations

from typing import Any

#: storage_platform -> 流程声明。
FLOWS: dict[str, dict[str, Any]] = {
    # ---------------------------------------------------------------- WorkBuddy
    # 主路径是手机号验证码；额外有一条「官方授权页接力」的轮询链路，
    # 两条都放在这里，控制台按 begin/poll 是否齐备自动决定给不给入口。
    "workbuddy": {
        "kind": "phone",
        "prepare": {"path": "/api/login/start"},
        "send": {
            "path": "/api/login/send",
            "body": {
                "sid": "session.sid",
                "mobile": "form.phone",
                "country_code": "form.countryDigits",
            },
        },
        "verify": {
            "path": "/api/login/verify",
            "body": {"sid": "session.sid", "code": "form.code"},
        },
        "select": {
            "path": "/api/login/select",
            "body": {"sid": "session.sid", "index": "index"},
        },
        "begin": {"path": "/api/login/official/start"},
        "poll": {
            "path": "/api/login/official/poll",
            "query": {"sid": "session.sid|auth_id|id"},
        },
        "cancel": {
            "path": "/api/login/official/cancel",
            "query": {"sid": "session.sid|auth_id|id"},
        },
        "authorizeLabelKey": "add.method.official",
    },
    # -------------------------------------------------------------------- Loomy
    # 手机号 + 验证码；新号要补密码/昵称，老号直接登录。
    "loomy": {
        "kind": "phone",
        "send": {"path": "/api/loomy/auth/sms", "body": {"phone": "form.phone"}},
        "verify": {
            "path": "/api/loomy/auth/verify",
            "body": {
                "phone": "form.phone",
                "code": "form.code",
                "msgid": "session.msgid|id",
                "?password": "form.password",
                "?name": "form.name",
            },
        },
    },
    # ------------------------------------------------------------------ KroWork
    # 先 begin 拿 auth_id，再发码 / 提交（登录态只有 30 分钟）。
    "krowork": {
        "kind": "phone",
        "prepare": {"path": "/api/krowork/auth/begin", "body": {"realm": "=cn"}},
        "send": {
            "path": "/api/krowork/auth/send-code",
            "body": {
                "auth_id": "session.auth_id|id",
                "phone": "form.phone",
                "country": "form.country",
            },
        },
        "verify": {
            "path": "/api/krowork/auth/submit",
            "body": {
                "auth_id": "session.auth_id|id",
                "phone": "form.phone",
                "code": "form.code",
                "country": "form.country",
            },
        },
    },
    # ------------------------------------------------------------------- Marvis
    # 服务端无头浏览器打开腾讯授权页，从 DOM 里读出二维码 —— 用户全程不碰浏览器。
    "marvis": {
        "kind": "browser",
        "qr": True,
        "loginTypes": [
            {"value": "QC", "labelKey": "page.accounts.authLoginQq"},
            {"value": "WX", "labelKey": "page.accounts.authLoginWx"},
        ],
        "begin": {
            "path": "/api/marvis/auth/begin",
            "body": {"login_type": "options.loginType|=QC"},
        },
        "poll": {"path": "/api/marvis/auth/poll", "query": {"auth_id": "session.auth_id|id"}},
        "manual": {
            "path": "/api/marvis/auth/start",
            "body": {"login_type": "options.loginType|=QC"},
        },
        "fallback": {
            "kind": "callback",
            "path": "/api/marvis/auth/submit",
            "body": {"auth_id": "session.auth_id", "callback": "form.value"},
            "hintKey": "page.accounts.authFallback.marvis",
        },
        "cancel": {"path": "/api/marvis/auth/cancel", "query": {"auth_id": "session.auth_id"}},
    },
    # ------------------------------------------------------------------ Raccoon
    "raccoon": {
        "kind": "browser",
        "qr": True,
        "begin": {"path": "/api/raccoon/auth/begin"},
        "poll": {"path": "/api/raccoon/auth/poll", "query": {"auth_id": "session.auth_id|id"}},
    },
    # -------------------------------------------------------------- WPS 灵犀
    # 服务端领码 → 手机 WPS 扫 → 确认入池，全程不开浏览器。
    "wps-lingxi": {
        "kind": "browser",
        "qr": True,
        "begin": {"path": "/api/wps-lingxi/auth/start"},
        "poll": {"path": "/api/wps-lingxi/auth/poll", "query": {"auth_id": "session.auth_id|id"}},
        "cancel": {"path": "/api/wps-lingxi/auth/cancel", "body": {"auth_id": "session.auth_id"}},
        "steps": [
            "page.accounts.authStepQrScan",
            "page.accounts.authStepQrConfirm",
            "page.accounts.authStepPool",
        ],
    },
    # -------------------------------------------------------------------- Qoder
    # 设备码：服务端生成带 PKCE 的授权链接，手机/任意浏览器打开选账号授权，
    # 凭证由服务端拿 nonce + verifier 换回来。没有二维码，别声明 `qr`。
    "qoder": {
        "kind": "browser",
        "begin": {"path": "/api/qoder/auth/start", "query": {"realm": "$realm"}},
        "poll": {"path": "/api/qoder/auth/poll", "query": {"auth_id": "session.auth_id|id"}},
        "cancel": {"path": "/api/qoder/auth/cancel", "body": {"auth_id": "session.auth_id"}},
    },
    # --------------------------------------------------------------------- Trae
    "trae": {
        "kind": "browser",
        "begin": {"path": "/api/trae/device/start", "query": {"realm": "$realm"}},
        "poll": {"path": "/api/trae/device/poll", "query": {"nonce": "session.nonce|auth_id|id"}},
        "fallback": {
            "kind": "callback",
            "path": "/api/trae/device/callback",
            "body": {"nonce": "session.nonce", "callback_url": "form.value"},
        },
    },
    # ------------------------------------------------------------------ MiniMax
    "minimax": {
        "kind": "browser",
        "begin": {"path": "/api/minimax/device/start", "query": {"realm": "$realm"}},
        "poll": {"path": "/api/minimax/device/poll", "query": {"auth_id": "session.auth_id|id"}},
    },
    # ------------------------------------------------------------------- QuWork
    # 手机号 + 短信验证码（客户端自己的登录链 /api/user/client/login），
    # 登录成功顺手把「每日登录赠送」也算进去了。没有扫码、没有浏览器。
    "quwork": {
        "kind": "phone",
        "send": {
            "path": "/api/quwork/login/code",
            "body": {"phone": "form.phone"},
        },
        "verify": {
            "path": "/api/quwork/login",
            "body": {"phone": "form.phone", "code": "form.code"},
        },
    },
    # ------------------------------------------------------------------ AStudio
    # 默认不开浏览器：手机号 + 短信验证码（官方发码前的滑块在官网，用户自己拖）。
    "astudio": {
        "kind": "browser",
        "begin": {"path": "/api/astudio/auth/begin"},
        "poll": {"path": "/api/astudio/auth/poll", "query": {"auth_id": "session.auth_id|id"}},
        "cancel": {"path": "/api/astudio/auth/cancel", "body": {"auth_id": "session.auth_id"}},
        "manual": {"path": "/api/astudio/auth/browser/start"},
        "steps": [
            "page.accounts.authStepSmsPhone",
            "page.accounts.authStepSmsCode",
            "page.accounts.authStepSmsSubmit",
        ],
        "fallback": {
            "kind": "sms",
            "path": "/api/astudio/auth/sms/login",
            "body": {
                "mobile": "form.username",
                "code": "form.password",
                "auth_id": "session.auth_id",
            },
            "hintKey": "page.accounts.authFallback.sms",
        },
    },
    # -------------------------------------------------------------------- Codar
    # 手机号 + 阿里云 Captcha4（滑块在控制台里拖，四元组随发码请求提交）。
    # 另有浏览器授权（begin/poll）与账号密码兜底。**没有扫码入口**。
    "codar": {
        "kind": "phone",
        "captcha": {"kind": "aliyun4", "configPath": "/api/codar/auth/captcha-config"},
        "send": {
            "path": "/api/codar/auth/sms/start",
            "body": {"phone": "form.phone", "@captcha": "@captcha"},
        },
        "verify": {
            "path": "/api/codar/auth/sms/submit",
            "body": {"phone": "form.phone", "code": "form.code"},
        },
        "begin": {"path": "/api/codar/auth/begin"},
        "poll": {"path": "/api/codar/auth/poll", "query": {"auth_id": "session.auth_id|id"}},
        "fallback": {
            "kind": "password",
            "path": "/api/codar/auth/password",
            "body": {"username": "form.username", "password": "form.password"},
        },
    },
    # ----------------------------------------------------------------- LobsterAI
    # 有道统一账号：浏览器回调 + 手动回填授权码兜底（网关不在本机时用兜底）。
    "lobsterai": {
        "kind": "browser",
        "begin": {"path": "/api/lobsterai/auth/start"},
        "poll": {
            "path": "/api/lobsterai/auth/status",
            "query": {"state": "session.state|session|auth_id|id"},
        },
        "fallback": {
            "kind": "callback",
            "path": "/api/lobsterai/auth/exchange",
            "body": {"code": "form.value"},
        },
    },
    # ------------------------------------------------------------------ Bohrium
    # 服务端起独立 profile 的浏览器登录，CDP 读 brmToken 落库（三档环境见 services/live.py）。
    "bohrium": {
        "kind": "browser",
        "begin": {"path": "/api/bohrium/auth/start"},
        "poll": {
            "path": "/api/bohrium/auth/poll",
            "query": {"session": "session.session|sid|auth_id|id"},
        },
        "cancel": {"path": "/api/bohrium/auth/cancel", "query": {"session": "session.session|sid"}},
        "authorizeLabelKey": "add.method.authorize",
    },
    # ---------------------------------------------------------------- 千问办公
    # ---------------------------------------------------------------- 百度搭子
    # 手机号 + 短信验证码（百度 passport `regphonesend` / `login`）。
    # 登录成功后由 BCE 单点下发 `bce-*` cookie，网关再用它换 app token ——
    # 与「粘贴 cookie」是同一条链路的两种入口，所以不再算 paste-only。
    "dumate": {
        "kind": "phone",
        "send": {"path": "/api/dumate/auth/send",
                 "body": {"phone": "form.phone"}},
        "verify": {"path": "/api/dumate/auth/login",
                   "body": {"phone": "form.phone", "code": "form.code"}},
        # 服务器发码要百度 wasm 签名（实测只能靠浏览器），所以再给一条
        # 「浏览器登录」：起一个隔离窗口，用户在里面登录，我们抓 cookie。
        "begin": {"path": "/api/dumate/auth/browser/start"},
        "poll": {"path": "/api/dumate/auth/browser/poll",
                 "query": {"session_id": "session.session_id|auth_id|id"}},
        "cancel": {"path": "/api/dumate/auth/browser/cancel",
                   "body": {"session_id": "session.session_id"}},
    },
    # 千问办公（2026-12-23 晚定稿）：**不再有任何会弹浏览器的入口**。
    #
    # 三条历史链路全部证伪：
    #   · 设备授权页 `/device/selectAccounts` —— 网关对任何 query 回
    #     `400 INVALID_DEVICE_FLOW`；`device_code` grant 客户也没开
    #     （`Client does not have the …device_code grant`）。
    #   · 服务端直连手机号 `/auth/qr-login/transactions` —— 上游要浏览器侧
    #     阿里 umid 风控令牌，服务端拼不出来（`invalid QR login request`）。
    #   · 浏览器接力 —— 能通，但要弹窗口，不是「免浏览器」，已从控制台撤掉。
    #
    # 现在两条**都不弹浏览器**的路：
    #
    # ① 授权链接 + 回调（`begin`/`poll` 不参与，用 `begin` 只发链接）：
    #    `POST /api/qwenwork/auth/oauth/start`   → 返回一条授权链接（服务端不起浏览器）
    #    用户在**自己**的浏览器/手机里打开、手机号登录
    #    `POST /api/qwenwork/auth/oauth/callback` → 把回调地址/`code` 交回来换票
    #    （`redirect_uri` 是入参：Hydra 只认客户端注册值，默认 `qwenwork-cn://`）
    #
    # ② 客户端授权导入（纯协议、可续期）：
    #    `POST /api/qwenwork/auth/client/import`
    #    读本机官方客户端登录态（DPAPI + OSCrypt 解 `auth-v2.dat`），
    #    取 `ory_rt_…` refresh token；过期后网关用 `/auth/oauth/token` 续期
    #    （实测 200 且 RT 轮换，续期后自动写回客户端，客户端不掉线）。
    #
    # ③ 设备授权（官方链接 + 轮询）—— 2026-12-23 深夜打通：
    #    `POST /api/qwenwork/auth/start` 生成链接（**不弹浏览器**，回执带
    #    `opened:true`，前端只渲染链接，用户自己点）；
    #    `GET /api/qwenwork/auth/poll?auth_id=` 轮询取票，拿到即入库。
    #    关键三点（之前 400 的全部原因）：UA 必须是 `QwenWork/2.1.0`、
    #    全套 `X-QwenWork-*` 头、`nonce`/`machine_id` 是 UUID；链接一次性，
    #    服务端不能预检（会 409 REPLAYED）。
    "qwenwork": {
        "kind": "browser",
        "begin": {"path": "/api/qwenwork/auth/start"},
        "poll": {
            "path": "/api/qwenwork/auth/poll",
            "query": {"auth_id": "session.auth_id|id"},
        },
        "cancel": {"path": "/api/qwenwork/auth/cancel",
                   "body": {"auth_id": "session.auth_id"}},
        "fallback": {
            "kind": "callback",
            "path": "/api/qwenwork/auth/oauth/start",
            "body": {},
        },
    },
    # FreeCode（2026-12-25 接入）：设备码授权，不弹浏览器。
    #   上游给 user_code + verification_uri，用户在**自己的**浏览器里点授权；
    #   服务端轮询换票并直接建号（refresh_token + DPoP 私钥 + 机器身份）。
    #   poll 只认 GET —— 前端 `pollBrowserAuth` 发的是 GET，POST 那条是给脚本用的。
    "freecode": {
        "kind": "browser",
        "begin": {"path": "/api/freecode/device-login/start"},
        "poll": {"path": "/api/freecode/device-login/status",
                 "query": {"device_code": "session.device_code"}},
        "cancel": {"path": "/api/freecode/device-login/cancel",
                   "body": {"device_code": "session.device_code"}},
    },
}


def describe(spec: Any) -> dict[str, Any]:
    """给某个 PlatformSpec 返回它的授权流程声明（没声明就是空 dict）。"""
    try:
        storage = str(spec.storage() or "")
    except Exception:  # noqa: BLE001 - 兼容鸭子类型的 spec
        storage = str(getattr(spec, "storage_platform", "") or getattr(spec, "id", ""))
    return dict(FLOWS.get(storage) or {})


def method_keys(flow: dict[str, Any]) -> list[str]:
    """由流程声明反推「添加账号」里该出现哪几种方式。

    控制台不再自己判断：`import-only` 之外，发码 + 校验齐备才给「手机号登录」，
    `begin` + `poll` 齐备才给「授权登录」；手动/导入永远有。
    """
    keys: list[str] = []
    if flow.get("send") and flow.get("verify"):
        keys.append("phone")
    if flow.get("begin") and flow.get("poll"):
        keys.append("authorize")
    keys.extend(["manual", "import"])
    return keys
