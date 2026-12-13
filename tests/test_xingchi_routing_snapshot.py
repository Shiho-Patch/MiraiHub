"""Finite offline gates for the routing diagnostic snapshot only."""
from __future__ import annotations

import ast
import copy
import hashlib
import importlib
import inspect
import json
import sys
import threading
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PRODUCT = Path("admin/platform/xingchi/observe.py")
DEPENDENCY = Path("admin/platform/xingchi/response_stream.py")
FIXTURE = json.loads((REPO / "tests/fixtures/xingchi_observe_base.json").read_text(encoding="utf-8"))
CONTRACT = FIXTURE["contract"]
FIELDS = frozenset({"selection_reason", "owner_account_id", "selected_account_id",
                    "inflight_before", "inflight_after_hold", "inflight_after",
                    "inflight_account_id", "affinity_commit"})
LEASE_FIELDS = frozenset({"inflight_before", "inflight_after_hold", "inflight_after", "inflight_account_id"})
METHODS = ("selection", "lease_started", "lease_finished", "affinity_commit", "preparation")

from tests.helpers.xingchi_protocol import observation as observe


def routing(snapshot):
    return {key: value for key, value in snapshot.items() if key in FIELDS}


def selected(trace, account=17, reason="cold"):
    trace.selection({"selection_reason": reason, "owner_account_id": account,
                     "selected_account_id": account})


def function_nodes(tree):
    result = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            result[node.name] = node
        elif isinstance(node, ast.ClassDef):
            for method in node.body:
                if isinstance(method, ast.FunctionDef):
                    result[node.name + "." + method.name] = method
    return result


class CaptureWriter:
    def __init__(self):
        self.jobs = []
        self.trace = None

    def submit(self, job):
        if self.trace is not None:
            lock = self.trace._diagnostic_lock
            if not lock.acquire(blocking=False):
                raise AssertionError("writer submitted under diagnostic lock")
            lock.release()
        self.jobs.append(copy.deepcopy(job))
        return True


