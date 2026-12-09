"""Audit 2026-11-26 regression locks — deployment batch.

* O-03 (P2): ``reconcile_driver_task`` completed a post-reboot driver task
  on MAJOR-VERSION MATCH ALONE — a target major coinciding with the
  still-running driver's major (patch-level upgrade) completed the task
  without any reboot having happened. The task now records the pre-reboot
  ``boot_id`` at start; reconcile only completes when the boot id changed
  (a reboot actually happened) AND the major matches. Tasks recorded
  before this fix carry no boot_id and keep the legacy major-only check.
* P-08 (P3): the deployment task store's in-memory ``_tasks``/``_tails``
  tables grew unbounded — ``_persist_locked`` wrote only the newest
  MAX_TASKS records to the file, but finished tasks accumulated in memory
  for the whole process lifetime. Terminal tasks beyond the cap are now
  evicted oldest-first; live (queued/running/awaiting_reboot) tasks are
  never pruned.
* P-06 (P3): ``VllmAccessLogCore._by_ip`` held one aggregate per distinct
  client IP forever — a long vLLM session behind a NAT grows it without
  bound. It is capped (BY_IP_CAP) and evicts the least-recently-seen
  aggregate.
"""

import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from backend.service import deployment_entry as entry
from backend.service.deployment_common import TERMINAL_STATUSES
from backend.service.deployment_task_ctx import Task
from backend.service.deployment_task_manager import DeploymentTaskManager
from backend.service.vllm_access_log_core import BY_IP_CAP, VllmAccessLogCore


def _fake_state():
    state = {
        "mirrors": {"pypi": "", "hf": ""},
        "selected": {"driver": "", "cuda": "", "cuda_install_system": True,
                     "vllm_version": "", "vllm_runtime": "builtin"},
        "snapshots": {
            "driver": {"current_pkg": "", "previous_pkg": "", "previous_version": ""},
            "cuda": {"installed_version": "", "toolkit_path": ""},
            "vllm": {"version": "", "previous_version": "", "venv": ""},
        },
        "history": [],
    }
    return state


class _FakeTaskManager:
    def __init__(self):
        self.created: list[Task] = []
        self.submitted: list[tuple[Task, object]] = []
        self.completed: list[str] = []

    def create(self, kind, title, steps):
        task = Task(f"dep_test_{len(self.created)}", kind, title, steps)
        self.created.append(task)
        return task

    def submit(self, task, runner):
        self.submitted.append((task, runner))

    def supersede_awaiting_driver(self):
        pass

    def pending_driver_task(self):
        return None

    def complete_driver(self, task):
        task.status = "success"
        task.finished_at = "2026-11-26T00:00:00"
        self.completed.append(task.id)

    def log(self, task_id, message):
        pass


class _FakeExecutor:
    def __init__(self, driver_line: str = "615.30.01"):
        self.driver_line = driver_line
        self.calls: list[str] = []

    def get_driver_list(self):
        return {"success": True,
                "current_driver": "550.127.05",
                "drivers": [{"package": "nvidia-driver-615-server-open",
                             "version": 615}]}

    def list_installed_driver_packages(self):
        return {"packages": [{"name": "nvidia-driver-550-server"}]}

    def execute(self, cmd, timeout=None, **kw):
        self.calls.append(cmd)
        if "boot_id" in cmd:
            return {"success": True, "stdout": "boot-pre-reboot\n", "stderr": ""}
        return {"success": True,
                "stdout": f"{self.driver_line}\nBOOTID=boot-post-reboot\n",
                "stderr": ""}


