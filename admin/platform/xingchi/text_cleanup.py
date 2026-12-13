"""Remove only complete assistant messages that contain a lone U+200B."""
from __future__ import annotations

import copy


_PLACEHOLDER = "​"
_ITEM_EVENTS = {"response.output_item.added", "response.output_item.done"}
_TERMINALS = {"response.completed", "response.incomplete", "response.failed",
              "response.cancelled"}


def _placeholder_message(item) -> bool:
    if (not isinstance(item, dict) or item.get("type") != "message"
            or item.get("role") != "assistant"):
        return False
    parts = item.get("content")
    if not isinstance(parts, list) or not parts:
        return False
    if any(not isinstance(part, dict) or part.get("type") != "output_text"
           or not isinstance(part.get("text"), str) for part in parts):
        return False
    return "".join(part["text"] for part in parts) == _PLACEHOLDER


def clean_response(response):
    """Drop an exact assistant placeholder; preserve all other text byte-for-byte."""
    if not isinstance(response, dict):
        return response
    result = copy.deepcopy(response)
    output = result.get("output")
    if isinstance(output, list):
        filtered = [item for item in output if not _placeholder_message(item)]
        if (len(filtered) != len(output)
                and result.get("output_text") == _PLACEHOLDER):
            result["output_text"] = ""
        result["output"] = filtered
    return result


class TextCleanup:
    """Hold an assistant message until its complete content is known.

    The only transformed value is a complete assistant message whose sole
    output-text body is U+200B. If any real or additional content appears, the
    buffered events are released unchanged. Holding starts at output_item.added
    and ends at output_item.done (or a terminal response), so ordinary text is
    delayed only until its first meaningful delta.
    """

    def __init__(self):
        self.indices = {}
        self.pending_keys = set()
        self.dropped_keys = set()
        self.pending_events = []

    @property
    def pending(self):
        return bool(self.pending_events)

    @staticmethod
    def _index_key(value):
        return ("index", value) if type(value) is int else None

    def _key(self, event):
        if "output_index" in event:
            key = self._index_key(event.get("output_index"))
            if key is not None:
                return key
        item_id = event.get("item_id")
        if isinstance(item_id, str) and item_id in self.indices:
            return self.indices[item_id]
        item = event.get("item")
        if (isinstance(item, dict) and isinstance(item.get("id"), str)
                and item.get("id") in self.indices):
            return self.indices[item["id"]]
        return ("id", item_id) if isinstance(item_id, (str, int)) else None

    def _register(self, event):
        item = event.get("item")
        if (isinstance(event.get("type"), str) and event.get("type") in _ITEM_EVENTS
                and isinstance(item, dict)
                and isinstance(item.get("id"), str)):
            key = (self._index_key(event.get("output_index"))
                   if "output_index" in event else None) or ("id", item["id"])
            self.indices[item["id"]] = key
            return key
        return self._key(event)

    def _release(self):
        events = [event for event in self.pending_events if self._key(event) not in self.dropped_keys]
        for event in events:
            if (isinstance(event.get("type"), str) and event.get("type") in _TERMINALS
                    and isinstance(event.get("response"), dict)):
                event["response"] = clean_response(event["response"])
        self.pending_events = []
        self.pending_keys.clear()
        self.dropped_keys.clear()
        return events

    def _drop_pending(self):
        return self._release()

    def feed(self, event):
        result = copy.deepcopy(event)
        if not isinstance(result, dict):
            return [result]
        kind = result.get("type")
        if not isinstance(kind, str):
            if self.pending:
                self.pending_events.append(result)
                return []
            return [result]
        key = self._register(result)

        if not self.pending:
            if kind == "response.output_item.added":
                item = result.get("item")
                if (isinstance(item, dict) and item.get("type") == "message"
                        and item.get("role") == "assistant"):
                    self.pending_keys.add(key)
                    self.pending_events.append(result)
                    if _placeholder_message(item):
                        self.dropped_keys.add(key)
                    return []
            if kind == "response.output_item.done" and _placeholder_message(result.get("item")):
                return []
            if kind in _TERMINALS and isinstance(result.get("response"), dict):
                result["response"] = clean_response(result["response"])
            return [result]

        self.pending_events.append(result)
        if kind == "response.output_item.added":
            item = result.get("item")
            if (isinstance(item, dict) and item.get("type") == "message"
                    and item.get("role") == "assistant"):
                self.pending_keys.add(key)
                if _placeholder_message(item):
                    self.dropped_keys.add(key)

        if kind == "response.output_item.done" and key in self.pending_keys:
            if _placeholder_message(result.get("item")):
                self.dropped_keys.add(key)
            self.pending_keys.discard(key)
            if not self.pending_keys:
                return self._release()

        if kind in _TERMINALS and isinstance(result.get("response"), dict):
            original = result["response"]
            output = original.get("output")
            for index, item in enumerate(output if isinstance(output, list) else []):
                item_id = item.get("id") if isinstance(item, dict) else None
                item_key = self.indices.get(item_id) if isinstance(item_id, str) else None
                item_key = item_key or self._index_key(index) or ("id", item_id)
                if item_key in self.pending_keys and _placeholder_message(item):
                    self.dropped_keys.add(item_key)
            self.pending_keys.clear()
            return self._release()

        return []

    def finish(self):
        """Flush an incomplete stream unchanged; do not infer a placeholder."""
        return self._release() if self.pending else []
