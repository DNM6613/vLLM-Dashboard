import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from backend.api import deployment as api_dep
from backend.executor.remote import deployment_ops as ops
from backend.service import deployment_service as ds

SAMPLE_DRIVERS_RAW = """
ERROR:root:could not get a device
== /sys/devices/pci0000:65/0000:65:00.0/nvme ==
  modalias : pci:v000010DEd00002685sv000010DE
  vendor   : 0x10de "NVIDIA Corporation"
  model    : NVIDIA GeForce RTX 5090
  driver   : nvidia-driver-570-server - distro supported
  driver   : nvidia-driver-580 - distro supported
  driver   : nvidia-driver-570-open - distro supported
  driver   : nvidia-driver-580-open - distro supported
== /sys/devices/pci0000:66/0000:66:00.0/nvme ==
  modalias : pci:v000010DEd00002685sv000010DE
  vendor   : 0x10de "NVIDIA Corporation"
  model    : NVIDIA GeForce RTX 5090
  driver   : nvidia-driver-580 - distro supported
  driver   : nvidia-driver-580-open - distro supported
  driver   : nvidia-driver-565 - distro third-party
  driver   : nouveau - xfree86-v4-3.0.x
"""


class TestParseUbuntuDrivers(unittest.TestCase):
    def test_parses_models_and_dedupes_across_gpus(self):
        result = ops.parse_ubuntu_drivers(SAMPLE_DRIVERS_RAW)
        self.assertEqual(result["gpu_models"], ["NVIDIA GeForce RTX 5090"])
        packages = [r["package"] for r in result["drivers"]]
        # nvidia-driver-580 / -open are listed per GPU but deduped to one row
        self.assertEqual(packages, [
            "nvidia-driver-570-server",
            "nvidia-driver-580",
            "nvidia-driver-570-open",
            "nvidia-driver-580-open",
            "nvidia-driver-565",
            "nouveau",
        ])

    def test_versions_tags_and_flags(self):
        rows = {r["package"]: r for r in ops.parse_ubuntu_drivers(SAMPLE_DRIVERS_RAW)["drivers"]}
        server = rows["nvidia-driver-570-server"]
        self.assertEqual(server["version"], 570)
        tag_keys = [t["key"] for t in server["tags"]]
        self.assertIn("version", tag_keys)
        self.assertIn("server", tag_keys)
        self.assertIn("distro", tag_keys)
        self.assertFalse(server["nouveau"])

        open_row = rows["nvidia-driver-580-open"]
        self.assertIn("open", [t["key"] for t in open_row["tags"]])
        self.assertEqual(open_row["attrs"], ["distro"])

        legacy = rows["nvidia-driver-565"]
        self.assertEqual(legacy["attrs"], ["distro", "third-party"])
        self.assertFalse(legacy["recommended"])

        nouveau = rows["nouveau"]
        self.assertIsNone(nouveau["version"])
        self.assertTrue(nouveau["nouveau"])

    def test_recommended_flag_from_attrs(self):
        raw = "  driver   : nvidia-driver-580 - distro recommended\n"
        rows = ops.parse_ubuntu_drivers(raw)["drivers"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["recommended"])
        self.assertEqual(rows[0]["version"], 580)


# Live capture from the AI server (2026-09-17): `modalias` / `vendor` lines
# are NOT indented on this host, `nvidia-driver-open` is a versionless meta
# entry. In the dpkg section `nvidia-driver-595` has status `un` (never
# installed — dpkg-query -W still lists it) while only
# `nvidia-driver-595-open` is genuinely installed (ii).
LIVE_DRIVER_PROBE_OUTPUT = """== /sys/devices/pci0000:c0/0000:c0:01.1/0000:c1:00.0 ==
modalias : pci:v000010DEd00002D04sv00001043sd00008A11bc03sc00i00
vendor   : NVIDIA Corporation
model    : GB206 [GeForce RTX 5060 Ti]
driver   : nvidia-driver-610 - distro non-free
driver   : nvidia-driver-595 - distro non-free
driver   : nvidia-driver-595-open - distro non-free recommended
driver   : nvidia-driver-595-server - distro non-free
driver   : nvidia-driver-595-server-open - distro non-free
driver   : nvidia-driver-open - third-party non-free
driver   : xserver-xorg-video-nouveau - distro free builtin
---VDB_SEP---
595.91.07
---VDB_SEP2---
nvidia-driver-595\tunknown ok not-installed
nvidia-driver-595-open\tinstall ok installed
nvidia-driver-binary\tunknown ok not-installed
DONE
"""


class _FakeExecutor:
    def __init__(self, stdout: str):
        self._stdout = stdout

    def execute(self, command, timeout=None, stdin_data=None):
        return {"success": True, "stdout": self._stdout, "stderr": "", "returncode": 0}


class TestGetDriverList(unittest.TestCase):
    def _probe(self, stdout: str):
        import types

        return types.MethodType(
            ops.DeploymentOps.get_driver_list, _FakeExecutor(stdout))()

    def test_parses_live_probe_output(self):
        res = self._probe(LIVE_DRIVER_PROBE_OUTPUT)
        self.assertTrue(res["success"])
        self.assertEqual(res["current_driver"], "595.91.07")
        # only the genuinely installed (ii) variant survives: the bare
        # nvidia-driver-595 has status `un` (never installed, yet listed
        # by dpkg-query -W), and nvidia-driver-binary is not a row in the
        # ubuntu-drivers list
        self.assertEqual(res["installed_packages"], ["nvidia-driver-595-open"])
        self.assertEqual(res["gpu_models"], ["GB206 [GeForce RTX 5060 Ti]"])
        rows = {r["package"]: r for r in res["drivers"]}
        self.assertEqual(rows["nvidia-driver-595"]["version"], 595)
        self.assertTrue(rows["nvidia-driver-595-open"]["recommended"])
        self.assertIsNone(rows["nvidia-driver-open"]["version"])
        self.assertTrue(rows["xserver-xorg-video-nouveau"]["nouveau"])

    def test_missing_dpkg_section_yields_empty_packages(self):
        stdout = (
            "driver   : nvidia-driver-580 - distro supported\n"
            "---VDB_SEP---\n580.65.06\nDONE\n")
        res = self._probe(stdout)
        self.assertEqual(res["current_driver"], "580.65.06")
        self.assertEqual(res["installed_packages"], [])


