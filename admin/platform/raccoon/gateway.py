"""小浣熊转发层：/v1/chat/completions、/v1/responses、/v1/messages、/v1/models、/v1/balance。

## 与小浣熊上游的关系

上游是**标准 OpenAI 形态**（`{llmBase}/chat/completions`，Bearer JWT），
所以 chat 这条链路基本是透传 —— 不需要像 Loomy 那样做协议重塑。

三处必须自己处理：

1. **信封**：上游业务错误可能是 HTTP 200 + `{"code": 401xx}`，
   `client.unwrap()` 已把它转成 `UpstreamError`。
2. **流式**：上游 `stream:true` 直接吐 `text/event-stream`，透传即可；
   但要自己拼收尾（usage 帧 + `[DONE]`）并记账。
3. **角色归一**：只保留 system/user/assistant（理由见 `_UPSTREAM_ROLES`）。

## 为什么没有「图像模型过滤」

`/model_catalog` 里 `categories[].type` 目前只有 `chat` 一类；
`visible=false` 的模型也会出现在目录里（那是上游的隐藏模型）。
`list_models` 里把 `visible=false` 的过滤掉，避免客户端选到不给调的型号。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time

from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, StreamingResponse

from admin.platform import shared
from admin import http_shared
from admin.platform import protocol_bridge as bridge
from admin.platform.raccoon.core import client
from admin.platform.raccoon.services import accounts as raccoon_accounts

logger = logging.getLogger("admin.platform.raccoon.gateway")

#: 拦截路径（dispatch 据此判断要不要转交）
PATHS = (
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/models",
    "/v1/balance",
)

PUBLIC = "raccoon"
MAX_ATTEMPTS = 3


#: 账号被风控临时限制（上游 200109）时的冷却秒数。
#:
#: ## 为什么不是 `_cool_seconds` 的 rate 区间 [5, 600]
#:
#: 200109 的文案是「检测到异常调用行为，当前账号已被临时限制使用」，
#: 与「这一下请求太快」是两件事。实测同一时刻目录接口与积分接口都还是
#: 200，只有对话被封 —— 也就是**按账号**的限制，恢复窗口是小时级而不是
#: 分钟级。给 600 秒的后果：冷却一到期选号立刻把这个号重新选进来，
#: 又撞 200109，于是它在池子里反复转世，日志里全是同一个号的失败。
#:
#: 取 6 小时：覆盖上游常见的风控窗口，又不至于把一个其实已经解封的号
#: 锁一整天（账号的 `last_err_msg` 会写明「疑似风控，可手动刷新解除」）。
BAN_COOL_SECONDS = 6 * 3600


def _cool_seconds(exc) -> int:
    """按错误类别给冷却秒数（对齐 `qoder/gateway.py` 的 per-kind 约定）。

    * `banned`：账号级风控封禁，`BAN_COOL_SECONDS`（6h）—— 见上方常量说明；
    * `rate`：优先用上游 `retry after`，夹逼到
      `[client._RATE_COOL_MIN_SECONDS, client._RATE_COOL_MAX_SECONDS]`；
      解析不到回落 600（上游大多只给文案、不给秒数）。
    * `auth` / `quota`：600（与改动前一致）。
    * 其余：0 —— 交给换号重试，不冷却。
    """
    if exc.kind == "banned":
        return BAN_COOL_SECONDS
    if exc.kind == "rate":
        seconds = client.retry_after_seconds(exc.detail or exc.message)
        if seconds is None:
            return 600
        return max(client._RATE_COOL_MIN_SECONDS,
                   min(client._RATE_COOL_MAX_SECONDS, seconds))
    if exc.kind in ("auth", "quota"):
        return 600
    return 0


#: 额度耗尽时 **(账号 × 模型)** 维度的冷却秒数。
#:
#: 为什么不再走 `_cool_seconds()` 的 `quota -> 600`（整号）：
#: 上游 1000007 / insufficient_points 是「积分余额不足」，它确实让这个号
#: 对**当前模型**不可用，但并没有证明这个号对别的模型也不能用。
#: 整号冷却 600s 会把「换个模型立刻能用」的号白扔一小时，
#: 而整池一起被摘掉时，用户看到的就是「所有账号都没额度」。
#:
#: 所以额度类失败**优先落模型维度**（`account_model_cool`），冷却期内
#: 选号对同模型跳过它、换别的模型照常用；账号级冷却只留给 auth / rate。
QUOTA_MODEL_COOL_SECONDS = 600


def _cool_quota_model(db, account, model: str) -> None:
    """(账号 × 模型) 级额度冷却：换模型可绕开，不整号摘掉。**不抛异常**。

    写入口径与 loomy / trae / 主链路的 `AccountModelCooldown` 一致：
    同 (账号, 模型) 只保留一行，重复命中累加 `hits` 并顺延 `until`。
    """
    if account is None or not str(model or "").strip():
        return
    try:
        from datetime import datetime, timedelta

        from admin.models import AccountModelCooldown

        now = datetime.utcnow()
        until = now + timedelta(seconds=QUOTA_MODEL_COOL_SECONDS)
        existing = (db.query(AccountModelCooldown)
                    .filter(AccountModelCooldown.account_id == account.id,
                            AccountModelCooldown.model == model)
                    .first())
        if existing is None:
            db.add(AccountModelCooldown(
                account_id=int(account.id or 0), model=model, until=until,
                kind="quota", reason="上游额度耗尽（积分余额不足）",
                reset_source="upstream"))
        else:
            existing.until = until
            existing.kind = "quota"
            existing.reason = "上游额度耗尽（积分余额不足）"
            existing.hits = int(existing.hits or 0) + 1
        db.commit()
    except Exception:  # noqa: BLE001 - 冷却写失败不影响响应
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


class _BadRequest(Exception):
    """请求体本身有问题（客户端错误），应由调用方转成 400。

    单独一个类型是为了让它**穿过** `except Exception` 的资源清理分支
    之后不被当成 5xx —— 同时又不绕过清理（直接 return 会泄漏 Session）。
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

#: 上游**实测接受**的角色集合（2026-12-26 真机逐项验证，见 normalize_messages）。
#:
#: 旧注释写的是「上游只认 system / user / assistant，`developer` 会被静默丢弃」
#: ——**那个结论是错的**。用暗号法在真机上做单变量对照（只有读到某角色里的
#: 暗号才可能答对），四条全部通过：
#:
#:     role=system    + 暗号 ZQ7 -> 答 "ZQ7"      ✅
#:     role=developer + 暗号 ZQ7 -> 答 "ZQ7"      ✅  （确实生效，不是被丢弃）
#:     role=tool      + 暗号 42  -> 答 "**42**"    ✅  （工具结果真参与推理）
#:     content 数组（text parts）-> 答 "ZQ7"      ✅
#:
#: 所以这里不再做「降级成纯文本」的破坏性改写 —— 那会让 agent 场景丢掉
#: 原生的函数调用协议（模型看不见 tool_call_id，只能靠一句 [tool result]
#: 猜是哪个调用的结果，实测会重复调同一个工具）。
#:
#: `developer` 仍然归一成 `system`：两者语义等价，而 system 是更老的
#: 协议形态，兼容面更宽。
_UPSTREAM_ROLES = frozenset({"system", "user", "assistant", "tool"})


def _realm(request) -> str:
    _storage, realm, _spec = shared.locate(request, PUBLIC)
    return realm or "cn"


def _client_ip(request) -> str:
    try:
        from admin.client_ip import request_ip

        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


