# -*- coding: utf-8 -*-
"""Trae CN **agent-v3** 通道：`POST /api/agent/v3/create_agent_task`。

## 为什么需要它（故障根因）

2026-12-21 起，Trae 国内网关对**部分账号**的 `POST /api/agent/v3/llm_utils_chat`
（也就是本项目 `core/solo.py` 用的 SOLO 通道）做**端点级拒绝**，一律回：

    HTTP 403 {"code":4011,"message":"access_rejected [U002]"}

而**同一个账号的官方客户端照常能对话** —— 因为客户端走的是另一条通道
`create_agent_task`（agent v3，请求体加密 + 任务事件流）。所以这个 4011
**不是账号凭据问题**：token 是好的，余额是好的，设备号也是好的，
只是"这条端点不对这个号开放了"。

对照实现（都验证过 v3 端点对这类账号仍返回 200）：

* `NextAgentX/qoder-trae-workbuddy-switch` → `crates/buddy-switch-gateway/src/trae/agent_v3.rs`
  （issue #347 第二轮，Rust 移植；分类为 `AccessRejected`：**不冷却、不禁用账号**，
  并在成功后把该账号 1 小时内直接走 v3）
* `shuishuipingan/trae2api-hub` → `trae_agent_v3.py`（Python 原始实现；
  另修了"会话 id 中毒"导致的持续 4011，见下面 `rotate_conversation`）

## 它做什么

1. 把 OpenAI 形态的 `messages` 拍平成单条 `user_input` 提示词 + 工具声明；
2. 用 AES-256-GCM 加封请求体，生成两颗校验头 `X-Request-Pin` / `X-Requested-At`；
3. 把 v3 任务事件流**就地翻译成 SOLO 事件流**（`output` / `token_usage` /
   `done` / `error`），因此 `gateway._solo_chat` 的事件渲染一行都不用改；
4. 收到 `event: error code=4011`（会话 id 中毒）时**换会话盐重试一次**
   —— 这是 trae2api-hub CHANGELOG 1.14.1 记的那个坑：某个
   `conversation_id` 在上游被卡住后，之后发往任何账号的 `create_agent_task`
   都会回 4011，与账号、余额、设备号全都无关。

## 线格式（改之前先看这几条）

* 端点：`https://api5-normal.mchost.guru/api/agent/v3/create_agent_task`
  （注意与 SOLO 的 `trae-api-cn.mchost.guru` **不同主机**）
* 请求体：`base64(nonce[12] || AESGCM(ciphertext||tag))`
  * `key = BASE_KEY`，前 8 字节与随机 `salt` 逐字节 XOR
  * `AAD = ASCII(str(X-Requested-At))`（秒级时间戳）
  * `X-Request-Pin = hex(salt)`，`X-Requested-At = 秒`，`X-Requested-At-Ms = 毫秒`
* `User-Agent` 必须是 `TraeClient/TTNet`；`Authorization: Cloud-IDE-JWT`
  与 `X-Ide-Token` / `X-Cloudide-Token` 三条并带
* 客户端版本 `3.4.38` / 版本码 `20261124`（用 IDE 的版本会被判 4001）
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid

logger = logging.getLogger("admin.platform.trae.agent_v3")

#: agent-v3 上游主机（与 SOLO 的 trae-api-cn 不是同一台）。
AGENT_V3_ORIGIN = "https://api5-normal.mchost.guru"
TASK_PATH = "/api/agent/v3/create_agent_task"

#: Trae 客户端内置的根密钥（32 字节 hex）。它不是账号凭据：
#: 每次请求仍会与随机 salt 派生出会话密钥。
BASE_KEY_HEX = "6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955"

CLIENT_VERSION = "3.4.38"
CLIENT_VERSION_CODE = "20261124"
PLUGIN_CHANNEL = "stable_cn"

#: 工具结果回传后的收尾提示（照搬参考实现）：避免模型用相同参数反复重调。
TOOL_RESULT_FOLLOWUP_NOTE = (
    "[System] The tool result(s) above are the completed results of the tool calls "
    "made for this turn. Do NOT call the same tool with the same arguments again. "
    "If you now have enough information to answer the user, reply directly in plain text."
)

#: 只有这些 function 走 agent-v3；`git_ai` / `multimodal` 这条通道承载不了。
_AGENT_TYPES = {"solo_work_lite": "solo_agent", "solo_agent": "solo_agent",
                "code_reviewer": "code_reviewer"}


class AgentV3Unsupported(ValueError):
    """这条请求无法在 agent-v3 上表达（带图 / 没有消息）。调用方回原错误。"""


# ---------------------------------------------------------------------------
# AES-256-GCM 加封
# ---------------------------------------------------------------------------
def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("agent-v3 需要 cryptography 提供 AES-GCM：%s" % exc) from exc
    return AESGCM


def base_key() -> bytes:
    raw = bytes.fromhex(BASE_KEY_HEX)
    if len(raw) != 32:
        raise RuntimeError("agent-v3 根密钥必须是 32 字节")
    return raw


def derive_key(salt: bytes) -> bytes:
    """`BASE_KEY` 前 8 字节与 salt 逐字节 XOR。"""
    key = bytearray(base_key())
    for index, byte in enumerate(salt[:8]):
        key[index] ^= byte
    return bytes(key)


def seal(plaintext: bytes, at: int, *, salt: bytes | None = None,
         nonce: bytes | None = None) -> dict:
    """加封一次请求体，返回 `{body, request_pin, requested_at}`。

    `salt` / `nonce` 只在自测里指定（复现同一密文），生产走随机。
    """
    salt = salt if salt is not None else uuid.uuid4().bytes[:8]
    nonce = nonce if nonce is not None else uuid.uuid4().bytes[:12]
    if len(salt) != 8 or len(nonce) != 12:
        raise ValueError("salt 必须是 8 字节、nonce 必须是 12 字节")
    cipher = _aesgcm()(derive_key(salt))
    sealed = cipher.encrypt(nonce, plaintext, str(at).encode("ascii"))
    return {"body": base64.b64encode(nonce + sealed).decode("ascii"),
            "request_pin": salt.hex(),
            "requested_at": str(at)}


def unseal(body: str, request_pin: str, requested_at: str) -> bytes:
    """`seal` 的逆运算（自测与排障用）。"""
    blob = base64.b64decode(body)
    if len(blob) < 12 + 16:
        raise ValueError("密文长度不合法")
    salt = bytes.fromhex(request_pin)
    return _aesgcm()(derive_key(salt)).decrypt(
        blob[:12], blob[12:], str(requested_at).encode("ascii"))


# ---------------------------------------------------------------------------
# 会话 id（4011 中毒时的轮换点）
# ---------------------------------------------------------------------------
_conv_lock = threading.Lock()
_conv_salts: dict[str, int] = {}


def _conv_salt(uid: str) -> int:
    with _conv_lock:
        return _conv_salts.get(uid, 0)


def rotate_conversation(uid: str) -> int:
    """把这个账号的会话盐 +1 ⇒ 下一次派生出全新的 `conversation_id`。

    trae2api-hub 1.14.1 的结论：某个 `conversation_id` 在上游被卡住后，
    用它的 `create_agent_task` 会**永久**回 4011（换账号也一样），
    只能换 id。这里按账号记盐，不影响别的会话。
    """
    with _conv_lock:
        value = _conv_salts.get(str(uid or ""), 0) + 1
        _conv_salts[str(uid or "")] = value
        return value


def conversation_id(uid: str, messages: list) -> str:
    """同一段对话复用同一个 `conversation_id`（上游按会话归组用量与前缀缓存）。"""
    basis = ""
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("role") or "").lower() in ("user", "human"):
            content = item.get("content")
            if isinstance(content, str):
                basis = content[:200]
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        basis = str(part.get("text") or "")[:200]
                        break
            if basis:
                break
    seed = "%s|%s|%d" % (uid or "", basis, _conv_salt(uid))
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()
    return "%s-%s-%s-%s-%s" % (digest[:8], digest[8:12], digest[12:16],
                               digest[16:20], digest[20:32])


# ---------------------------------------------------------------------------
# 设备身份 / 请求头
# ---------------------------------------------------------------------------
def _device_pair(data: dict, device_id: str = "", machine_id: str = "") -> tuple[str, str]:
    from admin.platform.trae.core import solo as trae_solo

    device = str(device_id or data.get("device_id")
                 or trae_solo.DEFAULT_DEVICE_ID)
    machine = str(machine_id or data.get("machine_id")
                  or trae_solo.DEFAULT_MACHINE_ID)
    return device, machine


def build_headers(creds, sealed: dict, *, device_id: str = "",
                  machine_id: str = "", now_ms: int = 0) -> dict:
    """v3 出站头。名字大小写不敏感，HTTP/2 会统一小写。"""
    from admin.platform.trae.core import client as tc

    data = tc.as_mapping(creds)
    token = tc.token_of(data)
    if not token:
        raise RuntimeError("账号缺少 access token")
    uid = str(tc.uid_of(data) or "")
    device, machine = _device_pair(data, device_id, machine_id)
    inner = data.get("account") if isinstance(data.get("account"), dict) else {}
    version = os.environ.get("TRAE_AGENT_V3_IDE_VERSION") or CLIENT_VERSION
    code = os.environ.get("TRAE_AGENT_V3_IDE_VERSION_CODE") or CLIENT_VERSION_CODE
    trace = uuid.uuid4().hex
    span = uuid.uuid4().hex[:16]
    now_ms = int(now_ms or time.time() * 1000)
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Accept-Encoding": "identity",
        "User-Agent": "TraeClient/TTNet",
        "Authorization": "Cloud-IDE-JWT " + token,
        "X-Cloudide-Token": token,
        "X-Ide-Token": token,
        "X-Uid": uid,
        "X-App-Id": str(data.get("app_id") or "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"),
        "App-Version": version,
        "X-App-Version": version,
        "X-Ide-Version": version,
        "X-Ide-Version-Code": code,
        "X-App-Version-Code": code,
        "X-Ide-Version-Type": "stable",
        "X-Plugin-Channel": PLUGIN_CHANNEL,
        "Package-Type": "stable_cn",
        "X-Device-Id": device,
        "X-Machine-Id": machine,
        "X-Device-Type": "windows",
        "X-Device-Cpu": "Intel",
        "X-OS-Version": "Windows 11 Pro",
        "X-Device-Brand": "All%20Series",
        "Request-Traffic-Type": "prod",
        "X-User-Region": inner.get("storeCountryCode") or "CN",
        "X-Harness": "1",
        "X-Bridge-Transport": "aha",
        "X-Agent-Host-Type": "0",
        "X-Lgw-Req-Sdk-Type": "3",
        "X-Custom-Trace-Id": trace,
        "Traceparent": "00-%s-%s-01" % (trace, span),
        "X-Flow-Traceparent": "04-%s-%s-01" % (trace, span),
        "X-Request-Id": "req_" + str(uuid.uuid4()),
        "X-Trae-Request-Id": str(uuid.uuid4()),
        "X-Request-Pin": sealed["request_pin"],
        "X-Requested-At": sealed["requested_at"],
        "X-Requested-At-Ms": str(now_ms),
    }
    return headers


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------
def _content_text(content) -> str:
    """抽正文；遇到图片抛 `AgentV3Unsupported`（本期不走 v3）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
                continue
            if not isinstance(part, dict):
                continue
            kind = str(part.get("type") or "")
            if kind in ("image_url", "image", "input_image") or \
                    "image_url" in part or "image" in part:
                raise AgentV3Unsupported("带图请求不走 agent-v3")
            text = part.get("text")
            if text is None:
                text = part.get("content")
            if isinstance(text, str):
                chunks.append(text)
        return "\n".join(chunks)
    if isinstance(content, dict):
        if "image_url" in content or "image" in content:
            raise AgentV3Unsupported("带图请求不走 agent-v3")
        text = content.get("text")
        if text is None:
            text = content.get("content")
        return str(text or "")
    return ""