class TestValidationHelpers(unittest.TestCase):
    def test_venv_name_validation(self):
        for valid in (".vllm", "~/envs/vllm", "/opt/vllm", "my-env_1"):
            ds._validate_venv_name(valid)  # must not raise
        for invalid in ("", "a b", "a" * 129, "env;rm", "../x", "a/../b"):
            with self.assertRaises(ds.DeploymentError, msg=invalid):
                ds._validate_venv_name(invalid)

    def test_resolve_venv_path(self):
        self.assertEqual(ds._resolve_venv_path(".vllm"), "$HOME/.vllm")
        self.assertEqual(ds._resolve_venv_path("~/.vllm"), "$HOME/.vllm")
        self.assertEqual(ds._resolve_venv_path("~"), "$HOME")
        self.assertEqual(ds._resolve_venv_path("/abs/path"), "/abs/path")

    def test_major_driver_version(self):
        self.assertEqual(ds._major_driver_version("570.86.15"), 570)
        self.assertIsNone(ds._major_driver_version(""))
        self.assertIsNone(ds._major_driver_version("garbage"))

    def test_suggest_error(self):
        self.assertIn("mirror", ds._suggest_error("curl: (28) timed out").lower())
        self.assertIn("apt/dpkg", ds._suggest_error("Could not get lock: /var/lib/dpkg/lock"))
        self.assertIn("disk", ds._suggest_error("No space left on device"))
        self.assertIn("sudo", ds._suggest_error("sudo: a password is required"))
        self.assertEqual(ds._suggest_error("something else entirely"), "")

    def test_compat_tables(self):
        # NVIDIA CUDA Toolkit release notes, "Corresponding Driver Versions"
        # (Linux x86_64, GA rows): 12.5 >= 555, 12.6 >= 560, 12.8 >= 570,
        # 12.9 >= 575, 13.0 >= 580, 13.1 >= 590, 13.2 >= 595, 13.3 >= 610;
        # 13.4 corresponds to the R615 driver.
        # vLLM's default wheel is built with CUDA 12.9, so VLLM_MIN_DRIVER
        # stays 575. DRIVER_MIN_CUDA stays empty: drivers are backward
        # compatible with older toolkits.
        self.assertEqual(ds.CUDA_MIN_DRIVER, {
            "12.5": 555, "12.6": 560, "12.8": 570,
            "12.9": 575, "13.0": 580, "13.1": 590, "13.2": 595,
            "13.3": 610, "13.4": 615,
        })
        self.assertEqual(ds.VLLM_MIN_DRIVER, 575)
        self.assertEqual(ds.DRIVER_MIN_CUDA, {})

    def test_driver_max_cuda(self):
        # Highest offered CUDA toolkit a driver can run (595 -> 13.2,
        # verified 2026-09-18 via nvidia-smi "CUDA Version: 13.2" on 595.91.07).
        self.assertEqual(ds.driver_max_cuda(595), "13.2")
        self.assertEqual(ds.driver_max_cuda(610), "13.3")
        self.assertEqual(ds.driver_max_cuda(615), "13.4")
        self.assertEqual(ds.driver_max_cuda(580), "13.0")
        self.assertEqual(ds.driver_max_cuda(590), "13.1")
        self.assertEqual(ds.driver_max_cuda(575), "12.9")
        self.assertEqual(ds.driver_max_cuda(570), "12.8")
        self.assertEqual(ds.driver_max_cuda(None), "")
        self.assertEqual(ds.driver_max_cuda(620), "13.4")

    def test_driver_pkg_major(self):
        self.assertEqual(ds._driver_pkg_major("nvidia-driver-610-open"), 610)
        self.assertEqual(ds._driver_pkg_major("nvidia-driver-595-server-open"), 595)
        self.assertIsNone(ds._driver_pkg_major(""))
        self.assertIsNone(ds._driver_pkg_major("nvidia-driver"))

    def test_check_runtime_toolkit_compat(self):
        ds._check_runtime_toolkit_compat("builtin", "", "12.9")
        ds._check_runtime_toolkit_compat("builtin", "", "")
        # user failure case 1: CUDA 12.9 toolkit + cu130 torch backend
        with self.assertRaises(ds.DeploymentError):
            ds._check_runtime_toolkit_compat("system", "13.3", "12.9")
        # No CUDA version selected: plain vllm install — no torch family is
        # pinned, so there is nothing to interlock, even against a 13.x
        # toolkit.
        ds._check_runtime_toolkit_compat("builtin", "", "13.0")
        ds._check_runtime_toolkit_compat("builtin", "", "13.3")
        ds._check_runtime_toolkit_compat("system", "", "13.0")
        # matching combinations pass
        ds._check_runtime_toolkit_compat("system", "13.3", "13.3")
        ds._check_runtime_toolkit_compat("system", "12.9", "12.9")
        ds._check_runtime_toolkit_compat("builtin", "12.9", "12.9")
        # no toolkit on the server -> nothing to mismatch
        ds._check_runtime_toolkit_compat("system", "13.3", "")
        # selected 12.x against an existing 13.x toolkit
        with self.assertRaises(ds.DeploymentError):
            ds._check_runtime_toolkit_compat("system", "12.9", "13.0")


