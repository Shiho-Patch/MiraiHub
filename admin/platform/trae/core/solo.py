"""Trae SOLO / Agent 通道：调 Agent 类模型（`deepseek-v4.1-flash` 等）。

## 为什么必须单独一条通道

Trae 的模型分成两类，**端点不同**：

    chat_v3 / IDE 补全类  -> POST /api/ide/v1/llm_raw_chat
    SOLO / Agent 类       -> POST /api/agent/v3/llm_utils_chat
                             function = solo_work_lite

`deepseek-v4.1-flash`、`glm-5.3-flash`、`kimi-k3` 这些都在**后者**。
拿它们去打 `llm_raw_chat` 会被上游回 `4023 model unknown` ——
错误码看着像「模型不存在」，实际是「这个端点不认识这类模型」。

这条通道只用 access token + 设备身份，**不需要** SQLCipher、
不需要本机 Trae 进程、不需要 AHA 桥。

## 实测（2026-10-30，CN 账号）

    deepseek-v4.1-flash  200 + reasoning_content 流式输出
    glm-5.3-flash        200
    kimi-k3              200
    deepseek-R1          200（这条走 v1 也行，两条通）

参考实现：trae2api / trae2api-hub 的 `trae_solo_chat()`。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import urllib.error
import urllib.request

logger = logging.getLogger("admin.platform.trae.solo")

SOLO_PATH = "/api/agent/v3/llm_utils_chat"
SOLO_HOST_CN = "https://trae-api-cn.mchost.guru"
SOLO_FUNCTION = "solo_work_lite"

#: 参考实现里写死的默认设备身份。
#:
#: 这条通道只校验「这个 token 配一个合法设备」，不要求设备与登录设备一致。
#: 用固定值的好处是号池里所有账号共享同一台"虚拟机"，不会因为本机
#: device_id 变化而失联。真实 device_id 也可以传，二者都通。
DEFAULT_DEVICE_ID = "1149420231460112"
DEFAULT_MACHINE_ID = "d979d81c1deda7a803cb6b76be69cff63b40dd24ea60d3fabbd865607f7ee695"
DEFAULT_APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"

#: 「这个账号的 `llm_utils_chat` 已被**端点级拒绝**」的记忆（uid -> 到期时间戳）。
#:
#: 2026-12-21 起 Trae CN 对部分账号的 `llm_utils_chat` 一律回
#: `403 {"code":4011,"message":"access_rejected [U002]"}`，而**同账号**的
#: `create_agent_task`（agent-v3）照常 200。判定一次就够了 —— 不记住的话，
#: 每个请求都要先撞一次 403 再回退，白白多一个 RTT，日志也全是误报的
#: "账号风控"。
#:
#: 这是**进程内记忆**：重启即丢，代价只是第一个请求多撞一次 403。
_V3_PREFERRED: dict[str, float] = {}
_v3_lock = threading.Lock()

#: 记忆时长（秒）。参考实现取 1 小时：窗口太短会反复撞 403，太长则
#: 上游放开后仍一直走 v3（v3 的上下文/多模态能力与 SOLO 不完全等价）。
V3_PREFERRED_TTL = 3600.0


def remember_v3(uid: str, ttl: float = V3_PREFERRED_TTL) -> None:
    """记下「该账号直连 agent-v3」。"""
    text = str(uid or "").strip()
    if not text:
        return
    import time as _time

    with _v3_lock:
        _V3_PREFERRED[text] = _time.time() + float(ttl)


def forget_v3(uid: str) -> None:
    with _v3_lock:
        _V3_PREFERRED.pop(str(uid or "").strip(), None)


def prefer_v3(uid: str) -> bool:
    """该账号是否处于「直接走 v3」窗口内。"""
    import time as _time

    text = str(uid or "").strip()
    if not text:
        return False
    with _v3_lock:
        until = _V3_PREFERRED.get(text)
        if until is None:
            return False
        if until <= _time.time():
            _V3_PREFERRED.pop(text, None)
            return False
        return True

#: SOLO 通道要求的客户端标识（冒充 antigravity-cockpit-tools 这个壳）
SOLO_UA = "Trae/0.1.61 antigravity-cockpit-tools"
SOLO_IDE_VERSION = "0.1.61"
SOLO_VERSION_CODE = "20260820"

#: 这些模型名归一到 SOLO 通道的 config_name
_SOLO_ALIASES = {
    "deepseek-v4.1-flash": "deepseek-v4.1-flash",
    "deepseek-v4-1-flash": "deepseek-v4.1-flash",
    "DeepSeek-V4.1-Flash": "deepseek-v4.1-flash",
}


def is_solo_model(model: str, realm: str = "") -> bool:
    """这个模型是否该走 SOLO 通道。

    两个判据取**或**，谁说是就走 SOLO：

      1. **目录分组**（用来接新模型）：客户端 `state.vscdb` 里该模型只在
         `solo_agent` 这类分组、不在 `chat_v3`，说明老端点不认它。
         上游上新模型只改自己的目录、不改我们的代码 —— 靠这一条，
         `Kuka-T` 这种「上线时只进 solo_agent」的新模型自动走对通道。
      2. `_SOLO_ALIASES` / `SOLO_ONLY`（实测兜底）：名单里的模型老端点
         实测回 4023。

    **两条为什么是「或」而不是「目录优先」**：目录分组是上游自己声明的
    能力，可能比实测结论更乐观（例如 `kimi-k3` 目录里有 `chat_v3`，
    但实测老端点对它回 4023）。让名单能否决目录，会把已经调通的模型
    打回 4023；让目录能否决名单，才是「新模型自动接上、老模型不回归」。
    所以：**目录只允许把模型加进 SOLO，不允许把它移出去**。

    只认第 2 条的后果（改之前）：新模型不在名单里 -> 打去 `llm_raw_chat`
    -> 上游回 4023「模型不存在」-> 被记成 model_block 负缓存 -> 面板上
    表现就是「同步不到 / 同步了也调不通」。
    """
    text = str(model or "").strip()
    if not text:
        return False
    if text in _SOLO_ALIASES or text.lower() in _SOLO_ALIASES:
        return True
    if text.lower() in SOLO_ONLY:
        return True
    hint = solo_hint(model, realm)
    if hint is True:
        return True
    if hint is False:
        # 目录明确把这个模型放在 `chat_v3` 这类**非** solo 分组里 —— 尊重目录。
        return False
    # 目录里查不到（网关没装客户端 / 还没同步过 / 客户端刚上新模型）：
    # 按模型家族前缀猜，别让新版本号白白被打回老端点吃 4023。
    return looks_like_solo_family(text)


#: SOLO / Agent 家族的模型名前缀。
#:
#: 为什么需要它：上游上新模型只改自己的目录、不改我们的代码。目录读不到时
#: （`solo_hint` 返回 `None`）如果一律判成「老端点模型」，新模型就会被打去
#: `llm_raw_chat` 回 **4023「模型不存在」**，还会被记成 model_block 负缓存。
#: 实测踩过的就是这种：客户端已经换成 `deepseek-v4.1-flash-1214`，
#: 而名单里只有 `deepseek-v4.1-flash`。
#:
#: **只按家族前缀猜，不做模糊匹配**：`deepseek-V3`（老端点也认）不带 `-v4`，
#: 不会被误判；真猜错了上游会回 4023，比「新模型永远用不了」代价小得多。
SOLO_FAMILY_PREFIXES = (
    "deepseek-v4",
    "deepseek-r1",
    "glm-5.",
    "kimi-k3",
    "mimo-v2",
    "minimax-m3",
    "step-5",
    "qwen3.8",
    "doubao-seed",
)


def looks_like_solo_family(model: str) -> bool:
    """模型名是否属于 SOLO / Agent 家族（目录未知时的兜底判据）。"""
    text = str(model or "").strip().lower()
    if not text:
        return False
    return any(text.startswith(prefix) for prefix in SOLO_FAMILY_PREFIXES)


def solo_hint(model: str, realm: str = "") -> bool | None:
    """从**目录**判断通道归属；目录里没有这个模型时返回 `None`（未知）。

    `None` 与 `False` 必须分开：目录缺失（本机没装客户端 / 还没同步过）
    时不能断言「它走老端点」，那会把新模型又打回 4023。
    """
    try:
        from admin.platform.trae.core import catalog as trae_catalog
    except Exception:  # noqa: BLE001 - 目录不可用就交给兜底名单
        return None
    hit = None
    try:
        hit = trae_catalog.entry(model, realm or None)
    except Exception:  # noqa: BLE001
        hit = None
    groups = (hit or {}).get("groups")
    if groups:
        return trae_catalog.is_solo_groups(groups)
    # 内存目录里没有分组（进程刚重启、还没 `pull`）时，回落到落库的 metadata：
    # 模型配置里的 `groups` 是 `pull_models` 从客户端目录抄过来的，同样可信。
    # 少了这一步，重启后的第一个请求就会把新模型误判成老端点模型 -> 4023。
    stored = stored_groups(model, realm)
    if stored:
        return trae_catalog.is_solo_groups(stored)
    if hit is not None:
        # 目录里**有这个模型**、只是没带分组信息：沿用旧判据（当老端点模型），
        # 不能因为「分组为空」就把它改判成 SOLO —— 那会把 `glm-5.2` 这类
        # 一直在 v1 上跑得好好的模型挪走。
        return False
    # 目录和库里**都没有**这个模型：未知。上游刚上的新模型走这里。
    return None


#: `stored_groups` 的一次性缓存：热路径上每次请求都查库会把选号拖慢。
#: 键是 `(realm, model.lower())`，`pull_models` 落库后由 `forget_stored` 清空。
_stored_cache: dict[tuple[str, str], list] = {}
_stored_lock = threading.Lock()


def forget_stored() -> None:
    """清掉落库分组的缓存（`pull_models` 写完库后调用）。"""
    with _stored_lock:
        _stored_cache.clear()


def stored_groups(model: str, realm: str = "") -> list:
    """从 `model_configs.upstream_metadata.groups` 取分组（查不到返回空表）。"""
    text = str(model or "").strip()
    if not text:
        return []
    key = (str(realm or ""), text.lower())
    with _stored_lock:
        if key in _stored_cache:
            return _stored_cache[key]
    groups: list = []
    try:
        import json

        from sqlalchemy import func

        from admin.db import SessionLocal
        from admin.models import ModelConfig

        wanted = [text.lower()]
        if realm:
            wanted.append("%s:%s" % (text.lower(), realm))
        with SessionLocal() as db:
            rows = (db.query(ModelConfig)
                    .filter(ModelConfig.platform == "trae")
                    .filter(func.lower(ModelConfig.model_id).in_(wanted))
                    .all())
            for row in rows:
                try:
                    meta = json.loads(row.upstream_metadata or "{}")
                except ValueError:
                    continue
                if isinstance(meta, dict) and meta.get("groups"):
                    groups = [str(g) for g in meta["groups"] if g]
                    break
    except Exception:  # noqa: BLE001 - 查库失败就当成「未知」
        groups = []
    with _stored_lock:
        _stored_cache[key] = groups
    return groups


#: 只在 SOLO 通道可用的模型（v1 会回 4023）
#:
#: **这只是兜底名单**，不是唯一来源：运行时先看目录分组（见 `is_solo_model`），
#: 这里只覆盖「客户端目录里没有 / 读不到」的情况。新增模型时不必急着加进来 ——
#: 目录里有分组就够了；加进来是为了在目录缺失时也不出错。
SOLO_ONLY = {
    "deepseek-v4.1-flash",
    "glm-5.3-flash",
    "glm-5.3",
    "glm-5.3-flashx",
    "kimi-k3",
    "kimi-k3.1-pro",
    "mimo-v2.6-flash",
    "mimo-v2.6-pro",
    "minimax-m3",
    "minimax-m3.1-flash",
    "step-5-preview",
    "qwen3.8-flash",
    "qwen3.8-max",
    "doubao-seed-2.1-turbo",
    "doubao-seed-2.1-pro",
    "doubao-seed-evolving",
    "doubao-seed-code",
}


def config_name_of(model: str) -> str:
    """模型的 `config_name`（SOLO 通道的正式名）。"""
    text = str(model or "").strip()
    return _SOLO_ALIASES.get(text) or _SOLO_ALIASES.get(text.lower()) or text


def upstream_model_name(model: str, realm: str = "") -> str:
    """对外模型名 -> 上游 `config_name`（**大小写必须与上游一致**）。

    上游对名字大小写敏感，而且两套端点报的错还不一样：

        llm_raw_chat  大写写错 -> 4023「模型不存在」
        agent-v3      大写写错 -> config item is empty for config opt:
                                  {..., "ConfigName":"DeepSeek-V4.1-Flash"}

    客户端传展示名（首字母大写、带空格）是常态，所以**发出去之前**必须归一：

      1. 先查模型目录（`catalog.upstream_name`，大小写/紧凑写法都能命中，
         数据源是客户端 `state.vscdb` 拉下来的真实全量）；
      2. 再用 `_SOLO_ALIASES` 兜底（目录缺失 / 进程刚重启时也能对上）；
      3. 都没命中就**原样返回**，让上游自己判 —— `deepseek-V3` 这类
         上游真名本身带大写，无脑 `lower()` 会把能用的名字改坏。
    """
    text = str(model or "").strip()
    if not text:
        return text
    try:
        from admin.platform.trae.core import catalog as trae_catalog

        hit = trae_catalog.upstream_name(text, realm or None)
        if hit:
            text = hit
    except Exception:  # noqa: BLE001 - 目录不可用就交给别名表
        logger.debug("模型目录不可用，回退别名表：%s", text, exc_info=True)
    return config_name_of(text)


def build_headers(creds: dict, *, device_id: str = "",
                  machine_id: str = "") -> dict:
    """SOLO 通道请求头。

    注意 `Authorization` 用 `Cloud-IDE-JWT`（不是 Bearer），
    并且 `X-Ide-Version-Code` 必须是 `20260820` —— 用 IDE 的版本号
    会被判 4015/4001。
    """
    from admin.platform.trae.core import client as tc

    data = tc.as_mapping(creds)
    token = tc.token_of(data)
    if not token:
        raise RuntimeError("账号缺少 access token")
    uid = str(tc.uid_of(data) or "")
    inner = data.get("account") if isinstance(data.get("account"), dict) else {}
    return {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": SOLO_UA,
        "Authorization": "Cloud-IDE-JWT " + token,
        "X-Cloudide-Token": token,
        "X-Ide-Token": token,
        "X-Uid": uid,
        "X-Machine-Id": machine_id or str(data.get("machine_id")
                                         or DEFAULT_MACHINE_ID),
        "X-Device-Id": device_id or str(data.get("device_id")
                                        or DEFAULT_DEVICE_ID),
        "X-App-Id": DEFAULT_APP_ID,
        "X-App-Version": "default",
        "X-Ide-Version": SOLO_IDE_VERSION,
        "X-Ide-Version-Code": SOLO_VERSION_CODE,
        "X-App-Version-Code": SOLO_VERSION_CODE,
        "X-Ide-Version-Type": "stable",
        "X-Device-Type": "windows",
        "X-OS-Version": "Windows 11 Pro",
        "X-Device-Brand": "83DG",
        "Request-Traffic-Type": "prod",
        "X-User-Region": inner.get("storeCountryCode") or "CN",
    }


def build_body(model: str, messages: list, *, max_tokens: int = 0,
               tools: list | None = None, realm: str = "") -> dict:
    """SOLO 通道请求体。

    必须同时带 `config_name` 和 `model`（两个都要，缺一个上游会走默认模型）；
    `function` 固定 `solo_work_lite`。
    """
    blocks: list[dict] = []
    for raw in messages or []:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "user").strip().lower()
        if role == "developer":
            role = "system"
        if role not in ("system", "user", "assistant"):
            role = "user"
        content = raw.get("content")
        if isinstance(content, str):
            parts = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, str):
                    parts.append({"type": "text", "text": part})
                elif isinstance(part, dict) and part.get("type") == "text":
                    parts.append({"type": "text",
                                  "text": str(part.get("text") or "")})
            if not parts:
                continue
        else:
            continue

        # ---- 工具调用：**保留原生结构，绝不转成文本** ----
        #
        # ## 两个反例，都是踩过的坑
        #
        # 1. 最初一律把 `role: tool` 转成 user 并**丢弃** `tool_calls`，
        #    模型看不到「上一轮调过什么、结果是什么」，于是第二轮又去读
        #    同一个文件，无限循环不收敛（实测连调 4 轮 read）。
        #
        # 2. 后来改成把调用写成可读文本 `[tool calls] read({...})`
        #    塞进正文 —— 修好了循环，却**教会了模型用文本输出工具调用**：
        #    它不再发真正的 `tool_calls` 事件，而是把
        #    `[tool calls] read({"file_path":"..."})` 当正文吐出来。
        #    客户端收到的是纯文字、没有可执行的调用，于是任务中断。
        #
        # ## 正确做法（实测验证）
        #
        # 上游 SOLO **原生支持** assistant 消息带 `tool_calls`，而且事件里的
        # 字段名是 `function_call`（不是 OpenAI 的 `function`）：
        #
        #     实测同一段历史：
        #       文本化给模型看 -> 正文「2 行」，tool 事件 0 个（不会真调用）
        #       原生结构给模型看 -> 正文空，tool 事件 3 个（正确发起调用）
        #
        # 所以：assistant 的 `tool_calls` 原样保留（`function` 翻译成
        # `function_call`），工具结果继续用 `user` 角色回传（上游没有
        # `tool` 角色，结果是「用户侧提供的信息」，语义正确）。
        _tcid = str(raw.get("tool_call_id") or "").strip()
        if _tcid:
            # 工具结果：转成 user 正文，但**不加** `[tool result]` 这类
            # 可被模仿的标记 —— 用一句自然语言交代来源即可。
            _text = "".join(str(p.get("text") or "") for p in parts
                            if isinstance(p, dict))
            parts = [{"type": "text", "text": _text}]
            blocks.append({"role": "user", "content": parts})
            continue

        _raw_calls = raw.get("tool_calls")
        if isinstance(_raw_calls, list) and _raw_calls:
            _calls = []
            for _c in _raw_calls:
                if not isinstance(_c, dict):
                    continue
                _fn = (_c.get("function") if isinstance(_c.get("function"), dict)
                       else _c.get("function_call") if isinstance(_c.get("function_call"), dict)
                       else {})
                _name = str(_fn.get("name") or "")
                if not _name:
                    continue
                _calls.append({
                    "id": str(_c.get("id") or ""),
                    "type": "function",
                    # SOLO 认 `function_call`；`function` 也一并带上做兼容
                    "function_call": {
                        "name": _name,
                        "arguments": str(_fn.get("arguments") or "{}"),
                        "partial_arguments": None,
                        "namespace": None,
                    },
                })
            if _calls:
                blocks.append({"role": "assistant", "content": parts,
                               "tool_calls": _calls})
                continue

        blocks.append({"role": role, "content": parts})
    if not blocks:
        raise ValueError("messages 不能为空")

    # `realm` 决定查哪个区的目录：两区可以有同名模型但上游名不同，
    # 不传区就会跨区命中（拿国内版的 config_name 打国际版）。
    name = upstream_model_name(model, realm)
    body = {
        "messages": blocks,
        "function": SOLO_FUNCTION,
        "stream": True,
        "config_name": name,
        "model": name,
        # 参考实现给 1000000：这个参数是上限而不是目标长度，
        # 给小了会被上游截断，给大不影响计费。
        "max_tokens": int(max_tokens or 1000000),
    }
    if tools:
        body["tools"] = _normalize_tools(tools)
    return body


def _normalize_tools(tools: list) -> list:
    """把 OpenAI 形态的 tools 转成 SOLO 通道认的形态。

    上游是 Go 服务，`FunctionDefinition.tools.function.parameters`
    **声明为 string**，传 JSON 对象会直接 4001：
        json: cannot unmarshal object into Go struct field
        FunctionDefinition.tools.function.parameters of type string

    所以 schema 必须序列化成字符串。同时补齐 `strict`（缺了某些工具会
    被上游忽略）。
    """
    import json as _json

    out: list = []
    for item in tools or []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else None
        if fn is None:
            continue
        params = fn.get("parameters")
        if isinstance(params, (dict, list)):
            params = _json.dumps(params, ensure_ascii=False)
        elif not isinstance(params, str):
            params = "{}"
        fixed = {
            "name": str(fn.get("name") or ""),
            "description": str(fn.get("description") or ""),
            "parameters": params,
        }
        out.append({"type": item.get("type") or "function", "function": fixed})
    return out


def open_stream(creds: dict, model: str, messages: list, *,
                max_tokens: int = 0, tools: list | None = None,
                timeout: float = 300.0, host: str = SOLO_HOST_CN,
                device_id: str = "", machine_id: str = ""):
    """发起 SOLO 流式请求，返回未读取的 response。

    ## 端到端拒绝（4011 `access_rejected [U002]`）的回退

    上游对部分账号把 `llm_utils_chat` **整条端点关掉**：一律
    `HTTP 403 {"code":4011,"message":"access_rejected [U002]"}`。
    这不是账号凭据问题（同账号的官方客户端、`create_agent_task` 都正常），
    所以这里**不抛给上游去冷却账号**，而是：

      1. 记住该账号（1 小时）→ 之后的请求直接走 agent-v3，不再撞 403；
      2. 本次请求立刻改走 agent-v3（`core/agent_v3.py`），事件流翻译成
         与 SOLO 完全相同的格式，`gateway._solo_chat` 一行都不用改；
      3. v3 也失败时，把**两段原因**一起抛出（包含原 4011），
         调用方据此判定这是端点问题而不是账号问题。

    `git_ai` / 带图请求无法在 v3 上表达，直接回原错误（不伪造成功）。
    """
    from admin.platform.trae.core import client as tc

    data = tc.as_mapping(creds)
    uid = str(tc.uid_of(data) or "")
    realm = tc.normalize_realm(data.get("realm") or "")
    v3_ready = _agent_v3_ready(data, realm, messages)

    # ---- 已在「v3 优先」窗口内：先试 v3，不通再回原通道 ----
    if v3_ready and prefer_v3(uid):
        try:
            logger.info("trae 账号 %s 处于 agent-v3 优先窗口，直接走 v3", uid)
            return _open_agent_v3(data, model, messages, max_tokens=max_tokens,
                                  tools=tools, timeout=timeout,
                                  device_id=device_id, machine_id=machine_id)
        except Exception as exc:  # noqa: BLE001 - v3 不通就回原通道
            logger.warning("agent-v3 优先窗口内失败（%s），回 llm_utils_chat", exc)
            forget_v3(uid)

    body = build_body(model, messages, max_tokens=max_tokens, tools=tools,
                      realm=realm)
    headers = build_headers(creds, device_id=device_id, machine_id=machine_id)
    url = str(host or SOLO_HOST_CN).rstrip("/") + SOLO_PATH
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST", headers=headers)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read(1500).decode("utf-8", "replace")
        if tc.is_access_rejected(exc.code, detail):
            remember_v3(uid)
            logger.warning(
                "trae 账号 %s 的 llm_utils_chat 被端点级拒绝（HTTP %s %s 字符），"
                "判定为 access_rejected：改走 agent-v3 并记入 1 小时优先窗口",
                uid, exc.code, len(detail))
            if v3_ready:
                try:
                    return _open_agent_v3(
                        data, model, messages, max_tokens=max_tokens,
                        tools=tools, timeout=timeout,
                        device_id=device_id, machine_id=machine_id)
                except Exception as v3_exc:  # noqa: BLE001
                    raise RuntimeError(
                        "SOLO HTTP %s: %s | agent-v3 回退同样失败：%s"
                        % (exc.code, detail[:400], str(v3_exc)[:400])) from v3_exc
            raise RuntimeError(
                "SOLO HTTP %s: %s（端点级拒绝 access_rejected：该账号的 "
                "llm_utils_chat 已被上游关闭，agent-v3 回退不可用）"
                % (exc.code, detail[:400])) from exc
        raise RuntimeError("SOLO HTTP %s: %s" % (exc.code, detail[:600])) from exc


def _agent_v3_ready(data: dict, realm: str, messages: list) -> bool:
    """这条请求能不能改走 agent-v3。

    三条都要满足：

      1. 有 agent-v3 通道（import 得到 `core.agent_v3`）；
      2. **区域是 CN** —— 4011 只在 CN 网关上出现，国际版没验证过 v3，
         不能拿没验证过的通道顶替（宁可如实回原错误）；
         显式配了 `TRAE_AGENT_V3_ORIGIN` / 账号字段 `agent_v3_origin` 时放行；
      3. 消息里**没有图**：v3 需要先走资源上传链路，本层没有实现，
         带图请求继续走原通道（拿原错误，不伪造）。
    """
    try:
        from admin.platform.trae.core import agent_v3
    except Exception:  # noqa: BLE001 - 没有这个模块就老老实实报原错误
        logger.debug("agent-v3 通道不可用", exc_info=True)
        return False
    if str(realm or "") != "cn" and not (
            os.environ.get("TRAE_AGENT_V3_ORIGIN")
            or data.get("agent_v3_origin")):
        return False
    try:
        agent_v3.flatten_messages(messages)
    except Exception:  # noqa: BLE001 - 带图 / 空消息
        return False
    return True


def _open_agent_v3(data: dict, model: str, messages: list, *,
                   max_tokens: int = 0, tools: list | None = None,
                   timeout: float = 300.0, device_id: str = "",
                   machine_id: str = ""):
    """走 `create_agent_task`，返回「像 SOLO 响应一样」的生成器。"""
    from admin.platform.trae.core import agent_v3

    return agent_v3.open_solo_stream(
        data, model, messages, max_tokens=max_tokens, tools=tools,
        timeout=timeout, device_id=device_id, machine_id=machine_id)


def iter_events(response):
    """逐条产出 SOLO SSE 事件（dict）。

    事件类型：
        metadata      -> 会话信息（可忽略）
        timing_cost   -> 上游耗时分解（可用于 TTFT 观测）
        output        -> `response` 是正式内容，`reasoning_content` 是思考
        error         -> `code` 非 0
        done          -> 结束
    """
    for raw_line in response:
        line = raw_line.decode("utf-8", "replace").strip()
        if not line:
            continue
        if line.startswith("event:"):
            continue
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if not raw or raw == "[DONE]":
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def collect(response) -> dict:
    """把 SOLO 流读完，聚合成 `{content, reasoning, finish_reason, usage}`。"""
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    finish_reason = "stop"
    usage: dict = {}
    model = ""
    for event in iter_events(response):
        code = event.get("code")
        if code not in (None, 0):
            raise RuntimeError("SOLO error %s: %s"
                               % (code, event.get("message") or ""))
        if event.get("model"):
            model = str(event["model"])
        if event.get("response"):
            text_parts.append(str(event["response"]))
        if event.get("reasoning_content"):
            reasoning_parts.append(str(event["reasoning_content"]))
        if event.get("finish_reason"):
            finish_reason = str(event["finish_reason"])
        if "prompt_tokens" in event:
            # **保留整个 event 里的 usage 字段**：只抄三个键会把
            # cached_tokens / prompt_tokens_details 丢掉（Trae 缓存恒为 0 的根因）。
            usage = {k: v for k, v in event.items()
                     if k.endswith("_tokens") or k in (
                         "cached_tokens", "prompt_tokens_details",
                         "completion_tokens_details", "cache_read_input_tokens",
                         "cache_creation_input_tokens", "prompt_cache_hit_tokens",
                         "credit", "credits", "cost")}
            usage["prompt_tokens"] = int(event.get("prompt_tokens") or 0)
            usage["completion_tokens"] = int(event.get("completion_tokens") or 0)
            usage["total_tokens"] = int(event.get("total_tokens") or 0)
            try:
                from upstream_compat import normalize_usage_cache

                normalize_usage_cache(usage)
            except Exception:  # noqa: BLE001
                pass
    return {"content": "".join(text_parts),
            "reasoning": "".join(reasoning_parts),
            "finish_reason": finish_reason, "usage": usage,
            "model": model}
