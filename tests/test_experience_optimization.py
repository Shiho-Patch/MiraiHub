from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from admin.db import Base
from admin.models import Account, ModelConfig, UsageLog
from admin import account_onboarding, rollup
from admin.account_binding import scope_accounts
from admin.platform import dispatch, models_router, overview_router


@pytest.fixture
def database():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        yield db, factory
    engine.dispose()


def test_onboarding_only_after_commit_and_first_platform(database):
    db, factory = database
    account_onboarding.install(factory)
    with patch.object(account_onboarding, "enqueue") as enqueue:
        first = Account(platform="marvis", uid="first", auth_json="{}")
        db.add(first)
        db.flush()
        enqueue.assert_not_called()
        db.commit()
        enqueue.assert_called_once_with((first.id,), ("marvis",))
        enqueue.reset_mock()
        second = Account(platform="marvis", uid="second", auth_json="{}")
        db.add(second)
        db.commit()
        enqueue.assert_called_once_with((second.id,), ())
        enqueue.reset_mock()
        db.add(Account(platform="qoder", uid="rolled-back", auth_json="{}"))
        db.flush()
        db.rollback()
        db.commit()
        enqueue.assert_not_called()


def test_platform_binding_intersects_multi_account_scope(database):
    db, _ = database
    a, b = Account(platform="marvis", auth_json="{}"), Account(platform="workbuddy", auth_json="{}")
    db.add_all([a, b])
    db.commit()
    key = SimpleNamespace(id=1, platform="marvis", account_ids=f"[{a.id},{b.id}]", account_id=None)
    assert [row.id for row in scope_accounts(db.query(Account), key=key)] == [a.id]


def test_platform_binding_rejects_header_override():
    key = SimpleNamespace(platform="marvis")
    request = SimpleNamespace(headers={"x-platform": "workbuddy"}, query_params={})
    with patch.object(dispatch, "_key_of", return_value=key), patch.object(dispatch, "_disabled_platforms", return_value=set()):
        with pytest.raises(dispatch.PlatformBindingViolation):
            dispatch.resolve(request)


def test_bound_key_never_reroutes_to_another_platform():
    key = SimpleNamespace(platform="marvis")
    with patch.object(dispatch, '_candidates_for_model') as candidates:
        assert dispatch._reroute_target(None, 'other-platform-model', key) is None
        candidates.assert_not_called()


def test_nested_rollback_does_not_enqueue_rolled_back_accounts(database):
    db, factory = database
    account_onboarding.install(factory)
    account_onboarding.install(factory)
    with patch.object(account_onboarding, 'enqueue') as enqueue:
        first = Account(platform='marvis', auth_json='{}')
        db.add(first)
        db.flush()
        nested = db.begin_nested()
        db.add(Account(platform='qoder', auth_json='{}'))
        db.flush()
        nested.rollback()
        enqueue.assert_not_called()
        db.commit()
        assert enqueue.call_count == 1
        assert enqueue.call_args.args[0] == (first.id,)


def test_platform_resources_use_gateway_and_persist_state(database):
    from admin import post_login
    from admin.models import SystemSetting
    import json
    db, factory = database
    account = Account(platform='marvis', auth_json='{}')
    db.add(account)
    db.commit()
    def refresh(session, aid):
        session.get(Account, aid).balance_remain = 200
        return {'ok': True}
    gateway = SimpleNamespace(account_ops=lambda: SimpleNamespace(refresh=refresh))
    with patch.object(post_login, 'SessionLocal', factory), patch.object(post_login, '_initialize_models') as models, patch('admin.platform.registry.spec_of_account', return_value=SimpleNamespace(realm='')), patch('admin.platform.registry.load_platform_gateway', return_value=gateway):
        post_login._initialize_platform_account(account.id, 'marvis')
        models.assert_called_once_with(account.id, 'marvis')
    db.expire_all()
    assert db.get(Account, account.id).balance_remain == 200
    assert json.loads(db.get(SystemSetting, 'account_resources:' + str(account.id)).value)['status'] == 'completed'


def test_first_platform_sync_runs_even_with_existing_model_configs(database):
    from admin import post_login
    db, factory = database
    account = Account(platform='marvis', auth_json='{}')
    db.add_all([account, ModelConfig(platform='workbuddy', model_id='existing', enabled=1),
                ModelConfig(platform='marvis', model_id='cached', enabled=1)])
    db.commit()
    with patch.object(post_login, 'SessionLocal', factory), patch('admin.routers.models._do_sync_models') as sync, patch('admin.routers.models._invalidate_routing_cache'):
        post_login._save_resource(account.id, 'queued', sync_models=True)
        post_login._initialize_models(account.id, 'marvis')
        sync.assert_called_once()
        assert sync.call_args.kwargs == {'platform': 'marvis'}
        post_login._save_resource(account.id, 'completed')
        sync.reset_mock()
        post_login._initialize_models(account.id, 'marvis')
        sync.assert_not_called()


def test_bound_model_list_has_separate_cache(database):
    db, _ = database
    db.add_all([ModelConfig(platform="marvis", model_id="gpt-4", enabled=1),
                ModelConfig(platform="workbuddy", model_id="gpt-4", enabled=1),
                ModelConfig(platform="workbuddy", model_id="claude-only", enabled=1)])
    db.commit()
    models_router._cache.clear()
    full = models_router.build_payload(db, aggregate_only=True)
    bound = models_router.build_payload(db, aggregate_only=True, platform="marvis")
    assert len(full["data"]) == 2
    assert len(bound["data"]) == 1
    assert "workbuddy" not in str(bound)


def test_rollup_overview_preserves_success_and_cache_counts(database):
    db, _ = database
    since = rollup.hour_start(datetime.utcnow()) - timedelta(hours=2)
    for platform in ("marvis", "workbuddy"):
        for offset, kind in ((1, "success"), (2, "upstream")):
            db.add(UsageLog(platform=platform, model="gpt-4", created_at=since + timedelta(minutes=offset),
                error_kind=kind, prompt_tokens=100, completion_tokens=20, total_tokens=120,
                cached_tokens=40, credits=2))
    db.commit()
    # Use raw path as the independent reference, then cover the same hours.
    raw = overview_router._window(db, since, UsageLog.id > 0)
    rollup.ensure_coverage(db, until=rollup.hour_start(datetime.utcnow()), budget=10)
    fast = overview_router._window(db, since)
    assert fast == raw
    with patch.object(overview_router, "_first_cached_at", return_value=None):
        cache = overview_router._cache_hit(db, since)
        assert cache["samples"] == 2
        assert cache["prompt_tokens"] == 200
        assert cache["cached_tokens"] == 80
        assert len(cache["by_platform"]) == 2
