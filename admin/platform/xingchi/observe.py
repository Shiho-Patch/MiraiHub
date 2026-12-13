"""Bounded request/response metadata; never persist prompts, tool payloads or keys."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from itertools import islice
from pathlib import Path

from admin.platform.xingchi.response_stream import SSEProtocolError, terminal_status

logger = logging.getLogger("admin.platform.xingchi.observe")
MAX_EVENT_BYTES = 1024 * 1024
MAX_EVENTS = 100000
MAX_TRACKED_ITEMS = 4096
MAX_REQUEST_RECORDS = 8
MAX_LOG_BYTES = 8 * 1024 * 1024
MAX_LOG_FILES = 8
MAX_BODY_ITEMS = 512
MAX_BODY_NODES = 4096
MAX_BODY_CHARS = 1024 * 1024
MAX_QUEUE_RECORDS = 256
MAX_RECORD_BYTES = 16 * 1024

_lock = threading.Lock()
_TOOL_TYPES = frozenset({
    "function_call", "custom_tool_call", "shell_call", "local_shell_call",
    "apply_patch_call", "computer_call", "mcp_call", "multi_agent_call",
    "web_search_call", "file_search_call", "image_generation_call",
    "code_interpreter_call", "tool_call", "tool_search_call", "other_call",
})
_ITEM_TYPES = _TOOL_TYPES | frozenset({
    "message", "reasoning", "agent_message", "configuration_update",
    "item_reference", "additional_tools", "mcp_list_tools", "mcp_approval_request",
    "mcp_approval_response", "program_output", "tool_search_output",
    "assistant", "user", "developer", "system", "tool", "other", "non_dict",
}) | frozenset(t + "_output" for t in _TOOL_TYPES)
_ROLES = frozenset({"assistant", "user", "developer", "system", "tool", "other"})
_SCALARS = frozenset({
    "trace", "session_hash", "mode", "stream", "model_hash", "status",
    "close_reason",
    "http_status", "duration_ms", "ttfb_ms", "attempts", "upstream_errors",
    "transport_errors", "parse_errors", "oversized_events", "events", "bytes",
    "text_chars", "tool_calls", "completed", "terminal_received", "truncated",
    "tools", "error_kind", "request_record", "schema",
    "transport_stage", "transport_exception", "transport_cause", "transport_after_bytes",
})
_PREPARATION_INTS = frozenset({
    "before", "after", "model_runs_before", "model_runs_after",
    "items_before", "items_after", "tool_calls_before", "tool_calls_after", "folded",
    "sanitized_encrypted", "converted_encrypted", "dropped_encrypted",
    "tail_forced", "budget_target_forced",
})
_PREPARATION_REASONS = frozenset({
    "line_budget_exceeded", "digest_budget_exceeded", "compaction_trigger_exceeds_limit",
    "protected_turns_exceed_limit", "protected_turns_exceed_target",
    "step_quota_unavailable", "rich_no_candidate", "rich_history_ineligible",
    "request_turn_limit_exceeded", "native_validation_failed",
    "unresolved_item_reference", "missing_call_id", "duplicate_call_id",
    "orphan_output", "orphan_call", "unsupported_native_item",
    "session_turn_limit_no_progress", "other",
})


def _hash(value) -> str:
    return hashlib.sha256(str(value).encode("utf-8", "replace")).hexdigest()[:32]


def _enabled() -> bool:
    return (os.environ.get("XINGCHI_OBSERVE") or "1").strip().lower() not in (
        "0", "false", "off", "no")


def _dir() -> Path:
    raw = (os.environ.get("XINGCHI_OBSERVE_DIR") or "").strip()
    if raw:
        return Path(raw)
    base = (os.environ.get("WORKBUDDY_DESKTOP_DATA") or "").strip()
    return Path(base) / "observe" if base else Path("observe")


def _number(value):
    return min(value, 10 ** 15) if isinstance(value, (int, float)) and not isinstance(
        value, bool) and 0 <= value < float("inf") else None


def _usage(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    result = {}
    for target, aliases in {
            "input_tokens": ("input_tokens", "prompt_tokens"),
            "output_tokens": ("output_tokens", "completion_tokens"),
            "total_tokens": ("total_tokens",), "cached_tokens": ("cached_tokens",),
            "reasoning_tokens": ("reasoning_tokens",)}.items():
        for key in aliases:
            value = _number(raw.get(key))
            if value is not None:
                result[target] = value
                break
    for key, target in (("input_tokens_details", "cached_tokens"),
                        ("prompt_tokens_details", "cached_tokens"),
                        ("output_tokens_details", "reasoning_tokens")):
        detail = raw.get(key)
        value = _number(detail.get(target)) if isinstance(detail, dict) else None
        if value is not None:
            result[target] = value
    return result


def _histogram(raw, allowed) -> dict:
    if not isinstance(raw, dict):
        return {}
    result = {}
    for key in allowed:
        value = _number(raw.get(key))
        if value is not None:
            result[key] = value
    return result


def _clean_payload(payload: dict) -> dict:
    result = {}
    for field in _PREPARATION_INTS:
        value = payload.get(field)
        if type(value) is int and 0 <= value <= 10 ** 15:
            result[field] = value
    if type(payload.get("run_pressure")) is bool:
        result["run_pressure"] = payload["run_pressure"]
    if "blocked_reason" in payload:
        reason = payload.get("blocked_reason")
        result["fold_blocked"] = bool(reason)
        if reason:
            result["fold_blocked_reason"] = (reason if isinstance(reason, str)
                                               and reason in _PREPARATION_REASONS else "other")
    elif type(payload.get("fold_blocked")) is bool:
        result["fold_blocked"] = payload["fold_blocked"]
        reason = payload.get("fold_blocked_reason")
        if isinstance(reason, str) and reason in _PREPARATION_REASONS:
            result["fold_blocked_reason"] = reason
    for key in _SCALARS:
        value = payload.get(key)
        if isinstance(value, str):
            result[key] = value[:128]
        elif isinstance(value, bool):
            result[key] = value
        else:
            number = _number(value)
            if number is not None:
                result[key] = number
    if "transport_stage" in result and result["transport_stage"] not in {"connect", "read", "drain"}:
        result["transport_stage"] = "other"
    for field in ("transport_exception", "transport_cause"):
        if field in result and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", str(result[field])):
            result[field] = "other"
    for field, allowed in {
            "selection_reason": {"cold", "sticky_owner", "borrow_hard_full",
                                 "owner_invalid", "owner_expired", "no_capacity", "other"},
            "affinity_commit": {"committed", "rejected", "skipped_borrowed",
                                "skipped_unsuccessful", "other"}}.items():
        if field in payload:
            value = payload[field]
            result[field] = value if isinstance(value, str) and value in allowed else "other"
    for field in ("owner_account_id", "selected_account_id", "inflight_account_id",
                  "inflight_before", "inflight_after_hold", "inflight_after"):
        value = payload.get(field)
        if type(value) is int and 0 <= value <= 10 ** 15:
            result[field] = value
    if isinstance(payload.get("usage"), dict):
        result["usage"] = _usage(payload["usage"])
    if isinstance(payload.get("tool_types"), dict):
        result["tool_types"] = _histogram(payload["tool_types"], _TOOL_TYPES)
    body = payload.get("body")
    if isinstance(body, dict):
        result["body"] = {}
        for key in ("items", "chars", "sampled", "truncated",
                    "sampled_items", "sampled_nodes", "item_budget", "node_budget",
                    "char_budget"):
            value = body.get(key)
            if isinstance(value, bool):
                result["body"][key] = value
            elif _number(value) is not None:
                result["body"][key] = _number(value)
        result["body"]["types"] = _histogram(body.get("types"), _ITEM_TYPES)
        result["body"]["roles"] = _histogram(body.get("roles"), _ROLES)
        result["body"]["last_types"] = [t if t in _ITEM_TYPES else "other"
                                          for t in body.get("last_types", [])[-6:]]
    return result


def body_stats(items) -> dict:
    """Bounded prefix metadata; chars measures sampled string lengths, not JSON size.

    No body serialization, full-tree walk, content retention or large string copy.
    Histograms describe sampled_items when truncated is true.
    """
    if not isinstance(items, list):
        items = []
    types, roles = {}, {}
    chars, nodes, sampled_items = 0, 0, 0
    item_limit = max(0, min(int(MAX_BODY_ITEMS), 512))
    node_limit = max(0, min(int(MAX_BODY_NODES), 4096))
    char_limit = max(0, min(int(MAX_BODY_CHARS), 1024 * 1024))
    truncated = len(items) > item_limit
    last_types = []
    for index in range(min(len(items), item_limit)):
        if nodes >= node_limit or chars >= char_limit:
            truncated = True
            break
        item = items[index]
        sampled_items += 1
        typ = (item.get("type") or item.get("role") or "other") if isinstance(item, dict) else "non_dict"
        typ = typ if isinstance(typ, str) and len(typ) <= 64 and typ in _ITEM_TYPES else "other"
        types[typ] = types.get(typ, 0) + 1
        last_types = (last_types + [typ])[-6:]
        if isinstance(item, dict) and item.get("role"):
            role = item["role"]
            role = role if isinstance(role, str) and len(role) <= 24 and role in _ROLES else "other"
            roles[role] = roles.get(role, 0) + 1
        stack = [item]
        while stack:
            value = stack.pop()
            nodes += 1
            if isinstance(value, str):
                remaining = char_limit - chars
                chars += min(len(value), remaining)
                if len(value) > remaining:
                    truncated = True
                    stack.clear()
                    break
            elif isinstance(value, (dict, list, tuple)):
                capacity = max(0, node_limit - nodes - len(stack))
                count = min(len(value), capacity)
                if count < len(value):
                    truncated = True
                if isinstance(value, dict):
                    children = list(islice(value.values(), count))
                    stack.extend(reversed(children))
                else:
                    for child_index in range(count - 1, -1, -1):
                        stack.append(value[child_index])
            if nodes >= node_limit:
                truncated = truncated or bool(stack) or index + 1 < len(items)
                stack.clear()
    return {"items": len(items), "types": types, "roles": roles,
            "last_types": last_types, "chars": chars,
            "sampled": True, "truncated": truncated, "sampled_items": sampled_items,
            "sampled_nodes": nodes, "item_budget": item_limit,
            "node_budget": node_limit, "char_budget": char_limit}


def _write_record(job) -> bool:
    """All filesystem work lives in the daemon writer, never the event loop."""
    try:
        line = json.dumps(job["data"], ensure_ascii=False, separators=(",", ":")) + "\n"
        size = len(line.encode("utf-8"))
        limit, files_limit = job["max_bytes"], job["max_files"]
        if size > min(job["max_record_bytes"], limit):
            return False
        with _lock:
            directory = Path(job["directory"])
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / ("observe-%s.jsonl" % time.strftime("%Y%m%d"))
            if path.exists() and path.stat().st_size + size > limit:
                if files_limit == 1:
                    path.unlink()
                for i in range(files_limit - 1, 0, -1):
                    source = path if i == 1 else Path(str(path) + ".%d" % (i - 1))
                    if source.exists():
                        source.replace(Path(str(path) + ".%d" % i))
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
            files = [p for p in directory.glob("observe-*.jsonl*")
                     if re.fullmatch(r"observe-\d{8}\.jsonl(?:\.\d+)?", p.name)]
            for old in sorted(files, key=lambda p: (p.stat().st_mtime_ns, p.name))[:-files_limit]:
                old.unlink()
        return True
    except Exception:  # noqa: BLE001
        logger.debug("星驰观测写入失败", exc_info=True)
        return False


class _MetadataWriter:
    """Bounded, lossy metadata queue; no producer waits on filesystem work."""

    def __init__(self, capacity=MAX_QUEUE_RECORDS, write=None):
        self.queue = queue.Queue(maxsize=max(1, min(int(capacity), 1024)))
        self.dropped = self.failures = self._submitted = self._finished = 0
        self._condition = threading.Condition()
        self._write = write or _write_record
        self.thread = threading.Thread(target=self._run, name="xingchi-observe-writer", daemon=True)
        self.thread.start()

    def submit(self, job) -> bool:
        with self._condition:
            sequence = self._submitted + 1
            try:
                self.queue.put_nowait((sequence, job))
            except queue.Full:
                self.dropped += 1
                return False
            self._submitted = sequence
            return True

    def _run(self):
        while True:
            sequence, job = self.queue.get()
            failed = False
            try:
                failed = self._write(job) is False
            except Exception:  # noqa: BLE001 - observation cannot stop forwarding
                failed = True
            finally:
                with self._condition:
                    self.failures += int(failed)
                    self._finished = sequence
                    self._condition.notify_all()
                self.queue.task_done()

    def flush(self, timeout=2.0) -> bool:
        """Wait at most timeout for accepted records to be processed, not persisted."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._condition:
            target = self._submitted
            while self._finished < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True


