"""Console session manager (facade).

Split per the file-size gate (<=300 lines). ``ConsoleSession`` (buffered PTY
reader/writer) lives in ``console/session.py`` and the ``/ws/console``
WebSocket endpoint in ``console/ws_console.py`` (re-exported below). This
module owns the session manager (single-flight creation, capacity eviction,
attach counting) and the ``console_session_manager`` singleton.

``config_manager`` / ``ws_api_key_valid`` are re-exported here because the
endpoint (``ws_console.py``) resolves them through this facade's globals —
tests rebind those attributes on this module and call
``websocket_console`` through it.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import threading
import time

from ..config.remote_client import config_manager as config_manager
from ..executor.remote.ssh import build_ssh_client
from ..middleware import ws_api_key_valid as ws_api_key_valid
from .session import ConsoleSession as ConsoleSession  # re-export
from .ws_console import (  # re-export (file-size split)
    CONSOLE_MAX_INPUT_CHARS as CONSOLE_MAX_INPUT_CHARS,
)
from .ws_console import (
    CONSOLE_POLL_INTERVAL as CONSOLE_POLL_INTERVAL,
)
from .ws_console import (
    WS_CHUNK_SIZE as WS_CHUNK_SIZE,
)
from .ws_console import (
    websocket_console as websocket_console,
)

logger = logging.getLogger(__name__)


class ConsoleSessionManager:

    _MAX_SESSIONS = 5
    # How long a concurrent get_or_create waits for an in-flight session
    # creation (SSH connect can take several seconds) before giving up.
    _CREATE_WAIT_TIMEOUT = 20.0
    _CREATING = object()

    def __init__(self):
        self._sessions: dict[str, ConsoleSession | object] = {}
        self._lock = threading.Lock()

    def _key(self, config):
        pw_hash = hashlib.sha256(
            (config.ssh_password or "").encode("utf-8")).hexdigest()[:12]
        return f"{config.host}:{config.ssh_port}:{config.ssh_username}:{pw_hash}"

    def _purge_stale(self) -> None:
        """Close and drop dead sessions. Call with the lock held."""
        stale_keys = [
            k for k, v in self._sessions.items()
            if v is not self._CREATING and not v.is_alive()
        ]
        for k in stale_keys:
            self._sessions[k].close()
            del self._sessions[k]

    def _evict_one_locked(self) -> bool:
        """Free a slot by evicting the first evictable session. Call with
        the lock held. Sessions with an attached WebSocket are never
        evicted — refusing is preferred over killing a live console.
        """
        for key, s in self._sessions.items():
            if s is self._CREATING:
                continue
            if s.active_ws > 0:
                continue
            s.close()
            del self._sessions[key]
            return True
        return False

    def attach(self, session: ConsoleSession) -> None:
        with self._lock:
            session.active_ws += 1

    def detach(self, session: ConsoleSession) -> None:
        with self._lock:
            session.active_ws = max(0, session.active_ws - 1)

    def get_or_create(self, config) -> tuple[ConsoleSession | None, bool]:
        key = self._key(config)
        deadline = time.monotonic() + self._CREATE_WAIT_TIMEOUT
        while True:
            with self._lock:
                self._purge_stale()
                session = self._sessions.get(key)
                if session is self._CREATING:
                    creating = True
                elif session is not None and session.is_alive():
                    return session, False
                else:
                    creating = False
                    if (len(self._sessions) >= self._MAX_SESSIONS
                            and not self._evict_one_locked()):
                        return None, False
                    self._sessions[key] = self._CREATING
            if creating:
                # A concurrent connection is establishing this session;
                # wait for it instead of failing immediately.
                if time.monotonic() >= deadline:
                    return None, False
                time.sleep(0.2)
                continue

            # audit 2026-11-04 D-02: if _create raises (e.g. shell allocation
            # refused after SSH auth, MaxSessions exhausted) the _CREATING
            # sentinel set above must be released, otherwise every later
            # connect for this host busy-waits the deadline and returns
            # (None, False) forever until the process restarts. Return
            # (None, False) so the caller takes its existing failure path and
            # the slot is retryable.
            try:
                session = self._create(config)
            except Exception as e:
                logger.error(
                    f"[Console] session creation failed for {config.host}: {e}")
                with self._lock:
                    if self._sessions.get(key) is self._CREATING:
                        del self._sessions[key]
                return None, False
            with self._lock:
                if self._sessions.get(key) is self._CREATING:
                    if session is not None:
                        self._sessions[key] = session
                        return session, True
                    del self._sessions[key]
                    return None, False
                if session is not None:
                    session.close()
            return None, False

    def get_session(self, config) -> ConsoleSession | None:
        key = self._key(config)
        with self._lock:
            session = self._sessions.get(key)
            if session is self._CREATING:
                return None
            if session is not None and session.is_alive():
                return session
        return None

    def _create(self, config) -> ConsoleSession | None:
        try:
            ssh = build_ssh_client(
                host=config.host,
                port=config.ssh_port,
                username=config.ssh_username,
                password=config.ssh_password,
                key_path=config.ssh_key_path or "",
            )
        except Exception as e:
            logger.error(f"[Console] SSH connection failed: {e}")
            return None

        # audit 2026-11-04 D-02: shell allocation / reader startup can fail
        # AFTER auth; a raise here leaked the SSH client (and, pre-fix, left
        # the get_or_create sentinel wedged). Close the connection and return
        # None on any late failure.
        try:
            channel = ssh.invoke_shell(term="xterm-256color", width=200, height=50)
            channel.setblocking(0)

            session = ConsoleSession(ssh, channel)
            session.start_reader()
        except Exception as e:
            logger.error(f"[Console] session setup failed for {config.host}: {e}")
            with contextlib.suppress(Exception):
                ssh.close()
            return None
        logger.info(f"[Console] Created new session for {config.host}")
        return session

    def active_session_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._sessions.values()
                       if s is not self._CREATING)

    def close_all(self) -> None:
        """audit 2026-11-26 B-06: close every live session (shutdown path).

        The app lifespan used to drop the process without closing the
        console SSH PTYs — the remote shells stayed open (and the
        reader threads' socket reads died mid-stream). Called from
        ``main.lifespan``'s finally block."""
        with self._lock:
            sessions = [s for s in self._sessions.values()
                        if s is not self._CREATING]
            self._sessions.clear()
        for s in sessions:
            with contextlib.suppress(Exception):
                s.close()

console_session_manager = ConsoleSessionManager()
