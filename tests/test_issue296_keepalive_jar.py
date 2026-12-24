"""issue #296 回归：refreshToken 被上游吊销之后的断链，以及保活的新口径。

前三条仍然成立（分类器 / jar 回存 / 探活不换凭证），后两条按参考实现
`workbuddy2api-panel` 重写：

* **保活只刷临期窗口**（`schedule.keepalive_refresh_window`）：排程只碰
  「access token 剩余寿命 <= 窗口」的号，手动「立即保活」永远真刷。原来「每 4 小时
  全池轮换 RT + 中间轮次打余额/资料探针」既把时间形状放大 6 倍，探针还会隐式触发
  一次**不落库**的刷新 —— 那正是 `invalid_grant: refresh token revoked` 的入场券。
* **refresh 本身就是探活**，失败按三态结账：`alive` 清零计数、`dead` 才计数、
  `inconclusive` 只记证据绝不喂计数；RT 死但 AT 还能用时只标 `renew_dead`。
"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager

import pytest

from admin import scheduler as sch


@pytest.fixture()
def db():
    from admin.db import SessionLocal, init_db
    from admin.models import Account, SystemSetting

    init_db()
    session = SessionLocal()
    try:
        session.query(Account).filter(Account.platform == "workbuddy").delete()
        session.query(SystemSetting).filter(
            SystemSetting.key.like("keepalive:%")).delete(synchronize_session=False)
        session.commit()
        yield session
    finally:
        try:
            session.rollback()
        except Exception:
            pass
        session.close()


# ---------------------------------------------------------------------------
# 1. 分类器：refresh 的死法必须落到 session_dead
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    "刷新 token 失败：invalid_grant: refresh token revoked",
    "刷新 token 失败：refresh token revoked",
    "refresh token failed: invalid_grant",
    "refresh token expired: invalid_grant: expired",
    "12153 refresh token failed",
])
def test_refresh_death_is_session_dead(body):
    from admin.routers.proxy import _classify_error

    assert _classify_error(0, body) == "session_dead"


def test_edge_blocked_refresh_is_not_a_death_sentence():
    """APISIX/openresty 把刷新请求一起拦了 —— 这不能证明 RT 死了。

    判死的代价是把这个号从池子里摘出去；而边缘 401 过后可能自己就好，
    误判一次就是白丢一个健康号。
    """
    from admin.routers.proxy import _classify_error

    assert (_classify_error(0, "refresh token failed: 401 Authorization Required openresty")
            == "upstream_auth_anomaly")


def test_network_blip_on_refresh_stays_transport():
    """超时只是抖动：不计失效次数，也不触发重登。"""
    from admin.routers.proxy import _classify_error

    assert _classify_error(0, "刷新 token 网络失败：timeout") == "transport"


# ---------------------------------------------------------------------------
# 2. jar 回存 —— 不回存就永远停在第一次导入那一刻
# ---------------------------------------------------------------------------

class _FakeClient:
    cookies = object()

    def get(self, url, **kw):                      # probe 的 OneID 分支会用到
        class _Resp:
            status_code = 302
            headers = {"location": ""}

        return _Resp()


class _FakeSession:
    def __init__(self):
        self.client = _FakeClient()
        self.plugin_state = "state-1"
        self.kc_url = ""
        self.broker_url = ""
        self.oneid_state = ""
        self.oneid_authorize_url = ""
        self.qimei_hint = ""

    def _headers(self, extra=None, referer=None):
        return dict(extra or {})

    def close(self):
        pass


@pytest.fixture()
def fake_login(monkeypatch):
    """把整条登录链换成假的，只留下「谁在什么时候被调用」的记账。"""
    from admin.platform.workbuddy.core import oneid_jar, relogin as rel, wb_login

    saved: list[tuple[str, object]] = []
    called = {"restage": 0, "credential": 0}

    monkeypatch.setattr(wb_login, "start_login", lambda **_: _FakeSession())
    monkeypatch.setattr(oneid_jar, "inject", lambda cookies: cookies)
    monkeypatch.setattr(oneid_jar, "save",
                        lambda _db, uid, client: saved.append((uid, client)) or 3)

    def fake_restage(sess, _wb_login, result):
        called["restage"] += 1
        result["keycloak_page"] = 200
        result["needs_oneid"] = False

    monkeypatch.setattr(rel, "_restage", fake_restage)
    monkeypatch.setattr(wb_login, "_bind_device_state", lambda sess: None)

    def fake_fetch(_state):
        called["credential"] += 1
        return {"accessToken": "at", "refreshToken": "rt"}

    monkeypatch.setattr(wb_login, "fetch_credential_by_state", fake_fetch)
    monkeypatch.setattr(rel, "apply_credential_to_account",
                        lambda _db, uid, token: {"applied": True, "applied_account": 1})
    return {"saved": saved, "called": called}


def test_relogin_persists_rotated_jar(db, fake_login):
    from admin.platform.workbuddy.core.relogin import relogin

    result = relogin("uid-296", [{"n": "session", "v": "x", "g": "keycloak"}],
                     db=db, apply_credential=True)

    assert result["verdict"] == "L1-OK"
    assert result["applied"] is True
    assert fake_login["saved"], "重登成功后没有回存 jar —— 下一次重登会从旧会话开始"
    assert fake_login["saved"][0][0] == "uid-296"
    assert result.get("jar_saved") == 3


def test_relogin_persists_jar_even_without_credential(db, fake_login, monkeypatch):
    """拿到 code 但没换出凭证时，cookie 已经滚过了，同样要存。"""
    import admin.platform.workbuddy.core.relogin as rel

    def restage_oneid(sess, _wb, result):
        sess.oneid_authorize_url = "https://oneid.example/authorize"
        result["keycloak_page"] = 200
        result["needs_oneid"] = True

    monkeypatch.setattr(rel, "_restage", restage_oneid)
    monkeypatch.setattr(rel, "_finish_without_sms", lambda sess, _wb, _r: None)

    result = rel.relogin("uid-296", [{"n": "session", "v": "x", "g": "keycloak"}], db=db)
    assert result["verdict"] == "NO-ONEID-SESSION"
    assert fake_login["saved"], "失败也不能把已经滚过的 cookie 一起丢掉"


def test_relogin_sends_device_header(db, fake_login, monkeypatch):
    """登录链要带与业务请求同一个设备号。

    不带的话，同一账号「登录时是无设备浏览器、使用时是带 qimei36 的桌面端」，
    这个前后不一致本身就是可判别信号。
    """
    from admin.platform.workbuddy.core import qimei
    from admin.platform.workbuddy.core.relogin import relogin

    monkeypatch.setattr(qimei, "for_account", lambda uid="", phone="": "qimei-296")
    seen: dict = {}
    import admin.platform.workbuddy.core.relogin as rel

    def fake_restage(sess, _wb, result):
        seen["hint"] = sess.qimei_hint
        result["keycloak_page"] = 200
        result["needs_oneid"] = False

    monkeypatch.setattr(rel, "_restage", fake_restage)
    relogin("uid-296", [{"n": "session", "v": "x", "g": "keycloak"}], db=db)
    assert seen["hint"] == "qimei-296"


# ---------------------------------------------------------------------------
# 3. jar 探活：只探链、不换凭证（保留为**手动**诊断能力，不再排进定时任务）
# ---------------------------------------------------------------------------

def test_probe_does_not_exchange_credential(db, fake_login):
    from admin.platform.workbuddy.core.relogin import probe

    result = probe("uid-296", [{"n": "session", "v": "x", "g": "keycloak"}], db=db)
    assert result["verdict"] == "JAR-ALIVE"
    assert result["by"] == "keycloak"
    assert fake_login["called"]["credential"] == 0, "探活不该调用 token 接口"
    assert fake_login["saved"], "探活也要把滚动后的 cookie 回存"


def test_probe_reports_needs_sms_when_oneid_session_gone(db, fake_login, monkeypatch):
    import admin.platform.workbuddy.core.relogin as rel

    def fake_restage(sess, _wb, result):
        sess.oneid_authorize_url = "https://oneid.example/authorize"
        result["keycloak_page"] = 200
        result["needs_oneid"] = True

    monkeypatch.setattr(rel, "_restage", fake_restage)
    result = rel.probe("uid-296", [{"n": "session", "v": "x", "g": "keycloak"}], db=db)
    assert result["verdict"] == "NEEDS-SMS"


def test_probe_chain_error_is_not_a_dead_jar(db, fake_login, monkeypatch):
    """链路出错（网络/页面结构变了）说明不了 jar 的死活，不能写进面板。"""
    import admin.platform.workbuddy.core.relogin as rel

    def boom(sess, _wb, result):
        raise RuntimeError("未取得 Keycloak 授权地址（HTTP 502）")

    monkeypatch.setattr(rel, "_restage", boom)
    result = rel.probe("uid-296", [{"n": "session", "v": "x", "g": "keycloak"}], db=db)
    assert result["verdict"] == "CHAIN-ERR"


# ---------------------------------------------------------------------------
# 4. 重登退避：登录行为本身就是最强信号；且只救**已判死**的号
# ---------------------------------------------------------------------------

def test_run_jar_relogin_only_touches_dead_accounts_and_respects_backoff(db, monkeypatch):
    from admin.models import Account
    from admin.platform.workbuddy.core import oneid_jar
    from admin.platform.workbuddy.core import relogin as rel

    dead = Account(platform="workbuddy", name="13800002960", uid="uid-296",
                   auth_json="{}", status="active", cool_kind="renew_dead")
    healthy = Account(platform="workbuddy", name="13800002966", uid="uid-ok",
                      auth_json="{}", status="active")
    db.add_all([dead, healthy])
    db.commit()

    called = {"relogin": 0}
    monkeypatch.setattr(oneid_jar, "load",
                        lambda _db, _uid: ([{"n": "session", "v": "x", "g": "keycloak"}], 0))
    monkeypatch.setattr(rel, "relogin",
                        lambda *a, **kw: called.__setitem__("relogin", called["relogin"] + 1)
                        or {"applied": False, "verdict": "CHAIN-ERR"})

    sch._jar_relogin_state.clear()
    sch.run_jar_relogin(db, schedule=None)
    sch.run_jar_relogin(db, schedule=None)

    assert called["relogin"] == 1, (
        "6 小时退避失效，或健康号也被拉去跑授权链（健康号探链已删除）")
    sch._jar_relogin_state.clear()


def test_backoff_label_is_not_a_failure():
    label = sch._jar_failure_label({"applied": False, "verdict": "BACKOFF"})
    assert "退避" in label
    assert "CHAIN" not in label


# ---------------------------------------------------------------------------
# 5. 时间摊开：确定性、落窗内、保间距、跨天换位
# ---------------------------------------------------------------------------

def test_spread_offsets_are_deterministic_and_bounded():
    from admin import keepalive_spread as ks

    uids = [f"uid-{i}" for i in range(200)]
    plan = ks.offsets("keepalive_tokens", uids, window_seconds=2700,
                      min_gap_seconds=5, day="2026-12-14")
    again = ks.offsets("keepalive_tokens", uids, window_seconds=2700,
                       min_gap_seconds=5, day="2026-12-14")

    assert plan == again, "同一天内必须确定 —— 否则重启就把错开的位置又打乱了"
    assert len(plan) == len(uids)
    assert all(0 <= off < 2700 for off in plan.values())
    ordered = sorted(plan.values())
    assert all(b - a >= 5 for a, b in zip(ordered, ordered[1:])), "最小间距没守住"


def test_spread_changes_across_days():
    from admin import keepalive_spread as ks

    uids = [f"uid-{i}" for i in range(50)]
    day1 = ks.offsets("keepalive_tokens", uids, window_seconds=2700, day="2026-12-14")
    day2 = ks.offsets("keepalive_tokens", uids, window_seconds=2700, day="2026-12-15")
    assert day1 != day2, "跨天必须换一组偏移，否则就是「每天同一时刻同一批」"


def test_spread_shrinks_gap_for_large_pools():
    """几千个号时，间距要自适应压到窗口容得下。

    否则后面的号全被钳到窗口末尾 —— 摊开退化成「几千个号在同一秒一起打」，
    比不摊开更糟。
    """
    from admin import keepalive_spread as ks

    uids = [f"uid-{i}" for i in range(3000)]
    plan = ks.offsets("keepalive_tokens", uids, window_seconds=1200,
                      min_gap_seconds=30, day="2026-12-14")
    assert len(plan) == len(uids)
    assert max(plan.values()) < 1200
    tail = sum(1 for off in plan.values() if off >= 1195)
    assert tail < 50, f"{tail} 个号被钳到窗口末尾，说明间距没有自适应"


def test_spread_disabled_when_window_is_zero():
    from admin import keepalive_spread as ks

    assert ks.offsets("keepalive_tokens", ["a", "b"], window_seconds=0) == {}


def test_fnv_matches_reference_parameters():
    """FNV-1a 32 位（与参考实现 `fnv.New32a()` 同参数）。"""
    from admin import keepalive_spread as ks

    assert ks.fnv1a32("") == 0x811C9DC5
    assert ks.fnv1a32("abc") == 0x1A47E90B
    assert ks.fnv1a32("uid-1") != ks.fnv1a32("uid-2")
    assert 0 <= ks.fnv1a32("随便什么中文") <= 0xFFFFFFFF


# ---------------------------------------------------------------------------
# 6. 保活新口径：临期窗口 + 三态结账
# ---------------------------------------------------------------------------

def _credential(*, expires_in_days: float = 30.0, rt: str = "rt") -> str:
    return json.dumps({"auth": {
        "accessToken": "at",
        "refreshToken": rt,
        "expiresAt": int(time.time() + expires_in_days * 86400),
    }})


@pytest.fixture()
def keepalive_env(db, monkeypatch):
    from admin import maintenance
    from admin.config import settings

    @contextmanager
    def slot(_account, _db, wait_seconds=30):
        yield None

    monkeypatch.setattr(maintenance, "token_slot", slot)
    monkeypatch.setattr(maintenance, "_reason", lambda _a: None)
    monkeypatch.setattr("admin.upstream_auth_guard.observe", lambda *a, **kw: False)
    # 摊开窗口按分钟睡：单测里必须关掉，否则一个用例要等到天亮。
    monkeypatch.setattr(settings, "KEEPALIVE_SPREAD_MINUTES", 0)
    return db


def _mk_account(db, uid, *, auth_json=None, **kw):
    from admin.models import Account

    acc = Account(platform="workbuddy", name=uid[-11:], uid=uid,
                  auth_json=auth_json or _credential(), status="active", **kw)
    db.add(acc)
    db.commit()
    return acc


def _patch_refresh(monkeypatch, outcome, calls=None):
    from admin.accounts import credential_refresh as cr

    calls = calls if calls is not None else {}

    def fake_refresh(_db, account, *, force=False, within_seconds=0.0, **kw):
        calls["force"] = force
        calls["within_seconds"] = within_seconds
        calls["account_id"] = getattr(account, "id", 0)
        return outcome

    monkeypatch.setattr(cr, "refresh_credentials", fake_refresh)
    return calls


def test_scheduled_keepalive_skips_fresh_token(keepalive_env, monkeypatch):
    """窗口外的号这一轮零上游开销地跳过（不是「探活一次」）。"""
    from admin.accounts import credential_refresh as cr
    from admin.models import Schedule

    db = keepalive_env
    _mk_account(db, "13800002964")
    outcome = cr.RefreshOutcome(verdict=cr.VERDICT_SKIPPED,
                                auth_json=_credential())
    calls = _patch_refresh(monkeypatch, outcome)

    schedule = Schedule(name="保活", task="keepalive_tokens", enabled=1,
                        interval_minutes=240, platform="workbuddy")
    db.add(schedule)
    db.commit()

    result = sch.run_keepalive_tokens(db, schedule=schedule)
    assert calls["force"] is False, "排程不该强制刷新"
    assert calls["within_seconds"] > 0, "必须带临期窗口"
    assert result["alive"] == 1
    outcomes = [row["outcome"] for row in result.get("accounts") or []]
    assert "skipped_fresh" in outcomes


def test_manual_keepalive_always_refreshes(keepalive_env, monkeypatch):
    """面板「立即保活」不被窗口挡住：用户问的是「现在还能不能续」。"""
    from admin.accounts import credential_refresh as cr

    db = keepalive_env
    _mk_account(db, "13800002965")
    outcome = cr.RefreshOutcome(verdict=cr.VERDICT_ALIVE, rotated=True,
                                auth_json=_credential())
    calls = _patch_refresh(monkeypatch, outcome)

    result = sch.run_keepalive_tokens(db, schedule=None)
    assert calls["force"] is True
    assert result["refreshed"] == 1
    outcomes = [row["outcome"] for row in result.get("accounts") or []]
    assert "rotated" in outcomes


def test_renew_dead_keeps_serving_account(keepalive_env, monkeypatch):
    """RT 被吊销但 AT 还能出流量 → 只标 `renew_dead`，不计数、不禁用。"""
    from admin.accounts import credential_refresh as cr

    db = keepalive_env
    acc = _mk_account(db, "13800002963", session_dead_fails=0)
    outcome = cr.RefreshOutcome(
        verdict=cr.VERDICT_DEAD, auth_json=_credential(expires_in_days=20),
        dead_kind="revoked", status=401,
        error="刷新 token 失败：12153:refresh token failed: invalid_grant: refresh token revoked")
    _patch_refresh(monkeypatch, outcome)

    sch.run_keepalive_tokens(db, schedule=None)

    db.expire_all()
    fresh = db.get(type(acc), acc.id)
    assert fresh.status == "active"
    assert fresh.cool_kind == "renew_dead"
    assert fresh.cool_until is None
    assert (fresh.session_dead_fails or 0) == 0, "RT 死但 AT 活不该喂计数"


def test_dead_rt_with_expired_at_counts_toward_disable(keepalive_env, monkeypatch):
    """AT 也已经不能用了 → 连续计数达阈值才禁用。"""
    from admin.accounts import credential_refresh as cr

    db = keepalive_env
    acc = _mk_account(db, "13800002967", session_dead_fails=2,
                      auth_json=_credential(expires_in_days=-1))
    outcome = cr.RefreshOutcome(verdict=cr.VERDICT_DEAD,
                                auth_json=_credential(expires_in_days=-1),
                                dead_kind="invalid_grant", status=401,
                                error="invalid_grant: offline user session not found")
    _patch_refresh(monkeypatch, outcome)

    result = sch.run_keepalive_tokens(db, schedule=None)

    db.expire_all()
    fresh = db.get(type(acc), acc.id)
    assert fresh.status == "disabled"
    assert fresh.cool_kind == "session_dead"
    assert result["disabled"] == 1


def test_inconclusive_never_counts(keepalive_env, monkeypatch):
    """refresh 没有判词（网络 / 5xx / 429 / 边缘拦截）→ 只记证据，绝不喂计数。"""
    from admin.accounts import credential_refresh as cr

    db = keepalive_env
    acc = _mk_account(db, "13800002968", session_dead_fails=1)
    outcome = cr.RefreshOutcome(verdict=cr.VERDICT_INCONCLUSIVE,
                                auth_json=_credential(), dead_kind="gateway401",
                                status=401, error="401 Authorization Required openresty")
    _patch_refresh(monkeypatch, outcome)

    sch.run_keepalive_tokens(db, schedule=None)

    db.expire_all()
    fresh = db.get(type(acc), acc.id)
    assert fresh.status == "active"
    assert (fresh.session_dead_fails or 0) == 1, "inconclusive 被喂了计数"
    assert fresh.cool_kind != "session_dead"


def test_success_clears_session_dead_counter(keepalive_env, monkeypatch):
    """任意成功都是「session 未死」的强证据 → 清零计数（防误杀）。"""
    from admin.accounts import credential_refresh as cr

    db = keepalive_env
    acc = _mk_account(db, "13800002969", session_dead_fails=2)
    outcome = cr.RefreshOutcome(verdict=cr.VERDICT_ALIVE, rotated=True,
                                auth_json=_credential())
    _patch_refresh(monkeypatch, outcome)

    sch.run_keepalive_tokens(db, schedule=None)

    db.expire_all()
    fresh = db.get(type(acc), acc.id)
    assert (fresh.session_dead_fails or 0) == 0
    assert fresh.status == "active"