def _tool_name_of(call: dict) -> tuple[str, str]:
    fn = call.get("function") if isinstance(call.get("function"), dict) else call
    return str(call.get("id") or ""), str(fn.get("name") or "")


def flatten_messages(messages: list) -> tuple[str, str]:
    """OpenAI 形态消息 → `(prompt, system_prompt)`。

    形状对齐参考实现：`User: …` / `Assistant: …`（后跟
    `[Assistant called tool …]`）/ `Tool result (call_id=…): …`，块间空行。
    """
    system_parts: list[str] = []
    blocks: list[str] = []
    names: dict[str, str] = {}
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("role") or "").lower() in ("assistant", "model"):
            for call in item.get("tool_calls") or []:
                if isinstance(call, dict):
                    cid, name = _tool_name_of(call)
                    if cid and name:
                        names[cid] = name
            call = item.get("function_call")
            if isinstance(call, dict):
                cid, name = _tool_name_of(call)
                if cid and name:
                    names[cid] = name

    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").lower()
        text = _content_text(item.get("content")).strip()
        if role in ("system", "developer"):
            if text:
                system_parts.append(text)
        elif role in ("user", "human"):
            blocks.append("User: " + text)
        elif role in ("assistant", "model"):
            block = ("Assistant: " + text) if text else "Assistant:"
            for call in item.get("tool_calls") or []:
                if isinstance(call, dict):
                    block += _call_note(call)
            call = item.get("function_call")
            if isinstance(call, dict):
                block += _call_note(call)
            blocks.append(block)
        elif role in ("tool", "function"):
            cid = str(item.get("tool_call_id") or "")
            name = str(item.get("name") or "") or names.get(cid, "")
            suffix = (", name=%s" % name) if name else ""
            blocks.append("Tool result (call_id=%s%s):\n%s" % (cid, suffix, text))
        elif text:
            blocks.append("%s: %s" % (role, text))

    if not blocks:
        raise AgentV3Unsupported("没有可发送的对话内容")
    return "\n\n".join(blocks), "\n\n".join(system_parts)


