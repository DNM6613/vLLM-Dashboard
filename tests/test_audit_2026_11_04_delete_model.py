"""delete_model regression lock (audit 2026-11-04, D-03 P0: zero-coverage attack surface).

`DELETE /api/v1/models/{model_id:path}` executes a remote `rm -rf` (backend/service/
model_catalog.py:162) — the single P0 data-destruction surface in the API. These tests
lock the defense layers that are currently in place (gate re-read confirmed them at
model_catalog.py:133-162):

* 404 unknown model; 503 when a running model's stop is not verified
* _assert_deletable applied to THREE layers (normalized / readlink-resolved /
  delete_target): absolute path, dangerous_paths_exact blacklist,
  safe_model_prefixes whitelist, minimum depth
* symlink escape (readlink -f resolving outside the whitelisted roots) -> 400, no rm
* rm/verify command shape (shlex-quoted) and REMAINS verification failure -> 500

All tests MUST PASS today — this is a lock on the existing protections, not an
xfail (the gate confirmed the protections are in place).
"""
import asyncio  # noqa: I001 (import order below is load-safe facade-first, not alphabetical)
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from backend.schemas.model import ModelStatus
# facade FIRST: importing the split submodule before its facade triggers the
# model_downloads -> model_download_status -> model_service re-import cycle
from backend.service import model_service as ms
from backend.service import model_catalog as mc


class _FakeSM:
    """Duck-typed state machine: delete_model only calls get_model/remove_model."""

    def __init__(self, model=None, remove_result=True):
        self._model = model
        self.removed: list[str] = []
        self._remove_result = remove_result

    def get_model(self, model_id):
        return self._model

    def remove_model(self, model_id):
        self.removed.append(model_id)
        return self._remove_result


def _model(path: str, status=ModelStatus.DOWNLOADED, model_id="m1"):
    return SimpleNamespace(id=model_id, path=path, status=status, locked=False)


def _scripted_executor(readlink_stdout="/opt/models/org--repo/snapshots/abc123\n",
                       rm_success=True, verify_stdout="DONE\n",
                       verify_success=True):
    ex = MagicMock()
    ex.calls: list[str] = []

    def _exec(cmd, timeout=None, stdin_data=None):
        ex.calls.append(cmd)
        if cmd.startswith("readlink -f"):
            return {"success": True, "stdout": readlink_stdout,
                    "stderr": "", "returncode": 0}
        if cmd.startswith("rm -rf"):
            return {"success": rm_success, "stdout": "",
                    "stderr": "" if rm_success else "rm: cannot remove",
                    "returncode": 0 if rm_success else 1}
        # verification command
        return {"success": verify_success, "stdout": verify_stdout,
                "stderr": "", "returncode": 0 if verify_success else 1}

    ex.execute.side_effect = _exec
    return ex


_MISSING = object()  # "no model" sentinel (distinct from the default model)


def _run_delete(path: str, ex, status=ModelStatus.DOWNLOADED,
                model_id="m1", remove_result=True, model=_MISSING):
    # model=_MISSING -> build the default model for `path`; model=None ->
    # the state machine knows no such model (404 branch)
    sm = _FakeSM(model=model if model is not _MISSING else _model(path, status, model_id),
                 remove_result=remove_result)
    with patch.object(ms, "state_machine", sm), \
         patch.object(mc, "get_remote_executor", return_value=ex), \
         patch.object(mc, "launch_config_manager") as lcm, \
         patch.object(ms, "_remove_benchmark_result"), \
         patch.object(ms, "_take_auto_bench_pending"):
        result = asyncio.run(mc.delete_model(model_id))
    return result, sm, lcm


# ---------------------------------------------------------------------------
# Happy path: the lock must pass while the protections hold
# ---------------------------------------------------------------------------

def test_happy_path_deletes_and_cleans_state():
    ex = _scripted_executor()
    result, sm, lcm = _run_delete("/opt/models/org--repo/snapshots/abc123", ex)

    assert result == {"status": "success"}
    assert sm.removed == ["m1"]
    lcm.delete_config.assert_called_once_with("m1")

    rms = [c for c in ex.calls if c.startswith("rm -rf")]
    assert len(rms) == 1
    # exact command shape: both the snapshot-stripped target and the original
    # path are passed, both shlex-quoted by construction
    assert rms[0] == (
        "rm -rf /opt/models/org--repo /opt/models/org--repo/snapshots/abc123 "
        "2>/dev/null")
    # verification ran and checked for REMAINS
    verifys = [c for c in ex.calls if "REMAINS" in c]
    assert len(verifys) == 1
    # readlink resolved BEFORE any rm
    assert ex.calls[0].startswith("readlink -f")


def test_home_prefix_depth_boundary_passes():
    # /home/ requires min_depth 3: /home/u/models (count=3) is the boundary
    ex = _scripted_executor(
        readlink_stdout="/home/u/models/org--repo/snapshots/abc\n")
    result, _sm, _ = _run_delete("/home/u/models/org--repo/snapshots/abc", ex)
    assert result == {"status": "success"}
    rms = [c for c in ex.calls if c.startswith("rm -rf")]
    assert rms[0] == (
        "rm -rf /home/u/models/org--repo "
        "/home/u/models/org--repo/snapshots/abc 2>/dev/null")


