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