class TestDeploymentState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.tmp.name, "state.json")
        self._patch = patch.object(ds, "STATE_FILE", self.state_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.tmp.cleanup()

    def test_defaults_persist_and_reload(self):
        state = ds.DeploymentState()
        self.assertEqual(state.get()["mirrors"]["hf"], "https://hf-mirror.com")
        state.update_section("selected", driver="nvidia-driver-580")
        self.assertEqual(state.get()["selected"]["driver"], "nvidia-driver-580")
        reloaded = ds.DeploymentState()
        self.assertEqual(reloaded.get()["selected"]["driver"], "nvidia-driver-580")

    def test_update_section_ignores_unknown_keys(self):
        state = ds.DeploymentState()
        state.update_section("selected", bogus="x")
        self.assertNotIn("bogus", state.get()["selected"])

    def test_history_capped_at_100(self):
        state = ds.DeploymentState()
        for i in range(120):
            state.push_history({"ts": f"t{i}", "kind": "driver",
                                "title": f"op {i}", "status": "success"})
        history = state.get()["history"]
        self.assertEqual(len(history), 100)
        self.assertEqual(history[-1]["title"], "op 119")
        self.assertEqual(history[0]["title"], "op 20")

    def test_corrupt_file_falls_back_to_defaults(self):
        with open(self.state_file, "w", encoding="utf-8") as f:
            f.write("{not json")
        state = ds.DeploymentState()
        self.assertEqual(state.get()["selected"]["driver"], "")
        self.assertEqual(state.get()["history"], [])


def _task_entry(task_id: str, status: str) -> dict:
    return {
        "id": task_id,
        "kind": "driver",
        "title": f"task {task_id}",
        "status": status,
        "steps": [{"name": "s1", "status": "done"}],
        "current_step": 0,
        "error": "",
        "suggestion": "",
        "result": {},
        "created_at": "2026-01-01 00:00:00",
        "started_at": "2026-01-01 00:00:01",
        "finished_at": "2026-01-01 00:00:02" if status == "success" else "",
    }


class TestTaskManager(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._patch = patch.multiple(
            ds,
            STATE_FILE=os.path.join(self.tmp.name, "state.json"),
            TASKS_FILE=os.path.join(self.tmp.name, "tasks.json"),
            DATA_DIR=self.tmp.name,
            LOG_DIR=os.path.join(self.tmp.name, "logs"),
        )
        self._patch.start()
        self._executor = patch.object(
            ds, "get_remote_executor", return_value=MagicMock())
        self._executor.start()
        self.tasks_file = os.path.join(self.tmp.name, "tasks.json")

    def tearDown(self):
        self._executor.stop()
        self._patch.stop()
        self.tmp.cleanup()

    @staticmethod
    def _wait_terminal(mgr: ds.DeploymentTaskManager, task: ds.Task, timeout: float = 5.0) -> None:
        # Joining the worker (not just polling the status) is required: the
        # final persist / history writes land after the terminal status flip,
        # and tearDown's tmpdir cleanup races with them otherwise.
        if not mgr.wait_terminal(task.id, timeout):
            raise AssertionError(f"task {task.id} worker did not exit in time")
        if task.status not in ds.TERMINAL_STATUSES:
            raise AssertionError(f"task {task.id} did not finish (status={task.status})")

    def test_recover_marks_running_tasks_interrupted(self):
        with open(self.tasks_file, "w", encoding="utf-8") as f:
            json.dump([_task_entry("dep_ok", "success"),
                       _task_entry("dep_run", "running")], f)
        mgr = ds.DeploymentTaskManager()
        recovered = mgr.get("dep_run")
        self.assertEqual(recovered.status, "interrupted")
        self.assertEqual(recovered.error, "Interrupted by dashboard restart")
        untouched = mgr.get("dep_ok")
        self.assertEqual(untouched.status, "success")

    def test_submit_success_completes_steps(self):
        mgr = ds.DeploymentTaskManager()
        task = mgr.create("driver", "unit-test", ["step-a", "step-b"])

        def runner(ctx):
            with ctx.step(0):
                ctx.log("hello from step 0")
            with ctx.step(1):
                ctx.log("step 1 done")

        mgr.submit(task, runner)
        self._wait_terminal(mgr, task)
        self.assertEqual(task.status, "success")
        self.assertEqual([s["status"] for s in task.steps], ["done", "done"])
        self.assertIn("hello from step 0", "\n".join(mgr.tail(task.id)))

    def test_file_tail_after_restart(self):
        mgr = ds.DeploymentTaskManager()
        task = mgr.create("driver", "unit-test", ["step-a"])

        def runner(ctx):
            with ctx.step(0):
                ctx.log("line one")
                ctx.log("line two")

        mgr.submit(task, runner)
        self._wait_terminal(mgr, task)
        # A fresh manager (dashboard restart) loses the in-memory tail but
        # the log file remains on disk.
        fresh = ds.DeploymentTaskManager()
        self.assertEqual(fresh.tail(task.id), [])
        lines = fresh.file_tail(task.id, 5)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("-- step-a --"))
        self.assertTrue(lines[1].endswith("line one"))
        self.assertTrue(lines[2].endswith("line two"))
        self.assertEqual(fresh.file_tail("dep_missing", 5), [])

    def test_ordering_stable_across_restart(self):
        # Task file order flips with every restart re-read; list() and
        # pending_driver_task() must not depend on dict insertion order.
        mgr = ds.DeploymentTaskManager()
        t1 = mgr.create("driver", "first", ["s"])
        # BCK-3: an inflight (queued/running) task of the same kind blocks
        # new creates; a terminal one does not.
        t1.status = "success"
        t2 = mgr.create("driver", "second", ["s"])
        t1.created_at = "2026-09-19 01:00:00"
        t2.created_at = "2026-09-19 02:00:00"
        t1.status = "awaiting_reboot"
        t2.status = "awaiting_reboot"
        mgr._persist_locked()
        fresh = ds.DeploymentTaskManager()
        self.assertEqual([t.id for t in fresh.list(10)], [t2.id, t1.id])
        self.assertEqual(fresh.pending_driver_task().id, t2.id)

    def test_submit_deployment_error_sets_failure_and_suggestion(self):
        mgr = ds.DeploymentTaskManager()
        task = mgr.create("vllm", "unit-test", ["step-a"])

        def runner(ctx):
            with ctx.step(0):
                raise ds.DeploymentError("No space left on device")

        mgr.submit(task, runner)
        self._wait_terminal(mgr, task)
        self.assertEqual(task.status, "failed")
        self.assertIn("No space left on device", task.error)
        self.assertIn("disk", task.suggestion.lower())

    def test_cancel_between_steps(self):
        # audit 2026-11-26 T-15: this used to sleep(0.15) inside the runner
        # to "open" the cancel window — a fixed sleep that flakes on slow CI
        # whenever the main thread takes >150ms to reach cancel(). Two Events
        # make the ordering deterministic: the runner waits for the main
        # thread to finish cancel() before it checks, on any machine.
        mgr = ds.DeploymentTaskManager()
        task = mgr.create("driver", "unit-test", ["s1", "s2"])
        started = threading.Event()
        cancel_done = threading.Event()

        def runner(ctx):
            started.set()
            # generous bound: a timeout here is a real failure, not a flake
            self.assertTrue(cancel_done.wait(10), "main thread never cancelled")
            ctx.check_cancelled()

        mgr.submit(task, runner)
        self.assertTrue(started.wait(2))
        self.assertTrue(mgr.cancel(task.id))
        cancel_done.set()
        self._wait_terminal(mgr, task)
        self.assertEqual(task.status, "cancelled")
        # never-reached steps are skipped
        self.assertEqual([s["status"] for s in task.steps], ["skipped", "skipped"])

    def test_read_log_incremental_offsets(self):
        mgr = ds.DeploymentTaskManager()
        task = mgr.create("driver", "unit-test", ["s1"])
        mgr.log(task.id, "line1")
        first, offset1 = mgr.read_log(task.id, 0)
        self.assertIn("line1", first)
        self.assertGreater(offset1, 0)

        mgr.log(task.id, "line2")
        second, offset2 = mgr.read_log(task.id, offset1)
        self.assertIn("line2", second)
        self.assertNotIn("line1", second)
        self.assertGreater(offset2, offset1)

    def test_pending_driver_task(self):
        mgr = ds.DeploymentTaskManager()
        task = mgr.create("driver", "pending", ["s1"])
        task.status = "awaiting_reboot"
        task.result = {"package": "nvidia-driver-580"}
        self.assertEqual(mgr.pending_driver_task().id, task.id)

    def test_persisted_tasks_capped_at_max(self):
        mgr = ds.DeploymentTaskManager()
        for i in range(ds.DeploymentTaskManager.MAX_TASKS + 5):
            task = mgr.create("driver", f"task {i}", ["s1"])
            task.status = "success"  # BCK-3: terminal tasks don't block the kind
        with open(self.tasks_file, encoding="utf-8") as f:
            entries = json.load(f)
        self.assertEqual(len(entries), ds.DeploymentTaskManager.MAX_TASKS)

    def test_latest_task_kind_filter(self):
        mgr = ds.DeploymentTaskManager()
        v = mgr.create("vllm", "v1", ["s1"])
        v.status = "success"
        v.created_at = "2026-01-01T00:00:00"
        c = mgr.create("cuda", "c1", ["s1"])
        c.created_at = "2026-01-01T00:00:01"
        self.assertEqual(mgr.latest_task(("cuda",)).id, c.id)
        self.assertEqual(mgr.latest_task(("vllm", "rollback_vllm")).id, v.id)
        self.assertEqual(mgr.latest_task().id, c.id)  # newest overall
        self.assertIsNone(mgr.latest_task(("reboot",)))


class TestStateEndpoint(unittest.TestCase):
    def _get_state(self, current_driver: str, selected_cuda: str = "") -> dict:
        from fastapi.testclient import TestClient

        from backend.main import app
        executor = MagicMock()
        executor.get_driver_list.return_value = {
            "success": True, "current_driver": current_driver}
        state_data = json.loads(json.dumps(ds._default_state()))
        state_data["selected"]["cuda"] = selected_cuda
        with patch.object(api_dep, "get_remote_executor", return_value=executor), \
             patch.object(ds.deployment_state, "data", state_data):
            client = TestClient(app)
            resp = client.get("/api/v1/deployment/state")
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_unlocked_when_driver_and_cuda_selected(self):
        body = self._get_state("580.65.06", selected_cuda="13.3")
        self.assertEqual(body["current_driver_major"], 580)
        self.assertFalse(body["locks"]["cuda"])

    def test_locked_when_no_driver(self):
        body = self._get_state("")
        self.assertIsNone(body["current_driver_major"])
        self.assertTrue(body["locks"]["cuda"])

    def test_state_surfaces_active_task(self):
        # The state endpoint must surface the newest deployment task (with
        # its log tail) — the in-place progress card's data source.
        task = ds.Task("dep_test_1", "vllm", "Install vLLM 0.33.0", ["s1", "s2"])
        task.status = "running"
        with patch.object(ds.task_manager, "latest_task", return_value=task), \
             patch.object(ds.task_manager, "tail", return_value=["[16:33:01] line"]), \
             patch.object(ds.task_manager, "file_tail", return_value=[]):
            body = self._get_state("580.65.06")
        self.assertEqual(body["active_task"]["id"], "dep_test_1")
        self.assertEqual(body["active_task"]["status"], "running")
        self.assertEqual(body["active_task"]["log_tail"], ["[16:33:01] line"])

    def test_state_active_task_none_when_no_tasks(self):
        with patch.object(ds.task_manager, "latest_task", return_value=None):
            body = self._get_state("580.65.06")
        self.assertIsNone(body["active_task"])


class TestDriversEndpoint(unittest.TestCase):
    def _get_drivers(self, installed_packages, drivers=None):
        from fastapi.testclient import TestClient

        from backend.main import app
        if drivers is None:
            drivers = [
                {"package": "nvidia-driver-595", "version": 595, "tags": []},
                {"package": "nvidia-driver-595-open", "version": 595, "tags": []},
                {"package": "nvidia-driver-595-server", "version": 595, "tags": []},
                {"package": "nvidia-driver-595-server-open", "version": 595, "tags": []},
                {"package": "nvidia-driver-580-server", "version": 580, "tags": []},
            ]
        executor = MagicMock()
        executor.get_driver_list.return_value = {
            "success": True,
            "gpu_models": ["GB206 [GeForce RTX 5060 Ti]"],
            "drivers": drivers,
            "current_driver": "595.91.07",
            "installed_packages": installed_packages,
        }
        config = MagicMock()
        config.host = "10.131.1.7"
        with patch.object(api_dep, "get_remote_executor", return_value=executor), \
             patch.object(api_dep, "config_manager") as cm:
            cm.get_config.return_value = config
            client = TestClient(app)
            resp = client.get("/api/v1/deployment/drivers")
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_marks_exact_installed_packages_only(self):
        # the probe returns only genuinely installed (ii) packages, so in the
        # real scenario just the concrete open variant is present
        body = self._get_drivers(["nvidia-driver-595-open"])
        flags = {r["package"]: r["installed"] for r in body["drivers"]}
        self.assertTrue(flags["nvidia-driver-595-open"])
        # same major version but not the installed variant -> no mark
        self.assertFalse(flags["nvidia-driver-595"])
        self.assertFalse(flags["nvidia-driver-595-server"])
        self.assertFalse(flags["nvidia-driver-595-server-open"])
        self.assertFalse(flags["nvidia-driver-580-server"])
        self.assertEqual(body["current_major"], 595)

    def test_no_version_fallback_when_dpkg_empty(self):
        # e.g. a .run-installed driver leaves no apt record: mark nothing
        # rather than flagging every variant sharing the major version
        body = self._get_drivers([])
        self.assertFalse(any(r["installed"] for r in body["drivers"]))
        self.assertEqual(body["current_major"], 595)

    def test_sorted_newest_version_first(self):
        # ubuntu-drivers devices output order is unstable run-to-run; the
        # endpoint must impose a deterministic order: newest major first,
        # versionless rows last, package name breaks ties
        rows = [
            {"package": "nvidia-driver-open", "version": None, "tags": []},
            {"package": "nvidia-driver-595-server", "version": 595, "tags": []},
            {"package": "xserver-xorg-video-nouveau", "version": None,
             "tags": [], "nouveau": True},
            {"package": "nvidia-driver-595", "version": 595, "tags": []},
            {"package": "nvidia-driver-580-server", "version": 580, "tags": []},
            {"package": "nvidia-driver-595-open", "version": 595, "tags": []},
        ]
        body = self._get_drivers([], drivers=rows)
        self.assertEqual(
            [r["package"] for r in body["drivers"]],
            [
                "nvidia-driver-595",
                "nvidia-driver-595-open",
                "nvidia-driver-595-server",
                "nvidia-driver-580-server",
                "nvidia-driver-open",
                "xserver-xorg-video-nouveau",
            ],
        )


class TestCudaEndpoint(unittest.TestCase):
    """current_toolkit: the probe now emits a bare nvcc version or the
    NO_NVCC sentinel — the sentinel must never reach the UI."""

    def setUp(self):
        # The /cuda response is now TTL-cached in the endpoint module; a
        # cached body from one test must never leak into the next.
        from backend.api import deployment_cache as dc
        dc._read_cache.clear()
        dc._read_inflight.clear()

    def _get_cuda(self, nvcc_stdout: str):
        from fastapi.testclient import TestClient

        from backend.main import app
        executor = MagicMock()
        executor.get_driver_list.return_value = {
            "success": True,
            "current_driver": "595.91.07",
        }
        executor.execute.return_value = {
            "success": True, "stdout": nvcc_stdout, "stderr": "", "returncode": 0}
        config = MagicMock()
        config.host = "10.131.1.7"
        state = MagicMock()
        state.get.return_value = ds._default_state()
        with patch.object(api_dep, "get_remote_executor", return_value=executor), \
             patch.object(api_dep, "config_manager") as cm, \
             patch.object(ds, "deployment_state", state):
            cm.get_config.return_value = config
            client = TestClient(app)
            resp = client.get("/api/v1/deployment/cuda")
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_toolkit_version_parsed(self):
        body = self._get_cuda("13.0\n")
        self.assertEqual(body["current_toolkit"], "13.0")
        self.assertEqual(body["driver_major"], 595)
        # flipped robust default
        self.assertTrue(body["install_system"])

    def test_no_nvcc_sentinel_becomes_empty(self):
        body = self._get_cuda("NO_NVCC\n")
        self.assertEqual(body["current_toolkit"], "")

    def test_offered_versions_and_min_driver(self):
        body = self._get_cuda("13.0\n")
        # Only toolkits with a torch wheel channel on the official index are
        # offered (verified 2026-09-18: no cu131/cu133 channels, no torch
        # wheels under cu134); the 2404-repo toolkits install cleanly on the
        # 26.04 target (user-verified: 12.9/13.0).
        self.assertEqual(body["versions"], ["12.9", "13.0", "13.2"])
        self.assertEqual(body["min_driver"], {
            "12.5": 555, "12.6": 560, "12.8": 570,
            "12.9": 575, "13.0": 580, "13.1": 590, "13.2": 595,
            "13.3": 610, "13.4": 615,
        })
        # installed 595 driver tops out at CUDA 13.2; no driver selected yet
        self.assertEqual(body["driver_max_cuda"], "13.2")
        self.assertIsNone(body["selected_driver_major"])
        self.assertEqual(body["selected_driver_max_cuda"], "")

    def test_selected_driver_max_cuda(self):
        from fastapi.testclient import TestClient

        from backend.main import app
        executor = MagicMock()
        executor.get_driver_list.return_value = {
            "success": True,
            "current_driver": "595.91.07",
        }
        executor.execute.return_value = {
            "success": True, "stdout": "13.0\n", "stderr": "", "returncode": 0}
        config = MagicMock()
        config.host = "10.131.1.7"
        state = MagicMock()
        base = ds._default_state()
        base["selected"]["driver"] = "nvidia-driver-610-open"
        state.get.return_value = base
        with patch.object(api_dep, "get_remote_executor", return_value=executor), \
             patch.object(api_dep, "config_manager") as cm, \
             patch.object(ds, "deployment_state", state):
            cm.get_config.return_value = config
            client = TestClient(app)
            resp = client.get("/api/v1/deployment/cuda")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["selected_driver_major"], 610)
        self.assertEqual(body["selected_driver_max_cuda"], "13.3")
        self.assertEqual(body["driver_max_cuda"], "13.2")


