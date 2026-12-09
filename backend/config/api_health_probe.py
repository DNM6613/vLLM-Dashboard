"""Shared vLLM API liveness read (the API light) — audit 2026-11-26 P-12.

Every open tab polls ``/server/health`` every 2 s; before this module each
poll ran its own fresh TCP connect + ``GET /health`` (30 TCP connects/min
per tab, 10 tabs = 1.5/s purely to keep a light lit — on top of the 15 s
status sync, the 5 s runtime-status and the 30 s watchdog, four
functionally duplicate liveness sources).

Isomorphic to the shared read caches used for /cuda, /vllm and
/model metrics (audit 2026-11-26 P-01/P-05): the probe result is cached
for a short TTL and concurrent polls within the window share a single
in-flight probe (single-flight). The cache TTL (1.5 s) is SHORTER than the
poll tick, so a dead vLLM turns the light red within one probe — and
failures are never cached, so a wedged "connected" cannot outlive a single
TTL window (the 2026-10-21 incident posture).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

# The 2 s frontend tick must always see a fresh-enough reading, and a dead
# vLLM must turn the light red within one poll — 1.5 s satisfies both.
API_HEALTH_CACHE_TTL = 1.5

_api_health_cache: tuple[float, tuple, dict[str, Any]] | None = None
_api_health_inflight: asyncio.Task[dict[str, Any]] | None = None


def reset_api_health_cache() -> None:
    """Test reset hook: clear the shared API-health cache."""
    global _api_health_cache, _api_health_inflight
    _api_health_cache = None
    _api_health_inflight = None


def _fingerprint(config) -> tuple:
    return (
        config.host,
        config.api_key,
        config.use_auth,
        tuple(sorted((config.extra_headers or {}).items())),
    )


async def read_api_health() -> dict[str, Any]:
    """Serve the vLLM liveness probe through the shared TTL cache.

    The no-server-configured fast path bypasses the cache (nothing to
    probe). Success and failure results are both cached for the TTL:
    unlike the model-metrics cache (which must never mask a fresh probe
    after a vLLM (re)start), the light's value is a pure liveness bit and
    caching a failure avoids re-storming a refused port 30 times/min.
    """
    global _api_health_cache, _api_health_inflight
    from .remote_client import config_manager
    config = config_manager.get_config()

    if not config.host or config.host in ("localhost", "127.0.0.1"):
        return {"reachable": True, "service_ok": True,
                "error_code": None, "status": "no server configured"}

    fp = _fingerprint(config)
    now = time.monotonic()
    if _api_health_cache is not None and _api_health_cache[1] == fp \
            and now - _api_health_cache[0] < API_HEALTH_CACHE_TTL:
        return _api_health_cache[2]

    if _api_health_inflight is not None and not _api_health_inflight.done():
        return await asyncio.shield(_api_health_inflight)

    task = asyncio.create_task(config_manager.get_health())
    _api_health_inflight = task

    def _settle(done: asyncio.Task[dict[str, Any]]) -> None:
        global _api_health_cache, _api_health_inflight
        if _api_health_inflight is done:
            _api_health_inflight = None
        if done.cancelled() or done.exception() is not None:
            return
        _api_health_cache = (time.monotonic(), fp, done.result())

    task.add_done_callback(_settle)
    try:
        return await asyncio.shield(task)
    except Exception:
        # get_health never raises (it maps every failure to a structured
        # payload) — this only guards a truly unexpected probe crash so the
        # inflight slot cannot wedge.
        if _api_health_inflight is task:
            _api_health_inflight = None
        raise
