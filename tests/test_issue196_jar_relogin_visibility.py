"""issue #196：jar 续期 / 自动重登链路的缺口与可观测性。

这一组用例锁住四个**已经修掉**的行为，防止它们回退：

1. `jar_relogin` 有默认排期（此前 runner 注册了但 `schedules` 里恒无此行）；
2. jar 失败原因能区分「太久没更新」与「已被上游撤销」；
3. `jar_note` 会落进逐号结论，不再是算出来就丢的局部变量；
4. 保活逐号轨迹有有界历史，能回答「连续几轮到底发生了什么」。

第 5 条（余额探测不覆盖认证证据）单独测，因为它的入口在
`run_refresh_balances` 的 worker 闭包里。
"""
from __future__ import annotations

import json
import time

import pytest

from admin import scheduler as sch


# ---------------------------------------------------------------------------
# 1. 默认排期
# ---------------------------------------------------------------------------

@pytest.fixture()
def db():
    from admin.db import SessionLocal, init_db

    init_db()
    session = SessionLocal()
    try:
        yield session
    finally:
        try:
            session.rollback()
        except Exception:
            pass
        session.close()


def _jar_rows(session):
    from admin.models import Schedule

    return session.query(Schedule).filter(Schedule.task == "jar_relogin").all()


def test_jar_relogin_is_not_seeded_by_default(db):
    """默认不排自动重登：它是「救活」动作，只在人工确认要救时开。

    自动重登会持续产生授权链请求（风控眼里最重的信号之一），而当前链路本身
    是断的（`OneID 授权地址缺少 state`）。参考实现也没有这一层：RT 死了就标
    `renew_dead`，等人工重登。
    """
    from admin.models import Schedule

    db.query(Schedule).filter(Schedule.task == "jar_relogin").delete()
    db.commit()

    sch.ensure_jar_relogin_schedule(db)
    assert _jar_rows(db) == []


def test_jar_relogin_schedule_is_seeded_when_enabled(db, monkeypatch):
    """显式打开后：新库 / 老库都要有一条排期（注册 runner 不等于排进调度）。"""
    from admin.config import settings
    from admin.models import Schedule

    db.query(Schedule).filter(Schedule.task == "jar_relogin").delete()
    db.commit()
    monkeypatch.setattr(settings, "JAR_RELOGIN_ENABLED", True)

    sch.ensure_jar_relogin_schedule(db)
    rows = _jar_rows(db)
    assert len(rows) == 1
    assert rows[0].enabled == 1
    assert rows[0].interval_minutes >= 30


def test_jar_relogin_schedule_is_idempotent(db, monkeypatch):
    """反复启动不能堆出多条同任务排期。"""
    from admin.config import settings
    from admin.models import Schedule

    db.query(Schedule).filter(Schedule.task == "jar_relogin").delete()
    db.commit()
    monkeypatch.setattr(settings, "JAR_RELOGIN_ENABLED", True)

    for _ in range(3):
        sch.ensure_jar_relogin_schedule(db)
    assert len(_jar_rows(db)) == 1


def test_jar_relogin_schedule_respects_existing_row(db):
    """用户调过的周期 / 停用状态不能被补种逻辑覆盖。"""
    from admin.models import Schedule

    db.query(Schedule).filter(Schedule.task == "jar_relogin").delete()
    db.commit()
    db.add(Schedule(name="我自己改过的名字", task="jar_relogin",
                    interval_minutes=45, enabled=0))
    db.commit()

    sch.ensure_jar_relogin_schedule(db)
    rows = _jar_rows(db)
    assert len(rows) == 1
    assert rows[0].interval_minutes == 45
    assert rows[0].name == "我自己改过的名字"
    assert rows[0].enabled == 0


