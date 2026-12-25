# -*- coding: utf-8 -*-
"""「每请求一枚新设备串」接线（`core/endpoints.py` + `core/device_pool.py`）的回归锁定。

## 这些断言在锁什么

上游 2026-12-25 起把 qimei36 变成**消耗品**（同一枚前 2 条 200、第 3 条起
403 4100404），所以网关必须每个请求换一枚。这条链路有四个地方能错，逐条钉死：

1. **开关语义**：显式 `0` 关闭、显式 `1` 打开、没设时「配了生成器才开」。
   —— 最后一条是为了不把单测 / 纯净装机拖进网络。
2. **三处同源**：`Ual-Access-MarvisExt.qimei36`、uskey 的 TLV 两处设备段
   （`OFF_QIMEI1` / `OFF_QIMEI2`）必须是**同一枚**。任何一处自己重算一次，
   上游立刻 4100404，而且不会告诉你是哪一处。
3. **真源优先于旧身份**：命中每请求模式时，**不能**回落到 snapshot / 真值表里
   钉死的那一枚（那正是「第一个请求之后全死」的成因）。
4. **失败只降级、不炸站**：池取不到串时回退旧路径，不抛 SignerUnavailable。

测试里的 openid / guid / token / 设备串全是占位值，不连网、不写盘、不读部署配置。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin.platform.marvis.core import (  # noqa: E402
    device_pool, endpoints, uskey_local)

#: 账号占位（全 test 值）。
ACCT = {"openid": "openid-test", "access_token": "token-test",
        "guid": "guid-test", "login_type": "QC"}

#: 池「发」出来的合成设备串（形态与真机一致：24 hex + 3000 + 8 hex）。
FRESH = "a1b2c3d4e5f60718293a4b5c" + "3000" + "0f1e2d3c"


def _device_of(uskey: str) -> tuple[str, str]:
    """从签好的 uskey 里读回 TLV 两处设备段。"""
    tlv = uskey_local.decode_uskey(uskey)["tlv"]
    first = tlv[uskey_local.OFF_QIMEI1:uskey_local.OFF_QIMEI1 + 18].hex()
    second = tlv[uskey_local.OFF_QIMEI2:uskey_local.OFF_QIMEI2 + 18].hex()
    return first, second


class SwitchSemantics(unittest.TestCase):
    """`_per_request_device()` 的三态语义。"""

    def setUp(self):
        for name in ("MARVIS_QIMEI_PER_REQUEST", "QIMEI_PYTHON_GENERATOR_CONFIG",
                     "QIMEI_GEN_URL"):
            patcher = mock.patch.dict(os.environ, {}, clear=False)
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("MARVIS_QIMEI_PER_REQUEST", None)
        os.environ.pop("QIMEI_PYTHON_GENERATOR_CONFIG", None)
        os.environ.pop("QIMEI_GEN_URL", None)

    def test_explicit_off(self):
        for value in ("0", "false", "no", "off", "OFF"):
            with mock.patch.dict(os.environ, {"MARVIS_QIMEI_PER_REQUEST": value}):
                self.assertFalse(endpoints._per_request_device(), value)

    def test_explicit_on(self):
        for value in ("1", "true", "yes", "on"):
            with mock.patch.dict(os.environ, {"MARVIS_QIMEI_PER_REQUEST": value}):
                self.assertTrue(endpoints._per_request_device(), value)

    def test_default_follows_generator_presence(self):
        """没设显式值：没有生成器就保持旧行为（不把单测拖进网络）。"""
        self.assertFalse(endpoints._per_request_device())
        with mock.patch.dict(os.environ, {"QIMEI_PYTHON_GENERATOR_CONFIG": "/x/config.json"}):
            self.assertTrue(endpoints._per_request_device())
        os.environ.pop("QIMEI_PYTHON_GENERATOR_CONFIG", None)
        with mock.patch.dict(os.environ, {"QIMEI_GEN_URL": "http://127.0.0.1:8793/qimei"}):
            self.assertTrue(endpoints._per_request_device())


class IdentityWiring(unittest.TestCase):
    """`uskey_identity()` 在三处同源 / 回退 / 强制换设备上的行为。"""

    def setUp(self):
        # 显式打开：默认值依赖「有没有配生成器」，用例里不赌这个前提。
        env = mock.patch.dict(os.environ, {"MARVIS_QIMEI_PER_REQUEST": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.take = mock.patch.object(device_pool, "take", return_value=FRESH)
        self.take_mock = self.take.start()
        self.addCleanup(self.take.stop)

    def test_fresh_device_feeds_header_and_both_tlv_slots(self):
        ident = endpoints.uskey_identity(ACCT, model="main-auto")
        self.assertEqual(ident["qimei36"], FRESH)
        first, second = _device_of(ident["uskey"])
        self.assertEqual(first, FRESH, "TLV 第一处设备段与 header 不一致")
        self.assertEqual(second, FRESH, "TLV 第二处设备段与 header 不一致")
        self.assertEqual(ident["guid"], ACCT["guid"])
        self.assertTrue(ident["nonce"] and ident["conversation_id"] and ident["response_id"])

    def test_header_ext_carries_the_same_device(self):
        """`Ual-Access-MarvisExt` 里的 qimei36 必须与签名用的一致（真机键序）。"""
        import json

        headers = endpoints.llm_headers(ACCT, model="main-auto")
        ext = json.loads(headers["Ual-Access-MarvisExt"])
        self.assertEqual(ext["qimei36"], FRESH)
        first, second = _device_of(ext["uskey"])
        self.assertEqual((first, second), (FRESH, FRESH))

    def test_flag_off_does_not_touch_the_pool(self):
        with mock.patch.dict(os.environ, {"MARVIS_QIMEI_PER_REQUEST": "0"}):
            ident = endpoints.uskey_identity(ACCT, model="main-auto")
        self.take_mock.assert_not_called()
        self.assertNotEqual(ident["qimei36"], FRESH)

    def test_force_fresh_device_overrides_flag_off(self):
        """4100404 重试用：开关关着也必须在这一次取新设备串。"""
        with mock.patch.dict(os.environ, {"MARVIS_QIMEI_PER_REQUEST": "0"}):
            with endpoints.force_fresh_device():
                ident = endpoints.uskey_identity(ACCT, model="main-auto")
        self.assertEqual(ident["qimei36"], FRESH)

    def test_empty_pool_falls_back_instead_of_failing(self):
        """生成器抽风时回退旧路径 —— 不能把请求打成 SignerUnavailable。"""
        self.take_mock.return_value = ""
        ident = endpoints.uskey_identity(ACCT, model="main-auto")
        self.assertNotEqual(ident["qimei36"], "")
        self.assertNotEqual(ident["qimei36"], FRESH)
        first, second = _device_of(ident["uskey"])
        self.assertEqual(first, second, "回退路径也必须三处同源")

    def test_status_exposes_pool_and_switch(self):
        state = endpoints.uskey_status()
        self.assertIn("per_request_device", state)
        self.assertIn("device_pool", state)
        self.assertIn("depth", state["device_pool"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
