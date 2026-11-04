"""Watchdog crash-history state + the restart-attempt machinery.

Split out of ``model_watchdog.py`` (file-size gate): the module-level
crash history / suspension / in-flight / pending-restart collections and
the restart attempt itself (presence probe, zombie force-kill, start
delivery) live here. ``model_watchdog.py`` re-exports the names and both
modules see the SAME collection objects (the test suite only mutates them
via ``.clear()`` / ``.add()`` / item assignment, never rebinds the module
attributes, so the re-exported references stay valid).

``_attempt_restart`` resolves ``state_machine`` and
``_deliver_start_command`` through the facade's globals (lazy import
inside the function — no module-level cycle) because the test-suite
rebinds ``model_watchdog.state_machine`` / ``model_watchdog
._deliver_start_command`` on the facade module; a binding from this
module's globals would make those patches invisible.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from fastapi import HTTPException

# NOTE: no module-level state_machine import here — _attempt_restart
# resolves it through the watchdog facade (see the module docstring).
from ..schemas.model import ModelStatus
from . import model_service as _ms

logger = logging.getLogger(__name__)

NO_START_COMMAND_MESSAGE = "自动启动失败：未配置启动命令（在启动配置中设置后手动启动）"

# model_id -> list of (timestamp, synthetic). Synthetic (replayed) events
# still schedule restart attempts but are excluded from the breaker count.
_crash_events: dict[str, list[tuple[datetime, bool]]] = {}
_inflight: set[str] = set()
_suspended: set[str] = set()
# model_id -> pending 10 s delayed-restart task. Audit 2026-10-23 A-2:
# keyed by model so a manual stop can CANCEL the scheduled attempt — the
# old set only cleared the crash history, and the task still fired and
# re-launched a model the user had just stopped.
_restart_tasks: dict[str, asyncio.Task] = {}


def _clear(model_id: str) -> None:
    # Cancel the pending restart of this model (audit 2026-10-23 A-2):
    # clearing the history alone left the scheduled task free to fire.
    task = _restart_tasks.pop(model_id, None)
    if task is not None:
        task.cancel()
    _crash_events.pop(model_id, None)
    _suspended.discard(model_id)


# NOTE: ``_restart_after_delay`` deliberately stays on the watchdog facade
# — the test suite REBINDS ``model_watchdog.RESTART_DELAY_SECONDS`` on the
# facade module (test_model_lock), and the sleep must read the rebound
# value, which a re-export of this module's globals would not see.


async def _deliver_start_command(command: str) -> None:
    """Send the start command to the persistent console PTY.

    The manual (browser) flow delivers the command itself — the frontend
    opens a console WebSocket in ``mode=start`` and sends it (see
    useConsoleWebSocket.startConsoleForModel). The watchdog has no client,
    so the backend must send it here: without this, every auto-start sets
    LOADING, the 10 s probe finds no vLLM process and rolls back, and the
    model flaps forever (incident 2026-10-17 10:15: ~65 undelivered
    attempts over 20 minutes until a manual start).
    """
    config = _ms.config_manager.get_config()
    session, _created = await asyncio.to_thread(
        _ms.console_session_manager.get_or_create, config)
    if session is None:
        logger.warning(
            "Model lock watchdog: no console session — start command "
            "not delivered (the probe rollback will retry)")
        return
    if not command.endswith("\n"):
        command += "\n"
    if session.send_command(command):
        logger.info("Model lock watchdog: start command delivered to console PTY")
    else:
        logger.warning(
            "Model lock watchdog: start command not delivered "
            "(PTY send window exhausted — the probe rollback will retry)")


async def _attempt_restart(model_id: str) -> None:
    # Lazy facade import (file-size split): state_machine and
    # _deliver_start_command are resolved through the facade's globals so
    # tests rebinding them on the facade module stay visible. At call time
    # every module is fully loaded (the facade imports this one, never the
    # other way round at module level).
    from . import model_watchdog as _facade
    model = _facade.state_machine.get_model(model_id)
    if model is None or not model.locked:
        _clear(model_id)
        return
    if model.status is ModelStatus.RUNNING:
        # Reached RUNNING = recovered (manual start or a successful
        # auto-start): clear crash history and any suspension.
        _clear(model_id)
        return
    if model.status is ModelStatus.LOADING:
        # An in-flight attempt (ours or manual) is NOT recovery: the crash
        # history must survive so a broken start command accumulates breaker
        # counts instead of being wiped every flap cycle — incident
        # 2026-10-17 10:15 looped ~65 times on exactly this. Recovery is
        # confirmed only by reaching RUNNING.
        return
    if model_id in _suspended or model_id in _inflight:
        return
    # audit 2026-11-04 D-12: a manual stop in flight is not a crash — the vLLM
    # API process is still tearing down (exactly the zombie-detection window),
    # so a force-kill + re-launch here would cancel a stop the user just issued
    # (same invariant as model_status_sync:142/171/186). Keep the crash event
    # for the next tick instead of restarting now.
    if _ms.is_stopping(model_id):
        return
    # Claim BEFORE any await (audit 2026-10-20 P1-2): the 10 s delayed
    # restart task and the 30 s tick can enter the same model concurrently;
    # a check-then-add that straddles the presence probe's awaits lets the
    # second attempt through, and its 409 used to wipe the breaker count
    # (incident 2026-10-17 10:15, concurrent-409 variant).
    _inflight.add(model_id)
    try:
        # P2-1 guard (audit 2026-10-17): after a dashboard restart the
        # in-memory status is the coerced STOPPED, so start_model's 409
        # check cannot see a live remote. Probe first — under the
        # single-lock design any vLLM process on the remote is ours; if it
        # is still alive, keep the event (the tick's sync reconciles the
        # status and clears it) and do not re-deliver the start command
        # (which may carry cleanup/kill logic).
        try:
            config = _ms.config_manager.get_config()
            target = _ms.resolve_api_target(config)
            present = await _ms._check_vllm_present_strict(config.host, target.port)
        except Exception as e:
            logger.warning(f"Model lock watchdog: presence probe failed for {model_id}: {e}")
            present = None
        if present is True:
            # Audit 2026-10-22 BCK-1: a live port is not proof of a live
            # engine — after an engine-core crash the API process keeps the
            # port open while /health answers non-2xx (the 2026-10-22 01:19
            # zombie sat invisible for 70 minutes). A healthy engine keeps
            # the old behavior (skip — sync reconciles the status); a dead
            # engine under a live port is force-killed and restarted here,
            # because waiting for sync would deadlock: sync's zombie
            # downgrade is what armed this event, and this guard used to
            # block the restart path forever.
            engine_healthy = await _ms._check_vllm_engine_health()
            if engine_healthy is not False:
                logger.info(
                    f"Model lock watchdog: {model_id} still has a vLLM process on the "
                    f"remote — skipping auto-start until sync reconciles the status")
                return
            executor = _ms.get_remote_executor()
            logger.error(
                f"Model lock watchdog: {model_id} zombie state — vLLM port alive "
                f"but /health unhealthy (engine core dead); force-killing the "
                f"leftover process before the restart")
            kill = await asyncio.to_thread(executor.stop_vllm, True, model.path)
            if not kill.get("success"):
                logger.warning(
                    f"Model lock watchdog: zombie force-kill of {model_id} reported "
                    f"failure: {kill.get('error')} — attempting the start anyway")
        result = await _ms.start_model(model_id)
        logger.info(f"Model lock watchdog: auto-restarted locked model {model_id}")
        try:
            await _facade._deliver_start_command(result.get("command", ""))
        except Exception as e:
            # Delivery failure must not kill the watchdog loop; the 10 s
            # probe rollback + re-arm retries the start on the next attempt.
            logger.warning(
                f"Model lock watchdog: start command delivery failed for "
                f"{model_id}: {e}")
    except HTTPException as e:
        if e.status_code == 409:
            # Distinguish WHO is blocking the start (audit 2026-10-20 P1-2):
            # an in-flight attempt (a manual start, or our own pre-fix
            # race) is NOT recovery — clearing here would wipe the breaker
            # count every flap cycle. Only an externally recovered model
            # (RUNNING) clears the history.
            other = _facade.state_machine.get_model(model_id)
            if other is not None and other.status is ModelStatus.LOADING:
                logger.info(
                    f"Model lock watchdog: {model_id} start conflicted with an "
                    f"in-flight attempt — keeping crash history")
            else:
                _clear(model_id)
        elif e.status_code == 400 and "Start command" in str(e.detail):
            _facade.state_machine.update_model_status(
                model_id, ModelStatus.FAILED, error_message=NO_START_COMMAND_MESSAGE)
            _clear(model_id)
            logger.error(
                f"Model lock watchdog: {model_id} has no start command — "
                f"auto-restart cleared")
        else:
            logger.warning(
                f"Model lock watchdog: auto-restart of {model_id} deferred "
                f"({e.status_code}: {e.detail}) — will retry on next tick")
    finally:
        _inflight.discard(model_id)
