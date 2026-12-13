"""Temporary module boundaries for the Xingchi inflight contract tests.

The counter, event hub, routers, lifecycle and security remain native. Unrelated
desktop discovery, background services and deployment configuration are inert.
"""
from contextlib import contextmanager
import builtins
import importlib
import io
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from types import ModuleType, SimpleNamespace

import pytest
from sqlalchemy.orm import declarative_base

ROOT = Path(__file__).resolve().parents[1]


def unconfigured(*args, **kwargs):
    raise AssertionError('unconfigured test I/O boundary')


class Modules:
    def __init__(self, patch):
        self.patch = patch

    def module(self, name, **values):
        module = ModuleType(name)
        module.__dict__.update(values)
        self.patch.setitem(sys.modules, name, module)
        if '.' in name:
            parent, child = name.rsplit('.', 1)
            self.patch.setattr(sys.modules[parent], child, module, raising=False)
        return module

    def package(self, name, relative):
        module = self.module(name)
        module.__path__ = [str(ROOT / relative)]
        return module

    def get(self, name):
        return sys.modules[name]

    def native(self, name):
        module = importlib.import_module(name)
        assert Path(module.__file__).resolve().is_relative_to(ROOT / 'admin')
        return module


@contextmanager
def isolated_admin(monkeypatch, tmp_path):
    """Keep module state and I/O within one temporary test case."""
    previous = {name: module for name, module in sys.modules.items()
                if name == 'admin' or name.startswith('admin.')}
    try:
        with monkeypatch.context() as patch:
            for name in previous:
                patch.delitem(sys.modules, name)
            patch.setattr(sys, 'dont_write_bytecode', True)
            for name in tuple(os.environ):
                if name.startswith('XINGCHI_') or name == 'WB_LIFECYCLE_INSTANCE_ID':
                    patch.delenv(name)
            # 合成响应对象不能被首字节闸提前读走。
            #
            # `tests/conftest.py` 本来在会话级把 `XINGCHI_FIRST_BYTE_SECONDS`
            # 设成 0，但上面这轮 `delenv` 会把它一起清掉 —— 于是闸门回到默认
            # 75 秒并真的去预读首块，`_relay`/`_drain` 的读写次数断言全部错位
            # （表现成 `AssertionError: read after terminal`）。这里显式补回。
            patch.setenv('XINGCHI_FIRST_BYTE_SECONDS', '0')
            modules = Modules(patch)
            modules.package('admin', 'admin')
            modules.package('admin.platform', 'admin/platform')
            modules.package('admin.routers', 'admin/routers')
            modules.module('admin.db', Base=declarative_base(),
                           SessionLocal=unconfigured, get_db=unconfigured)
            modules.module('admin.config', settings=SimpleNamespace(
                SESSION_BIND_DEVICE=True, CSRF_ENABLED=True, CORS_ORIGINS=[],
                KEEPALIVE_HOURS=[22]))
            modules.module('admin.env_guard', IS_PROD=False, is_prod_blocked=lambda path: False)
            native_open, native_io_open = builtins.open, io.open
            temporary = tmp_path.resolve()

            def checked_open(native):
                def open_file(file, mode='r', *args, **kwargs):
                    if isinstance(file, (str, bytes, os.PathLike)):
                        path = Path(os.fsdecode(file)).resolve()
                        if path.name.lower() == '.env' or path.suffix.lower() == '.pck':
                            raise AssertionError('deployment data is outside the test boundary')
                        if (any(flag in mode for flag in 'wax+') or
                                path.suffix.lower() in {'.db', '.sqlite', '.sqlite3'}):
                            assert path.is_relative_to(temporary), 'file access outside temporary directory'
                    return native(file, mode, *args, **kwargs)
                return open_file

            patch.setattr(builtins, 'open', checked_open(native_open))
            patch.setattr(io, 'open', checked_open(native_io_open))
            native_connect = sqlite3.dbapi2.connect

            def connect(database, *args, **kwargs):
                assert database != ':memory:' and Path(database).resolve().is_relative_to(temporary)
                return native_connect(database, *args, **kwargs)

            patch.setattr(sqlite3, 'connect', connect)
            patch.setattr(sqlite3.dbapi2, 'connect', connect)
            for name in ('Popen', 'run', 'call', 'check_call', 'check_output'):
                patch.setattr(subprocess, name, unconfigured)
            patch.setattr(os, 'system', unconfigured)
            for name in ('getaddrinfo', 'gethostbyname', 'gethostbyname_ex', 'gethostbyaddr'):
                patch.setattr(socket, name, unconfigured)
            local = threading.local()
            native_socketpair = socket.socketpair

            def internal_socketpair(*args, **kwargs):
                frame = sys._getframe(1)
                while frame is not None:
                    if (frame.f_code.co_name == '_make_self_pipe' and
                            frame.f_globals.get('__name__', '').startswith('asyncio.')):
                        break
                    frame = frame.f_back
                assert frame is not None, 'only asyncio may create an internal socketpair'
                local.internal = True
                try:
                    return native_socketpair(*args, **kwargs)
                finally:
                    local.internal = False

            patch.setattr(socket, 'socketpair', internal_socketpair)
            for name in ('bind', 'connect', 'connect_ex', 'sendto'):
                native = getattr(socket.socket, name)
                def guarded(sock, address, *args, _native=native, **kwargs):
                    if (getattr(local, 'internal', False) and isinstance(address, tuple)
                            and address[0] in {'127.0.0.1', '::1'}):
                        return _native(sock, address, *args, **kwargs)
                    return unconfigured()
                patch.setattr(socket.socket, name, guarded)
            threads_before = set(threading.enumerate())
            try:
                yield modules
            finally:
                deadline = time.monotonic() + 2.0
                created = [thread for thread in threading.enumerate()
                           if thread not in threads_before]
                for thread in created:
                    thread.join(max(0.0, deadline - time.monotonic()))
                remaining = [thread.name for thread in threading.enumerate()
                             if thread not in threads_before]
                assert not remaining, 'live test threads remained: ' + ', '.join(remaining)
                for name in tuple(sys.modules):
                    if name == 'admin' or name.startswith('admin.'):
                        sys.modules.pop(name, None)
    finally:
        for name in tuple(sys.modules):
            if name == 'admin' or name.startswith('admin.'):
                sys.modules.pop(name, None)
        sys.modules.update(previous)