class TestO03DriverBootId(unittest.TestCase):
    """The post-reboot verify must prove a reboot happened (boot id
    changed) — not merely that the major matches."""

    def _start_task_patched(self, executor):
        mgr = _FakeTaskManager()
        ds_facade = MagicMock()
        ds_facade.task_manager = mgr
        state = _fake_state()
        ds_facade.deployment_state = MagicMock()
        ds_facade.deployment_state.get.return_value = state
        with patch.object(entry, "_require_remote"), \
                patch.object(entry, "_reject_inflight"), \
                patch.object(entry, "get_remote_executor",
                             return_value=executor), \
                patch.object(entry, "_ds", ds_facade):
            task = entry.start_driver_task("nvidia-driver-615-server-open")
        return task, mgr, ds_facade

    def test_start_driver_task_records_boot_id(self):
        executor = _FakeExecutor()
        task, mgr, ds_facade = self._start_task_patched(executor)
        self.assertEqual(task.result["boot_id"], "boot-pre-reboot")
        self.assertEqual(task.result["target_major"], 615)
        self.assertEqual(len(mgr.submitted), 1)
        # The snapshot/selection writes still happened.
        ds_facade.deployment_state.set_snapshot.assert_called_once()
        ds_facade.deployment_state.update_section.assert_called_once()

    def test_start_driver_task_boot_probe_failure_keeps_empty_id(self):
        executor = _FakeExecutor()

        def failing_execute(cmd, timeout=None, **kw):
            raise OSError("ssh down")

        executor.execute = failing_execute
        # get_driver_list / list_installed_driver_packages still succeed,
        # only the boot_id probe (executor.execute) fails -> "".
        task, _mgr, _ds = self._start_task_patched(executor)
        self.assertEqual(task.result["boot_id"], "")

    def _reconcile(self, task_result: dict, stdout: str):
        mgr = _FakeTaskManager()
        task = Task("dep_test_1", "driver", "Apply driver", ["s"])
        task.status = "awaiting_reboot"
        task.result = task_result
        mgr.pending = task

        def pending():
            return mgr.pending

        executor = MagicMock()
        executor.execute.return_value = {"success": True, "stdout": stdout,
                                         "stderr": ""}
        ds_facade = MagicMock()
        ds_facade.task_manager = _MgrProxy(mgr, pending)
        ds_facade.deployment_state = MagicMock()
        with patch.object(entry, "get_remote_executor", return_value=executor), \
                patch.object(entry, "_ds", ds_facade):
            entry.reconcile_driver_task()
        return mgr, task

    def test_reconcile_refuses_when_boot_id_unchanged(self):
        # The major matches the target, but the boot id did not change —
        # no reboot happened, so the task must stay pending.
        mgr, task = self._reconcile(
            {"package": "nvidia-driver-615-server-open",
             "target_major": 615, "boot_id": "boot-post-reboot"},
            "615.30.01\nBOOTID=boot-post-reboot\n")
        self.assertEqual(task.status, "awaiting_reboot")
        self.assertEqual(mgr.completed, [])

    def test_reconcile_completes_when_boot_changed_and_major_matches(self):
        mgr, task = self._reconcile(
            {"package": "nvidia-driver-615-server-open",
             "target_major": 615, "boot_id": "boot-pre-reboot"},
            "615.30.01\nBOOTID=boot-post-reboot\n")
        self.assertEqual(task.status, "success")
        self.assertEqual(mgr.completed, [task.id])

    def test_reconcile_legacy_task_without_boot_id_uses_major_only(self):
        # Tasks recorded before the fix carry no boot_id — the legacy
        # major-only check must still complete them (no stranded tasks).
        mgr, task = self._reconcile(
            {"package": "nvidia-driver-615-server-open",
             "target_major": 615},
            "615.30.01\nBOOTID=boot-post-reboot\n")
        self.assertEqual(task.status, "success")
        self.assertEqual(mgr.completed, [task.id])

    def test_reconcile_refuses_when_boot_probe_missing(self):
        # boot_id was recorded but the probe output lacks the BOOTID line
        # (e.g. read failed) — cannot prove a reboot, so stay pending.
        mgr, task = self._reconcile(
            {"package": "nvidia-driver-615-server-open",
             "target_major": 615, "boot_id": "boot-pre-reboot"},
            "615.30.01\n")
        self.assertEqual(task.status, "awaiting_reboot")
        self.assertEqual(mgr.completed, [])


class _MgrProxy:
    """Wraps _FakeTaskManager with the pending_driver_task closure."""

    def __init__(self, inner, pending_fn):
        self._inner = inner
        self._pending_fn = pending_fn
        self.completed = inner.completed

    def pending_driver_task(self):
        return self._pending_fn()

    def complete_driver(self, task):
        self._inner.complete_driver(task)

    def log(self, task_id, message):
        pass