class TestPreflightPythonBounds(unittest.TestCase):
    """vLLM 0.29.0 requires_python is >=3.10,<3.15 (PyPI metadata) — the
    preflight check must enforce that range, not the old 3.9+ floor."""

    def _preflight(self, python: str) -> dict[str, dict]:
        from fastapi.testclient import TestClient

        from backend.main import app
        executor = MagicMock()
        executor.get_preflight.return_value = {
            "success": True,
            "os": "Ubuntu 26.04.1 LTS",
            "kernel": "7.0.0-31-generic",
            "gpus": [{"index": "0", "name": "GB206 [GeForce RTX 5060 Ti]",
                      "driver": "595.91.07", "memory": "16310 MiB"}],
            "gpu_missing": False,
            "cuda": "13.0",
            "python": python,
            "uv": "0.12.15",
            "uv_missing": False,
            "disk": ["796981740", "/"],
            "driver_tool": True,
            "net": {"https://pypi.org/simple/": "200"},
        }
        config = MagicMock()
        config.host = "10.131.1.7"
        with patch.object(api_dep, "get_remote_executor", return_value=executor), \
             patch.object(api_dep, "config_manager") as cm:
            cm.get_config.return_value = config
            client = TestClient(app)
            resp = client.get("/api/v1/deployment/preflight")
        self.assertEqual(resp.status_code, 200)
        return {i["key"]: i for i in resp.json()["items"]}

    def test_below_310_fails(self):
        self.assertEqual(self._preflight("3.9.19")["python"]["status"], "fail")

    def test_310_to_314_ok(self):
        for v in ("3.10.12", "3.12.7", "3.14.4"):
            self.assertEqual(self._preflight(v)["python"]["status"], "ok", v)

    def test_315_and_above_fails(self):
        self.assertEqual(self._preflight("3.15.0")["python"]["status"], "fail")


