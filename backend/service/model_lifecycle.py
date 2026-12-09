"""Model lifecycle: start / stop (remote stop verification, env unset).

Split out of ``model_service.py`` (file-size gate). Shared state and patch
hooks live on the ``model_service`` facade and are resolved through it.
The stop-side helpers (stop-wait command / wait loop / env unset) and the
stop-window flag block (``_stopping_models`` + window helpers, moved to
``model_stop_ops.py`` for the gate — audit 2026-11-26 closeout) live in
``model_stop_ops.py`` and are re-exported below: importers and tests keep
resolving every name through this facade, and the re-exported set is the
very object ``model_stop_ops`` mutates.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shlex

from fastapi import HTTPException

from ..config.model_launch_config import launch_config_manager, parse_env_vars
from ..config.remote_client import config_manager
from ..schemas.model import ModelStatus
from . import model_service as _ms
from .model_stop_ops import (
    _build_stop_wait_command as _build_stop_wait_command,
)
from .model_stop_ops import (
    _stopping_models as _stopping_models,
)
from .model_stop_ops import (
    _unset_launch_env_vars as _unset_launch_env_vars,
)
from .model_stop_ops import (
    _wait_for_remote_stop as _wait_for_remote_stop,
)
from .model_stop_ops import (
    begin_deletion_window as begin_deletion_window,
)
from .model_stop_ops import (
    begin_deployment_stop_window as begin_deployment_stop_window,
)
from .model_stop_ops import (
    end_deletion_window as end_deletion_window,
)
from .model_stop_ops import (
    end_deployment_stop_window as end_deployment_stop_window,
)
from .model_stop_ops import (
    is_stopping as is_stopping,
)
from .vllm_access_log import vllm_access_log

logger = logging.getLogger(__name__)

async def _verify_start_probe(model_id: str, api_host: str, api_port: int) -> None:
    # The console PTY auto-sends the start command a few seconds after
    # start_model returns. Verify the vLLM process actually appeared, so a
    # dead console does not leave the model stuck in LOADING until the
    # 2-minute sync grace expires. Roll back only on a definite negative —
    # an unknown probe result keeps the status for the sync loop to settle.
    await asyncio.sleep(_ms._START_PROBE_DELAY)
    model = _ms.state_machine.get_model(model_id)
    if not model or model.status != ModelStatus.LOADING:
        return
    present = await _ms._check_vllm_present_strict(api_host, api_port)
    if present is False:
        # A slow cold start (the console PTY delivers the start command late,
        # or the process takes a moment to spawn) can miss the first probe;
        # re-check once before declaring a crash, so a slow start does not
        # burn a spurious crash event toward the watchdog breaker
        # (audit 2026-10-20 P2-9).
        await asyncio.sleep(_ms._START_PROBE_DELAY)
        model = _ms.state_machine.get_model(model_id)
        if not model or model.status != ModelStatus.LOADING:
            return
        present = await _ms._check_vllm_present_strict(api_host, api_port)
    if present is False:
        # Audit 2026-10-22 BCK-5: a manual stop in flight removes the
        # process on purpose — skip the rollback/crash path entirely. If
        # the stop has ALREADY finished, the status re-check above caught
        # it (stop flips LOADING→STOPPED before clearing the flag).
        if model_id in _stopping_models:
            return
        logger.warning(
            f"No vLLM process detected ~{2 * _ms._START_PROBE_DELAY:.0f}s after start "
            f"for {model_id} — rolling back to STOPPED")
        _ms.state_machine.update_model_status(model_id, ModelStatus.STOPPED)
        _ms.state_machine.clear_current_model(model_id)
        # A silent start failure (e.g. the console PTY was not ready and the
        # start command was never delivered) must not orphan the watchdog:
        # re-arm the crash event so the next attempt retries, mirroring the
        # sync path's LOADING→STOPPED handling (incident 2026-10-17).
        if model.locked:
            _ms._watchdog_on_crash(model_id)


async def _start_model(model_id: str) -> dict:
    model = _ms.state_machine.get_model(model_id)
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")

    if model.status in (ModelStatus.RUNNING, ModelStatus.LOADING):
        raise HTTPException(status_code=409, detail=f"Model is already {model.status.value}")

    # audit 2026-11-26 B-03 (D-11 residual): snapshot for the post-probe
    # re-check below. last_started_at advances on every LOADING transition
    # (state_machine), so a newer value proves the model was (externally)
    # started during the ~40s probe window.
    snapshot_last_started = model.last_started_at

    # Audit 2026-10-22 BCK-2: refresh=True bypasses the cache and runs a
    # full SSH round in this thread — bound it with the event-loop wall
    # clock so a wedged round cannot stall the start path indefinitely.
    try:
        ssh = await asyncio.wait_for(
            asyncio.to_thread(_ms.check_ssh_connectivity, True),
            timeout=_ms.settings.SSH_CMD_TIMEOUT * 4,
        )
    except TimeoutError:
        raise HTTPException(
            status_code=503,
            detail="AI server unreachable via SSH — the connectivity probe itself timed out"
        )
    if not ssh.get("connected"):
        raise HTTPException(
            status_code=503,
            detail=f"AI server unreachable via SSH — model start requires SSH ({ssh.get('error', 'unknown error')})"
        )

    # audit 2026-11-04 D-11 (F-ARCH-06): the SSH probe above can take up to
    # SSH_CMD_TIMEOUT*4 (~40s). During that window the model's status can
    # change under us — a sync tick flips it RUNNING on positive process
    # evidence, the user then clicks stop (stop_model runs without the
    # start lock; the status stays RUNNING/LOADING until its kill is
    # verified), or a deployment stop window flips it STOPPED while setting
    # the stop flag. Without this re-check the transition below would move
    # the just-stopped model to LOADING and re-issue the start command,
    # silently undoing the user's explicit stop. Re-apply the entry
    # predicate from the top of this function (not RUNNING/LOADING — the
    # model may legitimately still be STOPPED/FAILED/DOWNLOADED, all valid
    # start sources here) and refuse while a stop is in flight. There is no
    # await between this check and the LOADING transition below, so the
    # two cannot be interleaved.
    model = _ms.state_machine.get_model(model_id)
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    if model.status in (ModelStatus.RUNNING, ModelStatus.LOADING):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Model status changed to {model.status.value} during the "
                f"SSH connectivity probe — start aborted"))
    if is_stopping(model_id):
        raise HTTPException(
            status_code=409,
            detail="Model is being stopped — start aborted")
    # audit 2026-11-26 B-03: D-11's re-check above covers an IN-FLIGHT
    # stop, not one that COMPLETED during the probe: an external start
    # (console PTY) followed by a finished stop leaves STOPPED with the
    # flag already cleared, so the re-check above would pass and silently
    # revive the model the user just stopped. A newer last_started_at
    # proves a start happened inside the window — refuse (retryable 409).
    if model.last_started_at is not None and (
            snapshot_last_started is None
            or model.last_started_at > snapshot_last_started):
        raise HTTPException(
            status_code=409,
            detail=(
                "Model was started during the SSH connectivity probe — "
                "start aborted; start again if intended"))

    config = launch_config_manager.load_config(model_id)
    if not config or not config.get("start_command"):
        raise HTTPException(status_code=400, detail="Start command not configured")

    try:
        parsed_env = parse_env_vars(config.get("env_vars", ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid environment variables: {e}")

    _ms.state_machine.update_model_status(model_id, ModelStatus.LOADING)
    _ms.state_machine.set_current_model(model_id)
    _ms._mark_auto_bench_pending(model_id)

    executor = _ms.get_remote_executor()
    activate_cmd = executor._get_activate_cmd()
    start_command = config["start_command"]
    if activate_cmd:
        start_command = re.sub(r'^source\s+\S*activate\S*\s*(?:&&\s*|\n)?', '', start_command).lstrip()
        full_command = f"{activate_cmd}{start_command}"
    else:
        full_command = start_command

    if parsed_env:
        full_command = "".join(
            f"export {key}={shlex.quote(value)} && " for key, value in parsed_env
        ) + full_command

    server_config = config_manager.get_config()
    target = _ms.resolve_api_target(server_config)
    task = asyncio.create_task(
        _ms._verify_start_probe(model_id, server_config.host, target.port))
    _ms._start_probe_tasks.add(task)
    task.add_done_callback(_ms._start_probe_tasks.discard)

    # Access-panel session boundary (2026-10-24 user ruling): every vLLM
    # service (re)start restarts the per-IP stats — the previous instance's
    # aggregates are dropped now, and the next poll skips the access log's
    # pre-restart tail (the start point is persisted so a dashboard restart
    # resumes the same session). Manual starts, stop-then-start switches,
    # and watchdog auto-relaunches all funnel through here.
    vllm_access_log.mark_session_start()

    return {
        "status": "loading",
        "model_id": model_id,
        "command": full_command
    }


async def start_model(model_id: str) -> dict:
    async with _ms._start_lock:
        return await _start_model(model_id)


async def stop_model(model_id: str) -> dict:
    executor = _ms.get_remote_executor()

    model = _ms.state_machine.get_model(model_id)
    model_path = model.path if model else ""

    # Audit 2026-10-22 BCK-5: the flag must cover the whole stop (kill +
    # verify-wait) so the start probe never sees the "process gone" window
    # of an intentional stop.
    _stopping_models.add(model_id)
    try:
        stop_result = await asyncio.to_thread(executor.stop_vllm, force=True, model_path=model_path)
        if stop_result.get("mode") == "global":
            logger.warning(
                f"stop_vllm fell back to GLOBAL kill for model {model_id} "
                f"(model_path={model_path!r} not matched — external launch or stale path)"
            )

        wait_path = model_path if stop_result.get("mode") == "scoped" else ""
        stopped = await _wait_for_remote_stop(executor, max_wait=5, model_path=wait_path)
        if not stopped:
            logger.warning(f"vLLM process still running after stop for model {model_id}")

        model = _ms.state_machine.get_model(model_id)
        # Audit 2026-10-23 A-6: a DELIVERED kill (SIGKILL cannot be ignored)
        # whose verify probe timed out is not evidence of a live process —
        # the ps check can lag behind GPU teardown. Keeping the model in its
        # old status would close the stop window and let the next sync
        # record a phantom crash (and the watchdog re-launch a model the
        # user just stopped). Only a FAILED kill keeps the old status for
        # the sync loop to reconcile.
        if model and (stopped or stop_result.get("success", False)):
            _ms.state_machine.update_model_status(model_id, ModelStatus.STOPPED)
            _ms.state_machine.clear_current_model(model_id)
            # A manual stop is a deliberate user action, not a crash:
            # drop any pending watchdog crash history (and suspension) so
            # a locked model is NOT re-launched right after the user
            # stopped it (incident 2026-10-22 stop↔auto-restart loop).
            _ms._watchdog_clear(model_id)

        await _unset_launch_env_vars(model_id)
    finally:
        _stopping_models.discard(model_id)

    result = {"status": "success" if stopped else "timeout", "stopped": stopped}
    if not stopped and stop_result.get("error"):
        result["error"] = stop_result["error"]
    return result
