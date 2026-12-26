# -*- coding: utf-8 -*-
"""FreeCode 第三轮缺口：去重 / 扫描条目 / 额度百分比 / 附加字段。"""
import json
import time
import types

import pytest

from admin.models import Account
from admin.platform.freecode import platform_gateway as pg
from admin.platform.freecode import public_auth as fc_public
from admin.platform.freecode.core import client, endpoints
from admin.platform.freecode.services import accounts as fa
from admin.platform.freecode.services import invite as invite_service


class _DB:
    """够用就行：query/delete/commit/rollback/add。"""

    def __init__(self, rows):
        self.rows = list(rows)
        self.added = []
        self.deleted = []

    def query(self, _model):
        rows = self.rows

        class _Q:
            def filter(self, *conds, **kw):
                return self

            def order_by(self, *a, **kw):
                return self

            def first(self):
                return rows[0] if rows else None

            def all(self):
                return list(rows)

        return _Q()

    def add(self, obj):
        self.added.append(obj)

    def delete(self, obj):
        self.deleted.append(obj)
        if obj in self.rows:
            self.rows.remove(obj)

    def commit(self):
        pass

    def rollback(self):
        pass

    def refresh(self, obj):
        pass


def _account(uid="fc:old", aid=1, name="FreeCode"):
    return Account(id=aid, platform="freecode", name=name, uid=uid, status="active",
                   auth_json=json.dumps({"refresh_token": "fc_rt_x", "access_token": "tok",
                                         "dpop_jwk": {"kty": "EC"}, "installation_id": "h1_x"}),
                   balance_total=2, balance_remain=2)


class TestDedupe:
    def test_profile_uid(self):
        assert fa.profile_uid({"id": "abc"}) == "fc:abc"
        assert fa.profile_uid({}) == ""

    def test_adopt_merges_same_profile(self, monkeypatch):
        old = _account("fc:bee", aid=1)
        new = _account("fc:old", aid=2)
        db = _DB([old, new])
        monkeypatch.setattr(client, "account_profile",
                            lambda *a, **k: {"id": "bee"})
        survivor = fa.adopt_profile(db, new)
        assert survivor is old
        assert new in db.deleted
        assert db.rows == [old]

    def test_adopt_switches_uid(self, monkeypatch):
        acc = _account("fc:old", aid=3)
        db = _DB([])
        monkeypatch.setattr(client, "account_profile",
                            lambda *a, **k: {"id": "newid"})
        assert fa.adopt_profile(db, acc) is acc
        assert acc.uid == "fc:newid"

    def test_unavailable_profile_keeps_uid(self, monkeypatch):
        acc = _account("fc:old", aid=4)
        db = _DB([acc])
        monkeypatch.setattr(client, "account_profile", lambda *a, **k: {})
        assert fa.adopt_profile(db, acc) is acc
        assert acc.uid == "fc:old"


class TestScan:
    def test_scan_lists_local_account(self, monkeypatch):
        monkeypatch.setattr(fa, "read_local_session",
                            lambda: {"refresh_token": "fc_rt_local", "identity": "idn"})
        monkeypatch.setattr(fa, "installation_id_of", lambda: "h1_test")
        monkeypatch.setattr(fa, "expires_at_of", lambda data: 1893456000.0)
        monkeypatch.setattr(pg.paths, "existing_dirs", lambda: ["C:/x"])
        monkeypatch.setattr(pg.paths, "session_file", lambda: "C:/x/session.json")
        out = pg.FreecodeAccountOps().scan()
        assert out["logged_in"] is True
        assert len(out["items"]) == 1
        assert out["items"][0]["uid"].startswith("fc:")
        assert "发现 1 个" in out["summary"]

    def test_scan_without_login_has_empty_items(self, monkeypatch):
        monkeypatch.setattr(fa, "read_local_session", lambda: None)
        monkeypatch.setattr(fa, "installation_id_of", lambda: "h1_test")
        monkeypatch.setattr(pg.paths, "existing_dirs", lambda: [])
        monkeypatch.setattr(pg.paths, "session_file", lambda: "C:/x/session.json")
        out = pg.FreecodeAccountOps().scan()
        assert out["items"] == []
        assert out["logged_in"] is False


