"""Deployment pipelines — vLLM install, rollback, reboot runners.

Split out of ``deployment_service.py`` (file-size gate). Driver / CUDA
pipelines live in ``deployment_pipelines_env.py``. The command builders
(``_build_vllm_install_commands`` / ``_build_supervisor_script`` /
``_check_runtime_toolkit_compat`` / ``_kernel_mirror_fallback_cmd`` /
``_install_precompiled_kernels``) and the ``_GH_PROXY`` constant live in
``deployment_pipelines_vllm_cmds.py`` and are re-exported below — tests
patch the facade's attributes and the runners here resolve their names
through the facade's globals.
"""

from __future__ import annotations

import re
import shlex
from typing import Any

from ..executor.remote.deployment_ops import UV_PATH_PREFIX
from . import deployment_service as _ds
from .deployment_common import DeploymentError
from .deployment_pipelines_vllm_cmds import (
    _GH_PROXY as _GH_PROXY,
)
from .deployment_pipelines_vllm_cmds import (
    _build_supervisor_script as _build_supervisor_script,
)
from .deployment_pipelines_vllm_cmds import (
    _build_vllm_install_commands as _build_vllm_install_commands,
)
from .deployment_pipelines_vllm_cmds import (
    _check_runtime_toolkit_compat as _check_runtime_toolkit_compat,
)
from .deployment_pipelines_vllm_cmds import (
    _install_precompiled_kernels as _install_precompiled_kernels,
)
from .deployment_pipelines_vllm_cmds import (
    _kernel_mirror_fallback_cmd as _kernel_mirror_fallback_cmd,
)
from .deployment_task_ctx import TaskContext


def _run_vllm(ctx: TaskContext, payload: dict[str, Any], venv_path: str,
              previous_version: str) -> None:
    mirrors = _ds.deployment_state.get()["mirrors"]
    prepare, install = _build_vllm_install_commands(payload, venv_path, mirrors)

    with ctx.step(0):
        stop = ctx.executor.stop_vllm(force=False)
        if stop.get("success"):
            ctx.log(f"vLLM stopped (mode: {stop.get('mode')})")
        else:
            ctx.log(f"warning: stop_vllm: {stop.get('error')}")
    with ctx.step(1):
        ctx.run_long(prepare, timeout=900)
    with ctx.step(2):
        ctx.run_long(install, timeout=7200)
    with ctx.step(3):
        verify = ctx.exec(
            f"bash -lc 'source {venv_path}/bin/activate 2>/dev/null; "
            f"vllm --version 2>&1 | head -n 3; python -c \"import vllm; print(vllm.__version__)\"'",
            timeout=120,
        )
        stdout = verify.get("stdout") or ""
        m = re.search(r"(\d+\.\d+\.\d+)", stdout)
        if not verify.get("success") or not m:
            raise DeploymentError(
                f"vLLM verification failed: {stdout.strip() or verify.get('stderr') or 'no output'}"
            )
        version = m.group(1)
        # audit 2026-11-04 D-09: when the user pinned a version, the measured
        # version must match it (same strictness as the rollback path :344) —
        # a stale/old vllm left in the venv must not be reported as a
        # successful install. "latest"/empty have no requested version to
        # assert against, so the measured version is only recorded.
        requested = (payload.get("version") or "").strip()
        if requested not in ("", "latest") and version != requested:
            raise DeploymentError(
                f"vLLM version mismatch: requested {requested} but the venv "
                f"reports {version} — the install did not land on the requested version"
            )
        _ds.deployment_state.set_snapshot("vllm", version=version,
                                          previous_version=previous_version,
                                          venv=payload.get("venv_name", ""))
        ctx.log(f"vLLM {version} verified in {venv_path}.")

    with ctx.step(4):
        _install_precompiled_kernels(ctx, venv_path)

    if payload.get("auto_register_service") and len(ctx.task.steps) > 5:
        with ctx.step(5):
            sup_script = _build_supervisor_script(venv_path, ctx.task.id)
            ctx.run_long(sup_script, timeout=300)
            ctx.log("supervisor template written (autostart=false — edit the model path, then enable).")


def _run_reboot(ctx: TaskContext) -> None:
    with ctx.step(0):
        result = ctx.executor.reboot_server()
        if not result.get("success"):
            raise DeploymentError(result.get("error") or "Reboot command failed")
        ctx.log("Reboot command issued. The server should be back within 1-3 minutes.")


def _run_rollback_vllm(ctx: TaskContext, target_version: str, venv_path: str,
                       mirrors: dict[str, Any]) -> None:
    py_bin = f"{venv_path}/bin/python"
    mirror = (mirrors.get("pypi") or "").strip()
    index_args = f"--index-url {shlex.quote(mirror)}" if mirror else ""
    with ctx.step(0):
        stop = ctx.executor.stop_vllm(force=False)
        if stop.get("success"):
            ctx.log(f"vLLM stopped (mode: {stop.get('mode')})")
        else:
            ctx.log(f"warning: stop_vllm: {stop.get('error')}")
    with ctx.step(1):
        ctx.run_long((UV_PATH_PREFIX + f"uv pip install {index_args} --python {py_bin} vllm=={target_version}").replace("  ", " "),
                     timeout=7200)
    with ctx.step(2):
        verify = ctx.exec(
            f"bash -lc 'source {venv_path}/bin/activate 2>/dev/null; "
            f"python -c \"import vllm; print(vllm.__version__)\"'",
            timeout=120,
        )
        stdout = verify.get("stdout") or ""
        if not verify.get("success") or target_version not in stdout:
            raise DeploymentError(
                f"Rollback verification failed: {stdout.strip() or verify.get('stderr') or 'no output'}"
            )
        _ds.deployment_state.set_snapshot("vllm", version=target_version)
        ctx.log(f"vLLM rolled back to {target_version}.")

    with ctx.step(3):
        _install_precompiled_kernels(ctx, venv_path)
