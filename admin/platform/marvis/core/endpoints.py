"""腾讯 Marvis 端点表 + 请求签名 —— 上游只有一套 host，但**两套鉴权**。

## 上游摘要（逆向自 magpie-marvis 插件，2026-11-08）

    host            https://yybadaccess.3g.qq.com
    模型网关        POST /v1/chat/completions      OpenAI 协议，SSE 流式
    令牌钱包        POST /v3/marvis_get_wallet     业务签名接口
    续签            POST /marvis_client_login/marvis_refresh_token        （见下）
    登录回调        GET  /marvis_client_login/marvis_oauth?login_type=&code=&state=
    QQ 授权         https://graph.qq.com/oauth2.0/authorize  (client_id=1903794758)
    微信授权        https://open.weixin.qq.com/connect/qrconnect (appid=wxb650708317d56f88)

## 两套鉴权**不能混**

    /v1/chat/completions   只要 Ual-Access-Openid / Access-Token / Login-Type / Guid
                           + Ual-Access-MarvisExt（uskey 指纹）。**不要**签名。
    /v3/*                  要 md5(query + timestamp + accessKey + nonce) 签名。

把签名头加到模型网关上是**错的**：会从 403 风控变成 401 登录态过期（插件侧实测）。

## 两个 UA 也不能混

    模型网关  必须是 `AsyncOpenAI/Python 2.32.0`（Marvis agent 自己的 httpx UA），
              换成浏览器 UA 会被风控拦（4100404）
    业务接口  用 Marvis 客户端的浏览器 UA（`Marvis/1.60.3300.408 ... Electron/44.7.0`），
              换成普通 Chrome UA 会被判参数无效
"""
from __future__ import annotations

import base64
import contextlib
import contextvars
import hashlib
import json
import logging
import os
import random
import secrets
import time
import uuid

from . import uskey
from . import uskey_cache
from . import uskey_signer
from . import device_pool

log = logging.getLogger(__name__)

#: 缓存层默认按哪个 model 建条目（调用方没给 model 时用）。
#:
#: 必须与 `MODEL_TABLE` 里的槽位名一致 —— uskey 的 bus_info 签了 model，
#: 换个名字就是另一份签名，缓存分桶也就跟着变。
_DEFAULT_SIGN_MODEL = "deepseek-v4-pro-external"

PLATFORM = "marvis"

#: 单区。Marvis 只有国内站点，没有国际版。
REGIONS = {
    "cn": {
        "label": "腾讯 Marvis",
        "base_url": "https://yybadaccess.3g.qq.com",
    },
}

REALM_IDS = {"cn": "marvis"}

#: 业务签名用的 accessKey —— 硬编码在 Marvis 渲染层，不是密钥管理下发的。
#: 少了它 /v3/* 一律 403，且错误信息只说「签名错误」。
ACCESS_KEY = "fpzkeTlcGLVP37qiOWd29MyaOqaJYxMi"

#: 业务 id，随每个 /v3/* 请求走 `Ual-Access-Businessid`
BUSINESS_ID = "marvis_client"

#: uskey 签名用的 busiid。
#:
#: ⚠ 与 `BUSINESS_ID` 不是一回事：`beacon_get_uskey` 的 busiid 参数
#: 有 9 字节上限（实测 —— 超过 9 字符会让输出从 376 变 392 字节，
#: 服务端按长度校验会判非法）。正版客户端传的是短数字串。
USKEY_BUSIID = "7800255"

#: 两个 OAuth 应用的 app id
QQ_APP_ID = "1903794758"
WX_APP_ID = "wxb650708317d56f88"

#: 模型网关 UA（**必须**是这个，见模块 docstring）
CLIENT_UA = "AsyncOpenAI/Python 2.32.0"

#: 业务接口 UA
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Marvis/1.60.3800.870 Chrome/152.0.7977.130 "
    "Electron/44.7.0 Safari/537.36"
)

#: 客户端版本 —— 用于 uskey 缓存分桶（见 `uskey_identity()`）。
#:
#: ⚠ `Ual-Access-MarvisExt` 里上报的 `clientVersion` 不是这个值，
#: 而是 `EXT_CLIENT_VERSION`（真客户端抓包实测的 .795）；两者差一个小版本，
#: 混用等于自报「另一台机器」。
#:
#: ## 为什么是常量、不探测本机客户端（2026-11-18）
#:
#: 上游会拿它和另外几个指纹交叉校验，报一个不存在的版本等于自曝伪造。
#: 但「去本机客户端目录读版本」这件事本身就是一条**对客户端的依赖**：
#: 网关要能脱离 Marvis 客户端独立跑（换机器、扔服务器、客户端卸载），
#: 那些场景下 `E:\Marvis\Application\*` 根本不存在。
#:
#: 所以取值顺序是：
#:     1. 环境变量 `MARVIS_CLIENT_VERSION` —— 上游改了版本要求时改这个，
#:        不用动代码，也不用装客户端；
#:     2. 下面这个常量 —— 与客户端 1.60.3400.35 同源，实测被上游接受。
#:
#: ⚠ 不要改回「扫描安装目录」。那会让网关在干净机器上探不到版本、
#:    退化成一个可能已失效的兜底值，故障点还藏在客户端装没装上。
#: 2026-12-23 对齐：magpie-marvis-2api v0.3.20 按官方 agent_chat 抓包重录了一组
#: 版本值（`clientVersion 1.60.3800.870` / `clientPlatformVersion 1.60.3800.108` /
#: `osVersion Windows-10-10.0.20348`）。我们原来发的是 1.60.3400.x 一代，
#: 比真机（本机 `D:\Marvis` 是 1.60.3800.795 / main 1.60.38.11）落后一个版本段。
#:
#: 实测口径（2026-12-23 15:4x，本机）：
#:   · 活号 624 用新值 → 200，说明上游接受；
#:   · 死号 623 用新值 → 仍 4100404，说明版本救不了被封账号（账号级判定）。
#: 所以这组值改的是「别自报旧机器」，不是解封手段。
CLIENT_VERSION_FALLBACK = "1.60.3800.870"


def _detect_client_version() -> str:
    """取上报用的版本号 —— **只认环境变量和常量，不碰客户端目录**。

    历史：这个函数一度去扫 `E:\\Marvis\\Application\\*` 和注册表求最新版本。
    在装了客户端的机器上跑得挺好，但它把「网关能不能工作」和「客户端在哪」
    绑在了一起 —— 挪机器就失效。既然目标是不依赖客户端，探测就必须去掉。
    """
    override = (os.getenv("MARVIS_CLIENT_VERSION") or "").strip()
    if override:
        return override
    return CLIENT_VERSION_FALLBACK


CLIENT_VERSION = _detect_client_version()

#: 登录方式 → `Ual-Access-Login-Type`（`/v3/*` 业务接口用这一组）
LOGIN_TYPE = {"QC": "1", "WX": "2", "WXAPP": "2"}

#: 模型网关（`/v1/chat/completions`）的 `Ual-Access-Login-Type`。
#:
#: 真客户端 200 抓包实测发的是 **6**，不是 QC→1 / WX→2 —— 这一处不对，上游按
#: 「设备登录态不可信」直接 4100404，且与请求体无关。业务接口不走这个值
#: （`/v3/*` 那边没有 6 的证据），所以两个入口分开取。
#:
#: 改的是所有模型网关请求的默认值，故留 `MARVIS_LOGIN_TYPE_LLM` 覆盖点：
#: 上游换口径时改环境变量就能回退，不用动代码。
LOGIN_TYPE_LLM = os.environ.get("MARVIS_LOGIN_TYPE_LLM") or "6"


