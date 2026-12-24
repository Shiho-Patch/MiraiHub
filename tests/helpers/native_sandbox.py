"""Load native modules only inside fixtures, with temporary synthetic state.

Package containers suppress application initialization. The database module owns
a fresh declarative Base and has no engine until a test supplies one. Modules
loaded during a case are discarded, then the previous admin namespace is restored.
"""
from contextlib import contextmanager
import builtins
import copy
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

from sqlalchemy.orm import declarative_base

ROOT = Path(__file__).resolve().parents[2]


def unconfigured(*args, **kwargs):
    raise AssertionError('unconfigured synthetic I/O boundary')


_LEGACY_ALIASES: dict[str, str] | None = None


def _legacy_aliases() -> dict[str, str]:
    """`admin/_compat.py` 的「旧路径 → 新分包」对照表。

    为什么这里要自己读一遍：根目录一百来个模块已经按职责迁进
    `admin/{accounts,jobs,routing,…}/`，应用侧仍留着 `from admin.<旧名> import`
    的写法，靠 `admin/__init__` 装的 meta_path 重定向兜着。但本沙箱把 `admin`
    换成了桩包（只有 `__path__`），重定向根本没装，于是按旧名取模块就会
    `ModuleNotFoundError`。所以在 `native()` 里先按表翻译一次。
    """
    global _LEGACY_ALIASES
    if _LEGACY_ALIASES is None:
        try:
            from admin._compat import _ALIASES
        except Exception:  # noqa: BLE001 - 取不到就按原名导入
            _LEGACY_ALIASES = {}
        else:
            _LEGACY_ALIASES = dict(_ALIASES)
    return _LEGACY_ALIASES


class CaptureWriter:
    def __init__(self):
        self.jobs = []

    def submit(self, job):
        self.jobs.append(copy.deepcopy(job))
        return True

    def flush(self, timeout=2):
        return True


class Modules:
    def __init__(self, patch):
        self.patch = patch
        self._observation = None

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
        self._native_observation()
        target = _legacy_aliases().get(name, name)
        module = importlib.import_module(target)
        path = Path(module.__file__).resolve()
        if not path.is_relative_to(ROOT / 'admin'):
            raise AssertionError('native module loaded outside the repository')
        if target != name:
            # 旧名字也挂进 sys.modules，用例里后续 `from admin.<旧名> import …`
            # 才有东西可找。条目随 fixture 的 admin.* 快照一起回收。
            sys.modules.setdefault(name, module)
        return module

    def _native_observation(self):
        """Import the complete observer with only its singleton writer inert.

        RequestTrace and every caller remain native. The real metadata writer's
        infinite queue worker is outside these integration tests' acceptance.
        """
        name = 'admin.platform.xingchi.observe'
        if self._observation is not None:
            assert sys.modules.get(name) is self._observation
            return
        assert name not in sys.modules, 'observer imported outside the fixture boundary'
        expected_path = (ROOT / 'admin/platform/xingchi/observe.py').resolve()
        native_start = threading.Thread.start
        importer = threading.current_thread()
        suppressed = []

        def start(thread, *args, **kwargs):
            target = getattr(thread, '_target', None)
            owner = getattr(target, '__self__', None)
            kind = type(owner)
            function = getattr(target, '__func__', None)
            module = sys.modules.get(name)
            exact_writer = (
                type(thread) is threading.Thread
                and thread.name == 'xingchi-observe-writer' and thread.daemon
                and kind.__module__ == name and kind.__name__ == '_MetadataWriter'
                and kind is getattr(module, '_MetadataWriter', None)
                and getattr(target, '__name__', None) == '_run'
                and function is kind.__dict__.get('_run')
                and Path(function.__code__.co_filename).resolve() == expected_path
                and getattr(owner, 'thread', None) is thread
                and threading.current_thread() is importer
            )
            if exact_writer:
                suppressed.append(thread)
                return None
            return native_start(thread, *args, **kwargs)

        # Restore start on both success and import failure, before replacing the
        # observer sink. Every other thread retains the native start behavior.
        with self.patch.context() as local_patch:
            local_patch.setattr(threading.Thread, 'start', start)
            module = importlib.import_module(name)
        assert threading.Thread.start is native_start
        assert len(suppressed) == 1
        assert module._writer.thread is suppressed[0]
        assert not suppressed[0].is_alive() and suppressed[0].ident is None
        self.patch.setattr(module, '_writer', CaptureWriter())
        self._observation = module