class TestP08TaskPrune(unittest.TestCase):
    """In-memory task tables must stay bounded at MAX_TASKS; live tasks
    (incl. awaiting_reboot) are never pruned."""

    def _make_mgr(self):
        mgr = DeploymentTaskManager.__new__(DeploymentTaskManager)
        import threading
        mgr._lock = threading.RLock()
        mgr._tasks = {}
        mgr._cancel = {}
        mgr._threads = {}
        mgr._tails = {}
        return mgr

    def _seed(self, mgr, n_terminal: int, created_at_base: datetime):
        base = created_at_base
        for i in range(n_terminal):
            t = Task(f"term_{i:03d}", "vllm", "x", ["s"])
            t.status = "success"
            t.created_at = (base + timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%S")
            mgr._tasks[t.id] = t
        live = Task("live_1", "driver", "pending reboot", ["s"])
        live.status = "awaiting_reboot"
        live.created_at = base.strftime("%Y-%m-%dT%H:%M:%S")
        mgr._tasks[live.id] = live
        return live

    def test_terminal_tasks_beyond_cap_evicted_oldest_first(self):
        mgr = self._make_mgr()
        base = datetime(2026, 11, 26, 0, 0, 0)
        self._seed(mgr, mgr.MAX_TASKS + 5, base)
        with mgr._lock:
            mgr._prune_locked()
        self.assertLessEqual(len(mgr._tasks), mgr.MAX_TASKS)
        self.assertIn("live_1", mgr._tasks, "awaiting_reboot task must never be pruned")
        # The 5 oldest terminal tasks were evicted.
        for i in range(5):
            self.assertNotIn(f"term_{i:03d}", mgr._tasks)
        # The newest terminal tasks survive.
        for i in range(mgr.MAX_TASKS + 5 - 5, mgr.MAX_TASKS + 5):
            self.assertIn(f"term_{i:03d}", mgr._tasks)

    def test_no_prune_within_cap(self):
        mgr = self._make_mgr()
        base = datetime(2026, 11, 26, 0, 0, 0)
        self._seed(mgr, mgr.MAX_TASKS - 1, base)
        before = dict(mgr._tasks)
        with mgr._lock:
            mgr._prune_locked()
        self.assertEqual(mgr._tasks, before)

    def test_persist_prunes_and_keeps_live(self):
        # _persist_locked calls _prune_locked — the long-running-process
        # leak was fed by every persist, so the cap must hold there too.
        mgr = self._make_mgr()
        base = datetime(2026, 11, 26, 0, 0, 0)
        self._seed(mgr, mgr.MAX_TASKS + 3, base)
        with patch("backend.service.deployment_task_store.os.makedirs"), \
                patch("backend.service.deployment_task_store.os.replace"), \
                patch("builtins.open", MagicMock()), mgr._lock:
            mgr._persist_locked()
        self.assertLessEqual(len(mgr._tasks), mgr.MAX_TASKS)
        self.assertIn("live_1", mgr._tasks)

    def test_terminal_statuses_match_common(self):
        # Guard: the prune decision keys off deployment_common.TERMINAL_STATUSES.
        for status in TERMINAL_STATUSES:
            self.assertIn(status, ("success", "failed", "cancelled", "interrupted"))


class TestP06ByIpCap(unittest.IsolatedAsyncioTestCase):
    """_by_ip is capped at BY_IP_CAP; the least-recently-seen IP is evicted."""

    async def test_by_ip_bounded_and_lru_evicted(self):
        core = VllmAccessLogCore()
        for i in range(BY_IP_CAP + 50):
            core.record(f"10.0.{i // 256}.{i % 256}", "GET", "/v1/models", 200)
        self.assertLessEqual(len(core._by_ip), BY_IP_CAP)
        # The 50 oldest IPs were evicted; the newest remain.
        self.assertNotIn("10.0.0.0", core._by_ip)
        self.assertIn(f"10.0.{(BY_IP_CAP + 49) // 256}.{(BY_IP_CAP + 49) % 256}",
                      core._by_ip)

    async def test_connections_respects_cap(self):
        core = VllmAccessLogCore()
        for i in range(BY_IP_CAP + 5):
            core.record(f"10.1.0.{i}", "GET", "/health", 200)
        rows = core.connections(limit=100)
        self.assertLessEqual(len(rows), BY_IP_CAP)


class TestP05RouteCaching(unittest.IsolatedAsyncioTestCase):
    """/state, /drivers and /preflight must ride the shared TTL cache:
    the second poll within the TTL re-pays no SSH probe, and an
    in-flight pipeline bypasses the cache (live progress)."""

    async def test_state_second_poll_is_cached(self):
        from backend.api import deployment_routes_tasks as routes

        calls = {"n": 0}

        async def fake_probe(fn, timeout=45):
            calls["n"] += 1
            return {"success": True, "current_driver": "615.30.01"}

        cfg = MagicMock(host="10.1.1.1", ssh_port=22, ssh_username="uforce")
        with patch.object(routes, "_probe_in_thread", new=fake_probe), \
                patch.object(routes._dep, "get_remote_executor"), \
                patch.object(routes._dep, "config_manager") as cm, \
                patch.object(routes, "any_task_inflight", return_value=False):
            cm.get_config.return_value = cfg
            r1 = await routes.get_state()
            r2 = await routes.get_state()
        self.assertEqual(calls["n"], 1, "the 5s poll must not re-probe per tick")
        self.assertIs(r1, r2, "the TTL cache serves the same payload object")
        self.assertEqual(r1["current_driver_major"], 615)

    async def test_state_inflight_pipeline_bypasses_cache(self):
        from backend.api import deployment_routes_tasks as routes

        calls = {"n": 0}

        async def fake_probe(fn, timeout=45):
            calls["n"] += 1
            return {"success": True, "current_driver": "615.30.01"}

        cfg = MagicMock(host="10.1.1.1", ssh_port=22, ssh_username="uforce")
        with patch.object(routes, "_probe_in_thread", new=fake_probe), \
                patch.object(routes._dep, "get_remote_executor"), \
                patch.object(routes._dep, "config_manager") as cm, \
                patch.object(routes, "any_task_inflight", return_value=True):
            cm.get_config.return_value = cfg
            await routes.get_state()
            await routes.get_state()
        self.assertEqual(calls["n"], 2, "an in-flight pipeline must stay live")

    async def test_drivers_second_poll_is_cached(self):
        from backend.api import deployment_routes_driver as routes

        calls = {"n": 0}

        async def fake_probe(fn, timeout=45):
            calls["n"] += 1
            return {"success": True, "current_driver": "615.30.01",
                    "drivers": [{"package": "nvidia-driver-615-server-open",
                                 "version": 615}],
                    "installed_packages": ["nvidia-driver-615-server-open"],
                    "gpu_models": ["NVIDIA H100"]}

        with patch.object(routes, "_probe_in_thread", new=fake_probe), \
                patch.object(routes, "_require_remote"), \
                patch.object(routes._dep, "get_remote_executor"), \
                patch.object(routes.ds, "reconcile_driver_task", lambda: None), \
                patch.object(routes, "any_task_inflight", return_value=False):
            r1 = await routes.get_drivers()
            r2 = await routes.get_drivers()
        self.assertEqual(calls["n"], 1)
        self.assertIs(r1, r2)
        self.assertEqual(r1["current_major"], 615)
        self.assertTrue(r1["drivers"][0]["installed"])

    async def test_preflight_second_poll_is_cached(self):
        from backend.api import deployment_routes_env as routes

        calls = {"n": 0}

        async def fake_probe(fn, timeout=75):
            calls["n"] += 1
            return {"success": True, "os": "Ubuntu 24.04.2 LTS",
                    "kernel": "6.8.0-40-generic",
                    "gpus": [{"name": "NVIDIA H100", "driver": "615.30.01"}],
                    "cuda": "13.0", "python": "3.12.3", "uv": "0.7.0",
                    "disk": ["50000000000"], "driver_tool": True,
                    "net": {"https://pypi.org/simple/": "200"}}

        with patch.object(routes, "_probe_in_thread", new=fake_probe), \
                patch.object(routes, "_require_remote"), \
                patch.object(routes._dep, "get_remote_executor"), \
                patch.object(routes, "any_task_inflight", return_value=False):
            r1 = await routes.get_preflight()
            r2 = await routes.get_preflight()
        self.assertEqual(calls["n"], 1)
        self.assertIs(r1, r2)
        self.assertTrue(r1["ok"])


if __name__ == "__main__":
    unittest.main()
