"""vLLM install pipeline version assertion (audit 2026-11-04, D-09 P2).

Confirmed at the gate as D-09: the install pipeline (backend/service/
deployment_pipelines_vllm.py:294-303) accepts ANY X.Y.Z found in the verify
output as success and writes the snapshot with it — there is no assertion that
the detected version matches the requested one. The rollback pipeline asserts
strictly (deployment_pipelines_vllm.py:344: `target_version not in stdout` ->
DeploymentError). Install must hold the same posture: "install vllm==0.99.0"
must not be reported as success when 0.32.0 is what ended up in the venv.

The control test locks the matching-version happy path (MUST PASS today and
after the fix — the fix must not disable the normal path). The xfail encodes
the missing version-match assertion.
"""
import contextlib  # noqa: I001 (import order below is load-safe facade-first, not alphabetical)
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# facade FIRST (import-order discipline — see test_audit_2026_11_04_delete_model)
from backend.service import deployment_service as ds
from backend.service import deployment_pipelines_vllm as dpv
from backend.service.deployment_common import DeploymentError


class _FakeCtx:
    """Duck-typed TaskContext: _run_vllm uses step/run_long/exec/log/executor/task."""

    def __init__(self, exec_outcomes):
        self._outcomes = list(exec_outcomes)
        self.executor = SimpleNamespace(
            stop_vllm=lambda **kw: {"success": True, "mode": "scoped"})
        self.task = SimpleNamespace(steps=[0, 1, 2, 3])

    def step(self, _i):
        return contextlib.nullcontext()

    def run_long(self, cmd, timeout=None):
        pass

    def exec(self, cmd, timeout=None):
        return self._outcomes.pop(0)

    def log(self, msg):
        pass


def _run(requested_version: str, verify_stdout: str) -> MagicMock:
    payload = {"version": requested_version, "venv_name": "vllm",
               "env_mode": "existing"}
    ctx = _FakeCtx([{"success": True, "stdout": verify_stdout}])
    state = MagicMock()
    state.get.return_value = {"mirrors": {}}
    with patch.object(ds, "deployment_state", state), \
         patch.object(dpv, "_install_precompiled_kernels", lambda c, v: None):
        dpv._run_vllm(ctx, payload, "/root/.vllm", "0.30.0")
    return state


def test_matching_version_passes_and_writes_snapshot():
    """Control: detected == requested -> success, snapshot records the version."""
    state = _run("0.33.0", "0.33.0\n0.33.0\n")
    call = state.set_snapshot.call_args
    assert call.args[0] == "vllm"
    assert call.kwargs["version"] == "0.33.0"
    assert call.kwargs["previous_version"] == "0.30.0"


def test_version_mismatch_must_fail_install():
    with pytest.raises(DeploymentError):
        _run("0.99.0", "0.32.0\n0.32.0\n")