def _call_note(call: dict) -> str:
    cid, name = _tool_name_of(call)
    fn = call.get("function") if isinstance(call.get("function"), dict) else call
    args = fn.get("arguments")
    if isinstance(args, str):
        text = args
    elif args is None:
        text = ""
    else:
        text = json.dumps(args, ensure_ascii=False)
    return "\n[Assistant called tool %s (call_id=%s) with arguments: %s]" % (
        name, cid, text)


def _tool_declarations(tools: list) -> tuple[list, dict]:
    """OpenAI `tools` → `(mcp_tool_list, mcp_tool_name)`。"""
    specs: list[dict] = []
    names: list[str] = []
    for item in tools or []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or "").strip()
        if not name or name in names:
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        specs.append({
            "name": name,
            "full_label": "client_" + name,
            "description": str(fn.get("description") or ""),
            "input_schema": json.dumps(params, ensure_ascii=False),
        })
        names.append(name)
    if not specs:
        return [], {}
    return ([{"server_name": "client", "defer_loading_server_name": "client",
              "tools": specs}], {"client": names})


def _render_variables(uid: str, device: str, model_key: str, prompt: str,
                      system_prompt: str, now: datetime.datetime | None = None,
                      agent_type: str = "solo_agent") -> dict:
    now = now or datetime.datetime.now()
    weekday = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
               "Saturday", "Sunday"][now.weekday()]
    return {
        "agent_name": "Agent",
        "agent_type": agent_type,
        "is_solo_mode": True,
        "is_in_chat_mode": False,
        "is_in_plan_v2": True,
        "finish_tool_name": "finish",
        "response_can_be_text": True,
        "native_function_call": True,
        "is_auto_mode": False,
        "powered_by": model_key,
        "date": now.strftime("%Y-%m-%d"),
        # 同一天内保持稳定：逐秒变化的 current_time 会让上游前缀缓存全失效。
        "current_time": now.strftime("%Y%m%d") + " 00:00:00, " + weekday,
        "user_timezone": "Asia/Shanghai",
        "workspace_folder": "",
        "workspace_folders": "",
        "workspace_rule": "",
        "global_rule": "",
        "left_turns": None,
        "enable_multi_agent_reader": False,
        "sub_agents": None,
        "parent_agent_instruction": None,
        "user_auto_run_prompt": None,
        "custom_agent_prompt": system_prompt or None,
        "system_type": "Windows",
        "locale": "zh-cn",
        "language_settings": "zh-cn",
        "environment_context": "",
        "os_version": "Windows 11 Pro",
        "available_commands": None,
        "actived_environments": "",
        "supported_environments": "",
        "init_env_enabled": "true",
        "has_terminal_info": True,
        "max_terminals_count": 5,
        "available_terminals_count": 0,
        "available_terminals": ("<available_terminal>\nNo available terminals. "
                                "Running command will automatically create a new terminal.\n"
                                "</available_terminal>"),
        "terminal_shell_type": "powershell7+",
        "memory_info": None,
        "project_chat_memory_folder": "",
        "chat_memory_folder": "",
        "project_id_for_chat_memory": "",
        "enable_chat_memory_with_history": False,
        "enable_todo_list": True,
        "empty_todo_list": True,
        "current_filename": "",
        "brand": "Trae",
        "hash_workspace": False,
        "hash_code": 0,
        "hash_file": 0,
        "hash_folder": 0,
        "is_command": False,
        "identifier": "",
        "is_inline_chat": False,
        "badge_clickable": True,
        "workspace_path": "",
        "file_path": None,
        "is_workspace_folder_changed": False,
        "is_worktree": False,
        "home_dir": "",
        "unique_user_id": device or uid,
        "workspace_id": "",
        "user_data_dir": "",
        "skills_dir": None,
        "vm_session_base_dir": None,
        "work_dir": None,
        "upload_dir": None,
        "design_libraries_dir": None,
        "enable_terminal_tool": None,
        "enable_plan_mode": None,
        "language": "",
        "raw_input": prompt,
        "input": prompt,
        "doc_type": "",
        "sandbox_mode_enabled": "true",
        "sandbox_filesystem_config": "",
        "sandbox_network_config": None,
        "ralph_loop_context": None,
        "is_scheduled_task": None,
    }


