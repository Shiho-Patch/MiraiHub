# -*- coding: utf-8 -*-
"""main-auto 显式固定 DeepSeek 后端回归（2026-12-25）。

上游 `main-auto` 的自动路由会把普通对话派到 `qwen-finetune-Dpo-router-1112`，
只在工具/复杂意图时走 `deepseek-v4.1-flash-router`。MiraiHub 对外把
`main-auto` 作为 DeepSeek V4.1 Flash 暴露，因此在 `_open_chat_stream_direct()`
发送前把 body 副本的 model 固定为 DeepSeek 后端，并让 uskey 的 bus_info 与
实际发送的 model 保持一致；调用方 body 不被改写。

运行：python -B -m unittest discover -s tests -p test_marvis_main_auto_backend.py
"""
import importlib
import json
import sys
import types
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock


def _load_client():
    """私有包加载相对导入，避开 admin/__init__.py 的应用启动副作用。"""
    name = "_marvis_main_auto_backend_regression"
    package = types.ModuleType(name)
    package.__path__ = [str(Path(__file__).resolve().parents[1]
                            / "admin/platform/marvis/core")]
    sys.modules[name] = package
    try:
        return importlib.import_module(name + ".client")
    finally:
        for module_name in tuple(sys.modules):
            if module_name == name or module_name.startswith(name + "."):
                del sys.modules[module_name]


client = _load_client()
DEEPSEEK_ROUTER = "deepseek-v4.1-flash-router"
DEEPSEEK_EXTERNAL = "deepseek-v4.1-flash-external"
CHAT_URL = "https://marvis.invalid/v1/chat/completions"


class _DummyResponse:
    status = 200
    headers = {"Content-Type": "text/plain; charset=utf-8"}


class _CapturingOpener:
    def __init__(self):
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        return _DummyResponse()


class MainAutoBackendTests(unittest.TestCase):
    def _send(self, model="main-auto", raw_body=None, upstream_model=None):
        body = {"model": model, "stream": False,
                "messages": [{"role": "user", "content": "hi"}]}
        opener = _CapturingOpener()
        captured = {}

        def fake_headers(_acct, **kwargs):
            captured["model"] = kwargs.get("model")
            captured["conversation_id"] = kwargs.get("conversation_id")
            return {"Ual-Access-MarvisExt": "{}"}

        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(client, "_opener", return_value=opener))
            stack.enter_context(mock.patch.object(client, "_egress_proxy", return_value=""))
            stack.enter_context(mock.patch.object(client, "note_sentinel"))
            stack.enter_context(mock.patch.object(
                client, "conversation_id_for", return_value="conv-synthetic"))
            stack.enter_context(mock.patch.object(
                client, "response_id_for", return_value="rid-synthetic"))
            stack.enter_context(mock.patch.object(
                client.endpoints, "chat_url", return_value=CHAT_URL))
            stack.enter_context(mock.patch.object(
                client.endpoints, "llm_headers", side_effect=fake_headers))
            if upstream_model is not None:
                stack.enter_context(mock.patch.object(
                    client, "MAIN_AUTO_UPSTREAM_MODEL", upstream_model))
            response = client._open_chat_stream_direct(
                {}, "cn", body, raw_body=raw_body)
        return response, body, captured, opener.requests

    def test_default_pins_main_auto_to_deepseek_router(self):
        response, body, captured, requests = self._send()
        self.assertIsInstance(response, _DummyResponse)
        self.assertEqual(len(requests), 1)
        sent = json.loads(requests[0].data)
        self.assertEqual(sent["model"], DEEPSEEK_ROUTER)
        self.assertEqual(captured["model"], DEEPSEEK_ROUTER)
        # 调用方 body 不被就地改写（gateway 还要用它做选号/记账/回显）。
        self.assertEqual(body["model"], "main-auto")

    def test_default_pin_reserializes_even_with_raw_body(self):
        raw = json.dumps({"model": "main-auto", "stream": False,
                          "messages": [{"role": "user", "content": "hi"}]}).encode()
        _response, _body, captured, requests = self._send(raw_body=raw)
        sent = json.loads(requests[0].data)
        self.assertEqual(sent["model"], DEEPSEEK_ROUTER)
        self.assertEqual(captured["model"], DEEPSEEK_ROUTER)
        self.assertEqual(requests[0].data, json.dumps(
            {"model": DEEPSEEK_ROUTER, "stream": False,
             "messages": [{"role": "user", "content": "hi"}]},
            ensure_ascii=False).encode())

    def test_env_override_uses_requested_deepseek_backend(self):
        _response, _body, captured, requests = self._send(
            upstream_model=DEEPSEEK_EXTERNAL)
        self.assertEqual(json.loads(requests[0].data)["model"], DEEPSEEK_EXTERNAL)
        self.assertEqual(captured["model"], DEEPSEEK_EXTERNAL)

    def test_empty_override_restores_auto_routing_and_raw_body(self):
        raw = json.dumps({"model": "main-auto", "stream": False,
                          "messages": [{"role": "user", "content": "hi"}]}).encode()
        _response, body, captured, requests = self._send(
            raw_body=raw, upstream_model="")
        self.assertEqual(requests[0].data, raw)
        self.assertEqual(captured["model"], "main-auto")
        self.assertEqual(body["model"], "main-auto")

    def test_other_slots_are_untouched_and_keep_raw_body(self):
        raw = json.dumps({"model": "hy4", "stream": False,
                          "messages": [{"role": "user", "content": "hi"}]}).encode()
        _response, body, captured, requests = self._send(
            model="hy4", raw_body=raw)
        self.assertEqual(requests[0].data, raw)
        self.assertEqual(captured["model"], "hy4")
        self.assertEqual(body["model"], "hy4")


if __name__ == "__main__":
    unittest.main()
