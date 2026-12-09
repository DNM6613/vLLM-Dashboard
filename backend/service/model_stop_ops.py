"""Remote stop verification + launch env unset (model stop side).

Split out of ``model_lifecycle.py`` (file-size gate): the stop-wait
command builder, the stop-verification wait loop, the launch-env unset
helper, and — audit 2026-11-26 closeout — the stop-window flag block
(``_stopping_models`` + is_stopping/begin/end window helpers), which the
lifecycle facade re-exports so every importer and test patch target keeps
resolving through ``model_lifecycle``. The start path stays on the
lifecycle facade.
"""

from __future__ import annotations

import asyncio
import logging
import shlex
import time

from ..config.model_launch_config import launch_config_manager, parse_env_vars
from ..config.remote_client import config_manager
from ..console.session_manager import console_session_manager
from ..executor.remote.process_ops import (
    _STOP_SELF_SENTINEL,
    _VLLM_MAIN_PATTERN,
    _ps_filter_self,
)
from ..schemas.model import ModelStatus

logger = logging.getLogger(__name__)

def _build_stop_wait_command(model_path: str) -> str:
    if not model_path:
        return (
            f"{_STOP_SELF_SENTINEL}=1; "
            "gpu_pids=$(nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null); "
            "vllm_gpu=''; "
            "for pid in $gpu_pids; do "
            "  if ps -p $pid -o cmd= 2>/dev/null | grep -qi 'vllm'; then "
            "    vllm_gpu=\"$vllm_gpu $pid\"; "
            "  fi; "
            "done; "
            f"main_pids=$({_ps_filter_self(_VLLM_MAIN_PATTERN)}); "
            "if [ -z \"$vllm_gpu\" ] && [ -z \"$main_pids\" ]; then echo CLEAN; else echo BUSY; fi"
        )
    mp = shlex.quote(model_path)
    return (
        f"{_STOP_SELF_SENTINEL}=1; "
        f"mp={mp}; "
        f"main_pids=$(ps -eo pid=,args= 2>/dev/null | grep -v '{_STOP_SELF_SENTINEL}' | grep -F \"$mp\" | grep -i 'vllm' | awk '{{print $1}}'); "
        "gpu_hit=''; "
        "for gpid in $(nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null); do "
        "  if ps -p $gpid -o args= 2>/dev/null | grep -Fq \"$mp\"; then gpu_hit=$gpid; fi; "
        "done; "
        # Audit 2026-10-22 REM-4: a leaked VLLM::Worker grandchild does not
        # carry the model path in its cmdline, so the checks above would call
        # the stop CLEAN while the worker still holds the GPU. The platform
        # runs a single current model, so any live VLLM::Worker means this
        # stop is not finished. The probe chain's own cmdlines carry the
        # sentinel and are filtered by grep -v (same trick as main_pids).
        f"worker_cnt=$(ps -eo cmd= 2>/dev/null | grep -v '{_STOP_SELF_SENTINEL}' | grep -cE '{_STOP_SELF_SENTINEL}|VLLM::Worker'); "
        "if [ -z \"$main_pids\" ] && [ -z \"$gpu_hit\" ] && [ \"${worker_cnt:-0}\" = 0 ]; then echo CLEAN; else echo BUSY; fi"
    )


async def _wait_for_remote_stop(executor, max_wait: int = 8, model_path: str = "") -> bool:
    # Wall-clock deadline: SSH round-trips are not instantaneous, so counting
    # logical iterations let the real wait exceed max_wait. Check first (the
    # stop command already ran), then poll every second until the deadline.
    deadline = time.monotonic() + max_wait
    cmd = _build_stop_wait_command(model_path)
    while True:
        check = await asyncio.to_thread(executor.execute, cmd)
        if check["success"] and "CLEAN" in check["stdout"]:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(1)