def test_jar_relogin_kill_switch_disables_without_deleting(db, monkeypatch):
    """`ADMIN_JAR_RELOGIN_ENABLED=0` 只停用、不删除，保留手动触发能力。"""
    from admin.config import settings
    from admin.models import Schedule

    db.query(Schedule).filter(Schedule.task == "jar_relogin").delete()
    db.commit()
    monkeypatch.setattr(settings, "JAR_RELOGIN_ENABLED", True)
    sch.ensure_jar_relogin_schedule(db)

    monkeypatch.setattr(settings, "JAR_RELOGIN_ENABLED", False)
    sch.ensure_jar_relogin_schedule(db)
    rows = _jar_rows(db)
    assert len(rows) == 1
    assert rows[0].enabled == 0


# ---------------------------------------------------------------------------
# 2. 失败原因：jar 太旧 ≠ jar 被撤销
# ---------------------------------------------------------------------------

def test_failure_label_separates_stale_jar_from_revoked_jar():
    """两种失败必须能分开 —— 处置路径完全不同。"""
    stale = {"applied": False, "verdict": "CHAIN-ERR",
             "jar_stale": True, "jar_age_days": 21.3}
    revoked = {"applied": False, "verdict": "CHAIN-ERR"}
    no_jar = {"applied": False, "verdict": "NO-JAR"}

    assert "21.3 天" in sch._jar_failure_label(stale)
    assert "新鲜度窗口" not in sch._jar_failure_label(stale)

    assert sch._jar_failure_label(revoked) == "CHAIN-ERR"
    assert sch._jar_failure_label(no_jar) == "NO-JAR"


def test_failure_label_falls_back_to_apply_error():
    """没有 verdict 时用 apply_error，不能退化成空串或问号。"""
    label = sch._jar_failure_label(
        {"applied": False, "apply_error": "ConnectError: timed out"})
    assert label.startswith("ConnectError")


def test_failure_label_never_contains_credentials():
    """失败原因会进面板与 `last_err_msg`，只能有 verdict / 天数。"""
    label = sch._jar_failure_label(
        {"applied": False, "verdict": "CHAIN-ERR",
         "jar_stale": True, "jar_age_days": 3.0})
    lowered = label.lower()
    for forbidden in ("cookie:", "authorization", "refresh_token=", "bearer "):
        assert forbidden not in lowered


def test_annotate_marks_stale_jar(db, monkeypatch):
    """`oneid_jar.fresh()` 此前全仓零调用 —— 现在至少要影响失败结论。"""
    from admin.platform.workbuddy.core import oneid_jar

    monkeypatch.setattr(oneid_jar, "fresh", lambda _db, _uid: False)
    monkeypatch.setattr(oneid_jar, "load",
                        lambda _db, _uid: ([{"n": "session"}],
                                           int(time.time()) - 30 * 86400))

    result = sch._annotate_jar_staleness(db, "u-1", {"applied": False,
                                                     "verdict": "CHAIN-ERR"})
    assert result["jar_stale"] is True
    assert result["jar_age_days"] == pytest.approx(30.0, abs=0.2)


def test_annotate_leaves_success_alone(db):
    """成功时不需要新鲜度注释，不能给它添字段。"""
    result = sch._annotate_jar_staleness(db, "u-1", {"applied": True})
    assert "jar_stale" not in result


def test_annotate_never_raises(db, monkeypatch):
    """新鲜度判定失败不能把重登结论带走。"""
    from admin.platform.workbuddy.core import oneid_jar

    def boom(_db, _uid):
        raise RuntimeError("解密失败")

    monkeypatch.setattr(oneid_jar, "fresh", boom)
    result = sch._annotate_jar_staleness(db, "u-1",
                                         {"applied": False, "verdict": "CHAIN-ERR"})
    assert result["verdict"] == "CHAIN-ERR"


# ---------------------------------------------------------------------------
# 3. 逐号轨迹与有界历史
# ---------------------------------------------------------------------------

class _Acc:
    def __init__(self, id, name=""):
        self.id = id
        self.name = name


def test_trace_records_machine_readable_outcome():
    trace: list = []
    sch._trace_keepalive(trace, _Acc(7, "13800001111"), "rotated")
    assert trace[0]["id"] == 7
    assert trace[0]["outcome"] == "rotated"
    # 手机号要脱敏：轨迹会进面板、会被截图
    assert trace[0]["label"] == "138****1111"


