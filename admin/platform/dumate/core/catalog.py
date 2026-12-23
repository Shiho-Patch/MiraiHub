"""模型目录：加载 / 名称映射 / 输出上限 / `dm-auto-model` 档位。

## 目录从哪来

`core/catalog.default.json`（33 个对话入口，来源与 asOf 写在文件头的
`_source` / `_license` / `_asOf` 键里）。**懒加载**：import 本模块不读盘，
第一次调用 `models()` 才打开文件 —— `install()` 只登记 spec，不许做重活。

## 映射 5 步（recon §5.4，顺序命中即停）

1. 在 `cloud_upstream`（实测 7 个上真云端的路由名）→ **原样**
2. 在目录 33 个 id 里 → **原样**
   （客户端自己的路由名，**不许兜底** —— 否则用户选 A 拿到 B 且 200，
   从响应上根本察觉不到）
3. `cloud_aliases` 命中（`glm-5` → `glm-53` 这类同族改名）→ 映射
4. 普通别名表能映到云端名的（`gpt-4o` → `model-text`）→ 用映射结果
5. 其余 → `model-text`（兜底，两边同名同后端）

统一预处理：剥 `[1M]` 后缀（大小写不敏感）；命中
`claude-(sonnet|opus|haiku|fable)(-\\d{1,2})*` 时按通道表改写
（sonnet → `text.L0`、opus → `text.L1`、haiku → `model-text`、fable → `text.L2`）。

## 输出上限为什么不用目录值

目录里的 `limit.output` 是**客户端展示值**，与上游真值可能不同：
`model-text` 展示 384000，而上游 400 错误体声明 393216。
「实测值 > 目录值」—— 所以 `MODEL_CAPS` 优先，目录值次之，
都没有才回落全局 `DEFAULT_MAX_TOKENS`。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

#: 落库 / 记账用的平台名
PLATFORM = "dumate"

#: 全局输出上限兜底（recon §3.2 的 `DUMATE_MAX_MAX_TOKENS`）。
DEFAULT_MAX_TOKENS = 131072

#: 实测「上真云端」的 7 个路由名（第 1 步原样返回）。
#: 判据来自 `X-Dumate-Gw-Realmodel` 响应头与 400 错误体，不是猜的。
CLOUD_UPSTREAM = frozenset({
    "model-text",
    "kimi-k31",
    "glm-53",
    "glm-53-flash",
    "deepseek-v4-pro",
    "deepseek-v41-flash",
    "qwen38-flash",
})

#: 同族改名的云端别名（第 3 步）。
CLOUD_ALIASES = {
    "glm-5": "glm-53",
    "glm-5.3": "glm-53",
    "glm-5.3-flash": "glm-53-flash",
    "deepseek-v4.1": "deepseek-v4-pro",
    "deepseek-v4.1-pro": "deepseek-v4-pro",
    "deepseek-v4.1-flash": "deepseek-v41-flash",
    "kimi-k3.1": "kimi-k31",
    "kimi-k3.1-pro": "kimi-k31",
    "qwen-3.8-flash": "qwen38-flash",
}

#: `dm-auto-model` 的便利别名（裸名 / `-l0` 写法 → 目录里的正式 id）。
#: 上游只认 `dm-auto-model/text.L0` 这种带命名空间的形式，裸名会落第 5 步
#: 兜底成 `model-text` —— 用户明明点了「自动 L1」却跑 L0 后端，属于静默降级。
AUTO_TIER_ALIASES = {
    "dm-auto-model": "dm-auto-model/text.L0",
    "dm-auto-model-l0": "dm-auto-model/text.L0",
    "dm-auto-model-l1": "dm-auto-model/text.L1",
    "dm-auto-model-l2": "dm-auto-model/text.L2",
    "dm-auto": "dm-auto-model/text.L0",
    "dumate-auto": "dm-auto-model/text.L0",
}

#: 档位 → 实测真实后端（recon §5.3，来自 `X-Dumate-Gw-Realmodel` 与 400 错误体）。
#: L0/L1/L2 **不是三个独立模型，是三个自动选路档位**，L1/L2 多收一层溢价，
#: 所以身份与计费都不能合并 —— 这里单独留一张表供记账/排障归因。
AUTO_TIER_BACKEND = {
    "dm-auto-model/text.L0": "deepseek-v4.1-flash-low-latency",
    "dm-auto-model/text.L1": "kimi-k3",
    "dm-auto-model/text.L2": "qwen3.8-max",
    "dm-auto-model/mm.L0": "deepseek-v4.1-flash-low-latency",
    "dm-auto-model/mm.L1": "kimi-k3",
    "dm-auto-model/mm.L2": "qwen3.8-max",
}

#: 实测输出上限（recon §6）。键的两种写法都登记，方便按上游名或裸档名查。
MODEL_CAPS = {
    "model-text": 393216,
    "deepseek-v4.1-flash-low-latency": 393216,
    "dm-auto-model/text.L0": 393216,
    "dm-auto-model/mm.L0": 393216,
    "text.l0": 393216,
    "dm-auto-model/text.L1": 2000000,
    "text.l1": 2000000,
    "dm-auto-model/text.L2": 131072,
    "dm-auto-model/mm.L2": 131072,
    "text.l2": 131072,
    "glm-5": 131072,
}

#: 普通别名（第 4 步）：别的客户端/渠道常发的模型名 → 本平台能跑的一个。
#: 只收「同量级、能力接近」的映射；跨量级宁可兜底 `model-text`
#: （兜底也是本平台的默认档，不会掉到弱模型上）。
COMMON_ALIASES = {
    "gpt-4": "model-text",
    "gpt-4o": "model-text",
    "gpt-4o-mini": "model-text",
    "gpt-4.1": "model-text",
    "gpt-5": "model-text",
    "o1": "model-text",
    "o3": "model-text",
    "o4-mini": "model-text",
    "claude-3-5-sonnet": "dm-auto-model/text.L0",
    "claude-3-7-sonnet": "dm-auto-model/text.L0",
    "gemini-2.5-pro": "model-text",
    "qwen-max": "qwen3.8-max",
    "qwen-plus": "qwen38-flash",
    "qwen-turbo": "qwen38-flash",
    "glm-4": "glm-53",
    "glm-4-plus": "glm-53",
    "kimi": "kimi-k3",
    "moonshot-v1": "kimi-k3",
    "ernie": "model-text",
    "ernie-bot": "model-text",
    "doubao": "model-text",
}

#: `claude-(sonnet|opus|haiku|fable)` 的通道改写（recon §5.4 尾注）。
CHANNEL_REWRITE = {
    "sonnet": "dm-auto-model/text.L0",
    "opus": "dm-auto-model/text.L1",
    "haiku": "model-text",
    "fable": "dm-auto-model/text.L2",
}

_CLAUDE_RE = re.compile(r"^claude-(sonnet|opus|haiku|fable)(-\d{1,2})*$",
                        re.IGNORECASE)
#: `[1M]` 是客户端给长上下文档加的标记，上游不认，必须先剥。
_SUFFIX_RE = re.compile(r"\[\s*1\s*m\s*\]\s*$", re.IGNORECASE)

_CATALOG_LOCK = threading.Lock()
_CATALOG: dict | None = None
#: 上游**真清单**里出现过的 id（由 `gateway._upstream_catalog` 每次拉到后登记）。
#: 作用：这些名字必须**原样透传**，不能被本地别名表改写 —— 例如本账号的清单里
#: 就是 `glm-5`，而 `CLOUD_ALIASES` 会把 `glm-5` 改写成 `glm-53`（那是另一个
#: 套餐里的名字），改完上游直接 404。
_LIVE: set[str] = set()
_LIVE_LOCK = threading.Lock()
#: 400 错误体自学到的上限：`{model: (cap, learned_at)}`，7 天 TTL。
_LEARNED: dict[str, tuple[int, float]] = {}
_LEARNED_TTL = 7 * 86400.0

#: 400 错误体里三条实测文案，覆盖已知各后端的写法。
_RANGE_PATTERNS = (
    re.compile(r"max_tokens\s+range\s+is\s*\[\s*\d+\s*,\s*(\d+)\s*\]", re.I),
    re.compile(r"限制数值范围\s*\[\s*\d+\s*,\s*(\d+)\s*\]", re.I),
    re.compile(r"Range of max_tokens should be\s*\[\s*\d+\s*,\s*(\d+)\s*\]",
               re.I),
    re.compile(r"max_tokens.{0,40}?\[\s*\d+\s*,\s*(\d+)\s*\]", re.I | re.S),
)


# ---------------------------------------------------------------------------
# 目录加载（懒）
# ---------------------------------------------------------------------------
def _load() -> dict:
    global _CATALOG
    if _CATALOG is not None:
        return _CATALOG
    with _CATALOG_LOCK:
        if _CATALOG is not None:
            return _CATALOG
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "catalog.default.json")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            # 目录坏了也不能让网关起不来：只影响 /v1/models 的丰富度，
            # 映射会全走第 5 步兜底（`model-text` 一定存在）。
            raw = {}
        models = raw.get("models") if isinstance(raw, dict) else None
        _CATALOG = {
            "models": models if isinstance(models, dict) else {},
            "asOf": str((raw or {}).get("asOf") or ""),
            "source": str((raw or {}).get("_source") or ""),
            "license": str((raw or {}).get("_license") or ""),
            "excluded": int((raw or {}).get("excluded") or 0),
        }
        return _CATALOG


def models() -> dict:
    """`{id: 条目}`（懒加载）。"""
    return _load()["models"]


def catalog_meta() -> dict:
    """目录元信息（来源 / asOf / 排除数），给 `/api/dumate/models` 用。"""
    info = _load()
    return {"source": info["source"], "license": info["license"],
            "asOf": info["asOf"], "excluded": info["excluded"],
            "count": len(info["models"]),
            "builtin": len(info["models"]), "runtime": len(info["models"])}


def upstream_ids() -> list[str]:
    return sorted(models().keys())


def reload_catalog() -> int:
    """强制重载（目录文件被替换后用）。"""
    global _CATALOG
    with _CATALOG_LOCK:
        _CATALOG = None
    return len(models())


# ---------------------------------------------------------------------------
# 名称映射
# ---------------------------------------------------------------------------
def normalize_name(name) -> str:
    """预处理：去空白、剥 `[1M]` 后缀。"""
    text = str(name or "").strip()
    if not text:
        return ""
    return _SUFFIX_RE.sub("", text).strip()


def _claude_channel(name: str) -> str:
    match = _CLAUDE_RE.match(name)
    if not match:
        return ""
    return CHANNEL_REWRITE.get(match.group(1).lower(), "")


def resolve_model(name) -> str:
    """下游模型名 → 上游 `model` 字段值（5 步，顺序命中即停）。"""
    raw = normalize_name(name)
    if not raw:
        return "model-text"

    # 第 0 步：**上游真清单里有这个名字就原样发**。
    # 别名表是按「通用套餐」写的，和当前账号的清单不一定一致（实测本账号是
    # `glm-5`，而别名表把 `glm-5` 改写成 `glm-53` → 上游 404）。真清单优先级最高。
    if raw in live_ids():
        return raw

    # 预处理：claude-* 按通道改写（改写结果本身就是合法目录 id）
    channel = _claude_channel(raw)
    if channel:
        return channel

    lowered = raw.lower()

    # 1) 实测云端路由 → 原样
    if lowered in CLOUD_UPSTREAM:
        return lowered

    # 2) 目录 33 个 id → 原样（大小写敏感优先，再退不区分大小写）
    table = models()
    if raw in table:
        return raw
    for key in table:
        if str(key).lower() == lowered:
            return str(key)

    # 3) 云端别名 → 映射
    if lowered in CLOUD_ALIASES:
        return CLOUD_ALIASES[lowered]

    # 3b) `dm-auto-model` 便利别名 → 正式档位 id
    if lowered in AUTO_TIER_ALIASES:
        return AUTO_TIER_ALIASES[lowered]

    # 4) 普通别名 → 映射结果（映射结果可能还要再走一次第 3 步）
    mapped = COMMON_ALIASES.get(lowered, "")
    if mapped:
        return CLOUD_ALIASES.get(mapped.lower(), mapped)

    # 5) 兜底：`model-text`（本平台默认档，两边同名同后端）
    return "model-text"


def register_live(ids) -> int:
    """登记上游真清单里的模型 id（`gateway._upstream_catalog` 拉到后调用）。"""
    clean = {str(i).strip() for i in (ids or []) if str(i or "").strip()}
    if not clean:
        return len(live_ids())
    with _LIVE_LOCK:
        _LIVE.update(clean)
    return len(_LIVE)


def live_ids() -> set[str]:
    """当前已知的上游真清单 id（只读副本）。"""
    with _LIVE_LOCK:
        return set(_LIVE)


def alias_target(name) -> str:
    """**显式映射**到的上游名（没映射就返回空串，绝不返回兜底值）。

    与 `resolve_model()` 的区别：后者对未知名字会兜底成 `model-text`，
    这里只回答「有没有一条真的映射规则」。合并内置目录时用它判「这个别名
    在当前账号的清单里是否可用」—— 否则 `gpt-6-2-astra` 会因为兜底到
    `model-text`（live）而被当成可用，点进去 404。
    """
    raw = normalize_name(name)
    if not raw:
        return ""
    lowered = raw.lower()
    if lowered in CLOUD_ALIASES:
        return CLOUD_ALIASES[lowered]
    if lowered in AUTO_TIER_ALIASES:
        return AUTO_TIER_ALIASES[lowered]
    mapped = COMMON_ALIASES.get(lowered, "")
    if mapped:
        return CLOUD_ALIASES.get(mapped.lower(), mapped)
    channel = _claude_channel(raw)
    return channel or ""


def is_known(name) -> bool:
    """这个名字是不是**本平台真认得**（能映射到具体档位，而不是走兜底）。

    ## 为什么需要它（2026-12-23 用户发现 `gpt-6-2-astra-dumate`）

    模型管理页读的是 `model_configs` 表，那里面可能有别的平台同步过来的
    跨平台别名（例如 `gpt-6-2-astra` 打着 `platform=dumate` 的行），但
    **上游 43 条清单里根本没有 gpt-\***。`resolve_model()` 对未知名字会兜底成
    `model-text`，于是「点一个不存在的模型」也能跑通 —— 表面成功、实际偷偷
    降级到默认档，用户付了费还以为用的是 GPT。

    所以调用侧（`services/chat.prepare`）先用本函数判一次：不认识的直接 400，
    别让它静默降级。
    """
    raw = normalize_name(name)
    if not raw:
        return False
    lowered = raw.lower()
    if raw in live_ids():
        return True
    if lowered in CLOUD_UPSTREAM or lowered in CLOUD_ALIASES:
        return True
    if lowered in AUTO_TIER_ALIASES or lowered in COMMON_ALIASES:
        return True
    if _claude_channel(raw):
        return True
    table = models()
    if raw in table:
        return True
    return any(str(key).lower() == lowered for key in table)


def candidate_names(name) -> list[str]:
    """一个请求模型名可能对应的全部上游候选（记账/冷却匹配用）。

    与 `resolve_model` 的区别：那个是「打上游只能发一个」，这里是
    「这个请求在库里可能记成哪些名字」—— 库里的 `model_configs.model_id`
    可能是用户请求的原名，也可能是映射后的上游名，两边都要能查到倍率。
    """
    raw = normalize_name(name)
    out: list[str] = []
    for item in (raw, resolve_model(raw)):
        if item and item not in out:
            out.append(item)
    if raw:
        for key in (raw, raw.lower()):
            if key not in out:
                out.append(key)
    return out


# ---------------------------------------------------------------------------
# 输出上限
# ---------------------------------------------------------------------------
def cap_of(model, *, default: int | None = None) -> int:
    """该模型的输出上限（实测值 > 自学值 > 目录值 > 全局兜底）。"""
    raw = normalize_name(model)
    lowered = raw.lower()
    # 自学值优先：它是从这个模型自己的 400 错误体里读出来的，最可信。
    learned = _LEARNED.get(lowered) or _LEARNED.get(raw)
    if learned and time.time() - learned[1] < _LEARNED_TTL:
        return int(learned[0])
    for key in (raw, lowered):
        if key in MODEL_CAPS:
            return int(MODEL_CAPS[key])
    entry = models().get(raw) or {}
    limit = entry.get("limit") if isinstance(entry, dict) else None
    if isinstance(limit, dict):
        output = limit.get("output")
        if isinstance(output, int) and output > 0:
            return int(output)
    return int(default or DEFAULT_MAX_TOKENS)


def remember_cap(model, cap) -> None:
    """把「从 400 错误体学到」的上限记下来（7 天 TTL）。"""
    raw = normalize_name(model)
    try:
        value = int(cap)
    except (TypeError, ValueError):
        return
    if not raw or value <= 0:
        return
    _LEARNED[raw.lower()] = (value, time.time())
    # 自学表不能无限长：号池被刷模型名时会堆出几万条
    if len(_LEARNED) > 512:
        oldest = min(_LEARNED, key=lambda k: _LEARNED[k][1])
        _LEARNED.pop(oldest, None)


def parse_cap_from_error(text) -> int | None:
    """从 400 错误体里读出该模型的输出上限（读不到返回 None）。"""
    body = str(text or "")
    if not body:
        return None
    for pattern in _RANGE_PATTERNS:
        match = pattern.search(body)
        if not match:
            continue
        try:
            value = int(match.group(1))
        except (TypeError, ValueError):
            continue
        # 明显不合理的值（0 / 上亿）不要落盘污染 clamp
        if 1024 <= value <= 10_000_000:
            return value
    return None


def learn_from_error(model, text) -> int | None:
    """解析 + 落表（调用方在拿到 400 时调一次即可）。"""
    cap = parse_cap_from_error(text)
    if cap:
        remember_cap(model, cap)
    return cap


# ---------------------------------------------------------------------------
# 档位与元信息
# ---------------------------------------------------------------------------
def auto_tier_of(model) -> str:
    """`dm-auto-model` 的档位（`L0` / `L1` / `L2`），不是自动档返回空串。"""
    raw = normalize_name(model)
    if not raw:
        return ""
    match = re.search(r"\.(L[012])$", raw)
    return match.group(1) if match else ""


def auto_tier_backend(model) -> str:
    """档位对应的真实后端（排障/归因用；不确定返回空串）。"""
    return AUTO_TIER_BACKEND.get(normalize_name(model), "")


def meta_of(model) -> dict:
    """目录条目 → 归一化能力描述。"""
    raw = normalize_name(model)
    entry = models().get(raw)
    if not isinstance(entry, dict):
        entry = {}
    limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
    modalities = (entry.get("modalities")
                  if isinstance(entry.get("modalities"), dict) else {})
    inputs = modalities.get("input") if isinstance(modalities.get("input"),
                                                    list) else []
    thinking = (entry.get("thinking")
                if isinstance(entry.get("thinking"), dict) else {})
    return {
        "id": raw,
        "name": str(entry.get("name") or raw),
        "context": int(limit.get("context") or 0),
        "output": int(limit.get("output") or 0),
        "cap": cap_of(raw),
        "tool_call": entry.get("tool_call") is not False,
        "attachment": bool(entry.get("attachment")),
        "vision": "image" in [str(x) for x in inputs],
        "inputs": [str(x) for x in inputs],
        "thinking": str(thinking.get("mode") or ""),
        "auto_tier": auto_tier_of(raw),
        "auto_backend": auto_tier_backend(raw),
        "known": bool(entry),
    }


def models_payload(*, owned_by: str = PLATFORM, only: list[str] | None = None
                   ) -> list[dict]:
    """内置目录 → `/v1/models` 形状（33 条，字段与 qoder 的 `x_qoder` 同构）。"""
    table = models()
    ids = [str(i) for i in (only if only is not None else table.keys())]
    out: list[dict] = []
    for model_id in ids:
        if only is None and model_id not in table:
            continue
        meta = meta_of(model_id)
        out.append({
            "id": model_id,
            "object": "model",
            "created": 0,
            "owned_by": owned_by,
            "name": meta["name"],
            "x_dumate": {
                "display_name": meta["name"],
                "context": meta["context"],
                "max_output_tokens": meta["output"],
                "max_tokens_cap": meta["cap"],
                "tool_call": meta["tool_call"],
                "vision": meta["vision"],
                "attachment": meta["attachment"],
                "modalities": meta["inputs"],
                "thinking": meta["thinking"],
                "auto_tier": meta["auto_tier"],
                "auto_backend": meta["auto_backend"],
            },
        })
    out.sort(key=lambda item: item["id"])
    return out


def upstream_models_payload(raw: dict, *, owned_by: str = PLATFORM) -> list[dict]:
    """把上游 `GET /gateway/apis/v1/models` 的响应转成 `/v1/models` 形状。

    只做形状转换与过滤（recon §9 第 14 条：滤掉 embedding / reranker / ocr /
    mock / image / tmp* / `model-*`（除 `model-text`））—— 上游给的就是
    这个账号**真能调**的清单，比内置目录更准。
    """
    data = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id or not _keep_model(model_id):
            continue
        limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}
        modalities = (item.get("modalities")
                      if isinstance(item.get("modalities"), dict) else {})
        inputs = modalities.get("input") if isinstance(modalities.get("input"),
                                                        list) else []
        thinking = (item.get("thinking")
                    if isinstance(item.get("thinking"), dict) else {})
        out.append({
            "id": model_id,
            "object": "model",
            "created": 0,
            "owned_by": owned_by,
            "name": model_id,
            "x_dumate": {
                "display_name": model_id,
                "context": int(limit.get("input") or 0),
                "max_output_tokens": int(limit.get("output") or 0),
                "max_tokens_cap": cap_of(model_id),
                "tool_call": item.get("tool_call") is not False,
                "vision": "image" in [str(x) for x in inputs],
                "attachment": False,
                "modalities": [str(x) for x in inputs],
                "thinking": str(thinking.get("mode") or ""),
                "auto_tier": auto_tier_of(model_id),
                "auto_backend": auto_tier_backend(model_id),
            },
        })
    out.sort(key=lambda entry: entry["id"])
    return out


#: 上游目录里要剔掉的非对话入口（recon §5.2 的排除规则）。
_EXCLUDE_RE = re.compile(
    r"(embedding|reranker|ocr|llm-mock|^dumate-image|^tmp\d*-)", re.IGNORECASE)


#: `/v1/models` 里每条 `x_dumate.source` 的取值。
SOURCE_UPSTREAM = "upstream"
SOURCE_BUILTIN = "builtin"


def tag_source(rows: list[dict], source: str) -> list[dict]:
    """给条目打上来历（原地写 `x_dumate.source`，不复制）。"""
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        meta = item.get("x_dumate")
        if not isinstance(meta, dict):
            meta = {}
            item["x_dumate"] = meta
        meta["source"] = source
    return rows


def merge_payload(upstream: list[dict] | None, *,
                  owned_by: str = PLATFORM) -> list[dict]:
    """上游真清单 + 内置目录合并（**上游优先，内置补齐**）。

    ## 为什么必须合并（2026-12-23 用户反馈）

    `GET /gateway/apis/v1/models` 是**按账号**裁剪的：有的号只回 3 个档位
    （L0/L1/L2 或两三个 text），于是客户端选模型时只看得到 3 个，
    `deepseek-*` / `glm-*` 这些「上游其实能跑、只是没列给你」的名字一个都选不到。

    内置目录（`catalog.default.json`，33 条）是我们自己维护的候选面：
    补在末尾既不会盖掉上游给的真信息（上下文/多模态/倍速以本条为准），
    又让客户端有名字可选。真正调用时 `resolve_model()` 仍会把不认识的名字
    收敛到能跑的档位，所以多列几条不会变成 400。

    去重口径：**按 id**，上游在前；同 id 以上游那条为准（字段更准）。
    """
    live = tag_source([dict(item) for item in (upstream or [])
                       if isinstance(item, dict)], SOURCE_UPSTREAM)
    if not live:
        return tag_source(models_payload(owned_by=owned_by), SOURCE_BUILTIN)
    seen = {str(item.get("id") or "") for item in live}
    
    # 有真清单时，内置条目只补**确实能落到真清单**的那些：
    #   · 名字本身就在 live 里 → 补（字段以库里为准）
    #   · 有显式别名且目标在 live 里 → 补（如 `glm-5.3` → live 的 `glm-5`）
    #   · 其余一律不补 —— 否则 `gpt-6-2-astra` 会被兜底成 `model-text`（live）
    #     而混进列表，客户端选中后上游 404（2026-12-23 实测）。
    known = live_ids()

    merged = list(live)
    for item in models_payload(owned_by=owned_by):
        if str(item.get("id") or "") in seen:
            continue
        if known:
            model_id = str(item.get("id") or "")
            target = alias_target(model_id)
            if model_id not in known and not (target and target in known):
                continue
        merged.append(item)
    tag_source(merged[len(live):], SOURCE_BUILTIN)
    return merged


def payload_counts(rows: list[dict]) -> dict:
    """条目里上游 / 内置各几条（`/api/dumate/models` 的计数块）。"""
    counts = {SOURCE_UPSTREAM: 0, SOURCE_BUILTIN: 0, "unknown": 0}
    for item in rows or []:
        meta = item.get("x_dumate") if isinstance(item, dict) else None
        source = str((meta or {}).get("source") or "")
        if source in counts:
            counts[source] += 1
        else:
            counts["unknown"] += 1
    counts["total"] = len(rows or [])
    return counts


def _keep_model(model_id: str) -> bool:
    lowered = model_id.lower()
    if _EXCLUDE_RE.search(lowered):
        return False
    # `model-*` 大多是网关内部入口（routing / followup / aiassist / gui-use …），
    # 但 `model-text` 与 `model-tm-*` 是**真对话模型**（tm = 通明档位）：
    # `model-tm-deepseek` 实测能出正文，`model-tm-qwen-small` 同理。
    # 早先一律按前缀剔掉，结果「百度搭子」里看不到 deepseek（2026-12-23 反馈）。
    if lowered.startswith("model-") and not lowered.startswith(
            ("model-text", "model-tm-")):
        return False
    return True
