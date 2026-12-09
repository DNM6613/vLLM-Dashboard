"""QE-14 advisory-only transition table contract (audit 2026-11-26 T-11).

`StateMachine.update_model_status` (backend/controller/state_machine.py)
treats `_ALLOWED_TRANSITIONS` as ADVISORY: an "illegal" transition is
logged as a warning but still APPLIED, and the method keeps returning True
for a known model. All 15 call sites ignore the return value on purpose —
status-sync and the watchdog rely on transitions always landing.

Nothing pinned this: a future "fix" that turns the table into a rejection
(which would silently break status-sync/watchdog flows) left the suite
green. This test locks the contract as designed: illegal transition ->
no exception, status applied, warning recorded; legal transition -> no
warning. A throwaway StateMachine on a tmp state file keeps the global
singleton's state file untouched.
"""

import logging

from backend.controller.state_machine import StateMachine
from backend.schemas.model import ModelStatus


def test_transition_table_is_advisory_only(tmp_path, caplog):
    sm = StateMachine(state_file=str(tmp_path / "models_state.json"))
    sm.add_model("t11", "t11", "/opt/models/t11",
                 config={"name": "t11", "path": "/opt/models/t11"})

    # Park the model in RUNNING first (legal from STOPPED), where
    # _ALLOWED_TRANSITIONS lists only {RUNNING, STOPPED, FAILED} — a
    # DOWNLOADED transition from there is "illegal" by the table, but the
    # contract says: apply it anyway, warn, never reject.
    assert sm.update_model_status("t11", ModelStatus.RUNNING) is True
    with caplog.at_level(logging.WARNING):
        result = sm.update_model_status("t11", ModelStatus.DOWNLOADED, "t11 advisory")

    # not rejected: known model -> True, no exception, status applied
    assert result is True
    assert sm.get_model("t11").status is ModelStatus.DOWNLOADED

    # the advisory warning fired (pin the log, not just silence)
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("_ALLOWED_TRANSITIONS" in r.getMessage() for r in warnings)

    # control: a legal transition (DOWNLOADED -> STOPPED) applies with NO
    # warning — the advisory log stays a signal, not noise.
    n_before = len(caplog.records)
    assert sm.update_model_status("t11", ModelStatus.STOPPED) is True
    assert sm.get_model("t11").status is ModelStatus.STOPPED
    assert len(caplog.records) == n_before
