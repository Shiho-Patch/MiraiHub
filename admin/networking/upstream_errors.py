"""Keep upstream evidence separate from gateway decisions and client UI text."""
from __future__ import annotations

import json
from pathlib import Path
import re


#: 本模块已从 `admin/` 根目录迁进 `admin/networking/`，但资源仍在 `admin/data/`：
#: `parents[1]` = admin 包根。用它而不是 `with_name('data')`，否则会去找
#: `admin/networking/data/`（不存在，import 期直接 FileNotFoundError）。
_ADMIN_ROOT = Path(__file__).resolve().parents[1]

_MESSAGES = json.loads((_ADMIN_ROOT / 'data' / 'upstream_error_messages.json').read_text(encoding='utf-8'))


class UpstreamError(RuntimeError):
    def __init__(self, context: str, status: int, body: str):
        self.http_status = status
        self.raw_body = body
        self.upstream = error_info(body, status)
        super().__init__(f'{context}: HTTP {status} / {body}')


def error_info(body: str, status: int = 0) -> dict:
    raw = body or ''
    text = raw
    for prefix in ('[estimated] ', '[upstream] '):
        text = text.removeprefix(prefix)
    candidates = [text] + [line[5:].strip() for line in text.splitlines() if line.startswith('data:')]
    # Backend exceptions prefix the actual JSON response with method/path/HTTP.
    if not text.lstrip().startswith(('{', '[')) and not text.startswith(('data:', 'event:')):
        start = text.find('{')
        if start >= 0:
            candidates.append(text[start:])

    def visit(obj, depth=0):
        if not isinstance(obj, dict) or depth > 5 or 'choices' in obj:
            return None
        code = obj.get('code')
        if code is not None and not isinstance(code, bool) and str(code) not in ('', '0', '200'):
            return obj
        for key in ('error', 'data'):
            found = visit(obj.get(key), depth + 1)
            if found:
                return found
        if any(isinstance(obj.get(k), str) for k in ('msg', 'message', 'detail', 'details')):
            return obj
        return None

    obj = None
    parsed_body = None
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        found = visit(parsed)
        if parsed_body is None and isinstance(parsed, (dict, list)):
            parsed_body = parsed
        if found:
            obj = found
            if isinstance(parsed, (dict, list)):
                parsed_body = parsed
            break
    code = str(obj['code']) if obj and obj.get('code') is not None else None
    if code is None and text.lstrip().startswith('{') and '"choices"' not in text:
        # Legacy cooldown reasons were limited to 255 characters and may end
        # inside a JSON string. Recover only their explicit envelope code.
        codes = re.findall(r'"code"\s*:\s*"?(-?\d+)"?', text)
        code = next((c for c in codes if c not in ('0', '200')), None)
    message = next((obj[k] for k in ('msg', 'message', 'detail', 'details')
                    if isinstance(obj.get(k), str)), None) if obj else None
    display = obj.get('displayMsg') if obj else None
    client = _MESSAGES.get(code or str(status or http_status(raw)), {})
    return {'http_status': status or http_status(raw) or None, 'code': code,
            'message': message, 'display_message': display, 'raw': raw,
            # 完整的上游响应信封：管理员排障时需要看到除 code/msg 外的
            # requestId / data / displayMsg 等原始参数。
            'body': parsed_body,
            'client_message': client.get('message'), 'client_description': client.get('description')}


def http_status(message: str) -> int:
    # Never mistake a port, retry duration or a business code for HTTP status.
    match = re.search(r'\bHTTP(?:/\d(?:\.\d)?)?\s+(\d{3})\b', message or '', re.I)
    return int(match[1]) if match else 0


def stored_info(value: str, fallback: str = '') -> dict:
    try:
        result = json.loads(value or '')
        if isinstance(result, dict):
            return result
    except (ValueError, TypeError):
        pass
    return error_info(fallback)


#: refresh 失败的「死法」。两类处置**正好相反**，而上游用一个 `12153` 信封
#: 把两者糊在一起，所以必须靠原文再分一层：
#:
#:   revoked / invalid_grant  → 平台主动吊销，RT 真死，只能重新登录
#:   gateway401               → 边缘（APISIX / openresty）直接回 HTML，
#:                              RT 可能还活着，过一阵也可能自己好，重登未必需要
#:   expired / 12153          → 到期或应用层抖动，先重试一轮再判
#:
#: 顺序有意义：`gateway401` 排在最前，因为这类响应的 body 里没有任何业务信封，
#: 拿它去匹配 `invalid_grant` 只会误判。
_DEAD_KINDS = (
    ("gateway401", ("401 authorization required", "apisix", "openresty",
                    "403 forbidden")),
    ("revoked", ("refresh token revoked", "token revoked",
                 "has been revoked", "已被吊销")),
    ("expired", ("invalid_grant: expired", "refresh token expired",
                 "token expired")),
    ("invalid_grant", ("invalid_grant", "offline user session",
                       "session not found", "invalid session")),
    ("12153", ("12153",)),
)


def refresh_dead_kind(message: str) -> str:
    """把「refresh 失败」的原文归到一种死法上，返回 `unknown` 表示认不出。

    **只做分类，不做判定**：该不该禁用、要不要重登，仍由调用方的状态机决定。
    这里回答的只是「这次失败长什么样」，好让日志与面板能区分
    「只能重登」和「可能自愈」这两件完全不同的事。
    """
    text = str(message or '').lower()
    if not text:
        return 'unknown'
    for kind, markers in _DEAD_KINDS:
        if any(marker in text for marker in markers):
            return kind
    return 'unknown'