class TestGetPreflight(unittest.TestCase):
    """Sentinel discipline: NO_NVCC / NO_UV / "command not found" must never
    reach the UI — the backend emits stable, translatable English strings."""

    def _probe(self, stdout: str):
        import types

        return types.MethodType(
            ops.DeploymentOps.get_preflight, _FakeExecutor(stdout))()

    def _stdout(self, cuda: str = "NO_NVCC", uv: str = "NO_UV") -> str:
        return (
            "== OS ==\nUbuntu 26.04.1 LTS\n"
            "== KERNEL ==\n7.0.0-31-generic\n"
            "== GPU ==\n0, GB206 [GeForce RTX 5060 Ti], 595.91.07, 16310 MiB\n"
            f"== CUDA ==\n{cuda}\n"
            "== PYTHON ==\nPython 3.14.4\n"
            f"== UV ==\n{uv}\n"
            "== DISK ==\n796981740\t/\n"
            "== DRIVER_TOOL ==\n/usr/bin/ubuntu-drivers\n"
            "== NET ==\nNET https://pypi.org/simple/ 200\n"
            "== END ==\nDONE"
        )

    def test_uv_found_reports_version_only(self):
        res = self._probe(self._stdout(uv="uv 0.12.15 (x86_64-unknown-linux-gnu)"))
        self.assertEqual(res["uv"], "0.12.15")
        self.assertFalse(res["uv_missing"])

    def test_uv_command_not_found_is_flagged_missing(self):
        res = self._probe(self._stdout(uv="bash: line 1: uv: command not found\nNO_UV"))
        self.assertEqual(res["uv"], "")
        self.assertTrue(res["uv_missing"])

    def test_cuda_no_nvcc_becomes_translatable_value(self):
        res = self._probe(self._stdout(cuda="NO_NVCC"))
        self.assertEqual(
            res["cuda"], "not installed (optional — vLLM ships its own runtime)")

    def test_cuda_version_parsed(self):
        # the probe emits a bare version (nvcc -V reports "release X.Y",
        # never the "CUDA Version" banner — that belongs to nvidia-smi)
        res = self._probe(self._stdout(cuda="12.9"))
        self.assertEqual(res["cuda"], "12.9")

    def test_preflight_command_extends_path_for_uv(self):
        self.assertIn(ops.UV_PATH_PREFIX, ops.build_preflight_command())


class _FakeVllmExecutor:
    """Fake executor that records commands (for the vllm env probe)."""

    def __init__(self, stdout: str):
        self._stdout = stdout
        self.commands: list[str] = []

    def execute(self, command, timeout=None, stdin_data=None):
        self.commands.append(command)
        return {"success": True, "stdout": self._stdout, "stderr": "", "returncode": 0}

    def _get_activate_cmd(self) -> str:
        return ""


class TestGetVllmEnv(unittest.TestCase):
    def test_uv_probe_extends_path_and_parses_version(self):
        import types

        fake = _FakeVllmExecutor(
            "== UV ==\nuv 0.12.15 (x86_64-unknown-linux-gnu)\n== END ==\nDONE")
        res = types.MethodType(ops.DeploymentOps.get_vllm_env, fake)()
        self.assertEqual(res["uv"], "0.12.15")
        self.assertFalse(res["uv_missing"])
        # every uv invocation must carry the PATH extension
        self.assertTrue(
            all(ops.UV_PATH_PREFIX in c for c in fake.commands),
            f"commands missing {ops.UV_PATH_PREFIX!r}: {fake.commands}")

    def test_uv_missing_flag_when_command_not_found(self):
        import types

        fake = _FakeVllmExecutor(
            "== UV ==\nNO_UV\n== END ==\nDONE")
        res = types.MethodType(ops.DeploymentOps.get_vllm_env, fake)()
        self.assertEqual(res["uv"], "")
        self.assertTrue(res["uv_missing"])


class TestBuildVllmInstallCommands(unittest.TestCase):
    def test_system_torch_index_maps_to_cuda_version(self):
        # torch wheels are published per CUDA toolkit version: cu131/cu133
        # do not exist (S3 AccessDenied) and cu134 ships no torch wheels;
        # 13.2 binds cu132, the other 13.x fall back to cu130, 12.x follows
        # the selected version.
        base = {"env_mode": "existing", "venv_name": ".vllm",
                "version": "latest", "runtime_mode": "system"}
        for ver, want in (("13.0", "whl/cu130"), ("13.2", "whl/cu132"),
                          ("13.1", "whl/cu130"), ("13.3", "whl/cu130"),
                          ("13.4", "whl/cu130"), ("12.9", "whl/cu129")):
            _, install = ds._build_vllm_install_commands(
                {**base, "cuda_version": ver}, "$HOME/.vllm", {"pypi": ""})
            self.assertIn(want, install)
        # the 13.x index follows the effective CUDA — skip-install: the
        # toolkit already on the server wins over the selection
        _, install = ds._build_vllm_install_commands(
            {**base, "cuda_version": "13.0", "effective_cuda": "13.2"},
            "$HOME/.vllm", {"pypi": ""})
        self.assertIn("whl/cu132", install)
        # built-in runtime pins the cu129 index explicitly — the PyPI default
        # torch build is not named after its CUDA version
        _, install = ds._build_vllm_install_commands(
            {**base, "runtime_mode": "builtin", "cuda_version": "13.3"},
            "$HOME/.vllm", {"pypi": ""})
        self.assertIn(" torch --extra-index-url https://download.pytorch.org/whl/cu129", install)
        # No CUDA version selected: plain vllm install — PyPI's default
        # torch build applies, no torch index is pinned.
        for mode in ("system", "builtin"):
            _, install = ds._build_vllm_install_commands(
                {**base, "runtime_mode": mode}, "$HOME/.vllm", {"pypi": ""})
            self.assertIn("uv pip install --upgrade-package vllm --python $HOME/.vllm/bin/python vllm", install)
            self.assertNotIn("torch", install)

    def test_latest_install_forces_upgrade_but_pinned_does_not(self):
        # Incident 2026-11-03: 'Install vLLM (latest)' ran
        # `uv pip install vllm torch` — with 0.32.0 already installed uv saw
        # the requirement satisfied and the step was a silent no-op reported
        # as success (three runs in a row, version never moved). Latest mode
        # must force-upgrade the vllm package only; a pinned spec resolves
        # exactly and must not force-upgrade torch alongside it.
        base = {"env_mode": "existing", "venv_name": ".vllm",
                "runtime_mode": "system", "cuda_version": "13.0"}
        _, latest = ds._build_vllm_install_commands(
            {**base, "version": "latest"}, "$HOME/.vllm", {"pypi": ""})
        self.assertIn("--upgrade-package vllm", latest)
        _, pinned = ds._build_vllm_install_commands(
            {**base, "version": "0.33.0"}, "$HOME/.vllm", {"pypi": ""})
        self.assertNotIn("--upgrade-package", pinned)
        self.assertIn("vllm==0.33.0", pinned)
        # Torch branches carry a second index (download.pytorch.org): uv's
        # default first-index strategy once stranded the resolution on an
        # ancient certifi published there, making vllm>=0.33.0 look
        # unsatisfiable (incident 2026-11-03). Both indexes are first-party,
        # so unsafe-best-match is correct.
        self.assertIn("--index-strategy unsafe-best-match", latest)
        self.assertIn("--index-strategy unsafe-best-match", pinned)
        # Source-build branch: an editable install from a fresh clone can
        # carry the same dist version, so it needs --reinstall-package.
        _, src = ds._build_vllm_install_commands(
            {**base, "version": "latest", "source_build": True},
            "$HOME/.vllm", {"pypi": ""})
        self.assertIn("--reinstall-package vllm", src)

    def test_pypi_mirror_is_shell_quoted(self):
        # Audit 2026-10-20 P2-3: the mirror is user input interpolated into
        # a remote bash -c — a value carrying shell metacharacters must be
        # quoted (URL_RE is the outer gate, shlex.quote the inner one).
        base = {"env_mode": "existing", "venv_name": ".vllm",
                "version": "latest", "runtime_mode": "builtin"}
        clean = "https://mirrors.aliyun.com/pypi/simple/"
        _, install = ds._build_vllm_install_commands(
            base, "$HOME/.vllm", {"pypi": clean})
        self.assertIn(f"--index-url {clean}", install)
        evil = "https://pypi.example/simple/;reboot"
        _, install = ds._build_vllm_install_commands(
            base, "$HOME/.vllm", {"pypi": evil})
        self.assertIn(f"--index-url '{evil}'", install)


