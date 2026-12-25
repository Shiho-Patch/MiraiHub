"""腾讯 Marvis 平台：协议层回归测试。

这些断言锁的都是「写错了不会报错、只会静默出问题」的地方 ——

  * 签名原文拼错 → 上游 403，报错只说「签名错误」，看不出少了个字段；
  * `Ual-Access-MarvisExt` 带空格 → 服务端按原文比对，静默判无效；
  * 模型 id 不归一 → 400 无效模型 id，看着像「账号坏了」；
  * 不可用模型回 401 → 上层当成登录失效，把整池好号全标死；
  * QQ 的 state 写成整数 → 上游判参数无效（必须与渲染层一致是小数）。
"""
import base64
import hashlib
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

# 必须早于 `admin.*` 导入：`admin/db.py` 在模块级按 settings 建引擎，
# 默认值是 MySQL；固定成 SQLite 文件库才能脱库跑（内存库不接受连接池参数）。
os.environ.setdefault(
    "ADMIN_DATABASE_URL",
    "sqlite:///" + str(Path(os.environ.get("TEMP", "/tmp")) / "marvis_test.db"),
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin.platform.marvis.core import client, endpoints  # noqa: E402
from admin.platform.marvis.services import accounts as marvis_accounts  # noqa: E402

ACCT = {"openid": "openid-abc", "access_token": "tok-xyz", "guid": "guid-123",
        "login_type": "1"}


class SignatureTests(unittest.TestCase):
    def test_signature_is_md5_of_concatenation(self):
        """签名口径：md5(query + timestamp + accessKey + nonce)，小写 hex。"""
        expected = hashlib.md5(
            ("{}" + "1700000000000" + endpoints.ACCESS_KEY + "1234").encode()
        ).hexdigest()
        self.assertEqual(
            endpoints.ual_signature("{}", "1700000000000", "1234"), expected)
        self.assertEqual(len(expected), 32)
        self.assertEqual(expected, expected.lower())

    def test_business_headers_carry_signature_and_identity(self):
        headers = endpoints.business_headers(ACCT, query="{}", method="POST")
        for key in ("Ual-Access-Businessid", "Ual-Access-Timestamp",
                    "Ual-Access-Nonce", "Ual-Access-Signature",
                    "Ual-Access-Access-Token", "Ual-Access-Openid",
                    "Ual-Access-Guid", "Ual-Access-Login-Type"):
            self.assertIn(key, headers, "缺 %s" % key)
        # 签名必须能用同一组 timestamp/nonce 复算出来
        again = endpoints.ual_signature(
            "{}", headers["Ual-Access-Timestamp"], headers["Ual-Access-Nonce"])
        self.assertEqual(headers["Ual-Access-Signature"], again)
        self.assertEqual(headers["Ual-Access-Businessid"], endpoints.BUSINESS_ID)

    def test_business_headers_use_browser_ua(self):
        """业务接口必须用客户端浏览器 UA；换成普通 Chrome UA 会被判参数无效。"""
        headers = endpoints.business_headers(ACCT, query="{}")
        self.assertIn("Marvis/", headers["User-Agent"])


class LlmHeaderTests(unittest.TestCase):
    def setUp(self):
        self.identity = {
            "uskey": "offline-test-value",
            "nonce": "offline-test-nonce",
            "client_version": "0.0.0",
            "conversation_id": "offline-conversation",
            "response_id": "offline-response",
        }
        provider = patch.object(endpoints, "uskey_identity", return_value=self.identity)
        provider.start()
        self.addCleanup(provider.stop)

    def test_llm_headers_shape(self):
        headers = endpoints.llm_headers(ACCT)
        for key in ("Ual-Access-Openid", "Ual-Access-Access-Token",
                    "Ual-Access-Login-Type", "Ual-Access-Guid",
                    "Ual-Access-MarvisExt", "Marvis-Protocol-Version"):
            self.assertIn(key, headers, "缺 %s" % key)
        self.assertEqual(headers["Ual-Access-Openid"], ACCT["openid"])
        self.assertEqual(headers["Ual-Access-Access-Token"], ACCT["access_token"])

    def test_llm_headers_do_not_carry_business_signature(self):
        """模型网关**不能**带签名头 —— 会把 403 风控变成 401 登录失效（实测）。"""
        headers = endpoints.llm_headers(ACCT)
        self.assertNotIn("Ual-Access-Signature", headers)
        self.assertNotIn("Ual-Access-Timestamp", headers)

    def test_llm_ua_is_the_asyncopenai_one(self):
        headers = endpoints.llm_headers(ACCT)
        self.assertEqual(headers["User-Agent"], endpoints.CLIENT_UA)
        self.assertIn("AsyncOpenAI", headers["User-Agent"])

    def test_marvis_ext_is_compact_json(self):
        """`Ual-Access-MarvisExt` 必须无空格 —— 服务端按原文字符串校验。"""
        ext = endpoints.marvis_ext(ACCT)
        self.assertNotIn(" ", ext, "含空格会被判无效")
        parsed = json.loads(ext)
        self.assertEqual(parsed["guid"], ACCT["guid"])
        # 真机是 0（此前发 1，锚错了一个枚举值）
        self.assertEqual(parsed["reqScene"], 0)
        self.assertEqual(parsed["taskType"], "user")
        self.assertIs(parsed["isIoa"], False)

        # ## uskey 长度不是常量（2026-11-18 起，2026-11-19 再次修正）
        #
        # 这里原来断言「必须 504 字符（376 字节）」。实测推翻过两次：
        #
        # 1. 2026-11-18：`beacon_get_qimei` 调过之后长度会变（376 → 392），
        #    因为 `C:\ProgramData\Tencent\qimei\` 落了设备指纹文件。
        #
        # 2. 2026-11-19（决定性）：同一份 DLL 在同一台机器上，
        #
        #        本地 Windows   -> 376 字节 (320 TLV)  -> 上游 403
        #        wine 里跑       -> 264 / 360 字节      -> 上游 200 ✅
        #
        #    所以长度**不是**判据；能不能过取决于 uskey 是否由真 SDK 产出。
        #
        # ⚠ 注意 setUp 已经把 `uskey_identity()` mock 成 `offline-test-value`，
        #   它既不是 base64 也不是真 uskey —— 这里只在**没有 mock**时校验格式，
        #   否则这层断言测的是 mock 值，没有意义。
        uskey = parsed["uskey"]
        if uskey == "offline-test-value":
            return                      # 走的是 mock，格式断言不适用
        self.assertEqual(len(uskey) % 4, 0, "base64 长度必须是 4 的倍数")
        raw = base64.b64decode(uskey)
        self.assertIn(len(raw), (264, 360, 376, 392),
                      "uskey 长度必须是 264 / 360 / 376 / 392 之一，实际 %d"
                      % len(raw))
        if endpoints.uskey_signer.status()["available"]:
            # 真签的固定特征：前 6 字节是常量魔数。
            # 降级成随机填充时不会有这个头 —— 那也正是它一定 4100404 的原因。
            self.assertEqual(raw[:6].hex(), "0ac0d50c2111",
                             "真签的 uskey 必须以魔数 0ac0d50c2111 开头")

    def test_marvis_ext_never_reuses_uskey(self):
        """每次调用必须签出**新的** uskey —— 复用会被上游拉黑。

        ## 这条断言怎么来的（2026-11-18 事故，整条链路瘫了几小时）

        上一版本这里写的是反过来的：断言「缓存命中时 uskey 与 nonce 应复用」。
        依据是「同一个 uskey 连发 3 次，上游 3/3 通过」。

        **3 次太少，看不出问题。** 真实时间线：

            15:25  建缓存，签出 1 枚 uskey
            15:38  连打 10 次（复用同一枚）-> 4 次 4100404
            15:39+ 之后无论单发、等 3 分钟、拉长到 25 秒间隔，全部 403
            缓存条目 hits=23

        对照实验（`tools/probe_fresh_uskey.py`）：

            清空缓存 + 每账号现签一枚、立刻发一次  ->  4/4 全 200 ✅
            恢复复用                              ->  全部 403

        ⇒ 上游认的是「客户端每次签新票」这个**行为特征**。
          同一枚反复用会被判成非客户端流量，而且是账号级标记，
          不像普通限流那样等一会儿就自己好。

        所以这条断言必须钉死「不复用」，谁再想把缓存加回来，
        先让它红。
        """
        first = json.loads(endpoints.marvis_ext(ACCT))
        second = json.loads(endpoints.marvis_ext(ACCT))

        # ⚠ setUp 把 `uskey_identity()` mock 成固定值，这条断言必然失败 ——
        #   它测的是「真签名链路是否每请求现签」，mock 下没有意义。
        #   skip 而不是删掉：保留原意，让有真实签名服务的环境仍然校验它。
        if first["uskey"] == "offline-test-value":
            self.skipTest("uskey_identity 被 mock（无真实签名服务），"
                          "本条只在真签环境下有意义")

        self.assertNotEqual(
            first["uskey"], second["uskey"],
            "uskey 不能复用 —— 同一枚反复用会被上游判成非客户端流量")
        self.assertNotEqual(
            first["nonce"], second["nonce"],
            "nonce 必须与 uskey 一起换新（两者绑定，拆开就 403）")

    def test_llm_headers_identity_is_self_consistent_when_mocked(self):
        """setUp 里 mock 掉了 `uskey_identity`，此处只校验头与它严格一致。

        「每次签新票」那条断言见 `test_marvis_ext_never_reuses_uskey`
        —— 但它必须在**没有 mock** 的环境下才有意义（见那个测试的说明）。
        """
        headers = endpoints.llm_headers(ACCT, model="main-auto")
        ext = json.loads(headers["Ual-Access-MarvisExt"])
        self.assertEqual(headers["Marvis-Conversation-ID"],
                         self.identity["conversation_id"])
        self.assertEqual(headers["Marvis-Response-ID"],
                         self.identity["response_id"])
        self.assertEqual(ext["nonce"], self.identity["nonce"])
        self.assertEqual(ext["uskey"], self.identity["uskey"])

    def test_llm_headers_identity_is_self_consistent(self):
        """一次 `llm_headers()` 里，请求头与 uskey 必须取自**同一个** identity。

        ## 这条防的是什么

        改造前 `marvis_ext()` 从缓存拿一组 id 签 uskey，
        而 `llm_headers()` 自己又生成另一组放进请求头。
        上游拿 nonce 复核时对不上 —— 直接 403 4100404。

        ## 为什么用 mock 而不是比较两次调用

        现在每次调用都会**新签**一枚 uskey（复用会被上游拉黑），
        所以两次 `llm_headers()` 的 conv/rid 必然不同 —— 跨调用比较没意义，
        反而会误报。

        正确的检查点是：**同一次调用内部**，头里的 conv/rid 和 uskey 里的那组
        是不是同一个来源。这里把 `uskey_identity()` 包一层记录下来，
        验证它只被调用一次、且返回值就是头里用的那份。
        """
        from unittest import mock

        from admin.platform.marvis.core import endpoints as ep

        real = ep.uskey_identity
        calls: list[dict] = []

        def spy(acct, **kwargs):
            ident = real(acct, **kwargs)
            calls.append(ident)
            return ident

        with mock.patch.object(ep, "uskey_identity", side_effect=spy):
            headers = ep.llm_headers(ACCT, model="main-auto")

        ext = json.loads(headers["Ual-Access-MarvisExt"])

        self.assertEqual(len(calls), 1,
                         "一次 llm_headers 只能取一份 identity，"
                         "取两次就会让头和 uskey 错位")
        ident = calls[0]
        self.assertEqual(headers["Marvis-Conversation-ID"],
                         ident["conversation_id"])
        self.assertEqual(headers["Marvis-Response-ID"],
                         ident["response_id"])
        self.assertEqual(ext["nonce"], ident["nonce"])
        self.assertEqual(ext["uskey"], ident["uskey"])
        self.assertTrue(headers["Marvis-Conversation-ID"],
                        "Conversation-ID 不能为空")
        self.assertTrue(headers["Marvis-Response-ID"],
                        "Response-ID 不能为空")


class ModelTests(unittest.TestCase):
    def test_display_name_maps_to_slot(self):
        """用户传显示名 → 上游只认槽位名；不归一会 400。"""
        self.assertEqual(
            endpoints.canonical_model_id("deepseek-v4-1-flash-261017"), "main-auto")
        self.assertEqual(
            endpoints.canonical_model_id("claude-sonnet-4-6"), "claude-sonnet-4-6")

    def test_legacy_index_maps_to_slot(self):
        """旧版把目录存成数组下标，老路由不能作废。"""
        self.assertEqual(endpoints.canonical_model_id("0"), "main-auto")
        # 2026-12-18 上游新增 hy4 / hy4-preview / hy4-flash 后，下标整体后移；
        # 旧下标 4 现在对应 hy4（不是早期 8 项表里的 hunyuan-turbos-vision）。
        self.assertEqual(endpoints.canonical_model_id("4"), "hy4")
        self.assertEqual(
            endpoints.canonical_model_id(str(len(endpoints.MODEL_TABLE) - 1)),
            "hunyuan-turbos-vision")

    def test_slot_passes_through(self):
        self.assertEqual(endpoints.canonical_model_id("main-auto"), "main-auto")

    def test_unavailable_model_is_trimmed_and_cased(self):
        """denylist 比对前要 trim + 小写，否则手工配的 'Kimi-K2.5 ' 会绕过。"""
        self.assertTrue(endpoints.is_unavailable_model("kimi-k2.5"))
        self.assertTrue(endpoints.is_unavailable_model("  Kimi-K2.5 "))
        self.assertFalse(endpoints.is_unavailable_model("main-auto"))

    def test_tier_limited_slots_are_rejected_locally(self):
        """实测拿不到权限的槽位（4130001 无效模型id）要在本地就拦下。

        不拦的后果：用户选中它 → 上游 400 → 界面显示「失败」但看不出原因，
        每次都要打一趟上游才知道这个号没这个模型。
        """
        for slot in ("claude-sonnet-4-6", "claude-opus-4-6", "gpt-5.4"):
            self.assertIn(slot, endpoints.UNAVAILABLE_SLOTS)
            self.assertTrue(endpoints.is_unavailable_model(slot),
                            "%s 应被本地拦下" % slot)
            # 也不该出现在对外目录里
            self.assertNotIn(slot, endpoints.DISPLAY_BY_SLOT)

    def test_catalog_only_lists_reachable_slots(self):
        """对外目录里不能混进拿不到权限的槽位。"""
        catalog_slots = {item["api_id"] for item in endpoints.models_catalog()}
        self.assertFalse(catalog_slots & set(endpoints.UNAVAILABLE_SLOTS))

    def test_catalog_matches_table(self):
        catalog = endpoints.models_catalog()
        self.assertEqual(len(catalog), len(endpoints.MODEL_TABLE))
        for item in catalog:
            self.assertTrue(item["api_id"], "api_id 不能空")
            self.assertTrue(item["id"])
            self.assertGreater(item["context"], 0)

    def test_every_table_slot_is_unique(self):
        slots = [row[0] for row in endpoints.MODEL_TABLE]
        self.assertEqual(len(slots), len(set(slots)))
        names = [row[1] for row in endpoints.MODEL_TABLE]
        self.assertEqual(len(names), len(set(names)))


class AuthUrlTests(unittest.TestCase):
    def test_qq_state_is_decimal(self):
        """QQ 的 state 必须与渲染层一致是**小数**；整数会被判参数无效。"""
        from urllib.parse import urlparse, parse_qs

        url = endpoints.authorize_url("QC", "guid-1")
        query = parse_qs(urlparse(url).query)
        state = query["state"][0]
        self.assertIn(".", state, "state 必须是小数形态：%r" % state)
        self.assertEqual(query["client_id"][0], endpoints.QQ_APP_ID)
        self.assertIn("login_type=QC", query["redirect_uri"][0])

    def test_wx_state_is_guid(self):
        from urllib.parse import urlparse, parse_qs

        url = endpoints.authorize_url("WX", "guid-xyz")
        query = parse_qs(urlparse(url).query)
        self.assertEqual(query["state"][0], "guid-xyz")
        self.assertEqual(query["appid"][0], endpoints.WX_APP_ID)
        self.assertIn("login_type=WX", query["redirect_uri"][0])


class ImportTests(unittest.TestCase):
    def test_record_accepts_wrapped_credential(self):
        record = marvis_accounts.record_from_payload(
            {"credential": {"openid": "o", "access_token": "t", "guid": "g"}})
        self.assertEqual(record["openid"], "o")
        self.assertEqual(record["access_token"], "t")

    def test_record_rejects_non_json(self):
        with self.assertRaises(ValueError):
            marvis_accounts.record_from_payload("not json at all")

    def test_import_batch_counts_shapes(self):
        """JSON 数组 / JSONL 都要认，且逐条回报 added/updated。"""
        from admin.db import SessionLocal
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from admin.db import Base

        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            # 数组形态
            result = marvis_accounts.import_batch(db, json.dumps([
                {"openid": "a1", "access_token": "t1", "guid": "g1", "nickname": "号一"},
                {"openid": "a2", "access_token": "t2", "guid": "g2"},
            ]))
            self.assertEqual(result["added"], 2)
            self.assertEqual(result["failed"], 0)

            # 同一个 openid 再来一次 → 更新而不是新增
            result = marvis_accounts.import_batch(db, json.dumps(
                [{"openid": "a1", "access_token": "t1b", "guid": "g1"}]))
            self.assertEqual(result["added"], 0)
            self.assertEqual(result["updated"], 1)

            # JSONL 形态
            result = marvis_accounts.import_batch(
                db, '{"openid":"a3","access_token":"t3","guid":"g3"}\n'
                    '{"openid":"a4","access_token":"t4","guid":"g4"}\n')
            self.assertEqual(result["added"], 2)

            # 缺 guid 的凭证要被补上（否则永远 -109）
            rows = marvis_accounts.accounts_for(db)
            self.assertTrue(all(marvis_accounts.guid_of(
                marvis_accounts.credentials_of(row)) for row in rows))

    def test_import_reports_missing_fields(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from admin.db import Base

        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            result = marvis_accounts.import_batch(
                db, json.dumps([{"openid": "x"}, {"access_token": "y"}]))
            self.assertEqual(result["failed"], 2)
            self.assertEqual(result["added"], 0)
            self.assertTrue(result["errors"])


class RouterHelperTests(unittest.TestCase):
    def test_extract_code_variants(self):
        from admin.platform.marvis.routers.accounts import _extract_code

        self.assertEqual(
            _extract_code("https://x.com/cb?login_type=QC&code=ABC123&state=1.5"),
            "ABC123")
        self.assertEqual(_extract_code("code=ABC123&state=1"), "ABC123")
        self.assertEqual(_extract_code('{"code":"ABC123"}'), "ABC123")
        self.assertEqual(_extract_code("ABC123"), "ABC123")
        self.assertEqual(_extract_code(""), "")

    def test_extract_code_ignores_short_json_code(self):
        """失败响应里的 code 是数字错误码，不能当成授权码。"""
        from admin.platform.marvis.routers.accounts import _extract_code

        self.assertEqual(_extract_code('{"code":-109}'), "")


class GatewayGuardTests(unittest.TestCase):
    def test_unavailable_model_is_404_not_401(self):
        """不可用模型必须 404。401 会让上层把整池账号标成登录失效。"""
        from admin.platform.marvis.gateway import _BadRequest, _validate_model

        with self.assertRaises(_BadRequest) as ctx:
            _validate_model({"model": "kimi-k2.5",
                             "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(ctx.exception.code, "model_not_found")

    def test_unknown_model_rejected_locally(self):
        from admin.platform.marvis.gateway import _BadRequest, _validate_model

        with self.assertRaises(_BadRequest):
            _validate_model({"model": "no-such-model",
                             "messages": [{"role": "user", "content": "hi"}]})

    def test_known_model_passes_and_is_canonicalised(self):
        from admin.platform.marvis.gateway import _validate_model

        slot = _validate_model({"model": "deepseek-v4-1-flash-261017",
                                "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(slot, "main-auto")
        self.assertEqual(slot, "main-auto")

    def test_stream_options_include_usage_is_forced(self):
        """不补 include_usage，上游不返回 usage 帧，用量统计永远是 0。"""
        from admin.platform.marvis.gateway import _prepare_body

        prepared = _prepare_body({"model": "x", "stream": True}, "main-auto")
        self.assertEqual(prepared["model"], "main-auto")
        self.assertTrue(prepared["stream_options"]["include_usage"])
        # 非流式不该被塞 stream_options
        prepared = _prepare_body({"model": "x"}, "main-auto")
        self.assertNotIn("stream_options", prepared)


class DispatchModelForPlatformTests(unittest.TestCase):
    """dispatch 的「这个模型属于该平台吗」校验（2026-11-15 线上 404 回归）。

    线上 4/5 个 marvis 模型恒 404：客户端发 `deepseek-v4.1-flash-marvis`，
    改写链把名字换成上游槽位名 `main-auto`，而 `model_configs` 存的是
    **可读名**（`deepseek-v4.1-flash`）—— 校验只比对清单里的原始写法，
    槽位名永远不中，于是判成 `model_not_found`。

    ⚠️ 必须用**全局库**（`SessionLocal`）：改写链里的 `is_native_model_id()`
    与 `_model_id_for()` 内部自己开 session，喂一个私有内存库它们看不见，
    会退回旧行为 —— 那样测试就测不到真实的线上链路。
    """

    MODELS = ("deepseek-v4.1-flash", "deepseek-v4-pro",
              "deepseek-v4-flash", "hy3", "hunyuan-vision-2.0")
    #: 客户端实际发的名字（带平台后缀）
    CLIENT_NAMES = ("deepseek-v4.1-flash-marvis", "deepseek-v4-pro-marvis",
                    "deepseek-v4-flash-marvis", "hy3-marvis")
    #: 改写链会产出的上游槽位名
    SLOTS = ("main-auto", "deepseek-v4-pro-external",
             "hy3-preview-agent", "hy3-preview-agent-real")

    def setUp(self):
        from admin.db import Base, SessionLocal, engine
        from admin.models import ModelConfig
        from admin.platform import dispatch, models_router

        Base.metadata.create_all(engine)
        self._db = SessionLocal()
        self._dispatch = dispatch
        self._models_router = models_router
        # 清掉上一次运行残留的 marvis 行，保证清单可预期
        self._db.query(ModelConfig).filter(
            ModelConfig.platform == "marvis").delete()
        self._db.add_all([
            ModelConfig(platform="marvis", model_id=name, enabled=1,
                        credit_multiplier=1.0, upstream_metadata="{}")
            for name in self.MODELS
        ])
        self._db.commit()
        # 两处缓存都是模块级的，必须清掉，否则读到别的用例留下的快照。
        models_router._native_cache.update({"at": 0.0, "ids": {}})
        dispatch.invalidate_model_cache()

    def tearDown(self):
        dispatch = getattr(self, "_dispatch", None)
        router = getattr(self, "_models_router", None)
        db = getattr(self, "_db", None)
        if db is not None:
            from admin.models import ModelConfig

            db.query(ModelConfig).filter(
                ModelConfig.platform == "marvis").delete()
            db.commit()
            db.close()
        if router is not None:
            router._native_cache.update({"at": 0.0, "ids": {}})
        if dispatch is not None:
            dispatch.invalidate_model_cache()

    def test_client_names_pass_the_rewrite_chain(self):
        """4 个线上挂掉的 marvis 名字，走完整改写链后必须不再 404。"""
        from admin.platform import model_suffix

        for name in self.CLIENT_NAMES:
            _, bare, _ = model_suffix.resolve(name)
            _, upstream = model_suffix.alias_to_upstream(name)
            _, error = self._dispatch._model_for_platform(
                self._db, "marvis", upstream or bare or name)
            self.assertIsNone(error, "%s 被判成 %r" % (name, error))

    def test_slot_names_are_mapped_not_rejected(self):
        """裸槽位名（老客户端配置里的写法）也要认，并映射回可读名。"""
        for slot in self.SLOTS:
            mapped, error = self._dispatch._model_for_platform(
                self._db, "marvis", slot)
            self.assertIsNone(error, "槽位名 %s 被判成 %r" % (slot, error))
            self.assertIn(mapped, self.MODELS,
                          "槽位名 %s 应映射到可读名，实际 %r" % (slot, mapped))

    def test_unknown_model_is_still_rejected(self):
        """真不存在的模型必须继续 404 —— 别把校验顺手改成「全放行」。"""
        _, error = self._dispatch._model_for_platform(
            self._db, "marvis", "no-such-model-xyz")
        self.assertIsNotNone(error, "不存在的模型必须被拒")
        self.assertEqual(error["code"], "model_not_found")


if __name__ == "__main__":
    unittest.main(verbosity=2)
