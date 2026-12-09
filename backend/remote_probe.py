"""Wall-clock bound for blocking remote (SSH) operations.

The executor's per-command timeout only covers opening the SSH channel —
reading the output is unbounded, so a stalled remote (e.g. the AI server's
sshd intermittently not sending its protocol banner) can hold a read
endpoint, and its worker thread, indefinitely. :func:`probe_in_thread`
runs the blocking call in a worker thread and caps the await: on timeout
the awaiter is released (the worker thread is abandoned) so the API can
answer 504 / a degraded payload instead of hanging forever and leaking
one pool worker per request.

audit 2026-11-26 P-07: that abandonment is exactly why probe-class work
must NOT run on the default ``asyncio.to_thread`` pool. When sshd is
half-dead (the project's documented recurring failure mode), every hung
probe abandons a worker; on the default pool (container 2-4 vCPU ≈
6-8 workers) 2-5 abandoned threads approach pool capacity and the
console ``get_or_create`` and business ``to_thread`` calls queue 10-45s
behind them (the 504 rate climbs). Probe-class work therefore runs on the
DEDICATED bounded :data:`probe_executor` below: abandoned rounds occupy
at most its 4 workers, and the console/business default pool stays free.
"""
import asyncio
import concurrent.futures
import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# audit 2026-11-26 P-07: dedicated bounded pool for probe-class blocking
# work (SSH exec probes, TCP reach checks, deployment 45-75 s rounds).
PROBE_EXECUTOR_WORKERS = 4
probe_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=PROBE_EXECUTOR_WORKERS, thread_name_prefix="remote-probe")


def _run_in_probe_pool(fn, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return loop.run_in_executor(probe_executor, fn, *args, **kwargs)


class RemoteProbeTimeout(Exception):
    """A remote probe exceeded its wall-clock bound."""


async def probe_in_thread(fn: Callable[..., Any], timeout: float,
                          op: str = "remote probe") -> Any:
    try:
        return await asyncio.wait_for(_run_in_probe_pool(fn), timeout=timeout)
    except TimeoutError as e:
        logger.warning(
            "Remote operation %r exceeded %.0fs wall-clock; "
            "abandoning its worker thread", op, timeout)
        raise RemoteProbeTimeout(f"{op} exceeded {timeout:.0f}s wall-clock") from e


async def run_probe_thread(fn: Callable[..., Any], *args) -> Any:
    """Run ``fn(*args)`` on the dedicated probe pool (no wall-clock bound).

    audit 2026-11-26 P-07: the boundless probe calls that previously rode
    the default to_thread pool (``connection_probes._check_ssh``,
    ``model_status_sync._check_vllm_present_strict``) route through here
    so a half-dead sshd cannot pile hung workers onto the console/
    business pool. Callers that need a wall-clock bound use
    :func:`probe_in_thread` instead."""
    return await _run_in_probe_pool(fn, *args)
