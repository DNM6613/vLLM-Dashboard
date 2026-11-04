"""Console session sentinel regression (audit 2026-11-04, D-02 P1: sentinel leak).

10-15 audit P1-1 (confirmed at the gate as D-02): the `_CREATING` sentinel is
written at backend/console/session_manager.py:100, and the latter half of
`_create` (invoke_shell / setblocking / ConsoleSession / start_reader, :144-148)
sits OUTSIDE the try/except that only wraps build_ssh_client (:132-142).
`get_or_create` (:109) has no try/finally, so when any of those raises,
`_sessions[key]` stays `_CREATING` forever:

* `_purge_stale` (:55) explicitly skips sentinels -> never reclaimed
* every subsequent connect busy-waits the 20 s deadline then returns (None, False)
* the host's console is permanently unavailable until the process restarts

The xfail encodes the post-fix invariant: the exception path must release the
slot (10-15 fix direction: try/except/finally around `_create` in
`get_or_create`, plus `ssh.close()` on late failures).
"""
import contextlib
from types import SimpleNamespace

from backend.console.session_manager import ConsoleSessionManager


class _FakeSession:
    def __init__(self, key="s"):
        self.key = key
        self._alive = True
        self.active_ws = 0

    def is_alive(self):
        return self._alive

    def close(self):
        self._alive = False


def _config(host="10.9.9.9"):
    return SimpleNamespace(host=host, ssh_port=22, ssh_username="root",
                           ssh_password="pw")


def test_create_exception_releases_creating_slot():
    m = ConsoleSessionManager()
    cfg = _config()
    saved_timeout = ConsoleSessionManager._CREATE_WAIT_TIMEOUT
    ConsoleSessionManager._CREATE_WAIT_TIMEOUT = 0.4  # keep the test fast
    try:
        def boom(config):
            raise RuntimeError("invoke_shell refused (MaxSessions exhausted)")

        m._create = boom
        # handled internally or propagated — the invariant below is what matters
        with contextlib.suppress(Exception):
            m.get_or_create(cfg)

        key = m._key(cfg)
        # invariant: the sentinel slot must be released, otherwise every later
        # get_or_create for this host busy-waits the deadline and returns
        # (None, False) forever
        assert key not in m._sessions

        # and the next create attempt must succeed
        m._create = lambda config: _FakeSession()
        session, is_new = m.get_or_create(cfg)
        assert session is not None
        assert is_new
    finally:
        ConsoleSessionManager._CREATE_WAIT_TIMEOUT = saved_timeout