class TestQuotaPercent:
    def test_credit_details_reports_percent(self, monkeypatch):
        acc = _account(aid=9)
        acc.auth_json = json.dumps({
            "usage": {"today": {"usedRatio": 0.5, "resetsAt": "2026-12-26T16:00:24.694Z"}},
            "usage_at": 1700000000.0,
            "slots": {"limit": 2, "active": 1}, "slots_at": 1700000000.0,
        })
        monkeypatch.setattr(pg, "account_of", lambda db, aid: acc)
        out = pg.FreecodeAccountOps().credit_details(_DB([acc]), 9)
        assert out["credits"]["unit"] == "percent"
        assert out["credits"]["unit_label"] == "额度"
        assert out["credits"]["percent"] == 50.0
        assert out["packages"][0]["packageCode"] == "daily"
        assert out["packages"][0]["unit"] == "%"
        assert out["packages"][0]["pct"] == 50.0
        assert out["packages"][1]["packageCode"] == "slots"


class TestInviteExtras:
    def test_account_extras_does_not_show_platform_invite(self, monkeypatch):
        monkeypatch.setattr(pg.invite_service, "current",
                            lambda db: {"invite_code": "CODE1", "invite_url": "https://x/ref-CODE1"})
        gw = pg.FreecodeGateway()
        acc = _account(aid=11)
        item = gw.account_extras(_DB([]), [acc])[11]
        assert "invite_code" not in item
        assert "invite_url" not in item
        assert item["invite_source"] == ""
        assert item["invite_platform_code"] == "CODE1"
        assert item["invite_editable"] is True

    def test_account_extras_account_override_wins(self, monkeypatch):
        monkeypatch.setattr(pg.invite_service, "current",
                            lambda db: {"invite_code": "CODE1", "invite_url": "https://x/ref-CODE1"})
        acc = _account(aid=15)
        data = json.loads(acc.auth_json)
        data["invite_code"] = "OWN2"
        data["invite_url"] = "https://x/ref-OWN2"
        acc.auth_json = json.dumps(data)
        item = pg.FreecodeGateway().account_extras(_DB([]), [acc])[15]
        assert item["invite_code"] == "OWN2"
        assert item["invite_source"] == "account"
        assert item["invite_override_code"] == "OWN2"
        assert item["invite_platform_code"] == "CODE1"

    def test_account_extras_unset_still_editable(self, monkeypatch):
        monkeypatch.setattr(pg.invite_service, "current", lambda db: {})
        item = pg.FreecodeGateway().account_extras(_DB([]), [_account(aid=12)])[12]
        assert item["invite_editable"] is True
        assert item["invite_source"] == ""
        assert "invite_code" not in item

    def test_save_account_invite_then_clear(self):
        acc = _account(aid=16)
        db = _DB([acc])
        saved = invite_service.save_account(db, acc, "OWN3", "https://x/ref-OWN3")
        assert saved == {"invite_code": "OWN3", "invite_url": "https://x/ref-OWN3",
                         "enabled": True}
        assert json.loads(acc.auth_json)["invite_code"] == "OWN3"
        cleared = invite_service.save_account(db, acc, "", "")
        assert cleared["enabled"] is False
        assert json.loads(acc.auth_json)["invite_code"] == ""

    def test_save_account_invite_rejects_bad_code(self):
        with pytest.raises(ValueError):
            invite_service.save_account(_DB([]), _account(aid=17), "bad code!", "")


class TestPlanPromotion:
    def test_credit_details_includes_promotion(self, monkeypatch):
        acc = _account(aid=13)
        acc.auth_json = json.dumps({
            "usage": {"today": {"usedRatio": 0.1, "resetsAt": "2026-12-26T16:00:24.694Z"}},
            "usage_at": 1700000000.0,
            "promotion": {"label": "Premium Week", "usedRatio": 0.25,
                          "resetsAt": "2026-12-28T00:00:00.000Z", "available": True},
        })
        monkeypatch.setattr(pg, "account_of", lambda db, aid: acc)
        out = pg.FreecodeAccountOps().credit_details(_DB([acc]), 13)
        codes = [p["packageCode"] for p in out["packages"]]
        assert codes == ["daily", "promotion"]
        promo = out["packages"][1]
        assert promo["name"] == "Premium Week"
        assert promo["remain"] == 75.0
        assert promo["unit"] == "%"

    def test_account_extras_reads_profile(self, monkeypatch):
        monkeypatch.setattr(pg.invite_service, "current", lambda db: {})
        acc = _account(aid=14)
        acc.auth_json = json.dumps({
            "refresh_token": "fc_rt_x",
            "profile": {"tier": "free", "email": "a@b.c",
                        "expiresAt": "2026-12-25T19:27:05.000Z"},
            "usage": {"today": {"usedRatio": 0.001, "resetsAt": "2026-12-26T16:00:24.694Z"}},
        })
        item = pg.FreecodeGateway().account_extras(_DB([]), [acc])[14]
        assert item["plan"] == "free"
        assert item["email"] == "a@b.c"
        assert item["quota_percent"] == 99.9

    def test_promotion_without_ratio_is_ignored(self):
        assert pg._promotion_of({"promotion": {"label": "x"}}) is None


