"""批量导入探活节奏的回归测试（2026-12-26）。

## 锁的是什么

`_prefetch_probes` 会在 `import` 时对每条记录打**两次**上游（目录 + 积分）。
原实现 16 路并发、毫无间隔，500 条上限意味着不到十秒就能打出上千次请求 ——
2026-12-26 实测这会直接把出口 IP 打进上游 429，而且**影响所有账号的后续
真实对话**（不是「某一个号被限」）。用户看到的是「导入成功了但马上不能用」。

三条约束：
  1. 某个请求撞到 `rate` 后，其余请求必须减速（而不是继续满速打）；
  2. 限流不能把账号判成失效 / 禁用（它是账号无关的）；
  3. 限流结果要在 `import_many` 的 notes 里说出来，而不是静默吞掉。
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault(
    "ADMIN_DATABASE_URL",
    "sqlite:///" + str(Path(os.environ.get("TEMP", "/tmp"))
                       / "raccoon_prefetch_test.db"),
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin.platform.raccoon.core import client  # noqa: E402
from admin.platform.raccoon.services import accounts as raccoon_accounts  # noqa: E402


class _FakeAccount:
    def __init__(self, aid: int, token: str):
        self.id = aid
        self.auth_json = '{"realm":"cn","token":"%s"}' % token
        self.domain = "cn"
        self.status = "active"
        self.name = "acc%d" % aid
        self.last_sync_at = None
        self.credits_synced_at = None
        self.last_err_msg = ""
        self.last_err_at = None
        self.balance_remain = 0
        self.balance_total = 0
        self.credits_expiring_soon = 0
        self.credits_snapshot = "{}"


class PrefetchThrottleTests(unittest.TestCase):
    def test_default_workers_is_lowered(self):
        """并发必须从 16 降到 8 以下 —— 否则 500 条导入会把出口打进限流。"""
        import inspect

        sig = inspect.signature(raccoon_accounts._prefetch_probes)
        self.assertLessEqual(sig.parameters["workers"].default, 8)

    def test_rate_error_marks_throttled_not_disabled(self):
        """撞到 429 的账号要标 throttled，绝不能变成失效/禁用语义。"""
        accounts = [_FakeAccount(1, "tok" * 10)]

        def boom(*_a, **_kw):
            raise client.UpstreamError("raccoon#1 上游错误（HTTP 429）",
                                       status=429, kind="rate")

        with mock.patch.object(raccoon_accounts.client, "fetch_models", boom):
            out = raccoon_accounts._prefetch_probes(accounts)
        self.assertEqual(out[1]["kind"], "throttled")
        # throttled 不是 partial / other / refresh —— 后面 import_many
        # 会据此保留账号原状
        self.assertNotIn(out[1]["kind"], ("refresh", "other", "partial"))

    def test_rate_error_on_points_also_throttled(self):
        accounts = [_FakeAccount(2, "tok" * 10)]

        def ok_models(*_a, **_kw):
            return [{"name": "m1"}]

        def boom_points(*_a, **_kw):
            raise client.UpstreamError("raccoon#2 上游错误（HTTP 429）",
                                       status=429, kind="rate")

        with mock.patch.object(raccoon_accounts.client, "fetch_models", ok_models):
            with mock.patch.object(raccoon_accounts.client, "fetch_points",
                                   boom_points):
                out = raccoon_accounts._prefetch_probes(accounts)
        self.assertEqual(out[2]["kind"], "throttled")

    def test_after_throttle_every_worker_sleeps(self):
        """一旦被限流，后续 worker 必须加间隔（用 sleep 调用次数验证）。"""
        accounts = [_FakeAccount(i, "tok" * 10) for i in range(1, 5)]
        state = {"n": 0}

        def sometimes_rate(*_a, **kw):
            state["n"] += 1
            if state["n"] == 1:
                raise client.UpstreamError("HTTP 429", status=429, kind="rate")
            return [{"name": "m1"}]

        slept = {"count": 0, "total": 0.0}

        def fake_sleep(seconds):
            slept["count"] += 1
            slept["total"] += float(seconds)

        with mock.patch.object(raccoon_accounts.client, "fetch_models",
                               sometimes_rate):
            with mock.patch.object(raccoon_accounts.client, "fetch_points",
                                   lambda *a, **k: {"available": 1}):
                with mock.patch.object(raccoon_accounts.time, "sleep", fake_sleep):
                    raccoon_accounts._prefetch_probes(accounts, workers=1)

        self.assertGreater(slept["count"], 0,
                           "撞到限流后必须减速，不能继续满速打")

    def test_auth_error_still_goes_to_refresh_path(self):
        """回归：auth 仍走 refresh（不能被限流逻辑盖掉）。"""
        accounts = [_FakeAccount(3, "tok" * 10)]

        def auth_fail(*_a, **_kw):
            raise client.UpstreamError("HTTP 403", status=403, kind="auth")

        with mock.patch.object(raccoon_accounts.client, "fetch_models", auth_fail):
            out = raccoon_accounts._prefetch_probes(accounts)
        self.assertEqual(out[3]["kind"], "refresh")


if __name__ == "__main__":
    unittest.main()
