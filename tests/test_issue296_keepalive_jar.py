"""issue #296 回归：refreshToken 被上游吊销之后的四条断链。

`jar 保活不可靠 / 401 还是 401` 不是单一 bug，是**四条链一起断了**。
这一组用例把它们逐条钉住（顺序与现场因果一致）：

1. **分类器**：`刷新 token 失败：invalid_grant: refresh token revoked` 以前被
   归成 `transport`（网络抖动）—— 于是 jar 重登、连续计数、禁用整段都进不去，
   号永远 `active`、永远 401。现在必须是 `session_dead`；而**边缘 401**
   （APISIX/openresty 把刷新请求一起拦了）不能据此判死。
2. **jar 回存**：重登成功必须把滚动后的会话 cookie 存回库里，否则下一次重登
   必然 `NO-ONEID-SESSION`，且永远不自愈。
3. **jar 保活**：`probe()` 只探链、不换凭证 —— 让 jar 一直被真实使用，
   并在死掉之前被发现，而不是救火时才发现。
4. **能出流量的号不被 3 振处死**：`sess is None` 时原来 `_access_token_alive`
   恒 False，`renew_dead` 分支实际不可达。

另加两条节奏约束（参考实现 `workbuddy2api-panel` 的同款思路）：
轮换节流（别每 4 小时把全池 RT 转一遍）与账号级时间摊开。
"""
from __future__ import annotations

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
            SystemSetting.key.like("keepalive:rotated:%")).delete(synchronize_session=False)
        session.query(SystemSetting).filter(
            SystemSetting.key.like("keepalive:jar_probe:%")).delete(synchronize_session=False)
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

    monkeypatch.setattr(wb_login, "start_login", lambda: _FakeSession())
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
# 3. jar 保活：只探链、不换凭证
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
# 4. 重登退避：登录行为本身就是最强信号
# ---------------------------------------------------------------------------

def test_try_jar_relogin_respects_backoff(db, monkeypatch):
    from admin.models import Account

    acc = Account(platform="workbuddy", name="13800002960", uid="uid-296",
                  auth_json="{}", status="active", cool_kind="renew_dead")
    db.add(acc)
    db.commit()

    called = {"relogin": 0}
    from admin.platform.workbuddy.core import relogin as rel
    from admin.platform.workbuddy.core import oneid_jar

    monkeypatch.setattr(oneid_jar, "load",
                        lambda _db, _uid: ([{"n": "session", "v": "x", "g": "keycloak"}], 0))
    monkeypatch.setattr(rel, "relogin",
                        lambda *a, **kw: called.__setitem__("relogin", called["relogin"] + 1) or {})

    sch._jar_relogin_state.clear()
    first = sch._try_jar_relogin(db, acc)
    second = sch._try_jar_relogin(db, acc)

    assert called["relogin"] == 1, "6 小时退避失效 —— 每 4 小时一轮会把重登噪声放大到每天 6 次"
    assert second.get("verdict") == "BACKOFF"
    assert first.get("verdict") != "BACKOFF"
    sch._jar_relogin_state.clear()


def test_backoff_label_is_not_a_failure():
    label = sch._jar_failure_label({"applied": False, "verdict": "BACKOFF"})
    assert "退避" in label
    assert "CHAIN" not in label


# ---------------------------------------------------------------------------
# 5. 轮换节流：别每 4 小时把全池 RT 转一遍
# ---------------------------------------------------------------------------

def test_rotation_is_throttled(db):
    from admin.models import Account

    acc = Account(platform="workbuddy", name="13800002961", uid="uid-rot",
                  auth_json="{}", status="active")
    db.add(acc)
    db.commit()

    assert sch._rotation_due(db, acc) is True, "从没轮换过的号必须先刷一次"
    sch._mark_rotation(db, acc)
    assert sch._rotation_due(db, acc) is False, "刚轮换过就不该再动 refreshToken"
    # 手动保活不受节流影响：用户点按钮问的是「现在还能不能续」
    assert sch._rotation_due(db, acc, force=True) is True
    # 时间推演：过了窗口就到期
    assert sch._rotation_due(db, acc, now=time.time() + 13 * 3600) is True


def test_rotation_throttle_can_be_disabled(db, monkeypatch):
    from admin.config import settings
    from admin.models import Account

    acc = Account(platform="workbuddy", name="13800002962", uid="uid-rot2",
                  auth_json="{}", status="active")
    db.add(acc)
    db.commit()

    sch._mark_rotation(db, acc)
    monkeypatch.setattr(settings, "KEEPALIVE_ROTATE_MIN_HOURS", 0)
    assert sch._rotation_due(db, acc) is True, "0 = 关闭节流，回到每轮都轮换"


# ---------------------------------------------------------------------------
# 6. 时间摊开：确定性、落窗内、保间距、跨天换位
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
    # 落在窗口末尾（最后 5 秒）的号必须是极少数，而不是绝大多数
    tail = sum(1 for off in plan.values() if off >= 1195)
    assert tail < 50, f"{tail} 个号被钳到窗口末尾，说明间距没有自适应"


def test_spread_disabled_when_window_is_zero():
    from admin import keepalive_spread as ks

    assert ks.offsets("keepalive_tokens", ["a", "b"], window_seconds=0) == {}


def test_fnv_matches_reference_parameters():
    """FNV-1a 32 位（与参考实现 `fnv.New32a()` 同参数）。

    不是逐位对拍，而是钉住三条性质：确定性、非负 32 位、对小输入敏感。
    """
    from admin import keepalive_spread as ks

    assert ks.fnv1a32("") == 0x811C9DC5
    assert ks.fnv1a32("abc") == 0x1A47E90B
    assert ks.fnv1a32("uid-1") != ks.fnv1a32("uid-2")
    assert 0 <= ks.fnv1a32("随便什么中文") <= 0xFFFFFFFF


