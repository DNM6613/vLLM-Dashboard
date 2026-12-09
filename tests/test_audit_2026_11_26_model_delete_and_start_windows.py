"""Audit 2026-11-26 regression locks — model lifecycle windows.

* B-02 (P2): ``delete_model`` killed a live vLLM and rm -rf'd its files
  WITHOUT the manual-stop flag — the status-sync tick recorded the delete's
  kill as a crash and the watchdog re-launched vLLM against the path being
  deleted (a just-deleted model "reviving" with load errors). The deletion
  now opens the same flag + watchdog-clear window as stop_model.
* B-03 (P3, D-11 residual): D-11's post-probe re-check covers an IN-FLIGHT
  stop, not one that COMPLETED during the ~40s probe window (external start
  + finished stop leaves STOPPED with the flag cleared). last_started_at
  advances on every LOADING transition, so a newer value proves an
  in-window start and aborts the stale start request.
* B-05 (P3): the /lock route must be async — the unlock path cancels a
  pending watchdog restart Task, which has to happen on the event-loop
  thread (Task.cancel from a worker thread is outside the asyncio API
  contract).
"""
import contextlib
import inspect
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from backend.schemas.model import ModelStatus
from backend.service import model_service

# model_lifecycle is imported lazily INSIDE the tests: at module-import
# time it must not be imported before model_service (the two import each
# other and importing it first trips the circular-import guard mid-
# initialization — same note as the 11-04 file).

LAUNCH_CFG = {"start_command": "vllm serve m1", "env_vars": ""}


class TestB02DeleteWindow(unittest.IsolatedAsyncioTestCase):
    """The stop flag must cover the whole deletion (kill + rm -rf)."""

    async def test_delete_covers_kill_and_rm_with_stop_flag(self):
        from backend.service import model_catalog, model_lifecycle

        mid = "test-b02-del-model"
        fake_model = SimpleNamespace(
            id=mid, path="/home/uforce/models/test-b02-del-model",
            status=ModelStatus.RUNNING, locked=False)
        calls = {"flag_at_kill": None, "flag_at_rm": None}

        class FakeExecutor:
            def stop_vllm(self, force=True, model_path=""):
                calls["flag_at_kill"] = model_lifecycle.is_stopping(mid)
                return {"success": True, "mode": "scoped"}

            def execute(self, cmd):
                calls["flag_at_rm"] = model_lifecycle.is_stopping(mid)
                if cmd.startswith("readlink"):
                    return {"success": True,
                            "stdout": "/home/uforce/models/test-b02-del-model",
                            "stderr": ""}
                if "echo REMAINS" in cmd:
                    return {"success": True, "stdout": "DONE", "stderr": ""}
                return {"success": True, "stdout": "", "stderr": ""}

        removed = {}

        async def fake_wait(executor, max_wait=5, model_path=""):
            return True

        with patch.object(model_service.state_machine, "get_model",
                           return_value=fake_model), \
                patch.object(model_service.state_machine, "remove_model",
                             side_effect=lambda m: removed.__setitem__(m, True) or True), \
                patch.object(model_service, "_wait_for_remote_stop",
                             new=fake_wait), \
                patch.object(model_service, "_watchdog_clear"), \
                patch.object(model_service, "_remove_benchmark_result"), \
                patch.object(model_service, "_take_auto_bench_pending"), \
                patch.object(model_catalog, "get_remote_executor",
                             return_value=FakeExecutor()), \
                patch.object(model_catalog.launch_config_manager, "delete_config"):
            result = await model_catalog.delete_model(mid)

        self.assertEqual(result["status"], "success")
        self.assertTrue(calls["flag_at_kill"],
                        "flag must be set BEFORE the kill is issued")
        self.assertTrue(calls["flag_at_rm"],
                        "flag must still be set during rm -rf")
        self.assertFalse(model_lifecycle.is_stopping(mid),
                         "flag must be cleared after the deletion")
        self.assertTrue(removed.get(mid))

    async def test_flag_cleared_when_delete_fails(self):
        from backend.service import model_catalog, model_lifecycle

        mid = "test-b02-del-fail"
        fake_model = SimpleNamespace(
            id=mid, path="/home/uforce/models/test-b02-del-fail",
            status=ModelStatus.STOPPED, locked=False)

        class FakeExecutor:
            def execute(self, cmd):
                return {"success": False, "stdout": "", "stderr": "boom"}

        with self.assertRaises(HTTPException), \
                patch.object(model_service.state_machine, "get_model",
                             return_value=fake_model), \
                patch.object(model_catalog, "get_remote_executor",
                             return_value=FakeExecutor()):
            await model_catalog.delete_model(mid)
        self.assertFalse(model_lifecycle.is_stopping(mid))


