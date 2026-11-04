"""Remote stop verification + launch env unset (model stop side).

Split out of ``model_lifecycle.py`` (file-size gate): the stop-wait
command builder, the stop-verification wait loop, and the launch-env
unset helper. These carry no module state of their own — the stop-window
flag (``_stopping_models``) and the start path stay on the lifecycle
facade, which re-exports this module's three helpers.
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
