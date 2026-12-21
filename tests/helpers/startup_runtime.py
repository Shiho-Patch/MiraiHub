"""Execute native startup/probe/catchup/drain definitions with explicit fake I/O."""
import ast
import asyncio
import copy
import logging
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from typing import Any, Callable

def selected(target, tree, relative, names, **values):
    path = tree / relative
    raw = path.read_bytes()
    parsed = ast.parse(raw.decode('utf-8-sig'), filename=str(path))
    nodes, entries = [], {}
    for original in parsed.body:
        name = getattr(original, 'name', None)
        if isinstance(original, ast.Assign):
            name = next((t.id for t in original.targets if isinstance(t, ast.Name) and t.id in names), None)
        elif isinstance(original, ast.AnnAssign) and isinstance(original.target, ast.Name):
            name = original.target.id
        if name not in names:
            continue
        entries[name] = None
        node = copy.deepcopy(original)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            node.decorator_list = []
        nodes.append(node)
    assert set(entries) == set(names), (relative, set(names) - set(entries))
    target.__dict__.update(values)
    target.__file__ = str(path)
    body = [ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)] + nodes
    exec(compile(ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])), str(path), 'exec'), target.__dict__)
    return target

class DeferredThread:
    """Keep unrelated version/probe loops inert; tests poke the real probe."""
    def __init__(self, **kwargs):
        self.name = kwargs['name']
        self.target = kwargs['target']
        self.started = False
    def start(self): self.started = True
    def is_alive(self): return self.started

class ControlledCancel:
    """A cancellation Event with a manual first-delay gate, no wall-clock 8s."""
    def __init__(self):
        self.cancel = threading.Event()
        self.release_delay = threading.Event()
        self.delay_entered = threading.Event()
        self.ready_wait = threading.Event()
        self.first = True
        self.requested_delay = None
    def set(self):
        self.cancel.set()
        self.release_delay.set()
    def is_set(self): return self.cancel.is_set()
    def wait(self, timeout=None):
        if self.first:
            self.first = False
            self.requested_delay = timeout
            self.delay_entered.set()
            if not self.release_delay.wait(3):
                raise AssertionError('synthetic delay gate was never released')
            return self.cancel.is_set()
        self.ready_wait.set()
        return self.cancel.wait(timeout)

