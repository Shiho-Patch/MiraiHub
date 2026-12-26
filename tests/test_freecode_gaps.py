"""FreeCode 五个 GUI 缺口的回归测试（2026-12-26）。

对应现场问题：

    1. 控制台「添加账号」里没有 FreeCode 的授权登录 → auth_flows 声明缺失；
    2. 公开注册页没有 FreeCode → public_auth 适配器缺失；
    3. 账号详情抽屉「加载积分明细失败：账号凭证缺少 auth」→ 默认平台协议串了；
    4. 列表里剩余/总额恒 0 → 槽位没写回统一列；
    5. 设备号一栏是「—」→ 没有 freecode/device.py。
"""
from __future__ import annotations

import base64
import json
import types

import pytest


class _Holder:
    def __init__(self, key, value=""):
        self.key = key
        self.value = value


class _FakeDB:
    """够 SystemSetting 用的最小 db：get/add/commit。"""

    def __init__(self):
        self.rows: dict[str, _Holder] = {}
        self.commits = 0

    def get(self, model, key):
        return self.rows.get(str(key))

    def add(self, row):
        self.rows[str(row.key)] = row

    def commit(self):
        self.commits += 1


@pytest.fixture(autouse=True)
def _platforms():
    from admin.platform import loader

    loader.load_platforms()