def test_trace_is_capped():
    """池子上千时不能把一条 SystemSetting 撑爆。"""
    trace: list = []
    for i in range(sch._KEEPALIVE_TRACE_MAX + 25):
        sch._trace_keepalive(trace, _Acc(i), "unchanged")
    assert len(trace) == sch._KEEPALIVE_TRACE_MAX


def test_history_is_bounded_and_keeps_latest(db, monkeypatch):
    from admin.config import settings

    monkeypatch.setattr(settings, "KEEPALIVE_HISTORY_ROUNDS", 3)
    for i in range(6):
        sch._record_keepalive_history(db, {"at": f"round-{i}", "accounts": []})

    row = db.get(__import__("admin.models", fromlist=["SystemSetting"]).SystemSetting,
                 "keepalive:history")
    history = json.loads(row.value)
    assert len(history) == 3
    # 保留的是**最近**三轮，不是最早三轮
    assert [item["at"] for item in history] == ["round-3", "round-4", "round-5"]


def test_history_survives_corrupted_value(db):
    """坏 JSON 不能让保活这一轮白跑。"""
    from admin.models import SystemSetting

    row = db.get(SystemSetting, "keepalive:history")
    if row is None:
        row = SystemSetting(key="keepalive:history", value="")
        db.add(row)
    row.value = "{not json"
    db.commit()

    sch._record_keepalive_history(db, {"at": "fresh", "accounts": []})
    history = json.loads(db.get(SystemSetting, "keepalive:history").value)
    assert [item["at"] for item in history] == ["fresh"]


# ---------------------------------------------------------------------------
# 4. 余额探测不覆盖认证证据
# ---------------------------------------------------------------------------

def test_refresh_balances_keeps_renew_dead_evidence(db, monkeypatch):
    """`renew_dead` 的号会被余额任务探到（`_looks_login_dead` 对它返回 False），
    而 `note_failure` 无条件覆盖 `last_err_msg` —— 认证结论就这样丢了。
    """
    from datetime import datetime

    from admin import maintenance
    from admin.models import Account
    from admin.routers import accounts as acc_router

    db.query(Account).filter(Account.platform == "workbuddy").delete()
    db.commit()
    acc = Account(platform="workbuddy", name="13800002222", uid="uid-196",
                  auth_json="{}", status="active",
                  cool_kind="renew_dead", cool_until=None,
                  last_err_at=datetime(2026, 12, 13, 0, 37, 10),
                  last_err_msg="不可续期（invalid_grant）：refresh token 已失效",
                  last_upstream_error='{"status": 401}',
                  balance_synced_at=None)
    db.add(acc)
    db.commit()
    acc_id = acc.id

    # 忠实复刻真实路径：`_refresh_balance` 失败时**先**调
    # `_remember_upstream_error`（它无条件重写 last_err_at / last_err_msg /
    # last_upstream_error），**再**调 on_error。只打桩成「啥也不写」的话
    # 这条用例就测不出任何东西了。
    def fake_refresh(account, with_expiry=True, proxy="", on_error=None):
        error = RuntimeError("balance probe failed: 402 积分不足")
        acc_router._remember_upstream_error(account, error)
        if on_error is not None:
            on_error(error)
        return False

    monkeypatch.setattr(acc_router, "_refresh_balance", fake_refresh)
    # 让探针判定不受 WAF / 冷却 / 在途锁影响
    monkeypatch.setattr(maintenance, "_reason", lambda _a: None)

    sch.run_refresh_balances(db, schedule=None)

    db.expire_all()
    fresh = db.get(Account, acc_id)
    assert "不可续期" in (fresh.last_err_msg or ""), (
        "余额探测的失败把「续签已被吊销」这条认证结论覆盖掉了")
    assert fresh.last_err_at == datetime(2026, 12, 13, 0, 37, 10)
    assert fresh.last_upstream_error == '{"status": 401}'
