"""Watchdog crash-breaker 600 s window pruning (audit 2026-11-26 T-07).

`on_model_crash` (backend/service/model_watchdog.py) prunes crash events
older than BREAKER_WINDOW_SECONDS (600 s) before counting them toward the
3-crash breaker. Neither branch was tested — both regressions were
invisible:

* comparison flipped / pruning removed -> crash events from >10 min ago
  still count, and a healthy model gets suspended after an old failure
  cluster;
* window made too wide -> stale events are never dropped, the breaker
  trips on history that should have expired (or, with a too-narrow window,
  real in-window events get dropped and the breaker never trips).

The time source needs no injection: the events' timestamps ARE the input —
seeding them at now()-900 s / now()-500 s exercises both sides of the
window deterministically. `state_machine.update_model_status` is stubbed so
the suspension's status write is asserted without touching the state file.
"""

from datetime import datetime, timedelta
from unittest.mock import patch

from backend.schemas.model import ModelStatus
from backend.service import model_watchdog as wd


class _StatusRecorder:
    """Duck-typed state_machine facade: records suspend-time writes."""

    def __init__(self):
        self.calls = []

    def update_model_status(self, model_id, status, error_message="", **kwargs):
        self.calls.append((model_id, status, error_message))
        return True


def _seed_events(model_id: str, ages_seconds: list[float]) -> None:
    now = datetime.now()
    wd._crash_events[model_id] = [
        (now - timedelta(seconds=age), False) for age in ages_seconds
    ]


def _cleanup(model_id: str) -> None:
    wd._crash_events.pop(model_id, None)
    wd._suspended.discard(model_id)


def test_events_outside_window_do_not_suspend():
    """audit 2026-11-26 T-07: 3 crashes recorded 800-900 s ago are OUT of
    the 600 s window — one more crash must NOT suspend the model, and the
    stale entries must be pruned out of the history."""
    mid = "t07-stale"
    rec = _StatusRecorder()
    _cleanup(mid)
    try:
        _seed_events(mid, [900, 850, 800])
        # no running event loop here: on_model_crash catches the RuntimeError
        # from get_running_loop() and leaves restart scheduling to the tick.
        with patch.object(wd, "state_machine", rec):
            wd.on_model_crash(mid)
        assert mid not in wd._suspended
        assert rec.calls == []
        # pruning dropped all stale entries; only the fresh crash remains
        assert len(wd._crash_events[mid]) == 1
    finally:
        _cleanup(mid)


def test_in_window_events_count_toward_breaker():
    """audit 2026-11-26 T-07: 1 stale (900 s) + 2 in-window (500/100 s)
    seeded events plus one fresh crash = 3 REAL in-window crashes -> the
    breaker suspends and marks the model FAILED with the suspend message;
    the stale event must not appear in the surviving history."""
    mid = "t07-fresh"
    rec = _StatusRecorder()
    _cleanup(mid)
    try:
        _seed_events(mid, [900, 500, 100])
        with patch.object(wd, "state_machine", rec):
            wd.on_model_crash(mid)  # the 3rd in-window real crash
        assert mid in wd._suspended
        assert len(rec.calls) == 1
        model_id, status, message = rec.calls[0]
        assert model_id == mid
        assert status is ModelStatus.FAILED
        assert message == wd.SUSPEND_MESSAGE.format(n=3)
        # surviving history holds only in-window events (stale one pruned)
        now = datetime.now()
        for t, _synthetic in wd._crash_events[mid]:
            assert now - t < timedelta(seconds=wd.BREAKER_WINDOW_SECONDS)
    finally:
        _cleanup(mid)