@pytest.fixture
def inflight_runtime(monkeypatch, tmp_path):
    with isolated_admin(monkeypatch, tmp_path) as modules:
        for name, relative in (
            ('admin.platform.xingchi', 'admin/platform/xingchi'),
            ('admin.platform.xingchi.services', 'admin/platform/xingchi/services'),
            ('admin.platform.xingchi.routers', 'admin/platform/xingchi/routers'),
        ):
            modules.package(name, relative)
        for name in ('admin.backend', 'admin.jobrunner', 'admin.wb_login',
                     'admin.platform.xingchi.platform_gateway',
                     'admin.platform.xingchi.services.browser',
                     'admin.platform.xingchi.services.login_capture',
                     'admin.platform.xingchi.services.open_site'):
            modules.module(name)
        modules.module('admin.platform.xingchi.services.rewards',
                       MAX_DRAWS_PER_RUN=20, MAX_BOXES_PER_RUN=20)
        modules.module('admin.upstream_errors', stored_info=lambda *args: {'test_marker': True})
        modules.module('admin.account_binding', binding_owners=lambda db: {},
                       scope_accounts=unconfigured)
        modules.module('admin.credential_codec', CredentialDecodeError=ValueError,
                       encrypt_credential=unconfigured, normalize_credential=unconfigured)
        modules.module('admin.device_identity', describe=lambda rows: {},
                       EMPTY={'synthetic_device': True})
        modules.module('admin.post_login', states=lambda *args, **kwargs: {})
        yield modules.native('admin.platform.xingchi.services.accounts')