class Runtime:
    def __init__(self, tree):
        self.tree = Path(tree)
        self.calls, self.start_calls, self.runs, self.threads = [], [], [], []
        self.run_entered, self.run_release = threading.Event(), threading.Event()
        self.run_release.set()
        self.clock = 1000.0
        self.db_ready, self.probe_result = True, (True, '')
        self.init_tables = True
        self.cleanups = []
        self.stop_results = []
        self.events = []
        def module(name, **values):
            value = ModuleType(name)
            value.__dict__.update(values)
            value.__path__ = []
            value.__synthetic_startup_hook__ = True
            sys.modules[name] = value
            if '.' in name:
                parent, child = name.rsplit('.', 1)
                setattr(sys.modules[parent], child, value)
            return value
        self.module = module
        for name in ('admin', 'admin.platform', 'admin.platform.xingchi', 'admin.platform.xingchi.services'):
            module(name)
        # 平台总闸（`admin/platform/xingchi/switch.py`）：`start_startup_catchup` 的
        # 函数体里有 `from admin.platform.xingchi import switch`，那是**运行期**
        # import。合成包 `__path__` 是空的，不在这里补一个合成子模块就会
        # `ImportError: cannot import name 'switch'`。沙箱语义 = 平台启用。
        module('admin.platform.xingchi.switch', disabled=lambda: False, enabled=lambda: True)
        logger = logging.getLogger('synthetic.startup-hook')
        logger.addHandler(logging.NullHandler())
        self.lifecycle_module = selected(module('admin.lifecycle'), self.tree, 'admin/lifecycle.py', {
            'PHASE_STARTING', 'PHASE_READY', 'PHASE_DRAINING', 'PHASE_STOPPING',
            'PHASE_STOPPED', 'PHASE_FAILED', 'PHASES', 'RESUMABLE_ACTION', 'LEASE_KINDS',
            '_FINAL_PHASES', 'INSTANCE_ENV', 'LifecycleConflict', 'Lease',
            '_new_instance_id', '_adopted_instance_id', 'Lifecycle'},
            asyncio=asyncio, os=os, secrets=secrets, threading=threading, time=time,
            Any=Any, Callable=Callable, logger=logger)
        self.lifecycle = self.lifecycle_module.Lifecycle()
        self.lifecycle_module.get_lifecycle = lambda: self.lifecycle
        def event():
            value = ControlledCancel()
            self.events.append(value)
            return value
        def reward_thread(**kwargs):
            assert kwargs['name'] == 'xingchi-reward-catchup'
            thread = threading.Thread(**kwargs)
            self.threads.append(thread)
            return thread
        reward_threading = SimpleNamespace(Lock=threading.Lock, Event=event,
            Thread=reward_thread, current_thread=threading.current_thread)
        self.rewards = selected(module('admin.platform.xingchi.services.rewards'), self.tree,
            'admin/platform/xingchi/services/rewards.py', {'_STARTUP_LOCK', '_STARTUP_STATE',
            'STARTUP_DELAY_SECONDS', 'STARTUP_DEDUPE_SECONDS', 'start_startup_catchup',
            'stop_startup_catchup',
            # `start_startup_catchup` 现在会先问「上一轮是不是刚跑过」，那个判断在
            # `_recent_round_within` / `_startup_skip_seconds` 里。少提取这两个，
            # 函数体执行时就 NameError —— 报错点在 start 里，根因却在白名单。
            '_recent_round_within', '_startup_skip_seconds'}, threading=reward_threading,
            time=SimpleNamespace(monotonic=lambda: self.clock), logger=logger,
            # `_startup_skip_seconds` 读 `os.environ.get(...)`：沙箱里没注入 os 就会
            # AttributeError，而它被 server 的 try/except 吞成"安排失败（不影响启动）"，
            # 测试只看到 start 没被调用，看不出根因。这里给一个空环境的替身。
            os=SimpleNamespace(getenv=lambda _key, default=None: default, environ={}),
            run_all=self.run_all, task_summary=lambda result: result)
        self.native_start = self.rewards.start_startup_catchup
        self.native_stop = self.rewards.stop_startup_catchup
        def observed_start():
            item = dict(phase=self.lifecycle.snapshot()['phase'],
                        instance_id=self.lifecycle.snapshot()['instance_id'])
            self.start_calls.append(item)
            item['queued'] = self.native_start()
            return item['queued']
        self.rewards.start_startup_catchup = observed_start
        def observed_stop(timeout):
            value = self.native_stop(timeout)
            self.stop_results.append(dict(timeout=timeout, result=value,
                thread=threading.current_thread().name, phase=self.lifecycle.snapshot()['phase']))
            return value
        self.rewards.stop_startup_catchup = observed_stop
        def called(name, result=None):
            def invoke(*args, **kwargs):
                self.calls.append(name)
                return result
            return invoke
        module('admin.runtime_settings', apply_overrides=called('runtime_settings', 0))
        module('admin.wb_paths', load_into_wb=called('wb_paths', {}))
        module('admin.scheduler', start_scheduler=called('scheduler'))
        module('admin.post_login', resume=called('post_login'))
        module('admin.platform.marvis', check_egress=called('check_egress'))
        module('admin.wb_login', start_gc_thread=called('login_gc'))
        module('admin.rollup', start_backfill_thread=called('rollup'))
        module('admin.pool', POOL=SimpleNamespace(configure=called('pool')))
        module('admin.platform.install_paths', warmup=called('warmup'))
        def server_thread(**kwargs):
            if kwargs['name'] in ('wb-client-version', 'wb-ready-probe'):
                self.calls.append('deferred:' + kwargs['name'])
                return DeferredThread(**kwargs)
            assert kwargs['name'] == 'wb-db-probe'
            return threading.Thread(**kwargs)
        class FakeSession:
            def __enter__(self): return self
            def __exit__(self, *args): return False
        async def cleanup(name): self.cleanups.append(name)
        self.server = selected(module('admin.server'), self.tree, 'admin/server.py', {
            '_init_after_database_ready', '_startup', '_publish_readiness',
            'ReadinessProbe', '_probe_with_timeout', 'start_degraded_readiness_probe',
            'graceful_shutdown'},
            get_lifecycle=lambda: self.lifecycle, logger=logger,
            threading=SimpleNamespace(Thread=server_thread, Lock=threading.Lock), time=time,
            SessionLocal=FakeSession, session_store=SimpleNamespace(purge=called('session_purge')),
            settings=SimpleNamespace(ADMIN_USERNAME='', ADMIN_PASSWORD='', SESSION_SINGLE=False,
                SESSION_BIND_DEVICE=False, CSRF_ENABLED=False, MAX_IN_FLIGHT=0, STICKY_ENABLED=False,
                STICKY_TTL_SECONDS=0, STICKY_GC_SECONDS=0, MAX_ROTATE=0),
            env_guard=SimpleNamespace(APP_ENV='synthetic', IS_PROD=False, fs_ops_allowed=lambda: False),
            keys=SimpleNamespace(), wait_database_ready=lambda: self.db_ready,
            init_db=lambda: self.init_tables, _required_tables_present=lambda: (True, ''),
            _database_probe=lambda: self.probe_result, _log_client_version=called('client_version'),
            _env_float=lambda name, default: default, READINESS_PROBE_TIMEOUT=2.0,
            READINESS_PROBE_INTERVAL=0.0, _DEGRADED_PROBE=None, _shutdown_drain_timeout=lambda: 3.0,
            # `graceful_shutdown` 在超时日志里用 `_describe_leases` 摊开未释放的
            # 租约；少注入这一项，关闭流程会 NameError，测试只看到 drain 没跑完。
            _describe_leases=lambda lifecycle: 'synthetic-leases',
            _flush_ip_activity=lambda: cleanup('ip_activity'),
            _stop_upstream_connections=lambda: cleanup('upstream_pool'),
            _stop_loop_watch=lambda: cleanup('loop_watch'))
    def run_all(self, trigger, cancelled=None):
        """模拟一轮补跑。

        `cancelled` 是 rewards 新增的排空让路回调（服务一进入排空就当场收手）：
        沙箱不带这个形参时，`run_all("startup", cancelled=...)` 会直接 TypeError，
        被 `_runner` 的 except 吞成"启动补跑失败"，测试只看到 worker 没跑起来。
        """
        state = self.lifecycle.snapshot()
        self.runs.append(dict(trigger=trigger, phase=state['phase'],
            instance_id=state['instance_id'], active_jobs=state['active_jobs']))
        self.run_entered.set()
        if not self.run_release.wait(3):
            raise AssertionError('synthetic admitted task was never released')
        return {'summary': 'synthetic-no-rewards-executed'}
    @property
    def cancel(self): return self.rewards._STARTUP_STATE.get('cancel')
    def release_delay(self):
        assert self.cancel is not None, 'missing startup catchup hook: no cancel state'
        assert self.cancel.delay_entered.wait(1), 'worker never reached its native delay'
        assert self.cancel.requested_delay == 8.0
        self.cancel.release_delay.set()
    def wait_run(self):
        assert self.run_entered.wait(2), 'native startup worker did not run after ready'
    def join_worker(self):
        for thread in self.threads:
            thread.join(1)
            assert not thread.is_alive(), 'catchup worker leaked'
    def close(self):
        self.run_release.set()
        self.native_stop(1.0)
        self.join_worker()