@contextmanager
def isolated_admin(monkeypatch, tmp_path):
    """Keep database/capture writes temporary and reject deployment I/O.

    Only asyncio's internal socketpair may use sockets. Authentication and unrelated
    platform I/O are explicit synthetic interfaces; they are not acceptance targets.
    No application modules are imported when this helper is collected by pytest.
    """
    with monkeypatch.context() as patch:
        previous = {name: module for name, module in sys.modules.items()
                    if name == 'admin' or name.startswith('admin.')}
        for name in previous:
            patch.delitem(sys.modules, name)
        patch.setattr(sys, 'dont_write_bytecode', True)
        for name in tuple(os.environ):
            if name.startswith('XINGCHI_') or name == 'WB_LIFECYCLE_INSTANCE_ID':
                patch.delenv(name)
        patch.setenv('XINGCHI_OBSERVE_DIR', str(tmp_path / 'observe'))
        # 合成响应对象不能被首字节闸提前读走。
        #
        # `tests/conftest.py` 在会话级把 `XINGCHI_FIRST_BYTE_SECONDS` 设成 0，
        # 但上面这轮 `delenv` 会把它一起清掉 —— 闸门于是回到默认 75 秒并真的
        # 预读首块，`_relay`/`_drain` 的读写次数断言全部错位（表现为
        # `AssertionError: read after terminal`）。这里显式补回来。
        patch.setenv('XINGCHI_FIRST_BYTE_SECONDS', '0')
        modules = Modules(patch)
        modules.package('admin', 'admin')
        modules.package('admin.platform', 'admin/platform')
        modules.package('admin.routers', 'admin/routers')
        modules.module('admin.db', Base=declarative_base(),
                       SessionLocal=unconfigured, get_db=unconfigured)
        modules.module('admin.config', settings=SimpleNamespace(KEEPALIVE_HOURS=[22]))
        modules.module('admin.security', require_admin=lambda: True,
                       clean_display_name=lambda value: value,
                       check_quota=unconfigured, get_key_row=unconfigured,
                       hash_key=unconfigured)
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
                        if not path.is_relative_to(temporary):
                            raise AssertionError('file access outside the temporary test directory')
                return native(file, mode, *args, **kwargs)
            return open_file

        patch.setattr(builtins, 'open', checked_open(native_open))
        patch.setattr(io, 'open', checked_open(native_io_open))
        native_connect = sqlite3.dbapi2.connect

        def connect(database, *args, **kwargs):
            if database == ':memory:' or not Path(database).resolve().is_relative_to(temporary):
                raise AssertionError('database must be a file in the temporary test directory')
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
            if frame is None:
                return unconfigured()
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
            try:
                deadline = time.monotonic() + 2.0
                for thread in tuple(threading.enumerate()):
                    if thread not in threads_before:
                        thread.join(max(0.0, deadline - time.monotonic()))
                remaining = [thread.name for thread in threading.enumerate()
                             if thread not in threads_before]
                assert not remaining, 'live test threads remained: ' + ', '.join(remaining)
            finally:
                # Dynamic imports bypass monkeypatch.setitem; remove those as well.
                for name in tuple(sys.modules):
                    if name == 'admin' or name.startswith('admin.'):
                        sys.modules.pop(name, None)
            # Explicitly restore after monkeypatch exits too: modules imported
            # dynamically may have used names that were patched on entry.
    for name in tuple(sys.modules):
        if (name == 'admin' or name.startswith('admin.')) and name not in previous:
            sys.modules.pop(name, None)
    sys.modules.update(previous)