def build_body(creds, model: str, messages: list, *, max_tokens: int = 0,
               tools: list | None = None, device_id: str = "",
               machine_id: str = "") -> dict:
    """组装 `create_agent_task` 请求体（未加密的明文 dict）。

    `model` 会先归一成上游 `config_name` —— **大小写错了上游只回一句
    `config item is empty for config opt: {...,"ConfigName":"DeepSeek-V4.1-Flash"}`**，
    扫日志的人根本看不出是名字写错。归一见 `solo.upstream_model_name`。
    """
    from admin.platform.trae.core import client as tc
    from admin.platform.trae.core import solo as trae_solo

    data = tc.as_mapping(creds)
    token = tc.token_of(data)
    if not token:
        raise RuntimeError("账号缺少 access token")
    uid = str(tc.uid_of(data) or "")
    device, _machine = _device_pair(data, device_id, machine_id)
    model = trae_solo.upstream_model_name(
        model, tc.normalize_realm(data.get("realm") or ""))
    if not model:
        raise AgentV3Unsupported("模型名为空")

    prompt, system = flatten_messages(messages)
    version = os.environ.get("TRAE_AGENT_V3_IDE_VERSION") or CLIENT_VERSION

    mcp_tool_list, mcp_tool_name = _tool_declarations(tools or [])
    parts = [prompt]
    declared = [item["name"] for server in mcp_tool_list
                for item in server.get("tools") or []]
    if declared:
        parts.append(
            "Available tools: %s.\nOnly these can be run in this conversation. "
            "Call one through run_mcp, with server_name \"client\" and tool_name "
            "exactly as written here. A call to any other name fails, even if an "
            "earlier turn made one." % ",".join(declared))
    has_tool_result = any(
        str(item.get("role") or "").lower() in ("tool", "function")
        for item in messages or [] if isinstance(item, dict))
    if has_tool_result:
        parts.append(TOOL_RESULT_FOLLOWUP_NOTE)
    prompt = "\n\n".join(parts)

    agent_type = _AGENT_TYPES.get("solo_agent", "solo_agent")
    query = json.dumps([{"type": "text", "data": {"content": prompt}}],
                       ensure_ascii=False)
    variables = _render_variables(uid, device, model, prompt, system,
                                  agent_type=agent_type)
    body = {
        "agent_id": None,
        "tunnel_id": None,
        "is_custom_model": False,
        "provider": "",
        "conversation_id": conversation_id(uid, messages),
        "session_id": uuid.uuid4().hex[:24],
        "user_id": uid,
        "device_id": device,
        "ide_version": version,
        "plugin_channel": PLUGIN_CHANNEL,
        "agent_type": agent_type,
        "function": "solo_agent",
        "config_name": model,
        "model_name": model,
        "config_source": 1,
        "agent_version": "v3",
        # 参考实现里 CN solo_agent 用 2（trae2api-hub build_task_body）；
        # 若上游回 4001 可按环境变量改 0（Rust 实现在非 Max 档用 0）。
        "mode_type": int(os.environ.get("TRAE_AGENT_V3_MODE_TYPE") or 2),
        "is_solo_mode": True,
        "session_type": "side_chat",
        "permission_profile_id": "auto_approval",
        "extra": {"auth_token": token, "user_scope": "marscode"},
        "query": query,
        "user_input": {
            "id": uuid.uuid4().hex[:24],
            "messages": [{"type": "text", "text_content": prompt}],
            "query": query,
        },
        "history_id_list": [],
        "missing_history": None,
        "available_tool_list": [],
        "mcp_tool_list": mcp_tool_list,
        "mcp_tool_name": mcp_tool_name,
        "render_context": {"variables": json.dumps(variables, ensure_ascii=False),
                           "references": {}},
        "request_seq": 1,
        "queue_id": None,
        "custom_agent_list": [],
        "custom_subagent_info": {},
        "extra_config": {
            "disable_parallel_agent": True,
            "enable_todo_list": True,
            "enable_core_memory": False,
            "enable_ask_user_question_tool_user_config": True,
            "enable_init_command_user_config": False,
            "enable_chat_memory_user_config": False,
            "enable_cloud_memory_client_config": False,
            "disable_exit_plan_mode_tool": True,
            "visible_session_ids": None,
            "hooks_configured": False,
        },
        "skill_list": [],
        "skill_list_changed": False,
        "access_type": 0,
        "is_remote_req": False,
        "mcp_folder_base_path": "",
        "enable_decouple_model_extra_config": True,
        "history_message_limit": 600,
        "raw_rules": ([{"file_path": "SYSTEM_INSTRUCTIONS.md",
                        "content": system, "rule_type": "always_apply"}]
                      if system else []),
    }
    if max_tokens and int(max_tokens) > 0:
        body["max_tokens"] = int(max_tokens)
    return body