_writer = _MetadataWriter()


def record(kind: str, payload: dict) -> None:
    """Snapshot only bounded allowlisted metadata, then enqueue without blocking."""
    if not _enabled() or kind not in ("request", "response"):
        return
    try:
        data = {"kind": kind, "ts": time.time(), "pid": os.getpid(), **_clean_payload(payload)}
        _writer.submit({"data": data, "directory": str(_dir()),
                        "max_bytes": max(1, min(int(MAX_LOG_BYTES), 8 * 1024 * 1024)),
                        "max_files": max(1, min(int(MAX_LOG_FILES), 8)),
                        "max_record_bytes": max(1, min(int(MAX_RECORD_BYTES), 16 * 1024))})
    except Exception:  # noqa: BLE001
        # Producer-side failures must not invoke a potentially synchronous log sink.
        return


def flush(timeout=2.0) -> bool:
    """Test/shutdown hook; production request handlers never wait for disk."""
    return _writer.flush(timeout)


def safe(observation, method: str, *args, **kwargs):
    """Keep parsing/instrumentation failures outside the forwarding control flow."""
    try:
        if observation is not None:
            return getattr(observation, method)(*args, **kwargs)
    except Exception:  # noqa: BLE001
        # This helper runs in forwarding tasks; diagnostics may never block on IO.
        pass
    return None