class TestProbeInThread(unittest.TestCase):
    """Wall-clock guard: a blocked SSH probe must surface as HTTP 504.

    The executor's per-command timeout only bounds channel open; a stalled
    remote (sshd not sending its protocol banner) can hold stdout.read()
    indefinitely. Read endpoints wrap probes in _probe_in_thread so they
    fail fast instead of hanging the whole modal.
    """

    def test_returns_result(self):
        self.assertEqual(asyncio.run(api_dep._probe_in_thread(lambda: 42, 5)), 42)

    def test_wall_clock_timeout_raises_504(self):
        from fastapi import HTTPException

        def _block():
            time.sleep(1)

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(api_dep._probe_in_thread(_block, 0.1))
        self.assertEqual(ctx.exception.status_code, 504)


class TestDriverReconcileTimer(unittest.TestCase):
    """The task center was removed from the home page, so the post-reboot
    driver verification no longer rides the 3 s /tasks poll. A background
    timer (``driver_reconcile_timer``, started in the app lifespan) now
    ticks ``reconcile_driver_task`` on its own. The /tasks endpoints were
    deleted entirely (audit 2026-10-20 P3-8, user ruling)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._files = patch.multiple(
            ds,
            STATE_FILE=os.path.join(self.tmp.name, "state.json"),
            TASKS_FILE=os.path.join(self.tmp.name, "tasks.json"),
            DATA_DIR=self.tmp.name,
            LOG_DIR=os.path.join(self.tmp.name, "logs"),
        )
        self._files.start()
        self.mgr = ds.DeploymentTaskManager()
        self.state = MagicMock()
        self.state.get.return_value = ds._default_state()
        self._tm = patch.object(ds, "task_manager", self.mgr)
        self._st = patch.object(ds, "deployment_state", self.state)
        self._tm.start()
        self._st.start()

    def tearDown(self):
        self._st.stop()
        self._tm.stop()
        self._files.stop()
        self.tmp.cleanup()

    def _pending_driver_task(self):
        task = self.mgr.create(
            "driver", "Apply driver nvidia-driver-615-server-open",
            ["Stop vLLM service", "Uninstall old driver",
             "Install target driver", "Wait for reboot"])
        task.status = "awaiting_reboot"
        task.result = {"package": "nvidia-driver-615-server-open",
                       "target_major": 615}
        return task

    def test_timer_tick_completes_rebooted_driver_task(self):
        import backend.service.deployment_entry as entry
        import backend.service.driver_reconcile_timer as timer
        task = self._pending_driver_task()
        executor = MagicMock()
        executor.execute.return_value = {
            "success": True, "stdout": "615.30.01\n", "stderr": "",
            "returncode": 0}
        with patch.object(entry, "get_remote_executor", return_value=executor):
            asyncio.run(timer._tick())
        self.assertEqual(task.status, "success")
        self.assertTrue(task.finished_at)
        self.assertIn("Reboot verified", "\n".join(self.mgr.tail(task.id)))

    def test_timer_skips_when_no_pending_driver_task(self):
        import backend.service.deployment_entry as entry
        import backend.service.driver_reconcile_timer as timer
        self.mgr.create("vllm", "Apply vLLM 0.9", ["s1"])
        with patch.object(entry, "reconcile_driver_task") as mock_reconcile:
            asyncio.run(timer._tick())
        mock_reconcile.assert_not_called()


class TestNoHeredocStepScripts(unittest.TestCase):
    """run_long + the sudo() password-stdin wrapper break multi-line
    (heredoc) commands two ways: the ``; ec=$?`` continuation lands on the
    line after the heredoc terminator (bash syntax error), and the child's
    stdin is the leftover password file (empty) — the target file is
    written 0 bytes. Incident 2026-10-02: both CUDA installs failed at
    'Write CUDA environment'. These step scripts must stay single logical
    lines with no heredoc."""

    def test_cuda_env_script_single_line_no_heredoc(self):
        from backend.service import deployment_pipelines_env as env_pipe
        script = env_pipe._build_cuda_env_script("dep_test_1")
        self.assertNotIn("\n", script)
        self.assertNotIn("<<", script)
        self.assertIn("printf '%s\\n'", script)
        # single-quoted: content is written literally, expanded only at login
        self.assertIn("'export CUDA_HOME=/usr/local/cuda'", script)
        self.assertIn("'export PATH=$CUDA_HOME/bin:$PATH'", script)
        self.assertIn(
            "'export LD_LIBRARY_PATH=$CUDA_HOME/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}'",
            script)
        self.assertIn("sudo cp /tmp/vdb_cuda_env_dep_test_1 /etc/profile.d/vllm-cuda.sh", script)
        self.assertIn("rm -f /tmp/vdb_cuda_env_dep_test_1", script)

    def test_supervisor_script_single_line_no_heredoc(self):
        from backend.service import deployment_pipelines_vllm as vllm_pipe
        script = vllm_pipe._build_supervisor_script("$HOME/.vllm", "dep_test_2")
        self.assertNotIn("\n", script)
        self.assertNotIn("<<", script)
        self.assertIn("'[program:vllm]'", script)
        self.assertIn("'command=$HOME/.vllm/bin/vllm serve <MODEL_PATH> --port 8000'", script)
        self.assertIn("'stdout_logfile=/var/log/vllm/vllm.log'", script)
        self.assertIn(
            "sudo cp /tmp/vdb_vllm_conf_dep_test_2 /etc/supervisor/conf.d/vllm-vdb.conf",
            script)
        self.assertIn("supervisorctl reread", script)

    def test_new_env_prepare_refuses_existing_venv(self):
        # Incident 2026-10-02: the fresh-install path stopped vLLM, then
        # died on the existing ~/.vllm (bare `uv venv`, no guard, no
        # --clear). The prepare step must fail fast on an existing venv.
        payload = {"env_mode": "new", "python_version": "", "version": "latest",
                   "cuda_version": "", "runtime_mode": "builtin"}
        prepare, _ = ds._build_vllm_install_commands(payload, "$HOME/.vllm", {"pypi": ""})
        self.assertIn("virtualenv already exists", prepare)
        self.assertLess(prepare.index("test -d $HOME/.vllm"), prepare.index("uv venv"))
        self.assertLess(prepare.index("exit 1"), prepare.index("uv venv"))
        # --clear would wipe a venv the running model may live in
        self.assertNotIn("--clear", prepare)


class TestReattachFinalize(unittest.TestCase):
    """audit 2026-10-20 P2-5 (user ruling): a reattached remote step that
    exited cleanly (code 0) still leaves the task failed — the pipeline's
    remaining steps never ran — but the message must say the step itself
    succeeded instead of blurring it into a failure."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._files = patch.multiple(
            ds,
            STATE_FILE=os.path.join(self.tmp.name, "state.json"),
            TASKS_FILE=os.path.join(self.tmp.name, "tasks.json"),
            DATA_DIR=self.tmp.name,
            LOG_DIR=os.path.join(self.tmp.name, "logs"),
        )
        self._files.start()
        self.mgr = ds.DeploymentTaskManager()
        self.state = MagicMock()
        self.state.get.return_value = ds._default_state()
        self._tm = patch.object(ds, "task_manager", self.mgr)
        self._st = patch.object(ds, "deployment_state", self.state)
        self._tm.start()
        self._st.start()

    def tearDown(self):
        self._st.stop()
        self._tm.stop()
        self._files.stop()
        self.tmp.cleanup()

    def _task(self):
        task = self.mgr.create("vllm", "Install vLLM 0.9", ["s1", "s2"])
        task.status = "running"
        task.result = {"job_files": {"log": "/tmp/x.log", "pid": "/tmp/x.pid",
                                     "exit": "/tmp/x.exit"}}
        return task

    def test_code_zero_keeps_failed_but_says_step_succeeded(self):
        task = self._task()
        self.mgr._finalize_reattached(task, 0)
        self.assertEqual(task.status, "failed")
        self.assertIn("completed successfully (code 0)", task.error)
        self.assertIn("remaining steps did not run", task.error)
        self.assertTrue(task.finished_at)
        self.assertNotIn("job_files", task.result)
        self.state.push_history.assert_called_once()

    def test_nonzero_code_shows_the_exit_code(self):
        task = self._task()
        self.mgr._finalize_reattached(task, 3)
        self.assertEqual(task.status, "failed")
        self.assertIn("exited with code 3", task.error)
        self.assertNotIn("completed successfully", task.error)

    def test_unknown_code_is_labeled(self):
        task = self._task()
        self.mgr._finalize_reattached(task, None)
        self.assertEqual(task.status, "failed")
        self.assertIn("unknown code", task.error)


