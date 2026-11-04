"""Watchdog zombie-branch guard regression (audit 2026-11-04, D-12 P2).

Confirmed at the gate as D-12 (F-ARCH-07): the watchdog BCK-1 zombie branch
(backend/service/model_watchdog.py:204-229) force-kills and re-starts the model
when "port alive + /health non-2xx", but the whole `_attempt_restart` function
has no `is_stopping` guard — the guard exists only at model_status_sync.py:142/
171/186. While a manual stop is in flight (`_stopping_models` set,
model_lifecycle.py:36/39) the vLLM API process is still tearing down — exactly
the standard zombie-detection window — so the watchdog re-launches a model the
user just stopped.

The xfail encodes the post-fix invariant (fix direction: `if is_stopping:
return` at the _attempt_restart / zombie-branch entry, keeping the crash event
for the next tick). The two control tests lock the currently-correct branches
and MUST PASS today and after the fix — the fix must not disable the normal
auto-restart path.

Encoding note: `_attempt_restart` is driven entirely with duck-typed stubs
(presence probe / engine-health probe / force-kill / start_model) — no real
remote, no real timing. The is_stopping decision is synchronous, which is what
keeps the unit-level lock stable (the D-11 start/stop *race* has a 40 s probe
window and is tracked as an advisory instead).

CRITICAL (fixed bug in this file's first revision): `patch.object()` only
returns a patcher — it patches nothing until it is STARTED (entered as a
context manager or `.start()`-ed). The original revision collected the
patchers in a list and only called `.stop()` on them, so every "patch" was a
silent no-op and the tests ran against the real state machine / real probes.
All patchers are now entered through a single ExitStack.
"""
import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from backend.schemas.model import ModelStatus
from backend.service import model_service as ms
from backend.service import model_watchdog as wd

MODEL_ID = "m1"


def _model(status=ModelStatus.STOPPED):
    return SimpleNamespace(id=MODEL_ID, path="/opt/models/m1/snapshots/x",
                           status=status, locked=True)


def _start_patches(present, engine_healthy, start_calls):
    """Build the (UNSTARTED) patchers for one _attempt_restart drive."""
    config = SimpleNamespace(host="10.9.9.9")
    cm = MagicMock()
    cm.get_config.return_value = config

    async def _present(_host, _port):
        return present

    async def _health():
        return engine_healthy

    async def _start(mid):
        start_calls.append(mid)
        return {"command": ""}

    async def _deliver(_cmd):
        pass

    return [
        patch.object(wd, "state_machine",
                     SimpleNamespace(get_model=lambda mid: _model())),
        patch.object(wd._ms, "config_manager", cm),
        patch.object(wd._ms, "resolve_api_target",
                     lambda cfg: SimpleNamespace(port=8000)),
        patch.object(wd._ms, "_check_vllm_present_strict", _present),
        patch.object(wd._ms, "_check_vllm_engine_health", _health),
        patch.object(wd._ms, "get_remote_executor",
                     return_value=MagicMock(
                         stop_vllm=MagicMock(return_value={"success": True}))),
        patch.object(wd._ms, "start_model", _start),
        patch.object(wd, "_deliver_start_command", _deliver),
    ]


def _clean():
    wd._inflight.discard(MODEL_ID)
    wd._suspended.discard(MODEL_ID)


def _run_attempt(present, engine_healthy, start_calls, manual_stop=False):
    """Drive one _attempt_restart with all probes stubbed; the patchers are
    entered (and reliably stopped) via ExitStack — see the module docstring
    for why un-started patchers were the first-revision bug."""
    _clean()
    try:
        with contextlib.ExitStack() as stack:
            for p in _start_patches(present, engine_healthy, start_calls):
                stack.enter_context(p)
            if manual_stop:
                # A manual stop is in flight. The is_stopping guard the D-12
                # fix must add can live on the facade (_ms.is_stopping) or be
                # imported directly into the watchdog module — patch both so
                # the expectation holds regardless of the fix's binding style
                # (fix-agnostic).
                stack.enter_context(
                    patch.object(ms, "is_stopping", lambda mid: True))
                stack.enter_context(
                    patch.object(wd, "is_stopping", lambda mid: True,
                                 create=True))
            asyncio.run(wd._attempt_restart(MODEL_ID))
    finally:
        _clean()


def test_zombie_restart_must_respect_manual_stop():
    start_calls: list = []
    # manual stop in flight; the zombie window is open (port alive, engine
    # dead) — the watchdog must NOT restart this model
    _run_attempt(True, False, start_calls, manual_stop=True)
    assert start_calls == []


def test_healthy_engine_skips_restart():
    """Control: port alive + engine healthy -> skip, sync reconciles."""
    start_calls: list = []
    _run_attempt(True, True, start_calls)
    assert start_calls == []


def test_zombie_window_without_manual_stop_still_restarts():
    """Control: zombie window, no manual stop in flight -> the BCK-1
    auto-restart MUST still fire (the D-12 fix must not disable it)."""
    start_calls: list = []
    _run_attempt(True, False, start_calls)
    assert start_calls == [MODEL_ID]