# ---------------------------------------------------------------------------
# 7. 能出流量的号不能被 3 振处死（`renew_dead` 实际可达）
# ---------------------------------------------------------------------------

class _Sess:
    def __init__(self, *a, **kw):
        self.closed = False
        self.cm = type("CM", (), {"_refresh": lambda self: None})()

    def updated_json(self):
        return '{"auth": {"accessToken": "at", "refreshToken": "rt"}}'

    def fetch_balance(self):
        return {}

    def fetch_account_profile(self):
        return {}

    def close(self):
        self.closed = True


@pytest.fixture()
def keepalive_env(db, monkeypatch):
    from admin import maintenance
    from admin.config import settings

    @contextmanager
    def slot(_account, _db, wait_seconds=30):
        yield None

    monkeypatch.setattr(maintenance, "token_slot", slot)
    monkeypatch.setattr(maintenance, "_reason", lambda _a: None)
    monkeypatch.setattr("admin.backend.AccountSession", lambda raw: _Sess())
    monkeypatch.setattr("admin.upstream_auth_guard.observe", lambda *a, **kw: False)
    # 摊开窗口按分钟睡：单测里必须关掉，否则一个用例要等到天亮。
    # 摊开算法本身在 `test_spread_*` 里单独覆盖。
    monkeypatch.setattr(settings, "KEEPALIVE_SPREAD_MINUTES", 0)
    return db


def _mk_account(db, uid, **kw):
    from admin.models import Account

    acc = Account(platform="workbuddy", name=uid[-11:], uid=uid,
                  auth_json='{"auth": {"accessToken": "at", "refreshToken": "rt"}}',
                  status="active", **kw)
    db.add(acc)
    db.commit()
    return acc


def test_renew_dead_keeps_serving_account(keepalive_env, monkeypatch):
    """refresh 死了但 AT 还能出流量 → 标 `renew_dead`，不摘出池子、不 3 振禁用。

    原实现里 `sess` 在异常路径恒为 None，`_access_token_alive(None)` 恒 False，
    于是这段「保留还能出流量的号」的分支**从来没执行过**。
    """
    db = keepalive_env
    acc = _mk_account(db, "13800002963", session_dead_fails=2)

    def boom(_db, _account, _factory):
        raise RuntimeError("刷新 token 失败：invalid_grant: refresh token revoked")

    monkeypatch.setattr(sch, "_refresh_under_account_lock", boom)
    monkeypatch.setattr(sch, "_try_jar_relogin",
                        lambda _db, _a: {"applied": False, "verdict": "NO-JAR"})
    monkeypatch.setattr(sch, "_access_token_alive", lambda _sess: True)

    sch.run_keepalive_tokens(db, schedule=None)

    db.expire_all()
    fresh = db.get(type(acc), acc.id)
    assert fresh.status == "active"
    assert fresh.cool_kind == "renew_dead"
    assert fresh.cool_until is None
    assert fresh.session_dead_fails == 2, (
        "保活清零了对话侧攒下的 401 计数 —— 号会长期留在池子里稳定出 401")


def test_keepalive_rotates_only_when_due(keepalive_env, monkeypatch):
    """轮换节流生效时，这一轮只探活、不动 refreshToken。"""
    from admin.models import Schedule

    db = keepalive_env
    acc = _mk_account(db, "13800002964")
    calls = {"refresh": 0, "probe": 0}

    def fake_refresh(_db, _account, _factory):
        calls["refresh"] += 1
        return _Sess(), False

    monkeypatch.setattr(sch, "_refresh_under_account_lock", fake_refresh)
    monkeypatch.setattr(sch, "_trusted_token_probe",
                        lambda _sess: calls.__setitem__("probe", calls["probe"] + 1))

    schedule = Schedule(name="保活", task="keepalive_tokens", enabled=1,
                        interval_minutes=240, platform="workbuddy")
    db.add(schedule)
    db.commit()

    result = sch.run_keepalive_tokens(db, schedule=schedule)
    assert calls["refresh"] == 1, "第一轮没有轮换记录，必须先刷一次"
    assert result["alive"] == 1

    # 第二轮：刚刷过，同一时间窗口内不该再轮换
    calls["refresh"] = 0
    result = sch.run_keepalive_tokens(db, schedule=schedule)
    assert calls["refresh"] == 0, "每 4 小时轮换一次 RT 的老行为又回来了"
    assert calls["probe"] >= 1, "节流不等于不碰上游：必须仍然探活"
    outcomes = [row["outcome"] for row in result.get("accounts") or []]
    assert "probe_only" in outcomes


def test_keepalive_manual_run_always_rotates(keepalive_env, monkeypatch):
    """面板「立即保活」不被节流挡住：用户问的是「现在还能不能续」。"""
    db = keepalive_env
    acc = _mk_account(db, "13800002965")
    sch._mark_rotation(db, acc)
    calls = {"refresh": 0}

    def fake_refresh(_db, _account, _factory):
        calls["refresh"] += 1
        return _Sess(), True

    monkeypatch.setattr(sch, "_refresh_under_account_lock", fake_refresh)
    monkeypatch.setattr(sch, "_trusted_token_probe", lambda _sess: None)

    sch.run_keepalive_tokens(db, schedule=None)
    assert calls["refresh"] == 1