def login_type_header(acct: dict) -> str:
    """`Ual-Access-Login-Type` 的取值：DB 里的登录方式 → 客户端实际发的数字。

    DB 存的是 `QC` / `WX`，header 必须发 `1` / `2` —— 直接透传
    `QC` 会被上游判参数无效（最终表现为 4100404）。已经是数字的原样透传，
    空值按 `1` 兜底。
    """
    raw = str(acct.get("login_type") or "").strip().upper()
    if raw in LOGIN_TYPE:
        return LOGIN_TYPE[raw]
    if raw.isdigit():
        return raw
    return "1"


# ---- 路径 ----
CHAT_PATH = "/v1/chat/completions"
WALLET_PATH = "/v3/marvis_get_wallet"
REFRESH_PATH = "/marvis_client_login/marvis_refresh_token"
OAUTH_PATH = "/marvis_client_login/marvis_oauth"

QQ_AUTHORIZE = "https://graph.qq.com/oauth2.0/authorize"
WX_AUTHORIZE = "https://open.weixin.qq.com/connect/qrconnect"


def base_of(realm: str = "") -> str:
    conf = REGIONS.get(realm or "cn") or REGIONS["cn"]
    return str(conf["base_url"]).rstrip("/")


def chat_url(realm: str = "") -> str:
    return base_of(realm) + CHAT_PATH


def wallet_url(realm: str = "") -> str:
    return base_of(realm) + WALLET_PATH


def refresh_url(realm: str = "") -> str:
    return base_of(realm) + REFRESH_PATH


def oauth_url(realm: str = "") -> str:
    return base_of(realm) + OAUTH_PATH


# ---------------------------------------------------------------------------
# 模型目录
# ---------------------------------------------------------------------------
#: `[槽位 id, 显示名, 上下文, 能力]`
#:
#: **真实模型名不能直接当 `model` 传**（上游回 400 无效模型 id），只能填槽位名；
#: 显示名是给人看的真实模型名。槽位表来自 Marvis 的 `config_defaults.yaml`
#: 注册表，只列真实存在的，不猜、不补。
#:
#: 不列 `file-auto` / `computer-auto` / `browser-auto` / `app-auto`：实测这四个
#: 全部路由到与 `main-auto` 相同的模型，列出来只会在列表里重复同名条目。
#:
#: ⚠ 这份表是**按实测收敛过**的（2026-11-09，真实账号逐个打通）：
#: 只保留确实能出字的槽位。上游按账号等级下发模型权限，免费号拿不到的那几个
#: 在 `UNAVAILABLE_SLOTS` 里留档，换高等级账号时可以搬回来。
MODEL_TABLE = (
    # ── DeepSeek ──
    ("main-auto", "deepseek-v4-1-flash-261017", 1_000_000,
     # vision：2026-11-23 直连上游实测，带 data URL 图片问「左半右半各什么
     # 颜色」，答「红色，蓝色」；反向配色答反、无图时明确回「没有收到截图」
     # —— 这个模型本来就是多模态的。
     {"reasoning": True, "tools": True, "vision": True}),
    # ⚠ 2026-12-18 实测：**槽位名还是老的，后端已经不是 Pro 了**。
    # 拿这个槽位打一发，上游回报 `model=deepseek-v4.1-flash-external`
    # （且带 `venusMarker`）。名字里的 `pro` 现在只说明「这个槽位曾经绑
    # Pro」——对外再写 Pro 就是在骗选模型的人。
    #
    # 槽位名不能跟着改（改了就是 400 无效模型 id），所以：显示名按实测
    # 改成真实后端 + 槽位标注，可读名仍是 `deepseek-v4-pro`，存量客户端
    # 配置照旧能打通。
    ("deepseek-v4-pro-external", "deepseek-v4.1-flash-external（pro 槽位）",
     1_000_000, {"reasoning": True, "tools": True}),
    # 同上：上游回报 `model=deepseek-v4-flash-volcengine`（火山引擎通道）。
    ("hy3-preview-agent", "deepseek-v4-flash-volcengine", 1_000_000,
     {"reasoning": True, "tools": True}),
    # ── 2026-12-18 上游新增，真实账号逐个实测（均 200 出字）──
    #
    # 为什么必须手抄：Marvis 的模型网关**没有** `/v1/models`（见
    # `client.list_models`），目录只能人工维护。上游加了槽位不会通知任何
    # 人，缺一条的现场表现就是「目录里查不到、但直接发 model 能出字」。
    # 这一批是 2026-12-18 冒出来的三个（外加 `hy4-flash`，见下）。
    #
    # `deepseek-v4.1-flash-external` 是 DeepSeek 官方通道（回报带
    # `venusMarker`，实测 0.9s 出字，显著快于 main-auto）。
    # vision 实测过，与 main-auto 同一套判据：64×64 左红右蓝图答
    # 「红色，蓝色」。
    ("deepseek-v4.1-flash-external", "deepseek-v4.1-flash-external", 128_000,
     {"reasoning": True, "tools": True, "vision": True}),
    # 混元系（上游回报 `model=hy4`）。上下文按 128_000 保守登记 ——
    # **未实测上限**，宁小不大：标大只会让网关放过去、然后在生成中途被
    # 上游截断，比本地先拒更难查。
    #
    # vision 同样实测过：两次独立请求都答对「红色 蓝色」。模型**自述**
    # 「不具备图像识别能力」是元认知错误，判能力看实际出图结果。
    ("hy4", "hy4", 128_000,
     {"reasoning": True, "tools": True, "vision": True}),
    # `hy4-preview` 上游回报 `model=hy4` —— 预览版与正式版同一后端。
    # 仍保留独立条目：客户端会按这个名字调，且实测响应更快。
    #
    # ⚠ 显示名**不能**写成 `hy4`：`SLOT_BY_DISPLAY` 是 {显示名: 槽位}，
    # 两条同显示名会让后写的那条盖掉先写的，发 `hy4` 反而落到 preview。
    #
    # ⚠ 聚合视图（不带 `X-Platform` 的 `/v1/models`）里看不到
    # `hy4-preview-marvis`：`model_alias.canonical_key()` 会把 `-preview`
    # 当噪声后缀剥掉，于是 hy4 与 hy4-preview 归成同一组，而聚合对
    # 「同平台同组」只保留第一条（`by_platform.setdefault`），marvis 的
    # preview 被同平台的 `hy4` 顶掉。这是聚合策略的既有行为，不是这里配错；
    # 要拿 preview 就带 `X-Platform: marvis`，那个视图是完整的。
    ("hy4-preview", "hy4-preview", 128_000,
     {"reasoning": True, "tools": True, "vision": True}),
    # 上游回报 `model=hy4-flash`。下面 `hy3-preview-agent-real` 现在也
    # 路由到这个后端。2026-12-24 腾讯云把 Hy4 flash 静默升级为 Hy4.1 flash，
    # **API model id 不变**（官方公告 + 真号实测均回显 `hy4-flash`），
    # 所以槽位继续叫 `hy4-flash`，显示名按上游 `/v3/marvis_get_config`
    # 下发的 `model_show_desc` 更新为 Hy4.1 flash。
    ("hy4-flash", "Hy4.1 flash（hy4-flash 槽位）", 128_000,
     {"reasoning": True, "tools": True, "vision": True}),
    # 2026-12-18 实测：这个槽位回报 `model=hy4-flash`（不再是 hy3）。
    # 可读名保留 `hy3` 给存量配置；显示名带槽位标注，避免和上面
    # `hy4-flash` 撞成同一个键。
    ("hy3-preview-agent-real", "hy4-flash（hy3 槽位）", 1_000_000,
      {"reasoning": True, "tools": True}),
    # ── 其他厂商 ──
    ("hunyuan-turbos-vision", "HY-Vision-2.0-instruct", 32_000,
     {"vision": True}),
)

