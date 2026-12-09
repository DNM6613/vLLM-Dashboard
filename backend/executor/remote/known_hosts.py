"""known_hosts trust-state helpers (file-size gate split from ``ssh.py``).

``ssh.py`` keeps the connection/keepalive/pool logic and owns the
``_known_hosts_path`` resolution (tests patch it there); every function
here takes the path as a parameter, so this module stays location-agnostic
and import-cycle-free.

Audit 2026-11-26 S-01: paramiko's ``HostKeys.save()`` truncates the file
first (open "w") — a crash or power loss mid-write leaves a truncated
known_hosts, which then breaks every later ``load_host_keys``. Persistence
therefore writes a temp file in the same directory and ``os.replace``s it
into place, and a corrupted file fails closed with an actionable
SSHException instead of an opaque ``hostkeys.InvalidHostKey`` traceback
(which is NOT an SSHException subclass — verified on paramiko 5.1.0).
"""

from __future__ import annotations

import contextlib
import os
import threading
from typing import Any

# Guards every known_hosts file I/O (load in ssh.py / persist below). Only
# the file I/O is inside the lock — the handshake runs outside it (audit
# 2026-10-22 REM-1: the missing_host_key callback fires synchronously in
# the connect() thread; holding the lock across the handshake deadlocked
# the first strict connect process-wide).
KNOWN_HOSTS_LOCK = threading.Lock()


def persist_host_keys_atomic(host_keys: Any, path: str) -> None:
    """Atomically persist ``host_keys`` to ``path`` (tmp + os.replace).
    Best-effort: OSError is swallowed, as before — a failed save must never
    take the connection path down with it."""
    tmp = f"{path}.tmp{os.getpid()}"
    try:
        host_keys.save(tmp)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def load_known_hosts(client: Any, path: str) -> None:
    """Load ``path`` into ``client``, failing closed with an actionable
    SSHException. A corrupted line (a save interrupted mid-write, or a bad
    hand edit) makes paramiko raise ``hostkeys.InvalidHostKey`` — not an
    SSHException subclass — which would otherwise escape as an opaque
    traceback and break every new connection to every host."""
    import paramiko
    try:
        client.load_host_keys(path)
    except Exception as exc:
        raise paramiko.SSHException(
            f"known_hosts is unreadable or corrupted ({path}): {exc}. "
            "Repair or delete the file to restore strict SSH."
        ) from exc


class RecordingHostKeyPolicy:
    """Strict-mode missing-host-key policy. Hosts present in the persisted
    known_hosts file are verified (a mismatch aborts the handshake in
    paramiko); a host seen for the first time is accepted AND recorded, so
    every later connection is actually checked. With the default
    AutoAddPolicy a new host's key stays in memory only, making strict mode
    a no-op."""

    def __init__(self, path: str) -> None:
        self._path = path

    # paramiko 5.x invokes the policy as
    # missing_host_key(client, hostkey_name, key) (client.py L448). The
    # argument order here was previously swapped (key, server_hostname),
    # which would AttributeError inside the handshake on the FIRST
    # connection to a not-yet-recorded host (known hosts never reach this
    # callback, so the bug stayed latent).
    def missing_host_key(self, client: Any, hostname: str, key: Any) -> None:
        client.get_host_keys().add(hostname, key.get_name(), key)
        with KNOWN_HOSTS_LOCK:
            persist_host_keys_atomic(client.get_host_keys(), self._path)