class TestInflightGuard(unittest.TestCase):
    """audit 2026-10-20 P2-6: a second pipeline of the same kind while one
    is in flight must be rejected immediately, before any SSH round-trip
    (a double-clicked "apply" used to spawn two parallel pipelines fighting
    over apt/uv locks)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._files = patch.multiple(
            ds,
            STATE_FILE=os.path.join(self.tmp.name, "state.json"),
            TASKS_FILE=os.path.join(self.tmp.name, "tasks.json"),
            DATA_DIR=self.tmp.name,
            LOG_DIR=os.path.join(self.tmp.name, "logs"),
        )
        self._files.start()
        self.mgr = ds.DeploymentTaskManager()
        self.state = MagicMock()
        self.state.get.return_value = ds._default_state()
        self._tm = patch.object(ds, "task_manager", self.mgr)
        self._st = patch.object(ds, "deployment_state", self.state)
        self._tm.start()
        self._st.start()
        import backend.service.deployment_entry as entry
        self.entry = entry
        cfg = MagicMock()
        cfg.host = "10.131.1.7"
        self._cfg = patch.object(entry.config_manager, "get_config", return_value=cfg)
        self._cfg.start()
        # defensive: if the guard is misplaced, the entry would fall through
        # to a REAL SSH executor — keep the mock in place so the test can
        # never touch the network.
        self._exec = patch.object(entry, "get_remote_executor", return_value=MagicMock())
        self._exec.start()

    def tearDown(self):
        self._exec.stop()
        self._cfg.stop()
        self._st.stop()
        self._tm.stop()
        self._files.stop()
        self.tmp.cleanup()

    def _seed_running(self, kind: str) -> None:
        task = self.mgr.create(kind, f"{kind} seed", ["s1"])
        task.status = "running"

    def test_driver_guard_rejects_second_start(self):
        self._seed_running("driver")
        from backend.service.deployment_common import DeploymentError
        with self.assertRaises(DeploymentError) as cm:
            self.entry.start_driver_task("nvidia-driver-580")
        self.assertIn("already in progress", str(cm.exception))
        self.assertEqual(len(self.mgr.list()), 1)  # no second task created

    def test_vllm_guard_rejects_second_start(self):
        self._seed_running("vllm")
        from backend.service.deployment_common import DeploymentError
        with self.assertRaises(DeploymentError) as cm:
            self.entry.start_vllm_task(
                {"version": "latest", "runtime_mode": "builtin", "env_mode": "new"})
        self.assertIn("already in progress", str(cm.exception))

    def test_cuda_guard_rejects_second_start(self):
        self._seed_running("cuda")
        from backend.service.deployment_common import DeploymentError
        with self.assertRaises(DeploymentError) as cm:
            self.entry.start_cuda_task("12.9", True)
        self.assertIn("already in progress", str(cm.exception))

    def test_rollback_vllm_guard_rejects_second_start(self):
        self._seed_running("rollback_vllm")
        from backend.service.deployment_common import DeploymentError
        with self.assertRaises(DeploymentError) as cm:
            self.entry.start_rollback_vllm()
        self.assertIn("already in progress", str(cm.exception))

    def test_guard_passes_with_no_inflight_task(self):
        # no task of the kind → the guard is silent
        self.entry._reject_inflight("vllm")

    def test_terminal_task_does_not_block_new_start(self):
        # finished (success/failed/cancelled) tasks must not block a new
        # pipeline of the same kind — the guard covers queued/running only.
        task = self.mgr.create("vllm", "done seed", ["s1"])
        task.status = "success"
        self.entry._reject_inflight("vllm")
        task.status = "failed"
        self.entry._reject_inflight("vllm")
        task.status = "awaiting_reboot"
        self.entry._reject_inflight("driver")


class TestVllmKernelsStepSchedule(unittest.TestCase):
    """vLLM 0.32.0 added `vllm download-kernels` (pre-install the
    precompiled kernels so the first start skips the compile round). The
    install and rollback pipelines must schedule it right after version
    verification — before the optional supervisor step."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._files = patch.multiple(
            ds,
            STATE_FILE=os.path.join(self.tmp.name, "state.json"),
            TASKS_FILE=os.path.join(self.tmp.name, "tasks.json"),
            DATA_DIR=self.tmp.name,
            LOG_DIR=os.path.join(self.tmp.name, "logs"),
        )
        self._files.start()
        import backend.service.deployment_entry as entry
        self.entry = entry
        self.mgr = ds.DeploymentTaskManager()
        # Capture the submitted task without running the pipeline (it would
        # need a live remote; the steps-list assertions don't execute it).
        self.mgr.submit = MagicMock()
        self.state = MagicMock()
        self.state.get.return_value = ds._default_state()
        self._tm = patch.object(ds, "task_manager", self.mgr)
        self._st = patch.object(ds, "deployment_state", self.state)
        self._tm.start()
        self._st.start()
        cfg = MagicMock()
        cfg.host = "10.131.1.7"
        cfg.venv_name = ""
        self._cfg = patch.object(entry.config_manager, "get_config", return_value=cfg)
        self._cfg.start()
        # Defensive: no SSH round-trip may escape (the entry points only
        # call the executor for the pre-start probes).
        self._exec = patch.object(entry, "get_remote_executor",
                                  return_value=MagicMock())
        self._exec.start()

    def tearDown(self):
        self._exec.stop()
        self._cfg.stop()
        self._st.stop()
        self._tm.stop()
        self._files.stop()
        self.tmp.cleanup()

    def test_vllm_steps_include_kernels_before_supervisor(self):
        task = self.entry.start_vllm_task(
            {"version": "0.32.0", "runtime_mode": "builtin", "env_mode": "new",
             "auto_register_service": True})
        self.assertEqual([s["name"] for s in task.steps], [
            "Stop vLLM service", "Prepare Python environment", "Install vLLM",
            "Verify version", "Install precompiled kernels",
            "Write supervisor template",
        ])
        self.assertTrue(self.mgr.submit.called)

    def test_vllm_steps_include_kernels_without_supervisor(self):
        task = self.entry.start_vllm_task(
            {"version": "0.32.0", "runtime_mode": "builtin", "env_mode": "new",
             "auto_register_service": False})
        names = [s["name"] for s in task.steps]
        self.assertEqual(names[-1], "Install precompiled kernels")
        self.assertNotIn("Write supervisor template", names)

    def test_rollback_steps_include_kernels(self):
        state = self.state.get.return_value
        state["snapshots"]["vllm"]["previous_version"] = "0.31.0"
        task = self.entry.start_rollback_vllm()
        self.assertEqual([s["name"] for s in task.steps], [
            "Stop vLLM service", "Reinstall vllm==0.31.0", "Verify version",
            "Install precompiled kernels",
        ])


