"""Collection must never inherit deployment database or Redis settings."""
import os
from pathlib import Path
import subprocess
import sys

from sqlalchemy.engine import make_url


def test_database_is_isolated_before_application_import():
    from admin.config import settings
    from admin.db import engine, scheduler_engine, stats_engine

    url = make_url(settings.DATABASE_URL)
    assert url.get_backend_name() == 'sqlite'
    assert Path(url.database).parent.name.startswith('miraihub-pytest-')
    for actual in (engine, scheduler_engine, stats_engine):
        assert actual.url == url
    assert os.environ['ADMIN_REDIS_URL'] == 'redis://127.0.0.1:1/15'
    assert settings.REDIS_URL == 'redis://127.0.0.1:1/15'


def test_inherited_deployment_urls_are_replaced_in_fresh_process():
    script = '''
import runpy
runpy.run_path('tests/conftest.py')
from admin.config import settings
assert settings.DATABASE_URL.startswith('sqlite:///')
assert 'miraihub-pytest-' in settings.DATABASE_URL
assert settings.REDIS_URL == 'redis://127.0.0.1:1/15'
'''
    env = dict(os.environ, ADMIN_DATABASE_URL='mysql+pymysql://invalid/production',
               ADMIN_REDIS_URL='redis://invalid:6379/0')
    result = subprocess.run([sys.executable, '-c', script], env=env,
                            cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_preloaded_deployment_configuration_stops_collection():
    script = '''
import runpy, sys
from types import ModuleType, SimpleNamespace
module = ModuleType('admin.config')
module.settings = SimpleNamespace(DATABASE_URL='mysql+pymysql://invalid/production')
sys.modules['admin.config'] = module
import pytest
try:
    runpy.run_path('tests/conftest.py')
except pytest.UsageError:
    pass
else:
    raise AssertionError('preloaded deployment settings were accepted')
'''
    result = subprocess.run([sys.executable, '-c', script],
                            cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
