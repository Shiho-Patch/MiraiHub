"""账号级风控封禁（上游 200109）的回归测试（2026-12-26）。

## 锁的是什么

真机现场（连续几十次对话之后）：

    HTTP 429
    {"error":{"code":200109,
              "message":"检测到异常调用行为，当前账号已被临时限制使用 [200109]",
              "type":"rate_limit_error"}}

同一时刻 `GET /model_catalog` 与 `GET /points/v1/balance` 仍是 **200** ——
凭证有效、积分正常，只有对话侧被封。旧分类按 `status == 429` 一律归
`rate`，于是：

  * `_cool_seconds` 返回 600 秒（文案里没有 retry after）；
  * 冷却一到期选号立刻把这个号重新选进来，**又撞 200109**；
  * 上游的实际恢复窗口是小时级，所以「自动恢复」根本不成立。

下面每条断言都对应一个「改回去就静默复现」的点。
"""
import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault(
    "ADMIN_DATABASE_URL",
    "sqlite:///" + str(Path(os.environ.get("TEMP", "/tmp"))
                       / "raccoon_ban_test.db"),
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin.platform.raccoon import gateway  # noqa: E402
from admin.platform.raccoon.core import client  # noqa: E402

#: 真机抓到的响应体（逐字段照抄）
REAL_200109 = {
    "error": {
        "code": 200109,
        "message": "检测到异常调用行为，当前账号已被临时限制使用 [200109]",
        "type": "rate_limit_error",
    }
}


def _exc(kind: str, **kw) -> client.UpstreamError:
    return client.UpstreamError("test", kind=kind, **kw)


class BanClassificationTests(unittest.TestCase):
    def test_200109_classified_as_banned_not_rate(self):
        """核心断言：200109 必须是 banned，不能是 rate。"""
        code = client._code_of(REAL_200109)
        raw = client._raw_message_of(REAL_200109)
        kind = client._classify(code, 429, raw=raw,
                                code_str=client._code_string_of(REAL_200109))
        self.assertEqual(code, 200109)
        self.assertEqual(kind, "banned")
        self.assertNotEqual(kind, "rate")

    def test_plain_429_still_rate(self):
        """回归：普通 429（无 200109）仍然必须判 rate。"""
        self.assertEqual(client._classify(None, 429, ""), "rate")
        self.assertEqual(client._classify(429, 429, ""), "rate")
        self.assertEqual(client._classify(42901, 429, ""), "rate")

    def test_rate_text_does_not_become_banned(self):
        """「频率限制」类文案不能被误判成封禁（那会让号被锁 6 小时）。"""
        kind = client._classify(None, 429, raw="请求过于频繁，请稍后重试")
        self.assertEqual(kind, "rate")

    def test_ban_text_fallback_without_code(self):
        """业务码缺失时，明确的「异常调用行为」文案也要能判 banned。"""
        kind = client._classify(None, 429,
                                raw="检测到异常调用行为，当前账号已被临时限制使用")
        self.assertEqual(kind, "banned")

    def test_200109_body_via_classify_path_used_by_request_json(self):
        """走 `request_json` 用的同一组抽取器，结论必须一致。"""
        self.assertEqual(client._code_of(REAL_200109), 200109)
        self.assertEqual(client._raw_message_of(REAL_200109),
                         "检测到异常调用行为，当前账号已被临时限制使用 [200109]")


class BanCooldownTests(unittest.TestCase):
    def test_ban_gets_hours_not_minutes(self):
        """banned 的冷却必须是小时级 —— 600 秒会让号在池子里反复转世。"""
        self.assertGreaterEqual(gateway.BAN_COOL_SECONDS, 3600)
        self.assertEqual(gateway._cool_seconds(_exc("banned")),
                         gateway.BAN_COOL_SECONDS)

    def test_ban_cooldown_longer_than_rate(self):
        rate_cool = gateway._cool_seconds(_exc("rate"))
        ban_cool = gateway._cool_seconds(_exc("banned"))
        self.assertGreater(ban_cool, rate_cool,
                           "封禁的冷却必须显著长于普通限流")

    def test_rate_cooldown_unchanged(self):
        """回归：rate 的既有区间不能动。"""
        cool = gateway._cool_seconds(_exc("rate"))
        self.assertGreaterEqual(cool, client._RATE_COOL_MIN_SECONDS)
        self.assertLessEqual(cool, client._RATE_COOL_MAX_SECONDS)

    def test_auth_and_quota_still_600(self):
        self.assertEqual(gateway._cool_seconds(_exc("auth")), 600)
        self.assertEqual(gateway._cool_seconds(_exc("quota")), 600)

    def test_other_kinds_no_cooldown(self):
        self.assertEqual(gateway._cool_seconds(_exc("upstream")), 0)
        self.assertEqual(gateway._cool_seconds(_exc("model")), 0)


if __name__ == "__main__":
    unittest.main()