def origin_of(creds=None, origin: str | None = None) -> str:
    if origin:
        return str(origin).rstrip("/")
    data = {}
    try:
        from admin.platform.trae.core import client as tc

        data = tc.as_mapping(creds)
    except Exception:  # noqa: BLE001
        data = {}
    return str(os.environ.get("TRAE_AGENT_V3_ORIGIN")
               or data.get("agent_v3_origin") or AGENT_V3_ORIGIN).rstrip("/")


def open_task(creds, body: dict, *, timeout: float = 300.0,
              origin: str | None = None, device_id: str = "",
              machine_id: str = ""):
    """加封并 POST 任务，返回未读取的 SSE 响应。失败抛 `RuntimeError`。"""
    plain = json.dumps(body, ensure_ascii=False).encode("utf-8")
    sealed = seal(plain, int(time.time()))
    headers = build_headers(creds, sealed, device_id=device_id,
                            machine_id=machine_id)
    url = origin_of(creds, origin) + TASK_PATH
    req = urllib.request.Request(url, data=sealed["body"].encode("ascii"),
                                 method="POST", headers=headers)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read(1500).decode("utf-8", "replace")
        raise RuntimeError("AGENT_V3 HTTP %s: %s" % (exc.code, detail[:600])) from exc


# ---------------------------------------------------------------------------
# v3 事件流 -> SOLO 事件流
# ---------------------------------------------------------------------------
def _frame(event: str, data: dict) -> list[bytes]:
    """一帧 v3/SOLO 事件 → **逐行**的 bytes。

    ⚠️ 必须按行产出，不能整帧一个 blob：消费方
    （`solo.iter_events` / 网关的流读取）是 `for line in response`，
    一个 blob 里塞两行会被当成「以 event: 开头的行」整行跳过 ——
    表现是「回退成功但一个字都收不到」。
    """
    text = json.dumps(data, ensure_ascii=False)
    return [("event: %s\n" % event).encode("utf-8"),
            ("data: %s\n" % text).encode("utf-8"),
            b"\n"]