def _fail(exc: client.UpstreamError) -> JSONResponse:
    """把上游错误转成响应。

    **上游原文只进日志，不进响应**：`message` 是给调用方看的短句，
    `detail`（客户端里已脱敏）落日志。否则上游若回显 Authorization，
    token 会随响应扩散到每一个调用方。
    """
    try:
        logger.warning("小浣熊上游失败 kind=%s status=%s code=%s msg=%s detail=%s",
                       getattr(exc, "kind", ""), getattr(exc, "status", ""),
                       getattr(exc, "code", ""),
                       str(getattr(exc, "message", ""))[:200],
                       str(getattr(exc, "detail", ""))[:600])
    except Exception:  # noqa: BLE001
        pass
    # 额度耗尽也保留上游状态 / code / message；scope 与建议放 gateway_hint。
    if getattr(exc, "kind", "") == "quota":
        scope = str(getattr(exc, "quota_scope", "") or "") or "account"
        extra = {"scope": scope}
        if scope.startswith("platform:"):
            extra["platform"] = scope.split(":", 1)[1]
            hint = ("上游平台 %s 的积分已耗尽，换号无效；请改用其它平台或模型。"
                    % extra["platform"])
        else:
            hint = "小浣熊账号额度已耗尽。"
        # 上游业务码同时保留在 upstream_code，兼容按旧字段排障的调用方。
        if exc.code not in (None, "") and not isinstance(exc.code, bool):
            extra["upstream_code"] = exc.code
        return shared.upstream_error_response(
            exc, platform=PUBLIC, hint=hint, extra=extra)

    # ------------------------------------------------------------------
    # 账号被风控临时限制（上游 200109）
    # ------------------------------------------------------------------
    #
    # 必须与普通 `rate` 分开说，否则用户按「限流」的思路去等一分钟、
    # 而实际上这个号要等小时级。文案要说清三件事：
    #   ① 不是 Key 的问题、② 换号能立刻恢复、③ 这个号要多久才可能回来。
    if getattr(exc, "kind", "") == "banned":
        extra = {"upstream_account": True, "retryable": False}
        if exc.code not in (None, "") and not isinstance(exc.code, bool):
            extra["upstream_code"] = exc.code
        return shared.upstream_error_response(
            exc, platform=PUBLIC,
            hint=("小浣熊把这个账号判成了异常调用（上游 200109「检测到异常调用行为」），"
                  "属于**账号级**临时限制，不是你的 API Key 无效、也不是网关限流。"
                  "网关已把这个账号冷却 %d 小时并自动改用池内其它账号；"
                  "若整池都命中，请稍后再试或在控制台更换账号。"
                  % (BAN_COOL_SECONDS // 3600)),
            extra=extra)

    return shared.upstream_error_response(exc, platform=PUBLIC)


async def _body_of(request) -> dict:
    """读 JSON body；GET/HEAD 无 body，直接返回空（读了会卡住）。"""
    if request.scope.get("method", "GET").upper() in ("GET", "HEAD", "OPTIONS"):
        return {}
    cached = request.scope.get("_wb_body")
    if isinstance(cached, bytes) and cached:
        try:
            data = json.loads(cached)
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


#: 上游认的文本段类型（OpenAI `text`、Responses `input_text`/`output_text`）
_TEXT_PART_KINDS = frozenset({"text", "input_text", "output_text"})
#: 上游认的图片段类型（OpenAI `image_url`、Responses `input_image`）
_IMAGE_PART_KINDS = frozenset({"image_url", "input_image"})


def _image_url_of(block: dict) -> str:
    """从图片段里挖出可直传的 url（OpenAI / Responses 形态）。

    只放行 `data:` 与 `http(s)://`：`file_id` 这类引用上游取不到，
    留着只会让整条请求 400。
    """
    raw = block.get("image_url")
    if isinstance(raw, dict):
        url = raw.get("url")
    elif isinstance(raw, str):
        url = raw
    else:
        url = block.get("url") or block.get("image")
    if not isinstance(url, str) or not url:
        return ""
    head = url[:8].lower()
    if head.startswith("data:") or head.startswith(("http://", "https://")):
        return url
    return ""


def _normalize_parts(content: list, *, vision: bool | None = None) -> list:
    """把 content 数组规范成上游认的 part 形态。

    文本段统一成 `{"type":"text","text":...}`（上游对 `input_text` /
    `output_text` 的接受度不如 `text` 稳），图片段统一成
    `{"type":"image_url","image_url":{"url":...}}`。

    `vision` 是模型的视觉能力：`False` 时**丢弃**图片段（发给非视觉模型
    只会 400），`None`（能力未知）时保守地丢弃 —— 宁可少一圈能力，
    也不要把一条本来能通的对话打成 400。
    audio / file 等上游没有对应通道的类型一律丢弃。
    """
    keep_images = bool(vision)
    parts: list = []
    for block in content:
        if isinstance(block, str):
            if block:
                parts.append({"type": "text", "text": block})
            continue
        if not isinstance(block, dict):
            continue
        kind = str(block.get("type") or "")
        if kind in _TEXT_PART_KINDS or not kind:
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append({"type": "text", "text": text})
            continue
        if kind in _IMAGE_PART_KINDS:
            if not keep_images:
                logger.debug("小浣熊：模型不支持视觉，丢弃 %s 块", kind)
                continue
            url = _image_url_of(block)
            if url:
                parts.append({"type": "image_url",
                              "image_url": {"url": url}})
            else:
                logger.debug("小浣熊：图片段里挖不到可直传的 url，丢弃")
            continue
        # audio / file / 未知类型：上游没有对应通道，丢弃
    return parts


def normalize_messages(raw, *, vision: bool | None = None) -> list[dict]:
    """把 messages 归一成上游**实测接受**的形态（尽量保真，不做破坏性改写）。

    ## 2026-12-26 真机复测推翻了这里的旧结论

    旧实现的三条断言都是错的，逐项用暗号法（把要验证的能力做成唯一能决定
    答案的条件）在真上游验证过：

    | 旧断言 | 实测结果 |
    |---|---|
    | 上游只认 system/user/assistant | `developer` 生效（暗号 ZQ7 ✅） |
    | `role=tool` 必须降级成 user 文本 | 原生 `role=tool` 生效（暗号 42 ✅） |
    | 图片块必须丢弃（只支持 chat 模型） | 带图问「左半右半颜色」→ 答「红色，蓝色」✅ |

    降级的代价是实打实的：把 `tool_calls` 捏成 ``[上一轮你调用过的工具]``
    代码块、把 tool 结果包成 ``[tool result for call_1]`` 文本之后，模型
    拿不到 `tool_call_id`，只能靠文本猜是哪次调用的结果 —— agent 多轮
    任务里会重复调同一个工具、或把上一个工具的结果对到下一次调用上。

    ## 现在的规则（保真优先）

      * `developer` → `system`（语义等价，system 兼容面更宽）；
      * `tool` / `function` → 保持 `tool`，**保留 `tool_call_id`**；
      * `assistant.tool_calls` **原样保留**（含 id / type / arguments 字符串），
        不再捏成 markdown 代码块；
      * `content` 数组：**含图片时保留数组形态**（上游认 image_url）；
        纯文本时压平成字符串（不需要数组时少一层结构，前缀缓存更稳）；
      * `system` 全部前置（中途出现的 system 会失去指令权重）；
      * 未知角色丢弃（上游会 400）。

    ## 图片为什么由 `vision` 决定而不是一律放行

    `/model_catalog` 里 11 个模型 `tags` 含 `vision`（真机带图返回 200 且
    答对了图上颜色），但 `raccoon-19b265` / `raccoon-405a1c` 没有这个 tag。
    一律放行会让图片在非视觉模型上变成 400；一律丢弃则把视觉能力关在
    网关里。所以由调用方按模型能力传 `vision`，未知时保守丢弃。
    """
    if not isinstance(raw, list):
        return []
    systems: list[dict] = []
    others: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role == "developer":
            role = "system"
        elif role == "function":
            # 老的 function 角色：上游不认，但内容是工具结果 ——
            # 只有当它自带 tool_call_id 时才值得保成 tool，否则丢弃。
            if item.get("tool_call_id") or item.get("name"):
                role = "tool"
        if role not in _UPSTREAM_ROLES:
            continue

        content = item.get("content")

        if isinstance(content, list):
            parts = _normalize_parts(content, vision=vision)
            # ⚠️ 判据必须是「归一后**真的**还有图片」，不能用原始的
            # `_has_image_parts()`：`file_id` 这类取不到的引用会在
            # `_normalize_parts` 里被丢掉，此时若仍按「有图」保留数组形态，
            # 发出去就是纯文本数组 —— 多一层结构、前缀缓存更难命中。
            kept_image = any(p.get("type") == "image_url" for p in parts)
            if kept_image:
                content = parts            # 含图：保留数组（上游认 image_url）
            else:
                # 纯文本（或图片已被丢弃）：压平成字符串。上游对「纯文本
                # 数组」也接受，但压平之后 body 更小、不同客户端的 part
                # 命名差异也被抹平了。
                content = "".join(str(p.get("text") or "") for p in parts
                                  if p.get("type") == "text")
                if not content:
                    content = None

        # ⚠️ `content is None` 不能直接丢：标准 OpenAI 的 assistant 工具调用
        # 就是 `{"role":"assistant","content":null,"tool_calls":[...]}`。
        if content is None:
            keep = ((role == "assistant"
                     and isinstance(item.get("tool_calls"), list)
                     and item["tool_calls"])
                    or (role == "tool"
                        and bool(str(item.get("tool_call_id") or "").strip())))
            if not keep:
                continue

        message: dict = {"role": role, "content": content}

        if role == "assistant":
            calls = item.get("tool_calls")
            if isinstance(calls, list):
                kept_calls = []
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                    args = fn.get("arguments")
                    # arguments 必须是**字符串**（OpenAI 协议）。若上游/上层
                    # 给的是 dict，序列化回去 —— 直接透传 dict 会被严格校验拒掉。
                    if isinstance(args, (dict, list)):
                        args = json.dumps(args, ensure_ascii=False)
                    kept_calls.append({
                        "id": str(call.get("id") or ""),
                        "type": str(call.get("type") or "function"),
                        "function": {"name": str(fn.get("name") or "unknown"),
                                     "arguments": args if isinstance(args, str) else "{}"},
                    })
                if kept_calls:
                    message["tool_calls"] = kept_calls

        elif role == "tool":
            # `tool_call_id` 是 tool 消息与 assistant.tool_calls 的唯一关联键，
            # 丢了它模型就不知道这是哪次调用的结果。
            tcid = str(item.get("tool_call_id") or "").strip()
            if tcid:
                message["tool_call_id"] = tcid
            name = str(item.get("name") or "").strip()
            if name:
                message["name"] = name

        if isinstance(content, str) and not content.strip() and \
                not message.get("tool_calls"):
            continue

        if role == "system":
            systems.append(message)
        else:
            others.append(message)
    return systems + others


def prepare_body(body: dict) -> dict:
    """请求体预处理：角色归一 + 补齐参数。

    ## 为什么必须把 `reasoning_effort` 翻译成 `raccoon_thinking_level`

    小浣熊的思考开关**不是** OpenAI 的 `reasoning_effort`，而是它自己的
    五档私有字段 `raccoon_thinking_level`（`off` / `level_1` … `level_5`）。
    官方客户端的模型目录里就写着（`params.raccoon_thinking`：
    `managed=true, supported=true, default_level=off`），客户端把用户选的
    档位原样放进这个字段。

    我们的网关以前只把下游的 `reasoning_effort` 透传上去 —— 上游不认识，
    于是**所有请求都停在 `off`**：模型不思考、`reasoning_content` 恒空，
    用户看到的就是「明明开了 max，模型一点没想」（2026-12-19 实测：
    传 `reasoning_effort=max` 推理 0 字；改传 `raccoon_thinking_level=level_5`
    后 reasoning_content 5518 字 / reasoning_tokens 1500）。

    ## 为什么要塞 `stream_options.include_usage`

    OpenAI 协议的流式响应**默认不返回 usage**（末帧只有 finish_reason）。
    不显式要求的话，`holder["usage"]` 永远是空的 —— 结果是
    **所有流式请求都记 0 token / 0 积分**，而非流式是正常的。
    计费面板因此系统性偏向流式流量，且看不出是漏记。

    上游若不认这个字段，多传一个未知参数通常无害（多数实现会忽略）。
    """
    out = dict(body)
    model = str(out.get("model") or "")
    # ⚠️ `allow_fetch=False`：请求主路径上只读缓存，绝不在转发链里
    # 开 Session / 打一次目录接口（理由见 `capabilities_of` 的 docstring）。
    caps = capabilities_of(model, allow_fetch=False)

    level = thinking_level_of(out)
    if level:
        converged = _converge_level(level, caps)
        if converged:
            out["raccoon_thinking_level"] = converged
        else:
            # 模型不支持关闭思考（`can_disable=False`）且下游要的就是 off：
            # 不改写，让上游用它自己的 default_level —— 硬塞一个它没有的
            # 档位只会静默跑成别的强度。
            out.pop("raccoon_thinking_level", None)
            logger.debug("小浣熊模型 %s 不支持挡位 %s，沿用上游默认", model, level)

    msgs = normalize_messages(body.get("messages"), vision=caps.get("vision"))
    out["messages"] = msgs
    _trace_cache_prefix(msgs)
    if not msgs:
        # ⚠️ 不要静默塞一句 "hi"。
        #
        # 触发这里的两类输入都**不该被悄悄改写**：
        #   1. 只带图片的用户消息 —— 若模型不支持图片，图片块在 normalize
        #      时被丢弃，于是整条消息变空。换成 "hi" 会得到一个「凭空回答」。
        #   2. 客户端传了非法 messages —— 明确报错比伪造请求有用。
        #
        # 抛 `ValueError`，由 `_forward` 转成 400 给调用方。
        raise ValueError("messages 归一后为空：请检查是否只发送了不受支持的"
                         "消息类型（如 audio / file 段，或图片发给了非视觉模型）")
    if out.get("stream"):
        # ⚠️ 用 setdefault 而不是整体替换：调用方可能已经带了 `include_usage`
        # 或厂商扩展键（实测上游对未知键宽容），替换会把它们一起抹掉。
        options = out.get("stream_options")
        options = dict(options) if isinstance(options, dict) else {}
        options.setdefault("include_usage", True)
        out["stream_options"] = options
    return out


def _trace_cache_prefix(messages) -> None:
    """记一条「前缀指纹」，用来解释命中率为什么是 0（`RACCOON_CACHE_TRACE=1` 时）。

    ## 为什么需要它

    上游只在**命中**时才回 `cached_tokens`，没命中就是 0 —— 于是控制台上
    一个 0.00% 无法区分「上游不支持」和「你的前缀每轮都在变」。
    2026-12-19 实测：同样的 system + 追加一轮对话，第二次命中 7168/7550；
    但真实会话里若首条 system 就带时间戳，整段前缀每轮都不同，永远命不中。

    日志里给出整段 messages 的 sha1 与各条消息的开头：
    相邻两次请求的 `sha1` 相同 → 前缀稳定（命不中就是上游的问题）；
    不同 → 客户端在改前缀（时间戳 / 工具顺序 / 系统提示重排），一眼能看出来。
    """
    import hashlib
    import os

    if not str(os.getenv("RACCOON_CACHE_TRACE") or "").strip("0 "):
        return
    try:
        raw = json.dumps(messages or [], ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
        heads = []
        for item in list(messages or [])[:2]:
            text = str((item or {}).get("content") or "")[:60].replace("\n", " ")
            heads.append(text)
        logger.info("小浣熊缓存指纹 | sha1=%s 字符=%d 条数=%d 起始=%r",
                    digest, len(raw), len(messages or []), heads)
    except Exception:  # noqa: BLE001 - 观测失败绝不打扰请求
        logger.debug("缓存指纹记录失败", exc_info=True)


#: 小浣熊的合法档位（与官方客户端 `raccoonThinkingLevels` 一致）
RACCOON_THINKING_LEVELS = frozenset(
    {"off", "level_1", "level_2", "level_3", "level_4", "level_5"})

#: 下游档位 -> 小浣熊档位。
#:
#: 映射按「语义最接近」而不是「数值直接搬」：官方五个档位的标签是
#: Minimal / Low / Medium / High / Max，正好一一对应。
_LEVEL_BY_EFFORT = {
    "off": "off", "none": "off", "disabled": "off",
    "minimal": "level_1",
    "low": "level_2",
    "medium": "level_3",
    "high": "level_4",
    "xhigh": "level_5",
    "max": "level_5",
    "ultra": "level_5",
    # `auto` 不翻译：上游不认这个词，落到它的 `default_level` 更安全
}


def _level_of_budget(budget: int) -> str:
    """Anthropic 式 `thinking.budget_tokens` -> 五档（按思考预算分桶）。"""
    if budget <= 0:
        return "off"
    if budget < 2048:
        return "level_1"
    if budget < 8192:
        return "level_2"
    if budget < 16384:
        return "level_3"
    if budget < 32768:
        return "level_4"
    return "level_5"


def thinking_level_of(body: dict) -> str:
    """从下游请求体推导小浣熊的思考档位（推导不出返回空串 = 不改写）。

    认四种写法：

      * 小浣熊原生：`raccoon_thinking_level: "level_5"`（客户端直连时就是它，
        也可能塞在 `metadata` / `_meta` 里）；
      * OpenAI：`reasoning_effort: "high"`；
      * Responses：`reasoning: {"effort": "high"}`；
      * Anthropic：`thinking: {"type": "enabled", "budget_tokens": 8192}`。

    解析不出来就返回空串 —— **绝不**替用户开思考（那是计费和延迟的坑），
    让上游用它自己的 `default_level`。
    """
    if not isinstance(body, dict):
        return ""
    for holder in (body, body.get("metadata"), body.get("_meta")):
        if not isinstance(holder, dict):
            continue
        raw = holder.get("raccoon_thinking_level") or holder.get("raccoonThinkingLevel")
        if isinstance(raw, str) and raw.strip().lower() in RACCOON_THINKING_LEVELS:
            return raw.strip().lower()
    effort = body.get("reasoning_effort") or body.get("reasoningEffort")
    if not effort:
        reasoning = body.get("reasoning")
        effort = reasoning.get("effort") if isinstance(reasoning, dict) else reasoning
    if isinstance(effort, str):
        mapped = _LEVEL_BY_EFFORT.get(effort.strip().lower())
        if mapped:
            return mapped
    thinking = body.get("thinking")
    if isinstance(thinking, dict):
        if thinking.get("type") == "disabled":
            return "off"
        budget = thinking.get("budget_tokens")
        if isinstance(budget, int) and not isinstance(budget, bool):
            return _level_of_budget(budget)
    return ""


# ---------------------------------------------------------------------------
# 模型能力（视觉 / 思考档位集合）
# ---------------------------------------------------------------------------
#
# 上游 `/model_catalog` 每个模型都带 `tags`（含 `vision`）与
# `params.raccoon_thinking.display_levels`，但网关不能为每条请求都拉一次
# 目录（那是每轮多一次上游往返，还会被计入风控频率）。所以这里做一层
# 进程内缓存：**按需拉一次、TTL 内复用、拉失败就退回保守默认**。
#
# 2026-12-26 真机实测的档位集合并不整齐（所以不能全局硬编五档）：
#
#     sn-sensenova-6-9-flash       level_1, level_3, level_5
#     sn-sensenova-6-8-flash-lite  level_1, level_2, level_4, level_5
#     sn-minimax-m4                全五档
#     sn-glm-5-4                   level_1, level_3, level_5
#
# 传一个模型没列的档位（如给 sensenova-6-9 传 level_2）上游**不报错**，
# 会静默按最接近的档位跑 —— 于是用户选「低思考」实际拿到的是别的强度，
# 计费也对不上。这里按模型真实集合做收敛：向上就近取它有的档位，
# 「off」只在 `can_disable` 为真时才保留（否则维持它自己的 default_level）。

#: 目录缓存的 TTL（秒）。上游目录变动不频繁，10 分钟足够新。
_CAPABILITY_TTL_SECONDS = 600

_capability_lock = threading.Lock()
#: `{model_name: {"levels": frozenset[str], "can_disable": bool,
#:                 "default_level": str, "vision": bool}}`
_capability_cache: dict[str, dict] = {}
_capability_fetched_at: float = 0.0
#: 拉取失败后的退避时间（秒）—— 别让坏凭证把每条请求都拖成一次失败的目录调用。
_CAPABILITY_RETRY_SECONDS = 60
_capability_failed_at: float = 0.0


def _parse_capabilities(models: list[dict]) -> dict[str, dict]:
    """`client.fetch_models()` 的扁平结果 -> 能力表。

    `fetch_models` 已经把 `params` 拍平成 `context_window` / `max_tokens` /
    `tags`，但**没有**带 `raccoon_thinking` 的档位集合（那是 `params` 里的
    嵌套结构）。这里从原始条目里取 —— 所以调用方传的是
    `client.fetch_models(..., raw=True)` 或直接走 `_catalog_capabilities()`。
    """
    out: dict[str, dict] = {}
    for item in models or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        thinking = item.get("raccoon_thinking")
        thinking = thinking if isinstance(thinking, dict) else {}
        levels = thinking.get("display_levels")
        level_set = frozenset(
            str(d.get("value")).strip().lower()
            for d in (levels or [])
            if isinstance(d, dict) and str(d.get("value") or "").strip())
        tags = item.get("tags") or []
        out[name] = {
            "levels": level_set,
            "can_disable": bool(thinking.get("can_disable")),
            "default_level": str(thinking.get("default_level") or "").strip().lower(),
            "vision": any(str(t).lower() == "vision" for t in tags),
        }
    return out


def _catalog_capabilities(token: str, realm: str,
                          account_id: int | None = None) -> dict[str, dict]:
    """拉一次目录并解析出能力表（网络段，可能在 `to_thread` 里跑）。"""
    from admin.platform.raccoon.core import client as _client
    from admin.platform.raccoon.core import endpoints as _ep

    url = _ep.llm_base_of(realm) + _ep.MODELS_PATH
    data = _client.request_json("GET", url, token=token, realm=realm,
                                account_id=account_id)
    categories = (data or {}).get("categories") if isinstance(data, dict) else None
    flat: list[dict] = []
    for cat in categories or []:
        for item in cat.get("models") or []:
            if not isinstance(item, dict):
                continue
            params = item.get("params") if isinstance(item.get("params"), dict) else {}
            flat.append({
                "name": item.get("name") or item.get("model_name"),
                "tags": item.get("tags") or [],
                "raccoon_thinking": params.get("raccoon_thinking"),
            })
    return _parse_capabilities(flat)


def capabilities_of(model: str, *, allow_fetch: bool = True) -> dict:
    """取某个模型的能力（缓存命中则零网络）。

    ## `allow_fetch=False`：只读缓存，绝不触发 IO

    `prepare_body` 是**请求主路径上的纯函数**：它被 `_forward` 调用时，
    调用方可能已经持有数据库 Session、也可能在测试/离线环境里完全
    没有可用的号池。若它顺手去开 `SessionLocal()` 并打一次上游，
    后果是：

      * 每条请求多一次「选号 + 目录拉取」，把号池租约和上游频率都占掉；
      * 无号的部署（账号还没导入）会**每条请求都失败一次**再退回默认；
      * 单元测试里会真的发起网络调用（`socket` 被 patch 时直接炸）。

    所以默认走 `allow_fetch=True`（给预热/显式刷新用），而
    `prepare_body` 传 `False`：只看缓存，没有就用保守默认。
    缓存由 `warm_capabilities()` 在请求之外（导入后 / 定时任务）预热。

    **绝不抛异常**：拿不到就返回空 dict（= 不认图片、档位不收敛），
    因为能力查询是优化项，不能因为它失败就把一条本来能通的对话打成 500。
    """
    global _capability_cache, _capability_fetched_at, _capability_failed_at

    name = str(model or "").strip()
    now = time.time()
    with _capability_lock:
        if _capability_cache and now - _capability_fetched_at < _CAPABILITY_TTL_SECONDS:
            cached = _capability_cache.get(name)
            if cached is not None:
                return cached
            # 缓存里有别的模型但没有这一个：说明目录变了（新上线的模型）。
            # 不立刻重拉，按保守默认走，等 TTL 到期再刷新。
            return {}
        if not allow_fetch:
            return {}
        if _capability_failed_at and now - _capability_failed_at < _CAPABILITY_RETRY_SECONDS:
            return {}

    fetched = _load_capabilities()
    if fetched is None:
        with _capability_lock:
            _capability_failed_at = time.time()
        return {}
    with _capability_lock:
        _capability_cache = fetched
        _capability_fetched_at = time.time()
        _capability_failed_at = 0.0
        return _capability_cache.get(name, {})


def warm_capabilities(force: bool = False) -> dict:
    """预热模型能力缓存（**在请求路径之外**调用）。

    调用点：
      * 导入 / 扫码入库之后（那些路径本来就持有已登录的账号）；
      * `raccoon_keepalive` 定时任务；
      * 控制台的「刷新额度」。

    返回缓存表（失败时为空 dict，不抛）。`force=True` 时忽略 TTL。
    """
    global _capability_cache, _capability_fetched_at, _capability_failed_at

    now = time.time()
    with _capability_lock:
        if (not force and _capability_cache
                and now - _capability_fetched_at < _CAPABILITY_TTL_SECONDS):
            return dict(_capability_cache)
    fetched = _load_capabilities()
    if not fetched:
        with _capability_lock:
            _capability_failed_at = time.time()
        return {}
    with _capability_lock:
        _capability_cache = fetched
        _capability_fetched_at = time.time()
        _capability_failed_at = 0.0
        return dict(_capability_cache)


def _load_capabilities() -> dict[str, dict] | None:
    """从号池取一个可用账号，拉一次目录。失败返回 `None`。

    用**独立短连接 Session**：这个过程可能发生在任意请求的线程里，
    不能借用调用方的 Session（会与记账 / 选号的事务互相干扰）。
    """
    try:
        from admin.db import SessionLocal
        from admin.platform import shared
        from admin.platform.raccoon.core import client as _client
        from admin.platform.raccoon.services import accounts as _acc

        with SessionLocal() as db:
            account = shared.select_account(
                db, storage=_acc.PLATFORM, realm="cn")
            if account is None:
                return None
            try:
                data = _acc.ensure_token(db, account)
            except _client.UpstreamError:
                return None
            token = _acc.token_of(data)
            if not token:
                return None
            caps = _catalog_capabilities(token, _acc.realm_of(account),
                                         int(account.id or 0))
            return caps or None
    except Exception as exc:  # noqa: BLE001 - 能力探测失败绝不打断请求
        logger.debug("小浣熊模型能力拉取失败：%s", type(exc).__name__)
        return None


def _converge_level(level: str, caps: dict) -> str:
    """把下游要的档位收敛到该模型**真实支持**的档位。

    ## 为什么必须收敛（2026-12-26 实测）

    给 `sn-sensenova-6-9-flash`（只有 level_1/3/5）传 `level_2`，上游回
    200 而不是 400 —— 它按最接近的档位静默跑了。用户在下游选「低思考」，
    实际拿到的强度是未知的，`reasoning_tokens` 也对不上预期。

    收敛规则：
      * 档位在模型集合里 → 原样；
      * `off` → 模型 `can_disable` 为真才给，否则**返回空串**（不改写，
        让上游用它自己的 `default_level`，那才是它真正会跑的值）；
      * 其余 → 在模型集合里找**数值最近**的档位（低→高就近取，避免
        用户选「低」却拿到「Max」）；
      * 模型集合为空（能力未知）→ 原样返回，不做猜测。
    """
    if not level:
        return ""
    levels = caps.get("levels") or frozenset()
    if not levels:
        return level
    if level in levels:
        return level
    if level == "off":
        return "off" if caps.get("can_disable") else ""
    # level_N -> 数值距离最近的可用档位
    try:
        want = int(level.rsplit("_", 1)[-1])
    except (ValueError, IndexError):
        return level
    best: tuple[int, str] | None = None
    for candidate in levels:
        try:
            num = int(candidate.rsplit("_", 1)[-1])
        except (ValueError, IndexError):
            continue
        delta = abs(num - want)
        if best is None or delta < best[0]:
            best = (delta, candidate)
    return best[1] if best else level


# ---------------------------------------------------------------------------
# 选号与调用
# ---------------------------------------------------------------------------
def _attempt(db, request, key, body: dict, realm: str):
    """选号 + 租约 + 调上游（失败换号重试）。

    ## 重试策略

    * **不重试**（直接跳出）的情况：客户端参数错（400/422）、
      模型不存在。这类错误与账号无关，换号也一样失败 ——
      继续换号只会把号池里健康的号逐个排掉。
    * **换号重试**：auth（这个号废了）、quota（这个号没额度了）、
      rate（换个号更快）、上游 5xx。

    每次循环都会 `exclude.add`，所以最多 MAX_ATTEMPTS 轮就一定能退出，
    不存在死循环。
    """
    model = str(body.get("model") or "")
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    #: 到目前为止的失败是否**全部**是额度问题（决定对外的 scope 粒度）
    quota_only = True
    tried = 0
    for _ in range(MAX_ATTEMPTS):
        account = shared.select_account(
            db, storage=raccoon_accounts.PLATFORM, realm=realm, key=key,
            model=model, exclude_ids=exclude)
        if account is None:
            break
        if not shared.lease(account):
            exclude.add(account.id)
            continue
        started = time.perf_counter()
        try:
            data = raccoon_accounts.ensure_token(db, account)
            result = client.request_json(
                "POST",
                raccoon_accounts.endpoints.llm_base_of(realm) + "/chat/completions",
                token=raccoon_accounts.token_of(data), realm=realm,
                json_body=body, account_id=int(account.id or 0))
            return result, account, started
        except client.UpstreamError as exc:
            shared.release(account)
            tried += 1
            cool = _cool_seconds(exc)
            if exc.kind == "quota" and model:
                # 额度类失败**先**落 (账号 × 模型) 冷却，不再整号冷却 600s。
                # 见 _cool_quota_model 的说明：换模型能绕开，整号摘掉太粗。
                _cool_quota_model(db, account, model)
                cool = 0
            shared.note_failure(
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model, public_platform=PUBLIC,
                cool_seconds=cool)
            # 把「谁的额度」钉在异常上：_fail() 据此写 402 的 scope 字段。
            # 尝试过至少两个号、且每一次都是额度 → 是平台级（换号无效）。
            all_quota = quota_only and exc.kind == "quota" and tried >= 2
            exc.quota_scope = ("platform:" + PUBLIC) if all_quota else "account"
            exc.account_id = int(getattr(account, "id", 0) or 0)
            exc.model = model
            quota_only = quota_only and exc.kind == "quota"
            last_error = exc
            exclude.add(account.id)
            # 客户端参数错（400/422）与账号无关：换号必然同样失败，
            # 立即停止，避免把健康号逐个排掉。
            #
            # ⚠️ 但 auth/quota/rate/**banned** 必须继续换号 —— 上游可能用
            # HTTP 400 承载业务码 401xx（`_classify(40101, 400)` = auth）；
            # 200109 是 **账号级** 封禁，换号正是唯一有效的处置。
            # 无条件 break 会让「这个号废了」变成「整次请求失败」，
            # 与上面 docstring 写的「auth → 换号重试」直接矛盾。
            if exc.status in (400, 422) and exc.kind not in (
                    "auth", "quota", "rate", "banned"):
                break
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            # 同流式路径：`logger.exception` 的 traceback 会带出
            # SQLAlchemy 绑定参数里的明文凭证，这里只记类型名。
            logger.warning("小浣熊调用失败 acc=%s: %s",
                           account.id, type(exc).__name__)
            last_error = client.UpstreamError("%s 调用异常（%s）"
                                              % (PUBLIC, type(exc).__name__),
                                              kind="upstream")
            exclude.add(account.id)
    if last_error is not None:
        raise last_error
    raise shared.PlatformRejected(
        503, "小浣熊没有可用账号（请先在控制台导入凭证并确认状态为启用）",
        kind="server_error", code="no_available_account",
        headers={"Retry-After": "3"})


def _bill(key, account, model, result, *, request, started=None, error="",
          stats: dict | None = None, account_id: int | None = None):
    try:
        from admin.db import SessionLocal

        usage = (result or {}).get("usage") or {}
        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        ttfb = total = 0
        if isinstance(stats, dict):
            ttfb = int(stats.get("ttfb_ms") or 0)
            total = int(stats.get("total_ms") or 0)
        if not (0 < ttfb <= (total or elapsed or 0)):
            ttfb = 0
        latency = max(total, elapsed or 0) or None
        if not ttfb:
            ttfb = latency
        with SessionLocal() as db:
            shared.record_usage(
                db,
                key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(account_id or getattr(account, "id", 0) or 0),
                model=model or str((result or {}).get("model") or ""),
                usage=usage, public_platform=PUBLIC,
                storage=raccoon_accounts.PLATFORM,
                error_kind=error, client_ip=_client_ip(request),
                use_case="raccoon-chat", seq=1,
                ttfb_ms=ttfb, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of_request(request))
    except Exception:  # noqa: BLE001
        logger.exception("小浣熊记账失败")


def _bill_error(key, request, body: dict, exc) -> None:
    """失败也落一行 `usage_logs`（error_kind=quota / rate / upstream…）。

    ## 为什么必须有

    以前只有成功路径记账：raccoon 的失败**一行都不落库**，于是
    「某个模型在这个平台上一直 1000007」在控制台的请求/用量页里完全看不见，
    只能靠一次次人肉试错；`dispatch._model_health_ok()` 的模型健康负缓存
    也拿不到证据（它的判据是 `usage_logs` 里该模型的成功/失败比）。

    这里只写「失败」这一件事，不扣额度（credits=0），不影响 Key 计费。
    """
    try:
        kind = str(getattr(exc, "kind", "") or "upstream")
        model = str(getattr(exc, "model", "") or (body or {}).get("model") or "")
        _bill(key, None, model, {}, request=request, error=kind,
              account_id=int(getattr(exc, "account_id", 0) or 0))
    except Exception:  # noqa: BLE001 - 记账失败不能影响错误响应
        logger.exception("小浣熊失败记账异常")


async def _forward(body: dict, request) -> JSONResponse:
    """鉴权 -> 选号 -> 上游 -> 记账。"""
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=PUBLIC)
        try:
            body = prepare_body(body)
        except ValueError as exc:
            # 请求体归一后为空（如只发了图片块）—— 明确的客户端错误，
            # 不是服务端故障，也绝不能伪造一句 "hi" 发上去。
            #
            # 这里可以直接 return：本函数有 `finally: db.close()`。
            # （流式那条路径没有同样的 finally，所以它用 _BadRequest
            #  穿过资源清理分支 —— 两处写法不同是有原因的。）
            return JSONResponse(
                {"error": {"type": "invalid_request_error",
                           "code": "empty_messages", "message": str(exc)}},
                status_code=400)
        try:
            # 选号 + 建连 + 读完整响应全程同步：留在事件循环上就是
            # 2026-11-16 那种「一次上游卡顿，全站停摆」，必须进工作线程。
            result, account, started = await asyncio.to_thread(
                _attempt, db, request, key, body, realm)
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            await asyncio.to_thread(_bill_error, key, request, body, exc)
            return _fail(exc)
        shared.release(account)
        shared.note_success(account)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        # `result` 可能是 `None`（上游 200 但 data 为空）。直接 JSONResponse(None)
        # 会给客户端一个字面量 `null`，/v1/chat/completions 的调用方解析
        # `choices[0]` 时崩掉。这里转成明确的错误。
        if not isinstance(result, dict):
            await asyncio.to_thread(_bill, key, account, str(body.get("model") or ""), {},
                  request=request, started=started, error="empty_upstream")
            return JSONResponse(
                {"error": {"type": "upstream_error", "code": "empty_response",
                           "message": "小浣熊上游返回空响应"}},
                status_code=502)
        await asyncio.to_thread(_bill, key, account, str(body.get("model") or ""), result,
              request=request, started=started)
        return JSONResponse(result)
    finally:
        db.close()


async def chat_completions(request):
    """对话入口。"""
    body = await _body_of(request)
    if not body.get("stream"):
        return await _forward(body, request)
    return await _forward_stream(body, request)


async def _forward_stream(body: dict, request):
    """流式：选号 -> 上游 SSE -> 逐帧透传 -> 收尾记账。

    小浣熊的流是标准 OpenAI chunk，**不用重塑**，只需：
      * 边转发边抓 `usage`（有的模型只在末帧给）
      * 转发结束后补 `[DONE]`（上游有时不给）
    """
    from admin.db import SessionLocal

    # **强制要 usage 尾帧**：客户端没带 `stream_options.include_usage` 时
    # 上游不发 usage —— 记账与客户端「消耗积分」全是 0。
    if body.get("stream") and not isinstance(
            (body.get("stream_options") or {}).get("include_usage"), bool):
        body = {**body, "stream_options": {"include_usage": True}}

    realm = _realm(request)
    db = SessionLocal()
    account = None
    upstream = None
    leased = False
    try:
        # ⚠️ `authenticate` 会抛 `PlatformRejected`（缺 Key / Key 无效）。
        # 这是**匿名请求也能打到**的路径，必须保证 db 被关掉：
        # 连接池上限 20+40，泄漏 60 次后全站 DB 操作都会超时。
        key = shared.authenticate(db, request, platform=PUBLIC)
        try:
            body = prepare_body(body)
        except ValueError as exc:
            # 请求体归一后为空（如只发了图片块）—— 明确的客户端错误。
            #
            # ⚠️ 这里**不能直接 return**：`return` 会跳过下面的
            # `except Exception`（那里才关 db），造成 Session 泄漏 ——
            # 匿名请求调用 60 次就能耗尽连接池、全站 DB 超时。
            # 用局部异常触发统一清理，再在 except 里转成 400。
            raise _BadRequest("empty_messages", str(exc)) from exc
        body["stream"] = True
        model = str(body.get("model") or "")
        stats: dict = {}
        exclude: set[int] = set()
        last_error = None
        started = time.perf_counter()

        for _ in range(MAX_ATTEMPTS):
            account = await asyncio.to_thread(shared.select_account,
                db, storage=raccoon_accounts.PLATFORM, realm=realm, key=key,
                model=model, exclude_ids=exclude)
            if account is None:
                break
            if not shared.lease(account):
                exclude.add(account.id)
                continue
            leased = True
            try:
                data = await asyncio.to_thread(raccoon_accounts.ensure_token, db, account)
                upstream = await http_shared.run_blocking(client.open_stream,
                    raccoon_accounts.endpoints.llm_base_of(realm) + "/chat/completions",
                    token=raccoon_accounts.token_of(data), realm=realm,
                    json_body=body, account_id=int(account.id or 0), stats=stats,
                               on_orphan=http_shared.close_quietly)
                break
            except client.UpstreamError as exc:
                shared.release(account)
                leased = False
                await asyncio.to_thread(shared.note_failure,
                    db, account, kind=exc.kind, detail=exc.detail or exc.message,
                    status=exc.status, model=model, public_platform=PUBLIC,
                    cool_seconds=_cool_seconds(exc))
                last_error = exc
                exclude.add(account.id)
            except Exception as exc:  # noqa: BLE001
                shared.release(account)
                leased = False
                # ⚠️ 不用 `logger.exception`：它会打出完整 traceback，
                # 而 SQLAlchemy 的异常 repr 带 `[parameters: (... 'eyJ...')]`，
                # 日志里就是一份明文凭证。只记类型名。
                logger.warning("小浣熊流式调用失败 acc=%s: %s",
                               account.id, type(exc).__name__)
                # 同理：`str(exc)` 会把绑定参数带进 message，
                # 而 message 会直接回给 /v1 调用方。
                last_error = client.UpstreamError(
                    "小浣熊调用异常（%s）" % type(exc).__name__, kind="upstream")
                exclude.add(account.id)
    except _BadRequest as exc:
        # 客户端错误：释放已持有资源（此处通常没有），关 db，回 400。
        if leased and account is not None:
            try:
                shared.release(account)
            except Exception:  # noqa: BLE001
                pass
        db.close()
        return JSONResponse(
            {"error": {"type": "invalid_request_error",
                       "code": exc.code, "message": exc.message}},
            status_code=400)
    except Exception:
        # 鉴权失败 / 选号中断：释放一切已持有的资源再抛出
        if leased and account is not None:
            try:
                shared.release(account)
            except Exception:  # noqa: BLE001
                pass
        if upstream is not None:
            try:
                upstream.close()
            except Exception:  # noqa: BLE001
                pass
        db.close()
        raise

    if upstream is None:
        db.close()
        if last_error is not None:
            await asyncio.to_thread(_bill_error, key, request, body, last_error)
            return _fail(last_error)
        raise shared.PlatformRejected(
            503, "小浣熊没有可用账号（请先在控制台导入凭证并确认状态为启用）",
            kind="server_error", code="no_available_account",
            headers={"Retry-After": "3"})

    holder: dict = {}
    cleaned = {"done": False}
    cleanup_lock = threading.Lock()

    def cleanup():
        """幂等清理：连接 / 租约 / Session / 记账。

        ## 为什么不能只靠生成器的 finally

        uvicorn 的 ASGI `spec_version` 是 2.3：客户端断连时会**取消 task**，
        同步生成器只是被丢弃，`finally` 要等 GC 才跑 —— 而 gc 时机不确定。
        实测：不显式 gc 时内层 `finally` 根本不执行。

        泄漏的后果不是「连接多占一会」，而是：
          * `shared.release()` 没跑 → 在途租约不减 →
            `MAX_IN_FLIGHT`（默认 3）耗尽后，**健康的号永久退出号池**；
          * httpx 连接与 DB Session 一起挂着。
        租约泄漏满 3 次，号池就 503，且**必须重启进程**才恢复。

        所以清理做成**幂等函数**，由 `starlette` 的
        `BackgroundTask`（响应结束/断开时一定会跑）兜底调用，
        生成器 finally 只作为快路径。
        """
        with cleanup_lock:   # 第 4 轮：读线程 / 钩子线程 / background 并发判重
            if cleaned["done"]:
                return
            cleaned["done"] = True
        try:
            if upstream is not None:
                upstream.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            shared.release(account)
            shared.note_success(account)
            db.commit()
        except Exception:  # noqa: BLE001
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        try:
            _bill(key, account, model, {"usage": holder.get("usage") or {}},
                  request=request, started=started, stats=stats)
        except Exception:  # noqa: BLE001
            logger.exception("小浣熊流式记账失败")
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass

    def generator():
        try:
            yield from _relay_stream(upstream, holder)
        except client.UpstreamError as exc:
            yield ("data: %s\n\n" % json.dumps(
                {"error": {"message": exc.message, "type": exc.kind}},
                ensure_ascii=False)).encode()
        except Exception as exc:  # noqa: BLE001
            # ⚠️ 这里必须兜住**所有**异常，不能只 catch UpstreamError。
            # 上游中途断流抛的是 `httpx.RemoteProtocolError` /
            # `httpx.ReadTimeout`，它不在 UpstreamError 的继承链上 ——
            # 旧写法会让异常逃出生成器，客户端收到的是
            # 「无 [DONE]、无错误帧」的裸截断，表现成「回复说到一半没了」，
            # 且网关日志里只有一条 traceback，看不出是流断的。
            # 补一个合法的错误帧 + [DONE]，客户端才能正常收尾。
            logger.warning("小浣熊流式转发中断：%s", type(exc).__name__)
            try:
                yield ("data: %s\n\n" % json.dumps(
                    {"error": {"message": "上游连接中断（%s）"
                                          % type(exc).__name__,
                               "type": "upstream_error"}},
                    ensure_ascii=False)).encode()
            except Exception:  # noqa: BLE001 - 客户端可能已断开
                pass
        finally:
            # 快路径：正常结束时立即清理
            cleanup()

    # 第 4 轮 R4-BE-05：/v1/messages、/v1/responses 把它交给中继；中继不会跑内层
    # 响应的 background，一帧没读时 generator 也不会启动 → 钩子兜底（守护线程）。
    # 第 5 轮（A6）：直连 /v1/chat/completions 时，响应头发送失败会让 __call__ 直接抛出，
    # background **不会**跑（上面「一定会跑」只对正常结束 / 读流中途断开成立）→
    # 用 guarded_stream_response，自身 finally 里也调未启动钩子。
    return bridge.guarded_stream_response(
        # **空闲心跳**：上游排队/限流/慢思考时整条流可能几十秒无字节，
        # 每 8 秒一帧**空增量 data 帧**（真实事件，会被解析并重置客户端
        # idle 计时器；旧注释帧已被证明无效，可用
        # MIRAIHUB_KEEPALIVE_DATA_FRAME=0 回退）。
        # P4：异步桥（不占 anyio 令牌；断连后停读上游并 close 生成器）
        http_shared.async_stream(generator(), ping=bridge.CHAT_PING),
        cleanup, name="raccoon-unstarted",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        # 兜底：读流中途客户端断开时 Starlette 仍会跑 background
        background=BackgroundTask(cleanup))


def _relay_stream(upstream, holder: dict):
    """逐事件转发上游 SSE，抓 usage，必要时补 `[DONE]`。

    ## 必须同时兼容两种上游形态

    SSE 规范里一个事件是「多行 `data:` 直到空行」。但真实上游分两类：

      A. **标准形态**：每个事件以空行结尾，长 body 会拆成多行 `data:`。
      B. **精简形态**：一条 `data:` 就是一个完整 JSON，**不发空行**。

    只按 A 处理会把 B 的连续几个 chunk 拼成一条非法 payload
    （`{"a":1}{"b":2}`），`json.loads` 失败 → 整段流内容丢失；
    只按 B 处理会把 A 的多行 body 拆成多个坏帧。

    判据：读到一条 `data:` 且**累积内容本身就是一个完整 JSON**，
    说明它自成事件（形态 B），立即提交；否则继续累积等空行（形态 A）。
    这个探测只在「还没有后续行」时做猜测 —— 一旦该事件后面确实跟了
    空行，两种判据结论一致，不会歧义。
    """
    saw_done = False
    data_lines: list[str] = []
    head_lines: list[str] = []

    def emit(payload: str, head: str):
        """产出单帧。返回 True 表示是 [DONE]。"""
        if payload.strip() == "[DONE]":
            holder.setdefault("usage", holder.get("usage") or {})
            return "done"
        try:
            chunk = json.loads(payload)
        except ValueError:
            # 不是 JSON：原样透传，别吞。
            # 注意 `id:` / `event:` / `retry:` 这些 head 行在 JSON 分支也要带上，
            # 否则 `Last-Event-ID` 续传会失效（之前只在非 JSON 分支拼 head）。
            body = "".join("data: %s\n" % x for x in payload.split("\n"))
            return head + body + "\n"
        # ⚠️ 上游偶尔发 `data: "pong"` / `data: [1,2,3]` 这类非对象帧
        # （心跳、厂商扩展）。直接 `.get()` 会 AttributeError，
        # 而它不在 `except UpstreamError` 覆盖范围内 —— 整个流被截断。
        if isinstance(chunk, dict):
            usage = chunk.get("usage")
            if isinstance(usage, dict) and usage:
                holder["usage"] = usage
        return head + "data: %s\n\n" % json.dumps(chunk, ensure_ascii=False)

    def commit():
        if not data_lines:
            return None
        return emit("\n".join(data_lines), "".join(head_lines))

    for raw in upstream.iter_lines():
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        line = line.rstrip("\r\n")

        # 空行 = 事件边界（形态 A）
        if not line:
            out = commit()
            data_lines, head_lines = [], []
            if out is None:
                continue
            if out == "done":
                saw_done = True
                yield b"data: [DONE]\n\n"
                continue
            yield out.encode()
            continue

        if line.startswith("data:"):
            piece = line[5:].lstrip()
            data_lines.append(piece)
            # 形态 B 探测：单行即完整 **对象** 时立刻提交。
            #
            # ⚠️ 判据必须是「以 `{` 开头且解析成 dict」，不能是「能 json.loads」。
            # 实测漏洞：形态 A 的多行事件写成
            #     data: 123
            #     data: 456
            #     data: 789
            # （想表达一个数组）时，`123` 本身是合法 JSON → 被当成形态 B
            # 提前提交，整个事件被拆成 3 帧。
            # 真实上游 chunk 都是闭合对象，加 `{` 前缀判断即可排除标量/数组；
            # 再要求结果是 dict，避免 `[1,2,3]` 这种扩展帧被误判。
            if len(data_lines) == 1 and piece.startswith("{"):
                try:
                    if not isinstance(json.loads(piece), dict):
                        raise ValueError("not a dict")
                except ValueError:
                    pass
                else:
                    out = commit()
                    data_lines, head_lines = [], []
                    if out == "done":
                        saw_done = True
                        yield b"data: [DONE]\n\n"
                    elif out is not None:
                        yield out.encode()
        elif line.startswith(":"):
            # 注释/心跳：直接透传，不参与事件聚合
            yield (line + "\n").encode()
        else:
            head_lines.append(line + "\n")

    # 上游没给结尾空行时，把最后一个事件补出去
    out = commit()
    if out is not None:
        if out == "done":
            saw_done = True
            yield b"data: [DONE]\n\n"
        else:
            yield out.encode()

    if not saw_done:
        yield b"data: [DONE]\n\n"


async def messages(request):
    """Anthropic 协议（**转换整段收敛到 protocol_bridge**）。

    请求方向 / 非流式响应方向原本就是完整的；本次把**流式方向**换成
    `bridge.anthropic_stream_relay` —— 旧中继把 `delta.tool_calls`
    静默丢掉、stop_reason 恒 `end_turn`、思考链混进正文、上游错误帧
    被吞。桥里全部修正：tool_use 块 + input_json_delta + thinking 块
    + 空闲心跳 + error 事件。
    """
    body = await _body_of(request)
    normalized = bridge.anthropic_to_openai(body)
    model = str(body.get("model") or "")
    if not body.get("stream"):
        normalized["stream"] = False
        response = await _forward(normalized, request)
        if getattr(response, "status_code", 200) >= 400:
            return response
        try:
            payload = json.loads(response.body)
        except Exception:  # noqa: BLE001
            return response
        return JSONResponse(bridge.openai_to_anthropic(payload, model))
    inner = await _forward_stream(normalized, request)
    if getattr(inner, "status_code", 200) >= 400:
        return inner
    return bridge.anthropic_stream_relay(inner, model, prefix="raccoon")


async def count_tokens(request):
    """本地估算（上游没有这个接口）。"""
    body = await _body_of(request)
    parts = []
    if isinstance(body.get("system"), str):
        parts.append(body["system"])
    for message in body.get("messages") or []:
        if isinstance(message, dict):
            content = message.get("content")
            parts.append(content if isinstance(content, str) else str(content or ""))
    text = "\n".join(parts)
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return JSONResponse({"input_tokens": cjk + max(1, (len(text) - cjk) // 4)})


async def responses(request):
    """OpenAI Responses 协议（**转换整段收敛到 protocol_bridge**）。

    旧实现不发 function_call 输出项、流式没有
    `response.function_call_arguments.delta`、`length` 截断被报成
    `completed`。桥里全部修正。
    """
    body = await _body_of(request)
    normalized = bridge.responses_to_openai(body)
    model = str(body.get("model") or "")
    if not body.get("stream"):
        normalized["stream"] = False
        response = await _forward(normalized, request)
        if getattr(response, "status_code", 200) >= 400:
            return response
        try:
            payload = json.loads(response.body)
        except Exception:  # noqa: BLE001
            return response
        return JSONResponse(bridge.openai_to_responses(payload, model))
    inner = await _forward_stream(normalized, request)
    if getattr(inner, "status_code", 200) >= 400:
        return inner
    return bridge.responses_stream_relay(inner, model, prefix="raccoon")


async def list_models(request):
    """/v1/models —— 返回**全部可调**模型；无号时回落数据库目录。

    ## 为什么不过滤 `visible`

    实测（2026-11-03）`raccoon-090dd3` 等 3 个模型的 `visible` 是 `false`，
    但它们**能正常对话**（`/v1/chat/completions` 返回 200 + 真实回复）。
    `visible` 是客户端 UI 的「要不要放进下拉框」，不是「能不能调」。
    按它过滤会把主力模型藏起来 —— 第一版就是这么错的，`/v1/models`
    返回空列表，而对话却是通的。

    所以：全部返回，用 `visible` 标注可见性由客户端自己决定。
    """
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        realm = _realm(request)
        account = await asyncio.to_thread(shared.select_account,
            db, storage=raccoon_accounts.PLATFORM, realm=realm,
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({
                "object": "list",
                "data": shared.catalog_from_db(db, raccoon_accounts.PLATFORM),
                "note": "号池没有可用小浣熊账号，仅返回配置目录"})
        try:
            data = await asyncio.to_thread(raccoon_accounts.ensure_token, db, account)
            token = raccoon_accounts.token_of(data)
            models = await asyncio.to_thread(client.fetch_models, token, realm,
                                         account_id=int(account.id or 0))
        except client.UpstreamError as exc:
            return _fail(exc)
    payload = [{"id": m["name"], "object": "model",
                "owned_by": "raccoon",
                # `name` 是**官方展示名**：模型 id 是小浣熊的内部代号
                # （`raccoon-090dd3` / `sn-glm-5-3`），只有展示名能和别的平台
                # 聚到一起（`DeepSeek-V4.1-Flash-1017` ↔ `DeepSeek-V4.1-Flash`）。
                # 同步时它还会落进 `note`，模型配置页终于能看懂这行是什么。
                "name": m.get("display") or m["name"],
                "display_name": m.get("display") or m["name"],
                # ⚠️ 必须带上描述：模型名是代号（`raccoon-090dd3` /
                # `sn-glm-5-3`），没有描述用户在模型配置里根本看不出
                # 它是什么、该不该开。上游 `/model_catalog` 的
                # `display_description` 正是那条文案，漏传就等于丢掉了
                # 唯一能解释模型用途的信息。
                "description": m.get("description") or "",
                # 计费倍率：`billing_effective_multiplier` 是**实扣**倍率
                # （限免 / 折扣之后），`billing_multiplier` 是标价。
                # 两者都透出，模型配置页才能显示「×0.25」而不是「无」，
                # 也才能解释「标价 0.5 但当前限免」。
                "billing_multiplier": m.get("billing_multiplier"),
                "billing_effective_multiplier": m.get("billing_effective_multiplier"),
                "billing_category": m.get("billing_category") or "",
                "billing_status": m.get("billing_status") or "",
                "billing_status_note": m.get("billing_status_note") or "",
                # 能力元数据（上游 tags / 上下文），同步后进 upstream_metadata，
                # 模型配置页的标签与 tooltip 都用得上。
                "tags": m.get("tags") or [],
                # ## 视觉能力显式标注
                #
                # 上游用 `tags` 里的 `vision` 表达这件事，但下游客户端不会去
                # 解析标签数组。`capabilities.vision` 让客户端一眼能判断
                # 「这个模型能不能收图」—— 网关也确实按它决定放不放图片。
                "capabilities": {
                    "vision": "vision" in [str(t).lower() for t in (m.get("tags") or [])],
                },
                "maxInputTokens": m.get("context_window"),
                "maxOutputTokens": m.get("max_tokens"),
                "visible": bool(m.get("visible", True))}
               for m in models]
    return JSONResponse({"object": "list", "data": payload})


async def balance(request):
    """/v1/balance —— 用第一个可用账号探一次积分。"""
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=PUBLIC)
        realm = _realm(request)
        account = await asyncio.to_thread(shared.select_account,
            db, storage=raccoon_accounts.PLATFORM, realm=realm,
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({"platform": PUBLIC, "realm": realm,
                                 "reachable": False, "models": 0,
                                 "note": "号池没有可用账号"}, status_code=503)
        try:
            data = await asyncio.to_thread(raccoon_accounts.ensure_token, db, account)
            token = raccoon_accounts.token_of(data)
            points = await asyncio.to_thread(client.fetch_points, token, realm,
                                         account_id=int(account.id or 0))
            models = await asyncio.to_thread(client.fetch_models, token, realm,
                                         account_id=int(account.id or 0))
        except client.UpstreamError as exc:
            return _fail(exc)
    return JSONResponse({"platform": PUBLIC, "realm": realm, "reachable": True,
                         "available": points.get("available"),
                         "daily": points.get("daily_balance"),
                         "models": len(models), "unit": "points"})


#: 请求体预处理后的路径表
_HANDLERS = {
    "/v1/chat/completions": chat_completions,
    "/v1/messages": messages,
    "/v1/messages/count_tokens": count_tokens,
    "/v1/responses": responses,
    "/v1/models": list_models,
    "/v1/balance": balance,
}


async def dispatch(request, path: str):
    """`PlatformDispatchMiddleware` 的唯一入口（**必须 async**）。"""
    handler = _HANDLERS.get(path)
    if handler is None:
        return JSONResponse(
            {"error": {"message": "小浣熊不支持 %s" % path,
                       "type": "invalid_request_error"}},
            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
