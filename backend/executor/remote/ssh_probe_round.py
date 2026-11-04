"""One fresh SSH probe round (network + service layer).

Split out of ``ssh_probe.py`` (file-size gate): a single ``_probe_once``
round is pure function — it reads nothing from the shared probe cache and
writes nothing to it, so the round logic and the cache/thread state live
in separate modules. ``ssh_probe.py`` re-exports this module's names, so
callers and tests keep resolving ``_probe_once`` through the facade.

``icmp_ping`` is resolved through the facade's globals (lazy import inside
``_probe_once``) — the test-suite rebinds ``ssh_probe.icmp_ping`` on the
facade module, and a module-level import here would make that patch
invisible. ``ssh_pool`` is a shared module object: the tests mutate
``ssh_pool.get`` on the object itself, which both modules see.
"""
from __future__ import annotations

import contextlib
import time
from typing import Any

from .ssh import ssh_pool

# Wall-clock bound for the ``echo ok`` round (channel open + read).
SSH_PROBE_CMD_TIMEOUT = 5


def _classify_service_error(error: str) -> str:
    if "authentication" in error.lower() or "permission denied" in error.lower():
        return "auth"
    return "no_response"


def _probe_once(config) -> dict[str, Any]:
    # Lazy facade import (file-size split): resolve icmp_ping through the
    # facade's globals so tests rebinding ``ssh_probe.icmp_ping`` stay
    # visible. At call time every module is fully loaded.
    from . import ssh_probe as _facade
    if not config.host or config.host in ("localhost", "127.0.0.1"):
        return {
            "connected": False,
            "error": "Remote host not configured",
            "error_code": "not_configured",
            "host_down": True,
            "net_state": "down",
            "latency_ms": None,
        }

    start_time = time.time()
    # Network layer first: one ICMP echo (1 s budget). Ping failure means
    # the host is unreachable — skip the SSH round trip entirely (the fast
    # path behind the header light's red state).
    try:
        rtt = _facade.icmp_ping(config.host)
    except OSError:
        rtt = None
    if rtt is None:
        return {
            "connected": False,
            "host_down": True,
            "error": "host unreachable (ping no response)",
            "error_code": "ping",
            "net_state": "down",
            "latency_ms": round((time.time() - start_time) * 1000, 2),
        }
    client = None
    try:
        # Reuse the shared pool: when a healthy idle connection is pooled the
        # probe costs one channel round-trip, not a full SSH handshake
        # (this probe runs every second).
        client = ssh_pool.get(
            config.host,
            config.ssh_port,
            config.ssh_username,
            config.ssh_password,
            config.ssh_key_path or "",
        )
        _stdin, stdout, _stderr = client.exec_command(
            "echo ok", timeout=SSH_PROBE_CMD_TIMEOUT)
        out = stdout.read().decode("utf-8", errors="replace")
        latency_ms = round((time.time() - start_time) * 1000, 2)

        if out.strip() == "ok":
            return {
                "connected": True,
                "latency_ms": latency_ms,
                "host": config.host,
                "port": config.ssh_port,
                "username": config.ssh_username,
                "error_code": None,
                "net_state": "up",
            }
        else:
            return {
                "connected": False,
                "error": "SSH probe returned unexpected output",
                "error_code": "no_response",
                "net_state": "up",
                "latency_ms": latency_ms
            }
    except Exception as e:
        latency_ms = round((time.time() - start_time) * 1000, 2)
        return {
            "connected": False,
            "error": str(e)[:200],
            "error_code": _classify_service_error(str(e)),
            "net_state": "up",
            "latency_ms": latency_ms
        }
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                ssh_pool.release(
                    client, config.host, config.ssh_port, config.ssh_username)