def _number(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_usage(payload: dict) -> dict | None:
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else payload
    if not isinstance(usage, dict):
        return None
    prompt = _number(usage.get("prompt_tokens") or usage.get("input_tokens"))
    completion = _number(usage.get("completion_tokens") or usage.get("output_tokens"))
    cache_read = max(_number(usage.get("cache_read_input_tokens")
                             or usage.get("cached_tokens")
                             or usage.get("prompt_cache_hit_tokens")),
                     _number((usage.get("prompt_tokens_details") or {}).get("cached_tokens")))
    cache_create = _number(usage.get("cache_creation_input_tokens")
                           or usage.get("cache_write_input_tokens"))
    reasoning = max(_number(usage.get("reasoning_tokens")),
                    _number((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")))
    total = max(_number(usage.get("total_tokens")), prompt + completion)
    if not any((prompt, completion, total, cache_read, cache_create)):
        return None
    out = dict(usage)
    out.update({"prompt_tokens": prompt, "completion_tokens": completion,
                "total_tokens": total})
    if cache_read:
        out["cache_read_input_tokens"] = cache_read
    if cache_create:
        out["cache_creation_input_tokens"] = cache_create
    if reasoning:
        out["reasoning_tokens"] = reasoning
    return out


def _normalize_finish(payload: dict) -> str:
    raw = str(payload.get("finish_reason") or payload.get("stop_reason")
              or "stop").strip().lower()
    if raw in ("", "stop", "end_turn", "stop_sequence"):
        return "stop"
    if raw in ("tool_use", "tool_calls", "function_call"):
        return "tool_calls"
    if raw in ("length", "max_tokens", "max_output_tokens"):
        return "length"
    if raw in ("content_filter", "refusal"):
        return "content_filter"
    return raw


def _error_of(payload: dict, raw: str) -> tuple[int, str]:
    error = payload.get("error")
    message = (payload.get("message") or payload.get("msg")
               or (error.get("message") if isinstance(error, dict) else error)
               or raw)
    code = payload.get("code")
    if code is None and isinstance(error, dict):
        code = error.get("code")
    return _number(code), str(message or "")


def _merge_args(pieces: list):
    """把参数分片合成一个 JSON 对象（Trae 有两种发送方式：整段 / 逐 key）。"""
    whole = ""
    for piece in pieces:
        whole += piece if isinstance(piece, str) else json.dumps(piece, ensure_ascii=False)
    text = whole.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        # 逐 key 分片拼起来不是合法 JSON ⇒ 按原文交出，不吞掉调用
        return {"arguments": text}
    return parsed if isinstance(parsed, dict) else {"arguments": text}


def _unwrap_call(name: str, args: dict, declared: set) -> tuple[str, dict]:
    """还原 `run_mcp` 包装与 `client_` 前缀（v3 的原生调用形态）。"""
    callee = str(name or "").strip()
    if callee in ("run_mcp", "mcp", "call_tool") and isinstance(args, dict):
        inner = args.get("tool_name") or args.get("name")
        if inner:
            callee = str(inner)
            server = args.get("server_name")
            payload = args.get("arguments") or args.get("args") or {}
            if server and str(server) not in ("client", ""):
                callee = "%s_%s" % (server, callee)
            args = payload if isinstance(payload, dict) else {"arguments": payload}
    if callee.startswith("client_"):
        callee = callee[len("client_"):]
    if declared and callee not in declared and callee != "finish":
        for candidate in declared:
            if candidate.endswith(callee) or callee.endswith(candidate):
                callee = candidate
                break
    return callee, args


class _Translator:
    """把 v3 任务事件逐帧翻成 SOLO 事件。"""

    def __init__(self, declared: set):
        self.declared = declared
        self.calls: list[dict] = []
        self.index: dict[str, int] = {}
        self.done = False
        self.seq = 0
        self.saw_content = False
        self.error_code = 0
        self.error_message = ""

    # -- 事件分发 ------------------------------------------------------
    def dispatch(self, event: str, payload: dict, out: list) -> None:
        if self.done:
            return
        kind = event.strip().lower()
        if kind == "error":
            code, message = _error_of(payload, json.dumps(payload, ensure_ascii=False))
            self.done = True
            self.error_code = code
            self.error_message = message
            out.extend(_frame("error", {"code": code, "message": message}))
            return
        if kind in ("token_usage", "usage"):
            usage = _normalize_usage(payload)
            if usage:
                out.extend(_frame("token_usage", usage))
            return
        if kind in ("tool_call", "tool_calls"):
            self.collect_call(payload)
            return
        if kind in ("turn_completion", "done", "chat_done"):
            self.flush_tools(out)
            self.done = True
            out.extend(_frame("done", {"finish_reason": _normalize_finish(payload)}))
            return
        if kind == "" and payload.get("code") is not None and \
                not any(payload.get(key) for key in ("response", "thought", "content")):
            code, message = _error_of(payload, json.dumps(payload, ensure_ascii=False))
            self.done = True
            self.error_code = code
            self.error_message = message
            out.extend(_frame("error", {"code": code, "message": message}))
            return
        text = ""
        if kind == "thought":
            text = str(payload.get("thought") or payload.get("response")
                       or payload.get("content") or "")
        elif kind in ("", "output", "message", "content", "delta"):
            text = str(payload.get("response") or payload.get("content")
                       or payload.get("delta") or payload.get("thought") or "")
        reasoning = str(payload.get("reasoning_content") or "")
        if text or reasoning:
            self.saw_content = True
            body = {}
            if text:
                body["response"] = text
            if reasoning:
                body["reasoning_content"] = reasoning
            out.extend(_frame("output", body))

    # -- 工具调用 ------------------------------------------------------
    def collect_call(self, payload: dict) -> None:
        cid = str(payload.get("toolcall_id") or payload.get("tool_call_id")
                  or payload.get("id") or "")
        name = str(payload.get("tool_name") or payload.get("name") or "")
        args = payload.get("arguments")
        if args is None:
            args = payload.get("args")
        if cid:
            key = "id:" + cid
            if key in self.index:
                slot = self.index[key]
            else:
                slot = len(self.calls)
                self.calls.append({"id": cid, "name": name, "pieces": []})
                self.index[key] = slot
        else:
            key = "name:" + name
            if key in self.index:
                slot = self.index[key]
            else:
                slot = len(self.calls)
                self.calls.append({"id": "", "name": name, "pieces": []})
                self.index[key] = slot
        call = self.calls[slot]
        if not call["name"] and name:
            call["name"] = name
        if args is not None and args != "":
            call["pieces"].append(args)

    def flush_tools(self, out: list) -> None:
        if not self.calls:
            return
        calls, self.calls, self.index = self.calls, [], {}
        rendered = []
        for call in calls:
            name = str(call["name"] or "").strip()
            args = _merge_args(call["pieces"])
            name, args = _unwrap_call(name, args, self.declared)
            if not name:
                continue
            cid = call["id"] or ("call_v3_%d" % self.seq)
            self.seq += 1
            rendered.append({"index": len(rendered), "id": cid,
                             "type": "function",
                             "function": {"name": name,
                                          "arguments": json.dumps(args, ensure_ascii=False)}})
        if rendered:
            out.extend(_frame("output", {"tool_calls": rendered}))


def iter_solo_frames(response, declared: set):
    """逐行读 v3 SSE，产出 SOLO 形态的帧（bytes）。"""
    translator = _Translator(declared)
    event = ""
    data_lines: list[str] = []
    saw_event = False

    def emit(out: list) -> None:
        nonlocal event, data_lines
        raw = "\n".join(data_lines)
        name, data = event, []
        event, data_lines = "", []
        if not raw.strip():
            return
        try:
            payload = json.loads(raw)
        except ValueError:
            return
        if isinstance(payload, dict):
            translator.dispatch(name, payload, out)

    try:
        for raw in response:
            line = raw.decode("utf-8", "replace") if isinstance(
                raw, (bytes, bytearray)) else str(raw)
            line = line.rstrip("\r\n")
            if line == "":
                out: list = []
                emit(out)
                for frame in out:
                    yield frame
                if translator.done:
                    return
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                saw_event = True
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
            elif not saw_event and line.strip().startswith("{"):
                data_lines.append(line.strip())
        out = []
        emit(out)
        for frame in out:
            yield frame
        if not translator.done:
            tail: list = []
            translator.flush_tools(tail)
            for frame in tail:
                yield frame
            for frame in _frame("error", {"code": 502,
                                          "message": "上游 agent 任务在 turn 完成前结束"
                                                     "（未收到 turn_completion）"}):
                yield frame
    finally:
        try:
            response.close()
        except Exception:  # noqa: BLE001
            pass


def is_access_rejected(status, detail: str) -> bool:
    """`403 + access_rejected / 4011` 是端点级拒绝，不是账号问题。

    判据只有一份，落在 `core/client.is_access_rejected`（这里只是转发，
    方便本模块单独被自测时不必再 import client）。
    """
    from admin.platform.trae.core import client as tc

    return tc.is_access_rejected(status, detail)


def open_solo_stream(creds, model: str, messages: list, *, max_tokens: int = 0,
                     tools: list | None = None, timeout: float = 300.0,
                     device_id: str = "", machine_id: str = "",
                     origin: str | None = None, retry_on_4011: bool = True):
    """打开 v3 任务并把事件流翻成 SOLO 帧；4011 时换会话 id 重试一次。

    返回生成器（`for line in gen`），与 `solo.open_stream` 的返回对象同接口：
    可迭代、可 `close()`。

    **建连是同步的**（和 SOLO 一致）：HTTP/加密/参数错误在 `open_stream`
    返回时就抛出来，不会等到流读到一半才炸 —— 否则网关那边
    `_open_solo` 的 try 抓不到，错误会被算成「流内错误」，账号处置
    也跟着走错分支。
    """
    from admin.platform.trae.core import client as tc

    uid = str(tc.uid_of(tc.as_mapping(creds)) or "")

    def body_for() -> tuple[dict, set]:
        built = build_body(creds, model, messages, max_tokens=max_tokens,
                           tools=tools, device_id=device_id,
                           machine_id=machine_id)
        names = set()
        for server in built.get("mcp_tool_list") or []:
            for item in server.get("tools") or []:
                if item.get("name"):
                    names.add(str(item["name"]))
        return built, names

    body, declared = body_for()
    # 同步建连：失败在这里抛（调用方按上游错误处置）
    first = open_task(creds, body, timeout=timeout, origin=origin,
                      device_id=device_id, machine_id=machine_id)

    def gen(response):
        attempts = 2 if retry_on_4011 else 1
        current = response
        active_declared = declared
        for attempt in range(attempts):
            saw_output = False
            rotate = False
            try:
                for frame in iter_solo_frames(current, active_declared):
                    if not saw_output and attempt + 1 < attempts and (
                            b'"code":4011' in frame
                            or b'"code": 4011' in frame
                            or b"access_rejected" in frame):
                        logger.info("agent-v3 4011 且尚未输出：轮换 conversation_id 重试")
                        rotate = True
                        break
                    if frame.startswith(b"event: output"):
                        saw_output = True
                    yield frame
            finally:
                try:
                    current.close()
                except Exception:  # noqa: BLE001
                    pass
            if not rotate:
                return
            rotate_conversation(uid)
            rotated, active_declared = body_for()
            current = open_task(creds, rotated, timeout=timeout, origin=origin,
                                device_id=device_id, machine_id=machine_id)
        return

    return gen(first)