class TestInstallPrecompiledKernels(unittest.TestCase):
    """The kernels step is an optimization: a failed `vllm download-kernels`
    (older vLLM without the subcommand, network hiccup) logs a warning and
    the pipeline continues — the vLLM install already verified. A user
    cancel still propagates."""

    def _ctx(self):
        return MagicMock()

    def test_success_logs_confirmation(self):
        from backend.service import deployment_pipelines_vllm as pv
        ctx = self._ctx()
        pv._install_precompiled_kernels(ctx, "/home/uforce/.vllm")
        ctx.run_long.assert_called_once()
        cmd = ctx.run_long.call_args[0][0]
        self.assertIn("vllm download-kernels", cmd)
        self.assertIn("source /home/uforce/.vllm/bin/activate", cmd)
        logged = " ".join(str(c.args[0]) for c in ctx.log.call_args_list)
        self.assertIn("Precompiled kernels installed", logged)

    def test_failure_is_non_fatal_and_warned(self):
        from backend.service import deployment_pipelines_vllm as pv
        ctx = self._ctx()
        ctx.run_long.side_effect = ds.DeploymentError("Step failed (exit code 1)")
        pv._install_precompiled_kernels(ctx, "/home/uforce/.vllm")  # must not raise
        logged = " ".join(str(c.args[0]) for c in ctx.log.call_args_list)
        self.assertIn("warning", logged)
        self.assertIn("first start", logged)

    def test_cancel_still_propagates(self):
        from backend.service import deployment_pipelines_vllm as pv
        ctx = self._ctx()
        ctx.run_long.side_effect = ds.TaskCancelled()
        with self.assertRaises(ds.TaskCancelled):
            pv._install_precompiled_kernels(ctx, "/home/uforce/.vllm")

    def test_run_vllm_survives_kernels_failure(self):
        # Full pipeline with the kernels step (run_long call #3, after
        # prepare and install) failing: the supervisor step must still run
        # and _run_vllm must return without raising.
        import types
        from contextlib import contextmanager

        from backend.service import deployment_pipelines_vllm as pv

        class _FakeCtx:
            def __init__(self, steps):
                self.task = types.SimpleNamespace(
                    id="t-kernels",
                    steps=[{"name": s, "status": "pending"} for s in steps])
                self.executor = MagicMock()
                self.executor.stop_vllm.return_value = {"success": True, "mode": "scoped"}
                self.logs = []
                self.step_indices = []
                self._run_long_calls = 0

            def log(self, message):
                self.logs.append(str(message))

            def exec(self, command, timeout=None, stdin_data=None):
                # the verify step must see a parseable vLLM version
                return {"success": True, "stdout": "0.32.0", "stderr": ""}

            def run_long(self, command, timeout=1800):
                self._run_long_calls += 1
                if self._run_long_calls in (3, 4):
                    # call 3 = direct `vllm download-kernels`, call 4 = the
                    # gh-proxy mirror fallback — both fail here.
                    raise ds.DeploymentError("Step failed (exit code 1)")
                return {"success": True, "exit_code": 0}

            @contextmanager
            def step(self, index):
                self.step_indices.append(index)
                yield

        steps = ["Stop vLLM service", "Prepare Python environment", "Install vLLM",
                 "Verify version", "Install precompiled kernels",
                 "Write supervisor template"]
        ctx = _FakeCtx(steps)
        payload = {"auto_register_service": True, "venv_name": ".vllm",
                   "env_mode": "new", "source_build": False, "runtime_mode": "builtin"}
        # get() must return the real default-state dict: _run_vllm reads
        # get()["mirrors"] and the install-command builder shell-quotes the
        # pypi mirror (a bare MagicMock is not a str).
        fake_state = MagicMock()
        fake_state.get.return_value = ds._default_state()
        with patch.object(ds, "deployment_state", fake_state):
            pv._run_vllm(ctx, payload, "/home/uforce/.vllm", "0.31.0")
        self.assertEqual(ctx.step_indices, [0, 1, 2, 3, 4, 5])
        joined = "\n".join(ctx.logs)
        # both attempts logged as failed before giving up
        self.assertIn("retrying via gh-proxy mirror fallback", joined)
        self.assertIn("warning: precompiled kernel install failed", joined)

    def test_kernel_fallback_success_no_warning(self):
        # Direct install fails (github unreachable), the gh-proxy fallback
        # succeeds: no terminal warning must be logged.
        import types
        from contextlib import contextmanager

        from backend.service import deployment_pipelines_vllm as pv

        class _FakeCtx:
            def __init__(self):
                self.task = types.SimpleNamespace(
                    id="t-fb",
                    steps=[{"name": s, "status": "pending"} for s in
                           ["Install precompiled kernels"]])
                self.logs = []
                self._calls = 0

            def log(self, message):
                self.logs.append(str(message))

            def run_long(self, command, timeout=1800):
                self._calls += 1
                if self._calls == 1:
                    raise ds.DeploymentError("Failed to fetch: github.com")
                # fallback command must be the mirror script
                assert "gh-proxy.com" in command
                return {"success": True, "exit_code": 0}

            @contextmanager
            def step(self, index):
                yield

        ctx = _FakeCtx()
        pv._install_precompiled_kernels(ctx, "/home/uforce/.vllm")
        joined = "\n".join(ctx.logs)
        self.assertIn("retrying via gh-proxy mirror fallback", joined)
        self.assertIn("gh-proxy mirror fallback", joined)
        self.assertNotIn("warning: precompiled kernel install failed", joined)

    def test_kernel_fallback_cmd_shape(self):
        # The fallback script: queries the flashinfer.ai index for the
        # jit-cache wheel names, downloads via gh-proxy, installs --no-deps.
        from backend.service import deployment_pipelines_vllm as pv

        cmd = pv._kernel_mirror_fallback_cmd("/home/uforce/.vllm")
        self.assertIn("flashinfer_cubin-${FI_VER}-py3-none-any.whl", cmd)
        self.assertIn("https://gh-proxy.com/", cmd)
        self.assertIn("https://flashinfer.ai/whl/${CU_LABEL}/", cmd)
        self.assertIn("--no-deps", cmd)
        self.assertIn("flashinfer-jit-cache-sm", cmd)


class TestCachedDeploymentRead(unittest.TestCase):
    """TTL + single-flight cache for the heavy deployment read endpoints
    (cuda/vllm) — the modal prefetches them at open and the 5s poll then
    re-requests them; without the cache every poll re-paid ~10s of SSH."""

    def setUp(self):
        from backend.api import deployment_cache as dc
        self.dc = dc
        dc._read_cache.clear()
        dc._read_inflight.clear()

    def test_ttl_hit_serves_cached_value_without_recompute(self):
        calls = []

        async def run():
            async def compute():
                calls.append(1)
                return {"n": len(calls)}
            first = await self.dc.cached_deployment_read("k", ttl=60, bypass=False, compute=compute)
            second = await self.dc.cached_deployment_read("k", ttl=60, bypass=False, compute=compute)
            return first, second

        first, second = asyncio.run(run())
        self.assertEqual((first, second), ({"n": 1}, {"n": 1}))
        self.assertEqual(len(calls), 1)

    def test_expired_entry_recomputes(self):
        calls = []

        async def run():
            async def compute():
                calls.append(1)
                return {"n": len(calls)}
            await self.dc.cached_deployment_read("k", ttl=-1, bypass=False, compute=compute)
            return await self.dc.cached_deployment_read("k", ttl=-1, bypass=False, compute=compute)

        self.assertEqual(asyncio.run(run()), {"n": 2})

    def test_bypass_skips_cache_entirely(self):
        calls = []

        async def run():
            async def compute():
                calls.append(1)
                return {"n": len(calls)}
            await self.dc.cached_deployment_read("k", ttl=60, bypass=True, compute=compute)
            # a bypassed call must not have populated the cache
            return await self.dc.cached_deployment_read("k", ttl=60, bypass=True, compute=compute)

        self.assertEqual(asyncio.run(run()), {"n": 2})
        self.assertEqual(len(calls), 2)

    def test_failure_is_not_cached(self):
        calls = []

        async def run():
            async def bad():
                calls.append(1)
                raise RuntimeError("probe down")
            with self.assertRaises(RuntimeError):
                await self.dc.cached_deployment_read("k", ttl=60, bypass=False, compute=bad)
            async def good():
                calls.append(1)
                return "ok"
            return await self.dc.cached_deployment_read("k", ttl=60, bypass=False, compute=good)

        self.assertEqual(asyncio.run(run()), "ok")
        self.assertEqual(len(calls), 2)

    def test_single_flight_shares_one_compute(self):
        calls = []
        gate = asyncio.Event()

        async def run():
            async def slow():
                calls.append(1)
                await gate.wait()
                return {"n": len(calls)}
            t1 = asyncio.create_task(self.dc.cached_deployment_read("k", ttl=60, bypass=False, compute=slow))
            await asyncio.sleep(0.05)  # let t1 register as the in-flight task
            t2 = asyncio.create_task(self.dc.cached_deployment_read("k", ttl=60, bypass=False, compute=slow))
            gate.set()
            return await asyncio.gather(t1, t2)

        r1, r2 = asyncio.run(run())
        self.assertEqual(r1, r2)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