class RoutingSnapshotGates(unittest.TestCase):
    def setUp(self):
        self.original_writer = observe._writer
        self.original_enabled, self.original_dir = observe._enabled, observe._dir
        self.writer = CaptureWriter()
        observe._writer = self.writer
        observe._enabled = lambda: True
        observe._dir = lambda: Path("synthetic-observe")

    def tearDown(self):
        observe._writer = self.original_writer
        observe._enabled, observe._dir = self.original_enabled, self.original_dir

    def trace(self):
        trace = observe.RequestTrace("synthetic-session", mode="responses", stream=False)
        self.writer.trace = trace
        return trace

    def records(self):
        return [job["data"] for job in self.writer.jobs]

    def test_g01_positional_signature_contract(self):
        for name, arguments in {"selection": ["self", "decision"],
                                "lease_started": ["self", "before", "held", "account_id"],
                                "lease_finished": ["self", "after", "account_id"],
                                "affinity_commit": ["self", "result"]}.items():
            parameters = list(inspect.signature(getattr(observe.RequestTrace, name)).parameters.values())
            self.assertEqual([p.name for p in parameters], arguments)
            self.assertTrue(all(p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD for p in parameters))
        self.assertEqual(len(FIELDS), 8)

    def test_g02_real_trace_record_capture(self):
        trace = self.trace()
        trace.request({})
        selected(trace)
        self.assertIsNone(observe.safe(trace, "lease_started", 2, 3, 17))
        trace.attempt()
        self.assertIsNone(observe.safe(trace, "affinity_commit", "committed"))
        self.assertIsNone(observe.safe(trace, "lease_finished", 2, 17))
        trace.finish("eof")
        trace.finish("cancelled")
        request, response = self.records()
        self.assertEqual([record["kind"] for record in self.records()], ["request", "response"])
        self.assertEqual(routing(request), {})
        self.assertEqual(routing(response), {"selection_reason": "cold", "owner_account_id": 17,
            "selected_account_id": 17, "inflight_account_id": 17, "inflight_before": 2,
            "inflight_after_hold": 3, "inflight_after": 2, "affinity_commit": "committed"})
        self.assertEqual(response["attempts"], 1)
        self.assertEqual(request["trace"], response["trace"])
        self.assertEqual(request["request_record"], 1)
        self.assertEqual(response["schema"], 3)
        self.assertEqual(response["pid"], __import__("os").getpid())
        self.assertNotIn("synthetic-session", json.dumps(self.records()))
        self.assertTrue(all(job["directory"] == "synthetic-observe" for job in self.writer.jobs))

    def test_g03_retry_and_no_capacity_replace_snapshot(self):
        for no_capacity in (False, True):
            with self.subTest(no_capacity=no_capacity):
                self.writer.jobs.clear()
                trace = self.trace()
                trace.request({})
                selected(trace, 17)
                trace.lease_started(2, 2, 17)
                trace.attempt()
                trace.upstream_error(503)
                trace.affinity_commit("skipped_unsuccessful")
                trace.lease_finished(1, 17)
                if no_capacity:
                    trace.selection({"selection_reason": "no_capacity", "owner_account_id": None,
                                     "selected_account_id": None})
                else:
                    selected(trace, 23, "owner_expired")
                self.assertFalse(LEASE_FIELDS.intersection(trace._base()))
                self.assertNotIn("affinity_commit", trace._base())
                if not no_capacity:
                    trace.lease_started(4, 4, 23)
                    trace.attempt()
                    trace.lease_finished(9, 17)
                trace.finish("error" if no_capacity else "cancelled")
                final = self.records()[-1]
                self.assertNotIn("inflight_after", final)
                self.assertNotIn("affinity_commit", final)
                self.assertEqual(final["attempts"], 1 if no_capacity else 2)
                if no_capacity:
                    self.assertEqual(routing(final), {"selection_reason": "no_capacity"})
                else:
                    self.assertEqual(final["selected_account_id"], 23)
                    self.assertEqual(final["inflight_account_id"], 23)
                    self.assertEqual(final["inflight_before"], 4)
                    trace.lease_finished(4, 23)
                    trace.finish("cancelled")
                    self.assertNotIn("inflight_after", final)
                    self.assertEqual(self.records()[-1], final)
                    self.assertEqual(len(self.records()), 2)

    def test_g04_lifecycle_guards_and_first_result(self):
        trace = self.trace()
        trace.lease_finished(0, 17)
        trace.lease_started(0, 1, 17)
        trace.affinity_commit("committed")
        self.assertEqual(routing(trace._base()), {})
        selected(trace, 17)
        trace.lease_started(0, 1, 23)
        trace.lease_finished(0, 17)
        self.assertFalse(LEASE_FIELDS.intersection(trace._base()))
        trace.lease_started(2, 3, 17)
        trace.lease_started(8, 9, 17)
        trace.affinity_commit("rejected")
        trace.affinity_commit("committed")
        trace.lease_finished(6, 23)
        self.assertNotIn("inflight_after", trace._base())
        trace.lease_finished(2, 17)
        trace.lease_started(8, 9, 17)
        trace.lease_finished(7, 17)
        trace.affinity_commit("skipped_borrowed")
        self.assertEqual(trace._base()["inflight_before"], 2)
        self.assertEqual(trace._base()["inflight_after_hold"], 3)
        self.assertEqual(trace._base()["inflight_after"], 2)
        self.assertEqual(trace._base()["affinity_commit"], "rejected")
        prior = routing(trace._base())
        trace.selection(None)
        self.assertEqual(routing(trace._base()), prior)
        selected(trace, 23)
        trace.lease_started(4, 5, 23)
        trace.lease_finished(0, 17)
        self.assertNotIn("inflight_after", trace._base())
        trace.selection({})
        self.assertEqual(routing(trace._base()), {})

    def test_g05_strict_fields_privacy_and_mismatch_witnesses(self):
        numeric_fields = FIELDS - {"selection_reason", "affinity_commit"}
        valid = (0, 1, 10 ** 15)
        invalid = (-1, True, False, 1.0, "1", None, 10 ** 15 + 1, [], {})
        for field in numeric_fields:
            for value in (*valid, *invalid):
                with self.subTest(field=field, value=value):
                    clean = observe._clean_payload({field: value})
                    self.assertEqual(clean, {field: value} if type(value) is int and value in valid else {})
        for field in ("selection_reason", "affinity_commit"):
            self.assertNotIn(field, observe._clean_payload({}))
            for value in CONTRACT["output_fields"][field]["allowed"]:
                self.assertEqual(observe._clean_payload({field: value}), {field: value})
            for value in (None, True, 1, "unlisted", {"nested": "synthetic-private-marker"}):
                self.assertEqual(observe._clean_payload({field: value}), {field: "other"})
        for index in range(3):
            for value in invalid:
                trace = self.trace()
                selected(trace)
                arguments = [2, 3, 17]
                arguments[index] = value
                trace.lease_started(*arguments)
                self.assertFalse(LEASE_FIELDS.intersection(trace._base()))
        for index in range(2):
            for value in invalid:
                trace = self.trace()
                selected(trace)
                trace.lease_started(2, 3, 17)
                arguments = [2, 17]
                arguments[index] = value
                trace.lease_finished(*arguments)
                self.assertNotIn("inflight_after", trace._base())
        zero = self.trace()
        selected(zero, 0)
        zero.lease_started(0, 0, 0)
        zero.lease_finished(0, 0)
        self.assertEqual(zero._base()["inflight_after"], 0)
        self.assertEqual(zero._base()["inflight_account_id"], 0)
        trace = self.trace()
        poison = {field: "synthetic-private-marker" for field in CONTRACT["forbidden_new_outputs"]}
        poison.update({"selection_reason": "cold", "selected_account_id": 17,
                       "owner_account_id": None, "trace": "synthetic-private-marker",
                       "body": {"items": 99}, "tools": 99})
        trace.selection(poison)
        poison["selected_account_id"] = 23
        self.assertEqual(routing(trace._base()), {"selection_reason": "cold", "selected_account_id": 17})
        self.assertEqual(trace._routing, {"selection_reason": "cold", "selected_account_id": 17})
        trace.lease_started(2, 3, 17)
        trace.affinity_commit({"result": "synthetic-private-marker"})
        trace.finish("cancelled")
        self.assertNotIn("synthetic-private-marker", json.dumps(self.records()))
        self.assertEqual(self.records()[-1]["affinity_commit"], "other")
        self.writer.jobs.clear()
        observe.record("response", {"inflight_before": "3", "selected_account_id": 10 ** 15 + 1,
                                    "affinity_commit": "unlisted", "binding_token": ["synthetic-private-marker"]})
        self.assertEqual(routing(self.records()[0]), {"affinity_commit": "other"})
        self.assertNotIn("binding_token", self.records()[0])

        class WrongSelection:
            called = False
            def selection(self, reason, owner_id, selected_id):
                self.called = True
        class WrongStart:
            value = None
            def lease_started(self, account_id, before, held):
                self.value = (account_id, before, held)
        class WrongFinish:
            value = None
            def lease_finished(self, account_id, after):
                self.value = (account_id, after)
        class WrongCommit:
            called = False
            def affinity_commit(self, state):
                state.get("result")
                self.called = True
        class WrongKeywordStart:
            called = False
            def lease_started(self, before, held, *, account_id):
                self.called = True
        wrong_selection, wrong_start, wrong_finish = WrongSelection(), WrongStart(), WrongFinish()
        wrong_commit, wrong_keyword = WrongCommit(), WrongKeywordStart()
        self.assertIsNone(observe.safe(wrong_selection, "selection", {"selected_account_id": 17}))
        self.assertFalse(wrong_selection.called)
        self.assertIsNone(observe.safe(wrong_start, "lease_started", 2, 3, 17))
        self.assertEqual(wrong_start.value, (2, 3, 17))
        self.assertNotEqual(wrong_start.value, (17, 2, 3))
        self.assertIsNone(observe.safe(wrong_finish, "lease_finished", 0, 17))
        self.assertEqual(wrong_finish.value, (0, 17))
        self.assertNotEqual(wrong_finish.value, (17, 0))
        self.assertIsNone(observe.safe(wrong_commit, "affinity_commit", "rejected"))
        self.assertFalse(wrong_commit.called)
        self.assertIsNone(observe.safe(wrong_keyword, "lease_started", 2, 3, 17))
        self.assertFalse(wrong_keyword.called)
        actual = self.trace()
        selected(actual)
        observe.safe(actual, "lease_started", 2, 3, 17)
        observe.safe(actual, "affinity_commit", "rejected")
        observe.safe(actual, "lease_finished", 0, 17)
        self.assertEqual(actual._base()["inflight_account_id"], 17)
        self.assertEqual(actual._base()["inflight_after"], 0)
        self.assertEqual(actual._base()["affinity_commit"], "rejected")

    def test_g06_two_threads_64_barrier_rounds(self):
        trace = self.trace()
        barrier = threading.Barrier(2)
        failures, snapshots = [], []
        result_lock = threading.Lock()
        def worker(worker_id):
            try:
                for iteration in range(64):
                    account = 1000 + iteration * 2 + worker_id
                    barrier.wait(timeout=1)
                    selected(trace, account)
                    barrier.wait(timeout=1)
                    trace.lease_started(iteration, iteration, account)
                    barrier.wait(timeout=1)
                    snapshot = trace._base()
                    diagnostic = routing(snapshot)
                    if "inflight_account_id" in diagnostic:
                        self.assertEqual(diagnostic["inflight_account_id"], diagnostic["selected_account_id"])
                    self.assertLessEqual(len(diagnostic), 8)
                    snapshot["selected_account_id"] = -1
                    snapshot["inflight_account_id"] = -1
                    current = trace._base()
                    self.assertNotEqual(current.get("selected_account_id"), -1)
                    self.assertNotEqual(current.get("inflight_account_id"), -1)
                    with result_lock:
                        snapshots.append(diagnostic)
                    barrier.wait(timeout=1)
            except BaseException as exc:
                with result_lock:
                    failures.append(type(exc).__name__ + ": " + str(exc))
                barrier.abort()
        threads = [threading.Thread(target=worker, args=(index,), daemon=True) for index in (0, 1)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
        alive = [thread.is_alive() for thread in threads]
        if any(alive):
            barrier.abort()
        self.assertFalse(any(alive), "bounded worker join timed out")
        self.assertEqual(failures, [])
        self.assertEqual(len(snapshots), 128)
        self.assertEqual(self.writer.jobs, [])

    def test_g06_writer_reader_overlap(self):
        trace = self.trace()
        barrier = threading.Barrier(2)
        writer_holds = threading.Event()
        reader_attempted = threading.Event()
        failures, snapshots, contentions = [], [], []
        threads = []

        class ProbeLock:
            def __init__(self):
                self.inner = threading.Lock()
                self.armed = False

            def __enter__(self):
                if threading.current_thread() is threads[1]:
                    if not writer_holds.wait(timeout=1):
                        raise AssertionError("writer did not reach armed mutation")
                    acquired = self.inner.acquire(blocking=False)
                    if acquired:
                        self.inner.release()
                        reader_attempted.set()
                        raise AssertionError("reader did not overlap a held mutation lock")
                    contentions.append(True)
                    reader_attempted.set()
                    self.inner.acquire()
                else:
                    self.inner.acquire()
                    if self.armed:
                        self.armed = False
                        writer_holds.set()
                        if not reader_attempted.wait(timeout=1):
                            self.inner.release()
                            raise AssertionError("reader did not attempt overlapping snapshot")
                return self

            def __exit__(self, *_):
                self.inner.release()

        probe = ProbeLock()
        trace._diagnostic_lock = probe

        def writer():
            try:
                for iteration in range(64):
                    writer_holds.clear()
                    reader_attempted.clear()
                    probe.armed = True
                    barrier.wait(timeout=1)
                    selected(trace, 2000 + iteration)
                    trace.lease_started(iteration, iteration, 2000 + iteration)
                    barrier.wait(timeout=1)
            except BaseException as exc:
                failures.append(type(exc).__name__ + ": " + str(exc))
                barrier.abort()

        def reader():
            try:
                for _ in range(64):
                    barrier.wait(timeout=1)
                    snapshot = routing(trace._base())
                    if "inflight_account_id" in snapshot:
                        self.assertEqual(snapshot["inflight_account_id"], snapshot["selected_account_id"])
                    snapshots.append(snapshot)
                    barrier.wait(timeout=1)
            except BaseException as exc:
                failures.append(type(exc).__name__ + ": " + str(exc))
                barrier.abort()

        threads.extend([threading.Thread(target=writer, daemon=True), threading.Thread(target=reader, daemon=True)])
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
        alive = [thread.is_alive() for thread in threads]
        if any(alive):
            barrier.abort()
        self.assertFalse(any(alive), "bounded overlapping workers timed out")
        self.assertEqual(failures, [])
        self.assertEqual(len(contentions), 64)
        self.assertEqual(len(snapshots), 64)
        self.assertEqual(self.writer.jobs, [])

    def test_g07_cancellation_before_and_after_cleanup(self):
        trace = self.trace()
        trace.request({})
        selected(trace)
        trace.lease_started(2, 3, 17)
        trace.affinity_commit("skipped_unsuccessful")
        trace.lease_finished(2, 17)
        trace.finish("cancelled")
        self.assertEqual(self.records()[-1]["inflight_after"], 2)
        self.assertEqual(self.records()[-1]["status"], "cancelled")
        trace.finish("cancelled")
        self.assertEqual(len(self.records()), 2)
        self.writer.jobs.clear()
        trace = self.trace()
        trace.request({})
        trace.finish("cancelled")
        final = copy.deepcopy(self.records()[-1])
        self.assertEqual(routing(final), {})
        selected(trace, 23)
        trace.lease_started(2, 3, 23)
        trace.affinity_commit("skipped_unsuccessful")
        trace.lease_finished(2, 23)
        trace.finish("cancelled")
        self.assertEqual(self.records()[-1], final)
        self.assertNotIn("inflight_after", final)
        self.assertNotIn("selection_reason", final)
        self.assertEqual([record["kind"] for record in self.records()], ["request", "response"])

    def test_g08_source_preservation_fixed_state_and_dependencies(self):
        baseline_base = ast.parse(FIXTURE["request_trace_base"]).body[0]
        current = ast.parse((REPO / PRODUCT).read_text(encoding="utf-8"))
        current_functions = function_nodes(current)
        self.assertEqual(set(current_functions) - set(FIXTURE["function_names"]), {"RequestTrace." + name for name in METHODS})
        allowed = {"_clean_payload", "RequestTrace.__init__", "RequestTrace._base",
                   *{"RequestTrace." + name for name in METHODS}}
        for name in set(FIXTURE["function_names"]) - allowed:
            actual = hashlib.sha256(ast.dump(current_functions[name]).encode()).hexdigest()
            self.assertEqual(actual, FIXTURE["unchanged_function_ast_sha256"][name], name)
        original_clean = current_functions["_clean_payload"]
        new_loops = [node for node in original_clean.body if isinstance(node, ast.For)
                     and (ast.unparse(node.target) == "(field, allowed)" or (
                         ast.unparse(node.target) == "field" and isinstance(node.iter, ast.Tuple)
                         and set(ast.literal_eval(node.iter)) == FIELDS - {"selection_reason", "affinity_commit"}))]
        self.assertEqual(len(new_loops), 2)
        original_clean.body = [node for node in original_clean.body if node not in new_loops]
        original_init = current_functions["RequestTrace.__init__"]
        state_names = {"_diagnostic_lock", "_routing", "_lease", "_preparation", "_lease_account_id",
                       "_lease_started", "_lease_finished"}
        new_assignments = [node for node in original_init.body if isinstance(node, ast.Assign) and any(
            isinstance(child, ast.Attribute) and child.attr in state_names for target in node.targets for child in ast.walk(target))]
        self.assertEqual(len(new_assignments), 5)
        original_init.body = [node for node in original_init.body if node not in new_assignments]
        trace_class = next(node for node in current.body if isinstance(node, ast.ClassDef) and node.name == "RequestTrace")
        trace_class.body = [baseline_base if isinstance(node, ast.FunctionDef) and node.name == "_base" else node
                            for node in trace_class.body if not isinstance(node, ast.FunctionDef) or node.name not in METHODS]
        self.assertEqual(hashlib.sha256(ast.dump(current).encode()).hexdigest(), FIXTURE["module_ast_sha256"])
        trace = self.trace()
        before = set(vars(trace))
        selected(trace)
        trace.lease_started(2, 3, 17)
        trace.affinity_commit("committed")
        trace.lease_finished(2, 17)
        self.assertEqual(set(vars(trace)), before)
        self.assertLessEqual(len(trace._routing) + len(trace._lease), 8)
        self.assertTrue(all(type(value) in (int, str) for value in (*trace._routing.values(), *trace._lease.values())))
        self.assertEqual(set(trace._routing) | set(trace._lease), FIELDS)
        trace.preparation({"before": 105, "after": 88, "folded": 17})
        self.assertEqual(trace._preparation, {"before": 105, "after": 88, "folded": 17})
        self.assertFalse(FIELDS.intersection(observe._SCALARS))
        for name in (*METHODS, "_base"):
            method = current_functions["RequestTrace." + name]
            for locked in (node for node in ast.walk(method) if isinstance(node, ast.With)):
                calls = [ast.unparse(node.func) for statement in locked.body for node in ast.walk(statement) if isinstance(node, ast.Call)]
                self.assertTrue(set(calls) <= {"dict", "self._routing.get"}, (name, calls))
        # 按字节算哈希会被 git 的换行策略带偏：Windows 上 core.autocrlf=true
        # 时 checkout 出来是 CRLF，同一份文件在 Linux CI 上是 LF，
        # 断言会只在本地挂。这里统一折成 LF 再算，语义仍是「文件内容没被改」。
        dependency_bytes = (REPO / DEPENDENCY).read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(hashlib.sha256(dependency_bytes).hexdigest(), FIXTURE["response_stream_sha256"])
        self.assertEqual(Path(inspect.getfile(observe.terminal_status)).resolve(), REPO / DEPENDENCY)
        self.assertEqual(Path(observe.__file__).resolve(), REPO / PRODUCT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
