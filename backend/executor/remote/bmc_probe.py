"""Shared BMC (IPMI) status probe for the dashboard — audit 2026-11-26 P-02.

Isomorphic to the SSH lamp's shared background probe (``ssh_probe.py``):
one background thread probes the BMC every ``BMC_PROBE_INTERVAL`` and the
per-request read path (``read_bmc_status``) serves its cache instead of
running a fresh ``fork/exec ipmitool`` + ICMP round per tab per 2 s tick.
Before this module, every open tab opened 30 RMCP+ sessions/min (old BMCs
keep small concurrent-session tables and rate-limit → probe timeouts →
yellow-flashing light) — N tabs now collapse into one background round.

The instance method ``PowerOps.check_bmc_status`` stays the FRESH probe:
the power-on verification loop and the chassis actions must read live
state, never a cached value. Only the API read path (the light) is shared.
"""
from __future__ import annotations

import concurrent.futures
import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

BMC_PROBE_INTERVAL = 5.0
# Beyond this cache age the shared probe thread is treated as wedged and
# restarted (same posture as ssh_probe, audit 2026-10-22 BCK-2 residue).
BMC_PROBE_STALE_SECONDS = 60.0
# Wall-clock bound for a self-heal round: one ipmitool round worst case is
# the 8 s BMC_STATUS_TIMEOUT plus the ICMP ping (1 s) — 12 s covers it.
BMC_PROBE_HEAL_TIMEOUT = 12.0

_bmc_probe_lock = threading.Lock()
_bmc_probe_cache: dict[str, Any] | None = None
_bmc_probe_fp: tuple | None = None
_bmc_probe_thread: threading.Thread | None = None
_bmc_probe_stop = threading.Event()
_bmc_probe_ts: float = 0.0
_bmc_probe_restart_ts: float = 0.0
_bmc_probe_stale_warn_ts: float = 0.0


def _bmc_probe_fingerprint(config) -> tuple:
    return (
        config.bmc_host,
        config.bmc_username or "admin",
        config.bmc_rmcp_port,
        config.bmc_password,
    )


def _run_bmc_probe() -> dict[str, Any]:
    """One fresh round through the (fresh) instance probe."""
    global _bmc_probe_cache, _bmc_probe_fp, _bmc_probe_ts
    from ...config.remote_client import config_manager
    from ..remote_executor import get_remote_executor
    config = config_manager.get_config()
    result = get_remote_executor().check_bmc_status()
    with _bmc_probe_lock:
        _bmc_probe_cache = result
        _bmc_probe_fp = _bmc_probe_fingerprint(config)
        _bmc_probe_ts = time.monotonic()
    return result


def _bmc_probe_loop() -> None:
    while not _bmc_probe_stop.is_set():
        time.sleep(BMC_PROBE_INTERVAL)
        if _bmc_probe_stop.is_set():
            return
        try:
            _run_bmc_probe()
        except Exception:
            logger.exception("BMC shared probe round failed (continues next round)")


def _restart_probe_thread_locked() -> None:
    """(Re)start the background probe thread. Call with the lock held."""
    global _bmc_probe_thread, _bmc_probe_restart_ts
    if _bmc_probe_thread is not None:
        _bmc_probe_stop.set()
        _bmc_probe_thread.join(timeout=2.0)
    _bmc_probe_stop.clear()
    _bmc_probe_thread = threading.Thread(
        target=_bmc_probe_loop, name="bmc-probe", daemon=True)
    _bmc_probe_thread.start()
    _bmc_probe_restart_ts = time.monotonic()


def _self_heal_round() -> dict[str, Any] | None:
    """One bounded fresh round; ``None`` when it exceeds the cap.

    One-shot executor (same pattern as ssh_probe / the BMC power-on path):
    an abandoned round keeps running in its own thread and exits on the
    ipmitool timeout, so a stuck round cannot pile up on a shared queue.
    """
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="bmc-probe-heal")
    try:
        return executor.submit(_run_bmc_probe).result(
            timeout=BMC_PROBE_HEAL_TIMEOUT)
    except concurrent.futures.TimeoutError:
        logger.warning(
            "BMC probe self-heal round exceeded %.0fs — serving last known "
            "state", BMC_PROBE_HEAL_TIMEOUT)
        return None
    finally:
        executor.shutdown(wait=False)


def reset_bmc_probe_cache() -> None:
    """Test hook: clear the shared BMC cache (thread keeps running)."""
    global _bmc_probe_cache, _bmc_probe_fp, _bmc_probe_ts
    with _bmc_probe_lock:
        _bmc_probe_cache = None
        _bmc_probe_fp = None
        _bmc_probe_ts = 0.0


def read_bmc_status() -> dict[str, Any]:
    """API read path (the light): serve the shared background probe's
    cache; a bounded self-heal round self-heals a stale cache so a dead
    or wedged thread cannot pin a stale value.

    Synchronous — the API route wraps it in a thread exactly as before.
    Unconfigured-BMC fast paths return immediately (no probe involved).
    """
    global _bmc_probe_stale_warn_ts
    from ...config.remote_client import config_manager
    config = config_manager.get_config()

    if not config.bmc_host:
        return {"configured": False, "connected": False, "power": None,
                "error": None, "error_code": "not_configured",
                "net_state": "up", "ping_rtt_ms": None}
    if not config.bmc_password:
        return {"configured": True, "connected": False, "power": None,
                "error": "BMC password not configured (Server Config: BMC Password)",
                "error_code": "not_configured",
                "net_state": "up", "ping_rtt_ms": None}

    age = 0.0
    service: dict[str, Any] | None = None
    with _bmc_probe_lock:
        if _bmc_probe_cache is not None and _bmc_probe_fp == _bmc_probe_fingerprint(config):
            age = time.monotonic() - _bmc_probe_ts
            if age > BMC_PROBE_STALE_SECONDS:
                # Wedged thread: restart (throttled, same as ssh_probe) and
                # keep serving the old value until the first new round.
                if time.monotonic() - _bmc_probe_restart_ts >= BMC_PROBE_STALE_SECONDS:
                    logger.warning(
                        "BMC shared probe cache %.0fs stale — restarting the "
                        "probe thread", age)
                    _restart_probe_thread_locked()
                elif time.monotonic() - _bmc_probe_stale_warn_ts >= 30.0:
                    _bmc_probe_stale_warn_ts = time.monotonic()
                    logger.warning(
                        "BMC shared probe cache %.0fs stale after restart "
                        "(thread still wedged)", age)
            service = dict(_bmc_probe_cache)
        elif _bmc_probe_thread is None or not _bmc_probe_thread.is_alive():
            _restart_probe_thread_locked()

    if service is None:
        healed = _self_heal_round()
        if healed is not None:
            service = healed
    if service is None:
        return {"configured": True, "connected": False, "power": None,
                "error": "BMC probe not ready", "error_code": "no_response",
                "net_state": "up", "ping_rtt_ms": None}
    return service