#: 客户端目录里有、但**当前等级账号调不动**的槽位。
#:
#: 实测（2026-11-09）这三个一律回 `{"code":4130001,"msg":"...无效模型id"}`，
#: 不是本网关的问题也不是参数问题 —— 是上游按账号等级下发的权限。
#:
#: 为什么不直接删掉：换到高等级账号时把它们从这张表搬回 `MODEL_TABLE` 即可，
#: 不用再去翻上游注册表。
UNAVAILABLE_SLOTS = {
    "claude-sonnet-4-6": "claude-sonnet-4-6（实测 4130001 无效模型id，需更高等级账号）",
    "claude-opus-4-6": "claude-opus-4-6（实测 4130001 无效模型id，需更高等级账号）",
    "gpt-5.4": "gpt-5.4-2026-03-05（实测 4130001 无效模型id，需更高等级账号）",
}

DEFAULT_OUTPUT_TOKENS = 32_000

#: 默认模型槽位（智能路由兜底）
DEFAULT_MODEL = "main-auto"

#: 槽位名 → 显示名
DISPLAY_BY_SLOT = {slot: name for slot, name, _ctx, _cap in MODEL_TABLE}
#: 显示名 → 槽位名
SLOT_BY_DISPLAY = {name: slot for slot, name, _ctx, _cap in MODEL_TABLE}

#: 槽位名 → **对外可读名**（客户端 / 控制台看到的模型名）。
#:
#: 为什么需要这一层：`main-auto` 是上游的**槽位名**（它只认这个），但把它
#: 当成模型名展示给用户是荒谬的 —— 用户在客户端里看到 `main-auto-marvis`
#: 完全不知道背后是 DeepSeek V4.1 Flash（2026-11-15 用户当场质疑）。
#: 而 `deepseek-v4-pro-external` 看着像模型名，所以只有 `main-auto` /
#: `hy3-preview-agent` 这几个槽位名「露馅」，表现为「Pro 没问题、Flash 有问题」。
#:
#: 映射到**真实模型名**后：
#:   * `/v1/models` 的 `id` 是 `deepseek-v4.1-flash`（+ 平台后缀）；
#:   * 客户端发这个名字时，`models_router.MODEL_NAME_MAP['marvis']` 的反查
#:     会把它换回槽位名再打上游（与 Qoder 的 `dfmodel` 同一套机制）。
READABLE_BY_SLOT = {
    "main-auto": "deepseek-v4.1-flash",        # deepseek-v4-1-flash-261017
    # 这两个可读名**故意不改**：存量客户端配置里写的就是它们，改了等于
    # 让老配置 404。它们背后的真实后端已在 MODEL_TABLE 的显示名里标清。
    "deepseek-v4-pro-external": "deepseek-v4-pro",   # 后端实为 v4.1-flash-external
    "hy3-preview-agent": "deepseek-v4-flash",  # 后端实为 v4-flash-volcengine
    "hy3-preview-agent-real": "hy3",
    "hunyuan-turbos-vision": "hunyuan-vision-2.0",   # HY-Vision-2.0-instruct
    # 2026-12-18 新增：名字本身就是可读形态，恒等映射 —— 显式写出来是为了
    # 让 `readable_model_id()` 不依赖 fallback，也让「两张表必须一致」这条
    # 约束有东西可查（见 tests/test_marvis_catalog_consistency.py）。
    "deepseek-v4.1-flash-external": "deepseek-v4.1-flash-external",
    "hy4": "hy4",
    "hy4-preview": "hy4-preview",
    "hy4-flash": "hy4-flash",
}
#: 可读名 → 槽位名（反查；大小写不敏感）
SLOT_BY_READABLE = {name.lower(): slot for slot, name in READABLE_BY_SLOT.items()}
#: 小写槽位名 → 槽位名（客户端把模型名大写化时也要能认）
SLOT_BY_LOWER = {slot.lower(): slot for slot in DISPLAY_BY_SLOT}
#: 上游真实模型名 → 槽位名（`deepseek-v4-1-flash-261017` → `main-auto`）。
#: 客户端从文档/别处抄来上游真名时也要能打，否则只能靠人肉换算槽位。
SLOT_BY_UPSTREAM = {name.lower(): slot for slot, name, _c, _cap in MODEL_TABLE}
#: 客户端/上游文案名 → 槽位名的补充别名。**上游不认这些名字**，本地归一后
#: 统一发槽位；新名字由 `scripts/sync_marvis_model_catalog.py` 同步写入
#: `catalog_overlay.json`，不必每次手改这里。
#: ⚠ 只放「与槽位名不同」的别名：槽位名本身已由 `SLOT_BY_LOWER` 处理，
#: 放进这里会抢在 `ALIAS_BY_INDEX` 前面，让旧数字下标错位。
MODEL_ALIASES = {}