class TestB03StartWindowSnapshot(unittest.IsolatedAsyncioTestCase):
    """A stale start request must not revive a model that was externally
    started (and then fully stopped) during the ~40s SSH probe."""

    def _patch_probe(self):
        from backend.service import model_lifecycle

        return [
            patch.object(model_service, "check_ssh_connectivity",
                         return_value={"connected": True}),
            patch.object(model_service.launch_config_manager, "load_config",
                         return_value=None),
            patch.object(model_lifecycle, "is_stopping",
                         return_value=False),
        ]

    async def test_start_aborted_when_model_started_during_probe(self):
        t0 = datetime(2026, 11, 26, 5, 0, 0)
        entry = SimpleNamespace(status=ModelStatus.STOPPED, locked=False,
                                last_started_at=t0)
        # An external start during the probe advanced last_started_at; the
        # subsequent stop finished (flag cleared) — the stale request must
        # be refused.
        post = SimpleNamespace(status=ModelStatus.STOPPED, locked=False,
                               last_started_at=t0 + timedelta(seconds=30))
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(
                model_service.state_machine, "get_model",
                side_effect=[entry, post]))
            for p in self._patch_probe():
                stack.enter_context(p)
            with self.assertRaises(HTTPException) as ctx:
                await model_service.start_model("m1")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("started during the SSH connectivity probe",
                      str(ctx.exception.detail))

    async def test_start_aborted_on_first_ever_start_during_probe(self):
        t0 = datetime(2026, 11, 26, 5, 0, 0)
        entry = SimpleNamespace(status=ModelStatus.STOPPED, locked=False,
                                last_started_at=None)
        post = SimpleNamespace(status=ModelStatus.STOPPED, locked=False,
                               last_started_at=t0)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(
                model_service.state_machine, "get_model",
                side_effect=[entry, post]))
            for p in self._patch_probe():
                stack.enter_context(p)
            with self.assertRaises(HTTPException) as ctx:
                await model_service.start_model("m1")
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_start_proceeds_when_last_started_unchanged(self):
        # Control: nothing started during the window (same timestamp) — the
        # re-check passes and the flow reaches the (absent) start command
        # validation with a 400, proving the new guard did not over-refuse.
        t0 = datetime(2026, 11, 26, 5, 0, 0)
        model = SimpleNamespace(status=ModelStatus.STOPPED, locked=False,
                                last_started_at=t0)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(
                model_service.state_machine, "get_model",
                return_value=model))
            for p in self._patch_probe():
                stack.enter_context(p)
            with self.assertRaises(HTTPException) as ctx:
                await model_service.start_model("m1")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("Start command not configured", str(ctx.exception.detail))


class TestB05LockRouteOnEventLoopThread(unittest.TestCase):
    def test_lock_route_is_coroutine_function(self):
        from backend.api import models as models_api
        self.assertTrue(
            inspect.iscoroutinefunction(models_api.set_model_lock),
            "/lock must be async so Task.cancel runs on the event-loop thread")


if __name__ == "__main__":
    unittest.main()
