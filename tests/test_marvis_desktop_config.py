"""Desktop configuration and frozen imports, isolated from real accounts."""
import importlib
import json
import os
from pathlib import Path
import sqlite3

import pytest


def test_desktop_defaults_are_complete_and_writable(tmp_path, monkeypatch):
    from desktop.marvis_config import configure_marvis
    from admin.platform.marvis.core import qimei_generate
    for key in tuple(os.environ):
        if key.startswith(("QIMEI_", "MARVIS_")):
            monkeypatch.delenv(key)
    configure_marvis(tmp_path)
    path = Path(os.environ["QIMEI_PYTHON_GENERATOR_CONFIG"])
    config = qimei_generate.load_config(str(path))
    assert config["app_key"] == "0WIN06Y06DKV1IUQ"
    assert os.environ["QIMEI_STATE_DIR"] == str(tmp_path / "marvis")
    config["app_version"] = "custom"
    path.write_text(json.dumps(config))
    configure_marvis(tmp_path)
    assert json.loads(path.read_text())["app_version"] == "custom"


def test_packaged_generator_does_not_load_python_source(monkeypatch):
    from admin.platform.marvis.core import qimei_generate, qimei_client
    qimei_generate._load_client.cache_clear()
    monkeypatch.setattr(qimei_generate.importlib.util, "spec_from_file_location",
                        lambda *_: pytest.fail("frozen modules must load from PYZ"))
    assert qimei_generate._load_client() is qimei_client
    qimei_generate._load_client.cache_clear()


def test_runtime_override_persists_and_clearing_restores_env(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from admin.models import Base
    from admin import runtime_settings as runtime
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    attr = "MARVIS_QIMEI_APP_KEY"
    monkeypatch.setattr(runtime.settings, attr, runtime._ENV_DEFAULTS[attr])
    monkeypatch.setenv(attr, str(runtime._ENV_DEFAULTS[attr]))
    with Session(engine) as db:
        assert runtime.save(db, {attr: "synthetic-app"})["changed"] == [attr]
        assert os.environ[attr] == "synthetic-app"
        runtime._set_value(attr, "process-restarted")
        runtime.apply_overrides(db)
        assert os.environ[attr] == "synthetic-app"
        runtime.save(db, {attr: None})
        assert os.environ[attr] == str(runtime._ENV_DEFAULTS[attr])
    engine.dispose()


def test_env_reload_respects_saved_override(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from admin.models import Base
    from admin import runtime_settings as runtime
    from admin.routers.runtime_config import reload_env
    attr = "MARVIS_QIMEI_APP_KEY"
    monkeypatch.setenv("WORKBUDDY_DESKTOP_DATA", str(tmp_path))
    monkeypatch.setenv(attr, "old-value")
    monkeypatch.setattr(runtime.settings, attr, "old-value")
    monkeypatch.setattr(runtime, "_ENV_DEFAULTS", dict(runtime._ENV_DEFAULTS))
    (tmp_path / ".env").write_text(attr + "=env-value")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        runtime.save(db, {attr: "panel-value"})
        reload_env(db)
        assert os.environ[attr] == "panel-value"
        runtime.save(db, {attr: None})
        assert os.environ[attr] == "env-value"
    engine.dispose()


def test_database_move_is_deferred_and_preserves_latest_data(tmp_path, monkeypatch):
    from desktop import app
    from admin.config import settings
    from admin.routers.runtime_config import change_database_path, DatabasePathIn
    source = tmp_path / "workbuddy.db"
    target = tmp_path / "moved" / "accounts.db"
    with sqlite3.connect(source) as db:
        db.execute("create table sample (value text)")
        db.execute("insert into sample values ('before')")
    (tmp_path / "config.json").write_text(json.dumps({
        "username": "synthetic", "password": "synthetic", "jwt_secret": "synthetic"}))
    monkeypatch.setenv("WORKBUDDY_DESKTOP", "1")
    monkeypatch.setenv("WORKBUDDY_DESKTOP_DATA", str(tmp_path))
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite:///" + source.as_posix())
    monkeypatch.setattr(app, "configure_node", lambda *_: None)
    monkeypatch.setattr(app.os, "chdir", lambda *_: None)
    assert change_database_path(DatabasePathIn(path=str(target)))["restart"]
    assert not target.exists()
    with sqlite3.connect(source) as db:
        db.execute("insert into sample values ('after-save')")
    before = dict(os.environ)
    try:
        app.configure_environment(tmp_path)
        with sqlite3.connect(target) as db:
            assert db.execute("select value from sample").fetchall() == [("before",), ("after-save",)]
        assert source.is_file()
    finally:
        os.environ.clear()
        os.environ.update(before)