def _load_catalog_overlay() -> dict:
    """读上游同步下来的目录覆盖层（缺失/损坏时静默忽略，静态表兜底）。

    同步脚本 `scripts/sync_marvis_model_catalog.py` 从
    `/v3/marvis_get_config` 拉取 `model_show_desc` 并写入同目录的
    `catalog_overlay.json`。覆盖层只改显示名和别名，不动槽位 id ——
    上游换展示文案时同步一次即可，不需要再改代码。
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "catalog_overlay.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


_OVERLAY = _load_catalog_overlay()
SLOT_NAMES_LOWER = {s.lower() for s in DISPLAY_BY_SLOT}
for _slot, _display in (_OVERLAY.get("display_overrides") or {}).items():
    if _slot in DISPLAY_BY_SLOT and isinstance(_display, str) and _display:
        DISPLAY_BY_SLOT[_slot] = _display
        SLOT_BY_DISPLAY[_display] = _slot
        SLOT_BY_UPSTREAM[_display.lower()] = _slot
for _alias, _slot in (_OVERLAY.get("aliases") or {}).items():
    if (_slot in DISPLAY_BY_SLOT and isinstance(_alias, str) and _alias
            and _alias.lower() not in SLOT_NAMES_LOWER):
        MODEL_ALIASES[_alias.lower()] = _slot

#: 旧版把目录存成数组下标（"0"…"7"），保留映射让老路由继续可用
ALIAS_BY_INDEX = {str(index): slot for index, (slot, *_rest) in enumerate(MODEL_TABLE)}

#: 已确认持续失败、本地直接拦掉的模型（上游 500 RPC / 空响应）
UNAVAILABLE_MODELS = frozenset({"kimi-k2.5"})


def canonical_model_id(model) -> str:
    """把用户传的 model 归一成上游槽位名。

    认四种写法：可读名（`deepseek-v4.1-flash`）/ 上游真实名
    （`deepseek-v4-1-flash-261017`）/ 旧数字下标（`"0"`）/ 已是槽位（`main-auto`）。
    前两种是**对外**的写法，后两种是历史与内部的写法，四条路都得通。
    """
    raw = str(model or "")
    if not raw:
        return raw
    idx = ALIAS_BY_INDEX.get(raw)
    if idx:
        return idx
    alias = MODEL_ALIASES.get(raw.strip().lower())
    if alias:
        return alias
    return (SLOT_BY_DISPLAY.get(raw)
            or SLOT_BY_READABLE.get(raw.strip().lower())
            or SLOT_BY_LOWER.get(raw.strip().lower())
            or SLOT_BY_UPSTREAM.get(raw.strip().lower())
            or raw)


def readable_model_id(model) -> str:
    """槽位名 → 对外可读名（查不到就原样返回）。"""
    slot = canonical_model_id(model)
    return READABLE_BY_SLOT.get(slot, UNAVAILABLE_SLOTS.get(slot, slot))


def display_model_id(model) -> str:
    slot = canonical_model_id(model)
    return DISPLAY_BY_SLOT.get(slot, UNAVAILABLE_SLOTS.get(slot, slot))


def is_unavailable_model(model) -> bool:
    """本地就要拦掉的模型：显式 denylist + 当前等级拿不到的槽位。"""
    slot = canonical_model_id(model).strip()
    if slot.lower() in UNAVAILABLE_MODELS:
        return True
    return slot in UNAVAILABLE_SLOTS


def models_catalog(realm: str = "") -> list[dict]:
    """模型目录（供 `/v1/models` 与选号排序用）。

    `id` 用**槽位名**（`main-auto`），因为：

      * 上游只认槽位名 —— 发真实模型名会 400 无效模型 id；
      * MiraiHub 的 `model_configs.model_id` 就是用户写进 `model` 字段的值，
        dispatch 也按它校验「模型属不属于这个平台」。

    真实模型名放 `name`（卡片上显示的就是实际在跑什么），不放进 `id`。

    ## ⚠️ `id` 也不能是**槽位名**（2026-11-15 修）

    改造前 `id` 直接给槽位名，于是客户端里出现 `main-auto-marvis`——
    用户完全看不出这是 DeepSeek V4.1 Flash（真人反馈原话：
    「怎么模型能叫这个名称呢？它不是 deep sea V4.1 Flash 吗」）。
    `deepseek-v4-pro-external` 恰好长得像模型名，所以只有 Flash 那几个
    「露馅」，表现为「Pro 没问题、Flash 有问题」。

    现在 `id` 给**可读名**（`deepseek-v4.1-flash`），槽位名只留在 `api_id`
    里给上游用；客户端发可读名进来，`canonical_model_id()` 会换回槽位。
    """
    out = []
    for slot, _name, context, cap in MODEL_TABLE:
        out.append({
            "id": readable_model_id(slot),
            "api_id": slot,
            "name": DISPLAY_BY_SLOT.get(slot, _name),
            "context": context,
            "max_output": DEFAULT_OUTPUT_TOKENS,
            "reasoning": bool(cap.get("reasoning")),
            "tools": bool(cap.get("tools")),
            "vision": bool(cap.get("vision")),
            "searches": bool(cap.get("search")),
        })
    return out


# ---------------------------------------------------------------------------
# 设备指纹
# ---------------------------------------------------------------------------
#: uskey 的字节长度（上游按长度校验格式）
USKEY_BYTES = 376

#: 签名器不可用的异常（`uskey_signer` 定义，这里做个转发别名）。
#:
#: 放这个别名是为了让上层只 import `endpoints` 就够，不用再引 `uskey_signer`，
#: 也避免调用方写成 `endpoints.uskey_signer.SignerUnavailable` 那种绕路。
SignerUnavailable = uskey_signer.SignerUnavailable


def uskey_fail_closed() -> bool:
    """签名不可用时是否 **fail-closed**（默认开启）。

    `MARVIS_USKEY_FAIL_CLOSED=0` 可退回旧行为（随机填充）。

    保留开关的理由：探针脚本要复现「随机 uskey → 4100404」的历史现象，
    那种场景**必须**能造出随机指纹；但线上主路径要的是反过来 ——
    宁可 503，也不要拿随机指纹去撞风控并污染账号池。
    """
    raw = (os.getenv("MARVIS_USKEY_FAIL_CLOSED") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def uskey_of(*, openid: str = "", busiid: str = USKEY_BUSIID,
             conversation_id: str = "", response_id: str = "",
             scene: str = "", model: str = "", nonce: str = "",
             agent_tag: str = "") -> str:
    """现签一个 uskey —— 直调本机 Beacon SDK，与正版客户端同源。

    走 `uskey_signer`：DLL 在就用 `beacon_get_uskey` 真签，
    不在就退回 376 字节随机填充（网关不断链，只在日志留 WARNING）。

    ⚠ `busiid` 必须 ≤ 9 字符，否则输出会多 16 字节。
    """
    return uskey_signer.uskey(
        openid=openid,
        busiid=busiid[:9],
        conversation_id=conversation_id,
        response_id=response_id,
        scene=scene,
        model=model,
        nonce=nonce,
        agent_tag=agent_tag,
    )


def uskey_status() -> dict:
    """uskey 签名器 + 设备串池的状态（控制台 / 自检用）。

    `device_pool` 那一段回答的是「这台机器还能不能自己造设备身份」：
    `depth` 掉到 0 且 `mint_fail` 在涨，说明生成器（或它的出口）出问题了，
    此时请求会退回真值表里的旧设备串 —— 那条必然 4100404，
    所以要在这里先看见，而不是等用户看到 503。
    """
    state = dict(uskey_signer.status())
    state["per_request_device"] = _per_request_device()
    state["device_pool"] = device_pool.stats()
    return state


#: 本次请求**强制**换设备串（只给「同号换设备重试一次」用）。
_FORCE_FRESH: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "marvis_force_fresh_device", default=False)


@contextlib.contextmanager
def force_fresh_device():
    """在 `with` 范围内，下一次签名一定现取一枚新设备串。

    用途：上游回 4100404 时，同账号、同出口、同 body 重试一次 ——
    只换设备身份，不换号、不重放给别的号（那才是风控最敏感的形状）。
    """
    token = _FORCE_FRESH.set(True)
    try:
        yield
    finally:
        _FORCE_FRESH.reset(token)


def _per_request_device() -> bool:
    """「每个请求一枚新设备串」—— **默认开**，`MARVIS_QIMEI_PER_REQUEST=0` 关。

    ## 为什么默认开（2026-12-25 实测，真号真上游）

    上游把设备串收紧成**消耗品**了：

        · 同一枚 qimei36 前 2 条请求 200，第 3 条起固定
          `403 {"code":4100404,"msg":"请求被风控拦截"}`（等 180 秒不恢复）；
        · 同一账号每请求换新串：20 条连发 **20/20 全 200**（零间隔）；
        · 真机客户端也栽在这上面：qimei.dll 只给一枚静态串，所以
          `qimei_debug_*.log` 里第一条能出字、之后一直「当前环境有误」。

    「一号一设备」的旧形态（真值表里存一行长期复用）在新规则下等于
    「第一个请求就把这台设备用光了」，后面全是 4100404 → 网关侧表现成
    503「防控设备异常」。所以默认值必须是「每请求换」。

    关掉的场景只有一个：本地拿真机抓的静态设备串做对照实验。

    ## 显式值优先，没设时按「有没有生成器」判

        `MARVIS_QIMEI_PER_REQUEST=0`  → 关（对照实验 / 回滚）
        `MARVIS_QIMEI_PER_REQUEST=1`  → 开
        没设                          → **配了生成器才开**

    最后一条是为了不把没配生成器的环境（单测、纯净装机、只做接口冒烟
    的机器）拖进网络：没配 `QIMEI_PYTHON_GENERATOR_CONFIG` 也没有
    `QIMEI_GEN_URL` 时，现签必然失败，每请求都白等一个超时才回退 ——
    那种环境保持旧行为反而正确。
    """
    raw = (os.getenv("MARVIS_QIMEI_PER_REQUEST") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    return bool((os.getenv("QIMEI_PYTHON_GENERATOR_CONFIG") or "").strip()
                or (os.getenv("QIMEI_GEN_URL") or "").strip())


def _generate_fresh_device() -> str:
    """现生成一枚 qimei36 并**立刻用于本次请求**（失败返回空串）。

    ## 为什么不能走预热池（2026-12-25 实测，对齐 magpie-marvis-2api 0.4.4）

    上游 2026-12-23 起要求「qimei36 刚申请就要用上」：

        · 现生成 → 立刻发：5 个账号 × 6~8 条连发全 200；
        · 预热池里提前签好、放几秒再发：同账号第 1~2 条 OK、第 3 条起
          4100404，甚至整批全 403 —— 串本身合法，但已经「不新鲜」。

    `device_pool.take()` 已改为同步现签现用（不预热、不缓存），这里只做
    一次出队，约 0.4~1.5s / 次（含一次 `snowflake.qq.com/ola/v2` 往返）。

    失败只在日志留 warning 并返回空串，让调用方回退账号既有设备；不在
    请求路径上做退避重试（旧版 5/15/25/35 秒会把请求挂到 80 秒）。
    """
    value = device_pool.take()
    if value:
        return value
    state = device_pool.stats()
    log.warning("现签设备串失败（mint_fail=%s last_error=%r），回退账号既有设备",
                state.get("mint_fail"), state.get("last_error") or "")
    return ""


def _signing_device(acct: dict) -> tuple[str, bytes | None]:
    """本次请求要用的设备串 —— **真值表优先，派生兜底**。

    优先级：

        1. `QIMEI_TABLE_PATH` / 状态表里这个账号的**已注册真实设备串**
        2. 按账号派生（`core/device.py`，结构合法但上游没见过的"虚拟设备"）

    只有真值表命中才在这里定值；没命中返回 `("", None)`，交给 `uskey_signer`
    走它原来的 `device.for_account(openid)` 派生 —— 「表里没有」的账号设备串
    与改动前完全一致，不会因为这次修复悄悄换一台设备。

    调用方拿到后**必须原样**传给 `uskey_signer.sign_for()`，再用同一份值写
    header —— 三处（header + TLV 两处）任何一处自己重算一遍都会不一致。
    """
    key = uskey.account_key_of(acct)

    # 每请求换设备串：上游对一枚设备串只放行一次（见 _per_request_device）。
    if _per_request_device() or _FORCE_FRESH.get():
        fresh = _generate_fresh_device()
        if fresh:
            try:
                return fresh, uskey.dev18_for(key or fresh, fresh)
            except ValueError:
                return fresh, None

    if not key:
        return "", None
    try:
        qimei = uskey.table_device(key)
    except (ValueError, uskey.SidecarError) as exc:
        log.debug("真值表读取失败，交给签名器自己派生：%s", exc)
        return "", None
    if not qimei:
        return "", None
    try:
        return qimei, uskey.dev18_for(key, qimei)
    except ValueError as exc:
        log.warning("真值表里的设备串不可用（%s…）：%s", qimei[:8], exc)
        return qimei, None


def _device_of_signed(signed: str, fallback: str = "", openid: str = "") -> str:
    """从**签好的 uskey 字节里**读回真正写进 TLV 的设备串。

    remote / dll 两条签名路径用自己的设备串签，本地算不出来；所以 header 以
    签出来的字节为准 —— 这样「header 的 qimei36」与「TLV 两处设备段」是同一
    份字节，不可能再错位。解不出来才退回解析值 / 派生值。
    """
    try:
        from . import uskey_local

        tlv = uskey_local.decode_uskey(str(signed or ""))["tlv"]
        start = uskey_local.OFF_QIMEI1
        raw = tlv[start:start + 18]
        if len(raw) == 18 and any(raw):
            return raw.hex()
    except Exception:  # noqa: BLE001 - 解不了不是故障，往下兜底
        log.debug("uskey 解不出设备串，退回本地解析值", exc_info=True)
    return fallback or _local_device_of(openid)


def uskey_identity(acct: dict, *, scene: str = "", agent_tag: str = "",
                   conversation_id: str = "", response_id: str = "",
                   model: str = "", busiid: str = USKEY_BUSIID) -> dict:
    """本次请求要用的**整组身份四件套** —— uskey / nonce / conv / rid。

    ## 为什么必须打包返回（2026-11-18 事故）

    改造前的样子是：`marvis_ext()` 内部读缓存拿到 (uskey, nonce, conv, rid)，
    用这一组签出 uskey；而 `llm_headers()` 那边**自己**又生成了新的
    conv/rid 放进请求头。

    结果：uskey 的 bus_info 里写的是 A 组 id，请求头带的是 B 组 id。
    上游拿 nonce 复核时对不上 —— 直接 403 4100404。
    现场表现就是「网关好好的突然全部 429 风控」，而且改提示词、
    换账号、换 Key 全都没用，因为坏的是身份自证本身。

    实测证据（probe_uskey_validation.py 组 E）：
        旧 uskey 配新 nonce  ->  403
    uskey 和 nonce/conv/rid 是一个不可拆的原子组。

    所以现在只有一个入口产出这组值，谁要发请求就整组拿走，
    不允许任何调用方自己再造一半。
    """
    openid = str(acct.get("openid") or "")
    version = str(acct.get("client_version") or CLIENT_VERSION)
    sign_model = model or _DEFAULT_SIGN_MODEL

    # ------------------------------------------------------------------
    # ① 每请求一枚新设备串（默认路径）
    # ------------------------------------------------------------------
    #
    # 放在 snapshot / 真值表**之前**：那两条都是「一个账号钉死一台设备」的
    # 旧形态，而 2026-12-25 之后上游把设备串变成了消耗品（前 2 条 200，
    # 第 3 条起 4100404）。钉死 = 第一个请求之后全死。
    #
    # 设备串只在这里定一次，uskey（TLV 两处）与 `Ual-Access-MarvisExt.qimei36`
    # 都从 `ident["qimei36"]` 取 —— 三处同源，物理上不可能再错位。
    if _per_request_device() or _FORCE_FRESH.get():
        fresh = _generate_fresh_device()
        if fresh:
            try:
                from . import uskey as account_signer
                from .uskey_local import mint_uskey

                key = account_signer.account_key_of(acct) or openid
                try:
                    dev18 = account_signer.dev18_for(key, fresh) if key else None
                except ValueError:
                    dev18 = None
                cid = conversation_id or str(uuid.uuid4())
                rid = response_id or uuid.uuid4().hex
                nonce = str(uuid.uuid4())
                info = account_signer.bus_info(
                    agent_tag=agent_tag or "main", conversation_id=cid,
                    response_id=rid, scene=scene or "agent_chat",
                    model=sign_model, nonce=nonce, openid=openid)
                signed = account_signer._validate(
                    {"uskey": mint_uskey(fresh, info, dev18), "qimei36": fresh})
                return {"uskey": signed["uskey"], "nonce": nonce,
                        "conversation_id": cid, "response_id": rid,
                        "qimei36": fresh, "guid": str(acct.get("guid") or ""),
                        "client_version": version, "cached": False}
            except Exception as exc:  # noqa: BLE001 - 造不出设备串就退回旧路径
                log.warning("现签设备串失败（%s），退回账号既有设备",
                            type(exc).__name__)

    if (os.getenv("QIMEI_SNAPSHOT_PATH") or "").strip() or os.getenv("QIMEI_MANAGED_IDENTITY") == "1":
        # Explicit snapshot mode must use the assigned account identity. Legacy
        # device-level remote/DLL signers cannot consume that identity.
        try:
            from . import device_identity
            from . import uskey as account_signer
            from .uskey_local import mint_uskey
            context = device_identity.resolve(acct)
            if os.getenv("MARVIS_USKEY_FORCE_SIDECAR") == "1":
                raise ValueError("snapshot signing requires the local backend")
            key = account_signer.account_key_of(acct)
            device = context.qimei36 if context else account_signer.qimei36(key)
            dev18 = context.dev18 if context else account_signer.dev18_for(key, device)
            cid = conversation_id or str(uuid.uuid4())
            if context:
                cid = context.conversation_id(cid)
            rid = response_id or uuid.uuid4().hex
            nonce = str(uuid.uuid4())
            info = account_signer.bus_info(agent_tag=agent_tag or "main", conversation_id=cid,
                                  response_id=rid, scene=scene or "agent_chat",
                                  model=sign_model, nonce=nonce, openid=openid)
            signed = account_signer._validate({"uskey": mint_uskey(device, info, dev18),
                                      "qimei36": device})
            return {"uskey": signed["uskey"], "nonce": nonce,
                    "conversation_id": cid, "response_id": rid,
                    "qimei36": device, "guid": context.guid if context else str(acct.get("guid") or ""),
                    "client_version": version, "cached": False}
        except Exception as exc:
            raise SignerUnavailable("Account device signing is unavailable",
                                    detail="required snapshot identity could not be signed") from exc

    # 设备串在**这一次身份组装**里定死：真值表里已注册的真实设备优先，
    # 没有才按账号派生。签名与 header 共用这一份 —— 别再各自算一遍。
    device_qimei, device_bytes = _signing_device(acct)

    #: 本次真签耗时（毫秒）。只用于日志埋点 —— 不放进返回值的 dict 里，
    #: 因为那份 dict 会被 `marvis_ext()` 序列化成请求头，多一个键就是脏头。
    sign_ms = 0.0

    def _sign(bus_info: str) -> str:
        """签一枚 uskey —— 设备串用 `_signing_device()` 定好的那一份；签不出来返回空串。

        ## 为什么是 `sign_for(…, openid)` 而不是 `_beacon.sign(…)`

        2026-11-19 实测（4 个号 + 新进程各自复现）：

          · `beacon_wrapper.dll` 是**设备级**组件，同一枚 DLL 里
            `beacon_get_qimei()` 永远返回同一串设备号
            （`db4215ebb2ed553ee359779430001461950c`）。4 个账号拿它签，
            TLV 里两处设备段完全一样，上游看到的是「设备 A → 402/403/404/411」
            —— 账号农场形状，先于任何速率特征被判死，回 `4100404`；
          · 长跑进程里 DLL 还会抖出 **264 字节短包**（16:03:48 网关写进
            `uskey_cache.json` 的那条，同 bus_info 在新进程是 376），
            短包解不出 TLV，同样 4100404。

        所以主路径换成 `uskey_signer.sign_for()`：设备串由 `_signing_device()`
        一次定死（真值表命中就用表里的真值，否则按 openid 派生 —— 见
        `core/device.py`），纯 Python mint，长度恒定 376 字节。
        DLL 只在派生路径抛异常时兜底。
        """
        nonlocal sign_ms
        began = time.perf_counter()
        try:
            return uskey_signer.sign_for(busiid, bus_info, openid,
                                         device_qimei=device_qimei,
                                         dev18=device_bytes)
        except Exception as exc:  # noqa: BLE001
            log.warning("uskey 签名失败：%s", exc)
            return ""
        finally:
            sign_ms = (time.perf_counter() - began) * 1000.0

    signed = uskey_cache.get_or_create(
        model=sign_model,
        openid=openid,
        sign_fn=_sign,
        scene=scene or "agent_chat",
        agent_tag=agent_tag or "main",
        conversation_id=conversation_id,
        response_id=response_id,
        client_version=version,
    )

    if signed is not None:
        uskey, nonce, cid, rid = signed
        log.debug("uskey 真签成功 | model=%s | cost=%.2fms", sign_model, sign_ms)
        return {"uskey": uskey, "nonce": nonce,
                "conversation_id": cid, "response_id": rid,
                "client_version": version, "cached": False,
                "qimei36": _device_of_signed(uskey, device_qimei, openid)}

    # ------------------------------------------------------------------
    # 走到这里 = 真签没成。两条路，默认走前者（fail-closed）
    # ------------------------------------------------------------------
    if uskey_fail_closed():
        # 不造随机 uskey、不发请求。理由见 `uskey_signer.SignerUnavailable`：
        # 随机指纹必然 4100404，而 4100404 会被网关记成「这个号被风控」，
        # 环境问题就此变成账号问题，后面全是无效排查。
        state = uskey_signer.status()
        reason = ""
        if isinstance(state, dict):
            reason = str(state.get("error") or state.get("mode") or "")
        raise SignerUnavailable(
            "Marvis 客户端指纹签名不可用，已按 fail-closed 拒绝本次请求"
            "（与 API Key、账号无关）",
            detail=reason[:300],
        )

    # 显式回退到旧行为（MARVIS_USKEY_FAIL_CLOSED=0）：随机填充。
    # 只给探针/复现实验用 —— 随机 uskey 一定被上游拒。
    log.warning("uskey 签名不可用，按 MARVIS_USKEY_FAIL_CLOSED=0 退回随机填充"
                "（上游会判 4100404，仅用于复现问题）")
    nonce = str(uuid.uuid4())
    cid = conversation_id or str(uuid.uuid4())
    rid = response_id or uuid.uuid4().hex
    uskey = uskey_of(
        openid=openid, busiid=busiid, conversation_id=cid, response_id=rid,
        scene=scene, model=model, nonce=nonce, agent_tag=agent_tag,
    )
    return {"uskey": uskey, "nonce": nonce,
            "conversation_id": cid, "response_id": rid,
            "client_version": version, "cached": False,
            "qimei36": _device_of_signed(uskey, device_qimei, openid)}


def _local_device_of(openid: str) -> str:
    """这个账号在 **TLV 里实际用的**设备串，供 header 复用。

    ## 为什么必须有这个函数

    TLV 载荷里有两处 18 字节设备段（`OFF_QIMEI1` / `OFF_QIMEI2`），
    header `Ual-Access-MarvisExt.qimei36` 是第三处 —— 三处**必须完全一致**。
    签名侧走 `device.for_account(openid)`（按账号派生），而 header 侧原来
    走 `ext_qimei36()` → `uskey.qimei36()`（**无参**）→ 没有 `MARVIS_QIMEI36`
    就抛异常 → 返回空串 → header 里根本不带这个键。

    上游看到的就是「TLV 有设备串、header 没有」，两处自相矛盾。
    这个函数让 header 直接取签名侧同一份值，从根上保证三处一致。

    注意：本次改动**只保证一致性**，是否因此影响上游判定尚未验证 ——
    实测修复前后上游都回 4100404（且换出口 IP、换签名方式、换真机 qimei
    均无效），成因另查。

    ⚠ 2026-11-29 起这里只是**最后的兜底**：主路径是 `uskey_identity()` 里
    `_signing_device()` 解析出的那一份（真值表 / snapshot 优先），签名后
    再由 `_device_of_signed()` 从 TLV 读回来。上游后续再给 `_local_device_of`
    换实现（或整段覆盖本文件）时，**不要**让它顶替 `uskey.qimei36(key)` ——
    它会丢掉真值表，把已注册设备串换成派生串，marvis 立刻回到 4100404。

    显式覆盖（`MARVIS_QIMEI36`）仍然优先 —— 走 `device.for_account` 时
    它已经在里面生效了，所以这里不需要再判断一次。
    """
    try:
        from . import device

        qimei, _dev18 = device.for_account(str(openid or ""))
        return qimei
    except Exception:  # noqa: BLE001 - 派生失败就当没有，绝不编一个值
        log.debug("按账号派生 qimei36 失败", exc_info=True)
        return ""


#: `Ual-Access-MarvisExt` 上报的客户端标识 —— 这一组是对着真客户端 200 抓包
#: 逐项对齐过的值，改任何一个都必须重新实测。
#:
#: 2026-11-18 抓包对照：osVersion 真机是 .29695（此前发 .26200，差一个大版本，
#: 等于自报「另一台机器」）；reqScene 真机是 0；真机还带 clientPlatform /
#: clientPlatformVersion 两个键 —— 少了它们等于只报了半台机器。
#: 2026-12-23 按 magpie-marvis-2api v0.3.20（官方 agent_chat 抓包）对齐。
#: 上一版是 .29695 / 1.60.3400.795 / 1.60.3400.35 —— 版本段比真机旧一代。
EXT_OS_VERSION = "Windows-10-10.0.26200"
EXT_CLIENT_VERSION = "1.60.3800.870"
EXT_CLIENT_PLATFORM = "Windows"
EXT_CLIENT_PLATFORM_VERSION = "1.60.3800.108"
EXT_REQ_SCENE = 0
EXT_TASK_TYPE = "user"


def ext_qimei36() -> str:
    """`Ual-Access-MarvisExt` 里的设备串 —— **只认**上游 `uskey.qimei36()`。

    上游 `uskey.qimei36()` 是**无参**的，设备串只有一个来源：部署方通过
    `MARVIS_QIMEI36` 显式提供的 36 个 hex。**不要**按账号派生 —— 按号派生会让
    同一个账号在不同节点上报不同设备，等于自报「设备簇异常」，正是 4100404 的
    触发面。取不到时返回空串，调用方**不写这个键**，绝不编一个值。
    """
    try:
        return uskey.qimei36()
    except (ValueError, uskey.SidecarError):
        return ""


def marvis_ext(acct: dict, *, scene: str = "", agent_tag: str = "",
               conversation_id: str = "", response_id: str = "",
               model: str = "", busiid: str = USKEY_BUSIID,
               identity: dict | None = None) -> str:
    """`Ual-Access-MarvisExt` 的值 —— 紧凑 JSON，**不能有空格**（服务端按原文比对）。

    `identity` 给了就直接用（调用方已经拿过整组四件套，避免重复签）；
    没给就现取一份。

    ⚠ 请求头里的 `Marvis-Conversation-ID` / `Marvis-Response-ID` 必须
    取自**同一个 identity**，否则 uskey 与头对不上会 403 —— 见
    `uskey_identity()` 的说明。

    键序照真客户端 200 抓包：qimei36 → osVersion → guid → uskey → nonce →
    reqScene(0) → taskType → clientVersion → clientPlatform →
    clientPlatformVersion → isIoa。`json.dumps` 保持插入序，不要加 sort_keys
    —— 服务端按原文比对。
    """
    ident = identity or uskey_identity(
        acct, scene=scene, agent_tag=agent_tag,
        conversation_id=conversation_id, response_id=response_id,
        model=model, busiid=busiid,
    )
    payload = {
        "osVersion": EXT_OS_VERSION,
        "guid": ident.get("guid", str(acct.get("guid") or "")),
        "uskey": ident["uskey"],
        "nonce": ident["nonce"],
        "reqScene": EXT_REQ_SCENE,
        "taskType": EXT_TASK_TYPE,
        "clientVersion": EXT_CLIENT_VERSION,
        "clientPlatform": EXT_CLIENT_PLATFORM,
        "clientPlatformVersion": EXT_CLIENT_PLATFORM_VERSION,
        "isIoa": False,
    }
    # 设备串写在最前面 —— 真机键序是 qimei36 → osVersion → guid → …。
    # 取不到就不写这个键：签名器自己会往 TLV 里带设备串，header 里多写一个猜的
    # 值只会造成「两处不一致」。
    device = ident["qimei36"] if "qimei36" in ident else ext_qimei36()
    if device:
        payload = {"qimei36": device, **payload}
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# 鉴权头
# ---------------------------------------------------------------------------
def llm_headers(acct: dict, *, scene: str = "agent_chat",
                agent_tag: str = "main",
                conversation_id: str = "", response_id: str = "",
                model: str = "") -> dict:
    """模型网关请求头（`/v1/chat/completions`）。

    ⚠ 不要签名、不要 Authorization 真实 token —— 这里 `Bearer placeholder`
    是 Marvis agent 自己的写法，鉴权靠 `Ual-Access-*` 那几个头。

    ## 默认值为什么是 agent_chat / main（2026-11-18 三组对照实测）

        网关旧默认 scene=preload_summary + 空 conv/rid  -> 403 4100404
        scene=agent_chat + agent_tag=main + 空 conv/rid -> 403 4100404
        scene=agent_chat + agent_tag=main + 有 conv/rid -> 200 ✅

    → **`Marvis-Conversation-ID` 与 `Marvis-Response-ID` 不能为空**，
      上游把空 id 当非法客户端直接判风控。

    ## ⚠ conv/rid 必须与 uskey 同源（2026-11-18 事故修复）

    改造前这里是「缺省时自己生成一对」：

        conversation_id = conversation_id or str(uuid.uuid4())
        response_id = response_id or uuid.uuid4().hex

    但 `marvis_ext()` 内部读缓存拿到的是**另一组** id 并签进了 uskey。
    于是请求头带 A 组 id、uskey 里写 B 组 id —— 上游复核时对不上，
    直接 403 4100404。

    现在先调 `uskey_identity()` 拿整组四件套，uskey 和这两个头
    取自同一份，物理上不可能再错位。
    """
    ident = uskey_identity(
        acct, scene=scene, agent_tag=agent_tag,
        conversation_id=conversation_id, response_id=response_id, model=model,
    )
    conversation_id = ident["conversation_id"]
    response_id = ident["response_id"]
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": CLIENT_UA,
        "X-Stainless-Lang": "python",
        "X-Stainless-Package-Version": "2.32.0",
        "X-Stainless-OS": "Windows",
        "X-Stainless-Arch": "other:amd64",
        "X-Stainless-Runtime": "CPython",
        "X-Stainless-Runtime-Version": "3.11.9",
        "X-Stainless-Async": "async:asyncio",
        "X-Stainless-Raw-Response": "true",
        # 官方 agent_chat 抓包里带这两个；少了它们是「同一 SDK 的另一套配置」，
        # 属于免费的对齐项（magpie v0.3.20 补齐，2026-12-23）。
        "X-Stainless-Read-Timeout": "600.0",
        "X-Stainless-Retry-Count": "0",
        "Authorization": "Bearer placeholder",
        "Ual-Access-Openid": str(acct.get("openid") or ""),
        "Ual-Access-Access-Token": str(acct.get("access_token") or ""),
        "Ual-Access-Login-Type": LOGIN_TYPE_LLM,
        "Ual-Access-Guid": ident.get("guid", str(acct.get("guid") or "")),
        "Marvis-AgentTag": agent_tag,
        "Marvis-Conversation-ID": conversation_id,
        "Marvis-Response-ID": response_id,
        "Marvis-Scene": scene,
        # 真客户端 200 抓包里这个头恒等于 Marvis-Response-ID（同一个 uuid），
        # 缺了它上游判「请求没带请求 id」→ 4100404。
        "Ual-Access-Requestid": response_id,
        "Marvis-Protocol-Version": "1000",
        "X-Device-GUID": ident.get("guid", str(acct.get("guid") or "")),
        "Ual-Access-MarvisExt": marvis_ext(acct, identity=ident),
    }
    # 真客户端这两者恒等；同一个 rid 已经进了 bus_info 的 marvisResponseID，
    # header 与 uskey 一旦不同源，上游用 nonce 复核立刻失效（403 4100404）。
    assert headers["Ual-Access-Requestid"] == headers["Marvis-Response-ID"] == response_id
    return headers


def ual_signature(query: str, timestamp: str, nonce: str) -> str:
    """`/v3/*` 的签名：`md5(query + timestamp + accessKey + nonce)`。"""
    raw = (query or "") + timestamp + ACCESS_KEY + nonce
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def business_headers(acct: dict, *, query: str, method: str = "GET") -> dict:
    """`/v3/*` 业务接口请求头（带签名）。

    `query` 的取值：GET 是查询串（不含 `?`），POST 是**请求体原文**。
    签名对象必须与实际发出的字节一致，否则 403。
    """
    timestamp = str(int(time.time() * 1000))
    nonce = str(1000 + random.randint(0, 8999))
    return {
        "Accept": "*/*",
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": BROWSER_UA,
        "Ual-Access-Businessid": BUSINESS_ID,
        "Ual-Access-Timestamp": timestamp,
        "Ual-Access-Nonce": nonce,
        "Ual-Access-Signature": ual_signature(query, timestamp, nonce),
        "Ual-Access-Guid": str(acct.get("guid") or ""),
        "Ual-Access-Access-Token": str(acct.get("access_token") or ""),
        "Ual-Access-Login-Type": login_type_header(acct),
        "Ual-Access-Openid": str(acct.get("openid") or ""),
        # 对齐本地客户端 update-api 实证：<guid>-<timestamp>
        "Ual-Access-Requestid": str(acct.get("guid") or "") + "-" + timestamp,
    }


# ---------------------------------------------------------------------------
# 续签请求体
# ---------------------------------------------------------------------------
#: 续签 body 里 `loginType` 的取值：**恒为字面量 `"Marvis"`**。
#:
#: 它不是 `Ual-Access-Login-Type`（那个是 QC→"1" / WX→"2"）。写成 "2" 会回
#: `{"code":-109,"msg":"RefreshToken missing required param (openid, guid, token)"}`
#: —— 「参数明明都给了却说缺参数」的真因就在这一层（2026-11-16 依 magpie
#: 客户端实现复核，见 `refresh_body` docstring）。
REFRESH_LOGIN_TYPE = "Marvis"


def refresh_body(acct: dict) -> str:
    """续签请求体 —— **原样字符串**，签名对象就是这串字节。

    ## 形状是打通的唯一关键（一次嵌套都不能少）

        {"userInfo":{"openId":"…","refreshToken":"…","accessToken":"…",
                     "loginType":"Marvis"}}

    ## 为什么以前一直 -109

    上游读参数的路径是 `body.userInfo.{openId,refreshToken,accessToken}`：

      · 少一层 `userInfo` 嵌套 → 读不到；
      · 字段名写 `openid`（全小写）→ 读不到（要 `openId`）；
      · `loginType` 写成 `"1"` / `"2"`（登录方式码）→ 读不到（要 `"Marvis"`）。

    三种都回同一句 `RefreshToken missing required param (openid, guid, token)`，
    所以从错误文案反推参数位置永远推不出来 —— 必须照客户端自己的形状发。
    """
    payload = {
        "userInfo": {
            "openId": str(acct.get("openid") or ""),
            "refreshToken": str(acct.get("refresh_token") or ""),
            "accessToken": str(acct.get("access_token") or ""),
            "loginType": REFRESH_LOGIN_TYPE,
        },
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def authorize_url(login_type: str = "QC", guid: str = "", state: str = "") -> str:
    """生成授权页地址（用户在浏览器里登 QQ / 微信，拿到 code）。

    ⚠ 三个细节都是实测踩出来的：

      · `redirect_uri` 必须带 `?login_type=XX`，否则服务端取不到登录方式；
      · QQ 的 `state` 必须与渲染层一致是**小数**（`Math.random()*100`），
        写成整数会被判参数无效。
      · **`state` 必须由调用方传进来并原样保存** —— 这个函数以前自己
        `repr(random.random()*100)` 生成一个，而 `auth_start` 又另外算了
        一个存进会话，换码时带的是后者。两者不一致 → QQ 侧判
        `-109 RC_PARAMS_INVALID`（2026-11-15 真机复现），现象就是
        「扫码授权成功了，一提交就报参数无效」。参数一旦传进来，这里
        绝不再改它的值。
    """
    from urllib.parse import urlencode, quote

    redirect = "%s?login_type=%s" % (oauth_url(), login_type)
    if login_type.upper() == "WX":
        params = {
            "appid": WX_APP_ID,
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": "snsapi_login",
            # 微信拿设备 guid 当 state（与 magpie 渲染层一致）
            "state": state or guid or "",
        }
        return WX_AUTHORIZE + "?" + urlencode(params, quote_via=quote)
    params = {
        "which": "Login",
        "display": "pc",
        "response_type": "code",
        "client_id": QQ_APP_ID,
        "redirect_uri": redirect,
        # 兜底也保持「小数」形态：没传 state 时自己算一个，但调用方
        # 应该传 —— 只有它能同时把同一个值存进会话。
        "state": state or new_oauth_state("QQ", ""),
    }
    return QQ_AUTHORIZE + "?" + urlencode(params, quote_via=quote)


def new_oauth_state(login_type: str, guid: str) -> str:
    """本次授权要用的 `state`（`auth_start` / 授权地址 / 换码三处必须一致）。

    QQ：小数（渲染层 `Math.random()*100` 同口径）。
    微信：设备 guid —— 微信会把 state 原样回传给 redirect_uri，用 guid
    既能归因，也保证「授权地址里的 state」＝「回调里的 state」＝「换码时发的
    state」三者完全一致。

    安全（2026-11-28 审查）：state 是 OAuth 的 CSRF 防护令牌，必须不可预测。
    原来用 `random.random()`（Mersenne Twister，可被推断）生成，现改
    `secrets`（CSPRNG），仅保留「0~100 的小数字符串」这一外部形态。
    """
    if str(login_type).upper() == "WX":
        return guid or ""
    return "%.7f" % (secrets.randbelow(100 * 10 ** 7) / 10 ** 7)