def test_readlink_failure_falls_back_to_normalized():
    # readlink unavailable -> real_path defaults to the normalized path;
    # deletion proceeds on the normalized path (current in-place behavior)
    ex = MagicMock()
    ex.calls = []

    def _exec(cmd, timeout=None, stdin_data=None):
        ex.calls.append(cmd)
        if cmd.startswith("readlink -f"):
            return {"success": False, "stdout": "", "stderr": "bad", "returncode": 1}
        if cmd.startswith("rm -rf"):
            return {"success": True, "stdout": "", "stderr": "", "returncode": 0}
        return {"success": True, "stdout": "DONE\n", "stderr": "", "returncode": 0}

    ex.execute.side_effect = _exec
    result, _, _ = _run_delete("/opt/models/org--repo/snapshots/abc123", ex)
    assert result == {"status": "success"}


# ---------------------------------------------------------------------------
# Negative cases: each refused before ANY remote command runs
# ---------------------------------------------------------------------------

def _assert_refused_400(path: str, model_id="m1", status=ModelStatus.DOWNLOADED):
    ex = _scripted_executor()
    with pytest.raises(HTTPException) as exc:
        _run_delete(path, ex, status=status, model_id=model_id)
    assert exc.value.status_code == 400
    # the refusal happens before readlink/rm/verify — zero remote traffic
    assert ex.calls == []


def test_unknown_model_404():
    ex = _scripted_executor()
    with pytest.raises(HTTPException) as exc:
        _run_delete("/opt/models/x/snapshots/y", ex, model=None)
    assert exc.value.status_code == 404
    assert ex.calls == []


def test_relative_path_refused_400():
    _assert_refused_400("models/org--repo/snapshots/abc")


def test_dangerous_exact_path_refused_400():
    _assert_refused_400("/etc")


def test_normalized_traversal_outside_prefix_refused_400():
    # normpath collapses the .. segments lexically -> /etc/cron.d/evil,
    # which fails the safe-prefix check before any remote command
    _assert_refused_400("/opt/models/../../etc/cron.d/evil")


def test_shallow_home_path_refused_400():
    # /home/ min_depth is 3; /home/u has count("/") == 2
    _assert_refused_400("/home/u")


def test_symlink_escape_outside_prefix_refused_400():
    # path itself is inside the whitelist, but the symlink resolves outside
    ex = _scripted_executor(readlink_stdout="/etc/ssh/authorized_keys\n")
    with pytest.raises(HTTPException) as exc:
        _run_delete("/opt/models/org--repo/snapshots/abc123", ex)
    assert exc.value.status_code == 400
    assert not any(c.startswith("rm -rf") for c in ex.calls)


# ---------------------------------------------------------------------------
# Failure modes after the guards passed
# ---------------------------------------------------------------------------

def test_running_model_stop_not_verified_503():
    ex = _scripted_executor()
    ex.stop_vllm = MagicMock(return_value={"success": True, "mode": "scoped"})

    async def _stop_not_confirmed(*a, **k):
        return False

    with patch.object(ms, "_wait_for_remote_stop", _stop_not_confirmed), pytest.raises(HTTPException) as exc:
        _run_delete("/opt/models/org--repo/snapshots/abc123", ex,
                    status=ModelStatus.RUNNING)
    assert exc.value.status_code == 503
    assert not any(c.startswith("rm -rf") for c in ex.calls)


def test_rm_failure_500_state_preserved():
    ex = _scripted_executor(rm_success=False)
    sm = _FakeSM(model=_model("/opt/models/org--repo/snapshots/abc123"))
    with patch.object(ms, "state_machine", sm), \
         patch.object(mc, "get_remote_executor", return_value=ex), \
         patch.object(mc, "launch_config_manager"), \
         patch.object(ms, "_remove_benchmark_result"), \
         patch.object(ms, "_take_auto_bench_pending"), pytest.raises(HTTPException) as exc:
        asyncio.run(mc.delete_model("m1"))
    assert exc.value.status_code == 500
    # the model entry must survive a failed deletion
    assert sm.removed == []


def test_verify_remains_500_state_preserved():
    ex = _scripted_executor(verify_stdout="REMAINS\nDONE\n")
    sm = _FakeSM(model=_model("/opt/models/org--repo/snapshots/abc123"))
    with patch.object(ms, "state_machine", sm), \
         patch.object(mc, "get_remote_executor", return_value=ex), \
         patch.object(mc, "launch_config_manager"), \
         patch.object(ms, "_remove_benchmark_result"), \
         patch.object(ms, "_take_auto_bench_pending"), pytest.raises(HTTPException) as exc:
        asyncio.run(mc.delete_model("m1"))
    assert exc.value.status_code == 500
    assert sm.removed == []


def test_verify_remote_unreachable_500():
    ex = _scripted_executor(verify_success=False)
    sm = _FakeSM(model=_model("/opt/models/org--repo/snapshots/abc123"))
    with patch.object(ms, "state_machine", sm), \
         patch.object(mc, "get_remote_executor", return_value=ex), \
         patch.object(mc, "launch_config_manager"), \
         patch.object(ms, "_remove_benchmark_result"), \
         patch.object(ms, "_take_auto_bench_pending"), pytest.raises(HTTPException) as exc:
        asyncio.run(mc.delete_model("m1"))
    assert exc.value.status_code == 500
    assert sm.removed == []
