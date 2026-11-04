"""Model lock watchdog: auto-restart a locked model after abnormal exit.

Semantics (2026-10-16, user-confirmed):
- Single lock at a time — enforced by ``state_machine.set_model_locked``
- Crash repair only: a manual stop of a locked model is NOT re-started;
  crash events are recorded solely by the status-sync transitions
  (RUNNING→STOPPED on positive evidence, LOADING→STOPPED with no vLLM
  process). The LOADING hard-cap reset (process present, port conflict)
  deliberately records no crash — restarting would fight an external vLLM.
- Covers AI-server restart and dashboard restart: a dashboard restart
  replays pre-restart RUNNING locked models as *synthetic* crash events
  (``state_machine.take_pending_locked_restarts``) — they schedule the
  restart attempt but do not count against the breaker (restarting the
  dashboard is not a model crash); an AI-server restart is detected by the
  next sync once the server is back.
- Never re-delivers the start command while a vLLM process is still alive
  on the remote: ``_attempt_restart`` probes remote presence first
  (``_check_vllm_present_strict``) because after a dashboard restart the
  in-memory status is the coerced STOPPED and the start_model 409 guard
  cannot see a live remote (audit 2026-10-17 P2-1). Exception: a *zombie*
  engine (port alive, /health non-2xx — the API process outlived the
  engine core) is force-killed and restarted right there, because the
  status-sync zombie downgrade that armed the crash event and this
  presence guard would otherwise deadlock (audit 2026-10-22 BCK-1).
- Breaker: 3 *real* crash/start-failure events within 10 minutes suspends
  auto-restart and marks the model FAILED. Crash history is cleared only
  when the model reaches RUNNING (or on unlock): an in-flight LOADING
  attempt must NOT reset the count, or a broken start command (OOM etc.)
  would flap forever — incident 2026-10-17 10:15 looped ~65 times because
  every watchdog attempt set LOADING and wiped the count before it could
  reach 3.

Split per the file-size gate (<=300 lines): the crash-history state and
the restart-attempt machinery live in ``model_watchdog_restart.py`` and
are re-exported below — both modules see the SAME collection objects.
``RESTART_DELAY_SECONDS`` and ``_restart_after_delay`` stay here: the test
suite rebinds ``model_watchdog.RESTART_DELAY_SECONDS`` on THIS module.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from fastapi import HTTPException

from ..config.model_launch_config import launch_config_manager
from ..controller.state_machine import state_machine
from ..schemas.model import ModelStatus
from . import model_service as _ms
from .model_watchdog_restart import (
    NO_START_COMMAND_MESSAGE as NO_START_COMMAND_MESSAGE,
)
from .model_watchdog_restart import (
    _attempt_restart as _attempt_restart,
)
from .model_watchdog_restart import (
    _clear as _clear,
)
from .model_watchdog_restart import (
    _crash_events as _crash_events,
)
from .model_watchdog_restart import (
    _deliver_start_command as _deliver_start_command,
)
from .model_watchdog_restart import (
    _inflight as _inflight,
)
from .model_watchdog_restart import (
    _restart_tasks as _restart_tasks,
)
from .model_watchdog_restart import (
    _suspended as _suspended,
)

logger = logging.getLogger(__name__)

RESTART_DELAY_SECONDS = 10.0
TICK_SECONDS = 30.0
BREAKER_WINDOW_SECONDS = 600.0
BREAKER_MAX_CRASHES = 3

SUSPEND_MESSAGE = (
    "自动启动已暂停：10 分钟内 {n} 次启动/运行失败。手动启动或解除/重新锁定后恢复"
)

_task: asyncio.Task | None = None
_stopping = False


def is_suspended(model_id: str) -> bool:
    return model_id in _suspended


def on_model_crash(model_id: str, synthetic: bool = False) -> None:
    """Record a crash of a locked model (status-sync transition hook).

    ``synthetic`` marks replayed pre-restart events: the event is still
    recorded (the tick needs it to retry a deferred start) but it does not
    count against the breaker — rapid dashboard restarts must not suspend
    auto-restart of a healthy model.
    """
    now = datetime.now()
    events = [(t, s) for t, s in _crash_events.get(model_id, [])
              if now - t < timedelta(seconds=BREAKER_WINDOW_SECONDS)]
    events.append((now, synthetic))
    _crash_events[model_id] = events

    real = [e for e in events if not e[1]]
    if len(real) >= BREAKER_MAX_CRASHES and model_id not in _suspended:
        _suspended.add(model_id)
        state_machine.update_model_status(
            model_id, ModelStatus.FAILED,
            error_message=SUSPEND_MESSAGE.format(n=len(real)),
        )
        logger.error(
            f"Model lock watchdog: {len(real)} crashes for {model_id} within "
            f"{BREAKER_WINDOW_SECONDS // 60} min — auto-restart suspended, "
            f"model marked FAILED")
        return

    try:
        task = asyncio.get_running_loop().create_task(_restart_after_delay(model_id))
    except RuntimeError:
        return  # no running loop (tests); the tick will pick the event up
    # A newer crash event supersedes the older pending attempt (the
    # _inflight guard already makes a double start impossible).
    _restart_tasks[model_id] = task

    def _forget(done_task: asyncio.Task) -> None:
        if _restart_tasks.get(model_id) is done_task:
            _restart_tasks.pop(model_id, None)

    task.add_done_callback(_forget)


async def _restart_after_delay(model_id: str) -> None:
    await asyncio.sleep(RESTART_DELAY_SECONDS)
    await _attempt_restart(model_id)


async def watchdog_tick() -> None:
    # A-1 (audit 2026-10-17): only reconcile remote state when there is
    # something to repair — a locked model or a pending crash event — so an
    # idle dashboard (no lock) adds no 30 s remote load / log churn.
    if not _crash_events and not any(m.locked for m in state_machine.get_all_models()):
        return
    try:
        await _ms._sync_status_once(timeout=3.0)
    except Exception as e:
        logger.warning(f"Model lock watchdog: status sync failed: {e}")
    # Recovery = the model actually reached RUNNING. A locked model in
    # LOADING (an in-flight attempt, ours or manual) must NOT clear the
    # crash history — see _attempt_restart (incident 2026-10-17 10:15:
    # the clear-on-LOADING let a broken start command flap ~65 times).
    for model in state_machine.get_all_models():
        if model.locked and model.status is ModelStatus.RUNNING:
            _clear(model.id)
    for model_id in list(_crash_events):
        model = state_machine.get_model(model_id)
        if model is None or not model.locked:
            _clear(model_id)
            continue
        # Audit 2026-10-23 A-7: a restart attempt must never kill the tick
        # — the loop owns the loop (an unguarded exception here died with
        # the watchdog task and auto-restart silently stopped).
        try:
            await _attempt_restart(model_id)
        except Exception:
            logger.exception(
                f"Model lock watchdog: restart attempt for {model_id} crashed — "
                f"the loop survives")


async def _watchdog_loop() -> None:
    while not _stopping:
        # Audit 2026-10-23 A-7: same guard for the tick itself (the sync or
        # a state change between the check and the tick could still raise).
        # `except Exception` does NOT swallow CancelledError, so
        # stop_watchdog's cancel unwinds cleanly.
        try:
            await watchdog_tick()
        except Exception:
            logger.exception("Model lock watchdog: tick crashed — the loop survives")
        await asyncio.sleep(TICK_SECONDS)


async def start_watchdog() -> None:
    global _task, _stopping
    if _task is not None and not _task.done():
        return
    for model_id in state_machine.take_pending_locked_restarts():
        model = state_machine.get_model(model_id)
        if model is not None and model.locked:
            logger.info(
                f"Model lock watchdog: replaying pre-restart RUNNING for "
                f"locked model {model_id}")
            on_model_crash(model_id, synthetic=True)
    _stopping = False
    _task = asyncio.create_task(_watchdog_loop())
    logger.info(f"Model lock watchdog started (tick {TICK_SECONDS:.0f}s)")


async def stop_watchdog() -> None:
    global _task, _stopping
    _stopping = True
    for task in list(_restart_tasks.values()):
        task.cancel()
    if _task is not None:
        _task.cancel()
        # Audit 2026-10-22 BCK-9: only the expected CancelledError is
        # swallowed — the old suppress(CancelledError, Exception) hid real
        # shutdown-path bugs without a trace.
        try:
            await _task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Model lock watchdog: loop failed to stop cleanly")
        _task = None


def apply_model_lock(model_id: str, locked: bool) -> dict:
    model = state_machine.get_model(model_id)
    if model is None:
        raise HTTPException(status_code=404, detail="Model not found")
    if locked:
        config = launch_config_manager.load_config(model_id)
        if not config or not config.get("start_command"):
            raise HTTPException(status_code=400, detail="Start command not configured")
    unlocked = state_machine.set_model_locked(model_id, locked)
    if not locked:
        _clear(model_id)
    return {"model_id": model_id, "locked": locked, "unlocked": unlocked}