def _b64(obj: dict) -> str:
    raw = json.dumps(obj, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# ---------------------------------------------------------------------------
# 1. 添加账号：授权登录
# ---------------------------------------------------------------------------
class TestAddAccountFlow:
    def test_freecode_declares_authorize(self):
        from admin.platform import auth_flows, registry

        spec = registry.get("freecode")
        assert spec is not None
        keys = auth_flows.method_keys(auth_flows.describe(spec))
        assert "authorize" in keys
        flow = auth_flows.describe(spec)
        # 前端 pollBrowserAuth 只发 GET，声明成 POST 会永远等不到结果。
        assert flow["poll"]["path"] == "/api/freecode/device-login/status"

    def test_declared_action_includes_invite(self):
        from admin.platform import registry

        actions = registry.get("freecode").extra.get("actions") or []
        assert "invite" in actions


# ---------------------------------------------------------------------------
# 2. 公开注册页：适配器
# ---------------------------------------------------------------------------
class TestPublicAdapter:
    def test_adapter_registered(self):
        from admin.access import public_auth as pa

        adapters = pa._load_adapters()
        assert "freecode" in adapters
        assert adapters["freecode"].spec.get("platform") == "freecode"
        assert "auth_url" in (adapters["freecode"].spec.get("modes") or [])
        assert pa.DEFAULT_PLATFORM_FLAGS.get("freecode") is False

    def test_public_begin_respects_flag(self, monkeypatch):
        from admin.access import public_auth as pa

        class _Req:
            base_url = "http://127.0.0.1:8790/"

        class _Ad:
            spec = {"platform": "freecode", "modes": ["auth_url"]}
            begin = staticmethod(lambda *a, **k: {"session": "s"})

        allowed = {"value": False}
        monkeypatch.setattr(pa, "_client_ip", lambda req: "1.2.3.4")
        monkeypatch.setattr(pa, "_rate_hit", lambda bucket, ip: True)
        monkeypatch.setattr(pa, "_adapter_of", lambda platform: _Ad())
        monkeypatch.setattr(pa, "_platform_allowed",
                            lambda db, platform: allowed["value"])

        with pytest.raises(pa.HTTPException) as err:
            pa.open_begin("freecode", pa.BeginIn(mode="auth_url"),
                          _Req(), db=None)
        assert err.value.status_code == 404

        allowed["value"] = True
        out = pa.open_begin("freecode", pa.BeginIn(mode="auth_url"),
                            _Req(), db=None)
        assert out["ok"] is True and out["session"] == "s"

    def test_poll_maps_pending_and_done(self, monkeypatch):
        from admin.platform.freecode import public_auth as fc_pa
        from admin.platform.freecode.services import accounts as fa

        monkeypatch.setattr(fa, "poll_device_login",
                            lambda db, code: {"ok": False, "pending": True,
                                              "reason": "authorization_pending"})
        assert fc_pa.poll("sid", None, {"data": {"device_code": "dc"}}) == {
            "status": "pending"}

        class _Query:
            def filter(self, *a, **k):
                return self

            def first(self):
                return types.SimpleNamespace(name="FreeCode（本机）")

        class _DB:
            def query(self, *a, **k):
                return _Query()

        monkeypatch.setattr(fa, "poll_device_login",
                            lambda db, code: {"ok": True, "account_id": 3,
                                              "created": False})
        out = fc_pa.poll("sid", _DB(), {"data": {"device_code": "dc"}})
        assert out["status"] == "done"
        # _mask 是 s[:2] + "***" + s[-2:]，中间一定有 ***。
        assert "***" in out["account"]["name"]


# ---------------------------------------------------------------------------
# 3. 邀请码 / 邀请链接
# ---------------------------------------------------------------------------
class TestInvite:
    def test_roundtrip(self):
        from admin.platform.freecode.services import invite as inv

        db = _FakeDB()
        saved = inv.save("FC-2026", "https://freecode.sh/activate", db)
        assert saved == {"invite_code": "FC-2026",
                         "invite_url": "https://freecode.sh/activate",
                         "enabled": True}
        assert inv.current(db)["invite_code"] == "FC-2026"

    def test_accepts_site_relative_link(self):
        from admin.platform.freecode.services import invite as inv

        assert inv.normalize_link("/join?invite=FC-2026") == "/join?invite=FC-2026"

    @pytest.mark.parametrize("bad", ["https://user:pw@x.sh/a", "http://x.sh/a", "ftp://x"])
    def test_rejects_bad_link(self, bad):
        from admin.platform.freecode.services import invite as inv

        with pytest.raises(ValueError):
            inv.normalize_link(bad)

    def test_rejects_bad_code(self):
        from admin.platform.freecode.services import invite as inv

        with pytest.raises(ValueError):
            inv.normalize_code("有 空格")


# ---------------------------------------------------------------------------
# 4. 设备号
# ---------------------------------------------------------------------------
class TestDeviceRow:
    def _account(self, data: dict):
        return types.SimpleNamespace(id=7, platform="freecode", uid="fc:x",
                                     auth_json=json.dumps(data))

    def test_shows_machine_identity(self):
        from admin.platform.freecode import device as fc_device

        acc = self._account({"installation_id": "h1_abc",
                             "identity": _b64({"v": 1, "f": "fp", "q": "strong"})})
        row = fc_device.describe_one(acc)
        assert row["device_id"] == "h1_abc"
        assert "机器身份" in row["device_source"]
        assert "strong" in row["device_source"]

    def test_empty_without_credentials(self):
        from admin.device_identity import EMPTY
        from admin.platform.freecode import device as fc_device

        assert fc_device.describe_one(self._account({})) == dict(EMPTY)


# ---------------------------------------------------------------------------
# 5. 积分明细 / 统一列额度
# ---------------------------------------------------------------------------
class TestCredits:
    def _account(self):
        return types.SimpleNamespace(
            id=3, name="FreeCode（本机）", platform="freecode", domain="",
            balance_total=2, balance_remain=1, credits_synced_at=None,
            auth_json=json.dumps({"slots": {"limit": 2, "active": 1},
                                  "slots_at": 1798214671.69}))

    def test_platform_credit_details_uses_slots(self, monkeypatch):
        from admin.platform.freecode import platform_gateway as pg

        account = self._account()
        monkeypatch.setattr(pg, "account_of", lambda db, acc_id: account)
        monkeypatch.setattr(pg.fa, "load",
                            lambda acc: json.loads(acc.auth_json))
        out = pg.FreecodeAccountOps().credit_details(None, 3)
        credits = out["credits"]
        assert credits["total_capacity"] == 2
        assert credits["total_remaining"] == 1
        assert credits["resources"][0]["packageCode"] == "slots"
        assert out["source"] == "platform"

    def test_admin_route_dispatches_to_platform(self, monkeypatch):
        """非默认平台绝不能落到 WorkBuddy 的 AccountSession。"""
        from admin.platform import registry
        from admin.routers import accounts as admin_accounts

        account = self._account()
        payload = {"id": 3, "credits": {"ok": True}, "source": "platform"}

        class _Ops:
            def credit_details(self, db, acc_id):
                return payload

        class _Gateway:
            def account_ops(self):
                return _Ops()

        monkeypatch.setattr(registry, "spec_of_account",
                            lambda acc: types.SimpleNamespace(storage=lambda: "freecode"))
        monkeypatch.setattr(registry, "load_platform_gateway",
                            lambda spec, realm: _Gateway())
        assert admin_accounts._platform_credit_details(None, account) is payload

    def test_slots_write_back_to_columns(self):
        from admin.platform.freecode import platform_gateway as pg

        account = types.SimpleNamespace(balance_total=0, balance_remain=0)
        pg._apply_slots(account, {"limit": 2, "active": 1})
        assert (account.balance_total, account.balance_remain) == (2, 1)
        # 上游只给 remaining 时不许编 limit
        untouched = types.SimpleNamespace(balance_total=5, balance_remain=5)
        pg._apply_slots(untouched, {"remaining": 1})
        assert (untouched.balance_total, untouched.balance_remain) == (5, 5)