async def _unset_launch_env_vars(model_id: str) -> None:
    """Unset the environment variables declared in the model's launch config in the
    persistent console PTY — the same shell where the start command's `export`s live."""
    config = launch_config_manager.load_config(model_id)
    if not config:
        return
    try:
        parsed_env = parse_env_vars(config.get("env_vars", ""))
    except ValueError as e:
        logger.warning(f"Failed to parse launch env vars for unset (model {model_id}): {e}")
        return
    keys = [k for k, _v in parsed_env]
    if not keys:
        return
    session = await asyncio.to_thread(
        console_session_manager.get_session, config_manager.get_config()
    )
    if session is None:
        return
    cmd = "unset " + " ".join(keys) + "\n"
    if session.send_command(cmd):
        logger.info(f"Unset {len(keys)} launch env var(s) in console session for model {model_id}")
    else:
        logger.warning(f"Failed to send unset command to console session for model {model_id}")


# Audit 2026-10-22 BCK-5: models currently being stopped by a user action.
# _verify_start_probe must not interpret the expected "process gone" as a
# start crash while a manual stop is in flight — that path would roll the
# status back to STOPPED, record a crash, and let the watchdog re-launch
# the model the user just stopped. The same flag guards the status-sync
# crash hooks (model_status_sync): during the stop window the process is
# already dead while the status is still RUNNING/LOADING, and without the
# guard the sync records a "crash" for a deliberate stop (incident
# 2026-10-22 stop↔auto-restart loop on a locked model).
#
# Audit 2026-11-26 closeout: moved here from model_lifecycle.py (file-size
# gate) verbatim; the lifecycle facade re-exports every name, and tests
# mutate ``model_lifecycle._stopping_models`` in place — the re-export
# binds this very set object, so all views stay identical.
_stopping_models: set[str] = set()


def is_stopping(model_id: str) -> bool:
    """True while a user-initiated stop is in flight for the model."""
    return model_id in _stopping_models


def begin_deployment_stop_window() -> list[str]:
    """Enter the deployment stop window (audit 2026-10-23 B-1).

    The deployment pipelines kill vLLM straight through the executor
    (``stop_vllm``), bypassing ``stop_model`` — so without this the next
    status sync reads the deliberate kill as a crash of every locked model
    it stopped (RUNNING/LOADING→STOPPED on positive evidence), letting the
    watchdog re-launch a model while ``uv pip install`` / ``apt purge`` is
    still running. Flipping the affected models to STOPPED inside the
    window (the pipeline's kill is global) attributes the stop to the
    deployment: no crash is recorded and nothing auto-restarts. The model
    is deliberately NOT re-started after the pipeline — the user starts it
    again explicitly. Returns the affected model ids; pass them to
    ``end_deployment_stop_window`` when the pipeline ends (success,
    failure, or cancel).
    """
    # Facade resolved at call time: model_stop_ops sits behind the
    # lifecycle import chain, so a module-level model_service import would
    # close the cycle depending on which module loads first.
    from . import model_service as _ms
    affected: list[str] = []
    for model in _ms.state_machine.get_all_models():
        if model.status in (ModelStatus.RUNNING, ModelStatus.LOADING):
            _stopping_models.add(model.id)
            _ms.state_machine.update_model_status(model.id, ModelStatus.STOPPED)
            _ms.state_machine.clear_current_model(model.id)
            # A deployment stop is a deliberate action, not a crash: drop
            # any pending crash history / suspension (same as a manual stop).
            _ms._watchdog_clear(model.id)
            affected.append(model.id)
    return affected


def end_deployment_stop_window(model_ids: list[str]) -> None:
    """Close the window opened by ``begin_deployment_stop_window`` (audit
    2026-10-23 B-1): the models were already flipped to STOPPED at window
    start, so no transition is pending — a plain discard is safe."""
    for model_id in model_ids:
        _stopping_models.discard(model_id)


def begin_deletion_window(model_id: str) -> None:
    """Audit 2026-11-26 B-02: open the manual-stop flag window for a model
    being deleted. delete_model kills the live vLLM and then rm -rf's its
    files — during the kill + rm window the status-sync crash hooks must
    see a manual stop, or the watchdog re-launches vLLM against the path
    being deleted (observed: a just-deleted model "reviving" with load
    errors). Same flag + watchdog clear as stop_model."""
    from . import model_service as _ms  # call-time facade (see above)
    _stopping_models.add(model_id)
    _ms._watchdog_clear(model_id)


def end_deletion_window(model_id: str) -> None:
    _stopping_models.discard(model_id)