def start(session_key: str, *, mode: str, stream: bool):
    try:
        return RequestTrace(session_key, mode=mode, stream=stream) if _enabled() else None
    except Exception:  # noqa: BLE001
        return None


class RequestTrace:
    """One inbound request, at most eight request records and one final response."""

    def __init__(self, session_key: str, *, mode: str, stream: bool):
        self.trace_id, self.session_hash = uuid.uuid4().hex, _hash(session_key)
        self.mode = mode[:32] if isinstance(mode, str) and mode else "other"
        self.stream, self.started = bool(stream), time.perf_counter()
        self._requests, self._finished, self._first = 0, False, None
        self._frame, self._frame_bytes, self._discard = [], 0, False
        self._wire_event_bytes = 0
        self._protocol_failed = False
        self._seen, self.tool_types, self.usage = set(), {}, {}
        self.events = self.bytes = self.text_chars = self.parse_errors = self.oversized_events = 0
        self.attempts = self.upstream_errors = self.transport_errors = 0
        self._transport = {}
        self._diagnostic_lock = threading.Lock()
        self._routing, self._lease = {}, {}
        self._preparation = {}
        self._lease_account_id = None
        self._lease_started = self._lease_finished = False
        self.truncated, self.terminal, self._deltas = False, "", False

    def _base(self):
        with self._diagnostic_lock:
            routing, lease = dict(self._routing), dict(self._lease)
        return {"trace": self.trace_id, "session_hash": self.session_hash,
                "schema": 3, "mode": self.mode, "stream": self.stream, **self._transport,
                **routing, **lease, **self._preparation}

    def preparation(self, stats):
        clean = _clean_payload({key: value for key, value in stats.items()
                                if key in _PREPARATION_INTS
                                or key in {"run_pressure", "blocked_reason",
                                           "fold_blocked", "fold_blocked_reason"}})
        self._preparation.update(clean)

    def selection(self, decision) -> None:
        if not isinstance(decision, dict):
            return
        clean = _clean_payload({name: decision[name] for name in (
            "selection_reason", "owner_account_id", "selected_account_id") if name in decision})
        with self._diagnostic_lock:
            self._routing, self._lease = clean, {}
            self._lease_account_id = None
            self._lease_started = self._lease_finished = False

    def lease_started(self, before, held, account_id) -> None:
        clean = _clean_payload({"inflight_before": before, "inflight_after_hold": held,
                                "inflight_account_id": account_id})
        if len(clean) != 3:
            return
        with self._diagnostic_lock:
            if self._lease_started or self._routing.get("selected_account_id") != account_id:
                return
            self._lease = clean
            self._lease_account_id = account_id
            self._lease_started, self._lease_finished = True, False

    def lease_finished(self, after, account_id) -> None:
        clean = _clean_payload({"inflight_after": after, "inflight_account_id": account_id})
        if len(clean) != 2:
            return
        with self._diagnostic_lock:
            if (not self._lease_started or self._lease_finished
                    or self._lease_account_id != account_id):
                return
            self._lease["inflight_after"] = clean["inflight_after"]
            self._lease_finished = True

    def affinity_commit(self, result) -> None:
        clean = _clean_payload({"affinity_commit": result})
        with self._diagnostic_lock:
            if (not self._lease_started or self._lease_finished
                    or self._routing.get("selected_account_id") != self._lease_account_id
                    or "affinity_commit" in self._routing):
                return
            self._routing["affinity_commit"] = clean["affinity_commit"]

    def request(self, payload: dict):
        if self._requests >= MAX_REQUEST_RECORDS:
            self.truncated = True
            return
        self._requests += 1
        clean = _clean_payload(payload)
        if payload.get("model") is not None:
            clean["model_hash"] = _hash(payload["model"])
        record("request", {**clean, **self._base(), "request_record": self._requests})

    def attempt(self):
        self.attempts += 1

    def upstream_error(self, status: int):
        self.upstream_errors += 1

    def transport_error(self, exc=None, *, stage="connect"):
        """Keep only exception class/phase, never messages, URLs or partial bytes."""
        self.transport_errors += 1
        metadata = {"transport_stage": stage, "transport_after_bytes": self.bytes > 0}
        if isinstance(exc, BaseException):
            metadata["transport_exception"] = type(exc).__name__
            cause = getattr(exc, "reason", None)
            if not isinstance(cause, BaseException):
                cause = exc.__cause__
            if isinstance(cause, BaseException):
                metadata["transport_cause"] = type(cause).__name__
        self._transport = _clean_payload(metadata)

    def _tool(self, item, index):
        if not isinstance(item, dict):
            return
        typ = str(item.get("type") or "")
        if not typ.endswith("_call"):
            return
        token = _hash(item.get("id") or item.get("call_id") or ("index:%s" % index))
        if token in self._seen:
            return
        if len(self._seen) >= MAX_TRACKED_ITEMS:
            self.truncated = True
            return
        self._seen.add(token)
        typ = typ if typ in _TOOL_TYPES else "other_call"
        self.tool_types[typ] = self.tool_types.get(typ, 0) + 1

    def _response(self, response, terminal=""):
        if not isinstance(response, dict):
            return
        if self.terminal or self._protocol_failed:
            return
        status = terminal or response.get("status")
        if isinstance(status, str) and status in ("completed", "incomplete", "failed", "cancelled"):
            try:
                terminal_status({"type": "response." + status, "response": response})
            except SSEProtocolError:
                self.parse_errors += 1
                self._protocol_failed = True
                return
            self.terminal = status
        self.usage.update(_usage(response.get("usage")))
        output = response.get("output")
        final_text = 0
        if isinstance(output, list):
            if len(output) > MAX_TRACKED_ITEMS:
                self.truncated = True
            for i, item in enumerate(output[:MAX_TRACKED_ITEMS]):
                self._tool(item, i)
                if not isinstance(item, dict) or item.get("type") != "message":
                    continue
                content = item.get("content")
                if isinstance(content, list):
                    for part in content[:MAX_TRACKED_ITEMS]:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            final_text += len(part["text"])
        if not self._deltas:
            self.text_chars = final_text

    def _event(self, event):
        if self.terminal or self._protocol_failed:
            return
        if self.events >= MAX_EVENTS:
            self.truncated = True
            return
        if not isinstance(event, dict):
            self.parse_errors += 1
            self._protocol_failed = True
            return
        self.events += 1
        try:
            terminal_status(event)
        except SSEProtocolError:
            self.parse_errors += 1
            self._protocol_failed = True
            return
        typ = event.get("type")
        if typ in ("response.output_item.added", "response.output_item.done"):
            self._tool(event.get("item"), event.get("output_index"))
        elif typ in ("response.output_text.delta", "response.refusal.delta"):
            delta = event.get("delta")
            if isinstance(delta, str):
                self._deltas = True
                self.text_chars += len(delta)
        elif typ in ("response.completed", "response.incomplete", "response.failed", "response.cancelled"):
            self._response(event.get("response"), typ.split(".")[-1])
        elif typ == "error":
            self.terminal = "failed"

    def _flush_frame(self):
        if self._frame and not self._discard and not self._protocol_failed and not self.terminal:
            try:
                self._event(json.loads("\n".join(self._frame)))
            except Exception:  # noqa: BLE001
                self.parse_errors += 1
                self._protocol_failed = True
        self._frame.clear()
        self._frame_bytes, self._discard = 0, False
        self._wire_event_bytes = 0

    def feed_line(self, raw: bytes):
        """Consume complete SSE lines without retaining an entire response."""
        if self._finished:
            return
        self.bytes += len(raw)
        if self.terminal or self._protocol_failed:
            return
        if self._first is None:
            self._first = time.perf_counter()
        if self.events >= MAX_EVENTS:
            self.truncated = True
            return
        start = 0
        while start < len(raw):
            if self.terminal or self._protocol_failed:
                break
            end = raw.find(b"\n", start)
            if end < 0:
                end = len(raw)
            length = end - start
            if length > MAX_EVENT_BYTES:
                self.oversized_events += 1
                self._protocol_failed = True
                self._frame.clear()
                self._frame_bytes, self._discard = 0, True
            else:
                line = raw[start:end].strip(b"\r")
                if line:
                    self._wire_event_bytes += len(line) + 1
                    if self._wire_event_bytes > MAX_EVENT_BYTES:
                        self.oversized_events += 1
                        self._protocol_failed = True
                        self._frame.clear()
                        self._discard = True
                        break
                try:
                    line.decode("utf-8")
                except UnicodeError:
                    self.parse_errors += 1
                    self._protocol_failed = True
                    self._frame.clear()
                    self._discard = True
                    break
                if not line:
                    self._flush_frame()
                elif line.startswith(b"data:") and not self._discard:
                    data = line[5:].lstrip(b" ")
                    if data and data != b"[DONE]":
                        self._frame_bytes += len(data)
                        if self._frame_bytes > MAX_EVENT_BYTES:
                            self.oversized_events += 1
                            self._protocol_failed = True
                            self._frame.clear()
                            self._discard = True
                        else:
                            try:
                                self._frame.append(data.decode("utf-8"))
                            except UnicodeError:
                                self.parse_errors += 1
                                self._protocol_failed = True
                                self._frame.clear()
                                self._discard = True
            start = end + 1

    def feed_response(self, raw: bytes):
        if self._finished or self.terminal or self._protocol_failed:
            return
        if raw.lstrip().startswith(b"{"):
            self.bytes += len(raw)
            if self._first is None:
                self._first = time.perf_counter()
            if len(raw) > MAX_EVENT_BYTES:
                self.oversized_events += 1
                self.truncated = True
                self._protocol_failed = True
                return
            try:
                self._response(json.loads(raw))
            except Exception:  # noqa: BLE001
                self.parse_errors += 1
                self._protocol_failed = True
            return
        # raw already exists for the native non-stream aggregator; do not split it all.
        start = 0
        for ending in re.finditer(br"\r\n|\r|\n", raw):
            end = ending.end()
            self.feed_line(raw[start:end])
            start = end
        if start < len(raw):
            self.feed_line(raw[start:])

    def ttfb_ms(self):
        """First-byte latency, or None for non-streaming / no byte seen."""
        if not self.stream or self._first is None:
            return None
        return max(1, int((self._first - self.started) * 1000))

    def finish(self, reason="eof", *, http_status=None, error_kind=""):
        if self._finished:
            return
        self._flush_frame()
        self._finished = True
        if not self._requests:
            self.request({})
        # A terminal event wins over how the connection ended.  A client that
        # closes immediately after response.completed is still a success, not
        # a cancellation; the close reason is kept separately.
        if self.terminal in ("completed", "incomplete", "failed", "cancelled"):
            status = self.terminal
        elif reason == "client_closed":
            status = "client_closed"
        elif reason in ("cancelled", "error", "http_error"):
            status = reason
        else:
            status = self.terminal or "eof_without_terminal"
        record("response", {**self._base(), "status": status, "close_reason": reason,
                            "http_status": http_status,
            "duration_ms": int((time.perf_counter() - self.started) * 1000),
            "ttfb_ms": int((self._first - self.started) * 1000)
                if self.stream and self._first is not None else None,
            "attempts": self.attempts, "upstream_errors": self.upstream_errors,
            "transport_errors": self.transport_errors, "events": self.events, "bytes": self.bytes,
            "text_chars": self.text_chars, "tool_calls": sum(self.tool_types.values()),
            "tool_types": dict(self.tool_types), "usage": dict(self.usage),
            "parse_errors": self.parse_errors, "oversized_events": self.oversized_events,
            "completed": status == "completed", "terminal_received": bool(self.terminal),
            "truncated": self.truncated, "error_kind": error_kind})


def count_sse(text: str) -> dict:
    """Compatibility helper; production streams use RequestTrace incrementally."""
    trace = RequestTrace("", mode="responses", stream=True)
    trace.feed_response(text.encode("utf-8"))
    trace._flush_frame()
    return {"tool_calls": sum(trace.tool_types.values()), "text_chars": trace.text_chars,
            "completed": trace.terminal == "completed", "usage": trace.usage}