class TestLiveModels:
    def test_live_models_uses_upstream(self, monkeypatch):
        acc = _account(aid=21)
        monkeypatch.setattr(pg, "accounts_for", lambda db: [acc])
        monkeypatch.setattr(fa, "ensure_token", lambda db, a, force=False: {
            "access_token": "tok", "dpop_jwk": {"kty": "EC"}})
        monkeypatch.setattr(client, "funded_models",
                            lambda *a, **k: {"models": [{"id": "free", "label": "Live Label"}]})
        pg._LIVE_MODELS.update({"at": 0.0, "items": []})
        items = pg.live_models(_DB([acc]), force=True)
        assert items[0]["id"] == "free"
        assert items[0]["name"] == "Live Label"


class TestReferralIntake:
    def test_referral_code_accepts_code_and_official_links(self):
        code = "TESTREF12345"
        assert invite_service.referral_code({"invite_code": code}) == code
        assert invite_service.referral_code(
            {"invite_url": "https://freecode.sh/?ref=" + code}) == code
        assert invite_service.referral_code(
            {"invite_url": "https://freecode.sh/ref-" + code}) == code
        assert invite_service.referral_code({"invite_code": "short"}) == ""
        assert invite_service.referral_code({}) == ""

    def test_device_login_appends_ref(self, monkeypatch):
        monkeypatch.setattr(fa, "installation_id_of", lambda: "h1_test")
        monkeypatch.setattr(fa, "_new_identity", lambda installation_id: "identity")
        monkeypatch.setattr(fa.protocol, "new_private_jwk", lambda: {"kty": "EC"})
        monkeypatch.setattr(fa.client, "device_code", lambda **kw: {
            "device_code": "dc-ref-test",
            "user_code": "ABCD1234",
            "verification_uri": "https://freecode.sh/activate?x=1",
            "expires_in": 600,
            "interval": 5,
        })
        fa._PENDING.pop("dc-ref-test", None)
        out = fa.start_device_login({"invite_code": "TESTREF12345"})
        assert out["verification_uri"] == (
            "https://freecode.sh/activate?x=1&ref=TESTREF12345")
        fa._PENDING.pop("dc-ref-test", None)

    def test_device_login_ignores_invalid_ref(self, monkeypatch):
        monkeypatch.setattr(fa, "installation_id_of", lambda: "h1_test")
        monkeypatch.setattr(fa, "_new_identity", lambda installation_id: "identity")
        monkeypatch.setattr(fa.protocol, "new_private_jwk", lambda: {"kty": "EC"})
        monkeypatch.setattr(fa.client, "device_code", lambda **kw: {
            "device_code": "dc-noref-test",
            "user_code": "ABCD1234",
            "verification_uri": "https://freecode.sh/activate",
            "expires_in": 600,
            "interval": 5,
        })
        fa._PENDING.pop("dc-noref-test", None)
        out = fa.start_device_login({"invite_code": "short"})
        assert out["verification_uri"] == "https://freecode.sh/activate"
        fa._PENDING.pop("dc-noref-test", None)

    def test_public_begin_uses_platform_ref(self, monkeypatch):
        import admin.access.public_auth as access_public

        seen = {}

        def fake_start(invite):
            seen.update(invite or {})
            return {
                "device_code": "dc-public-test",
                "user_code": "ABCD1234",
                "verification_uri": "https://freecode.sh/activate?ref="
                                    + str((invite or {}).get("invite_code") or ""),
                "expires_in": 600,
                "interval": 5,
            }

        monkeypatch.setattr(fc_public.fa, "start_device_login", fake_start)
        monkeypatch.setattr(fc_public.invite_service, "current",
                            lambda db: {"invite_code": "TESTREF12345",
                                        "invite_url": "", "enabled": True})
        monkeypatch.setattr(access_public, "register_session", lambda *a, **kw: "sid-test")
        out = fc_public.begin("device", object(), "1.2.3.4")
        assert seen["invite_code"] == "TESTREF12345"
        assert out["auth_url"] == (
            "https://freecode.sh/activate?ref=TESTREF12345")
        assert out["session"] == "sid-test"

