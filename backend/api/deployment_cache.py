"""Deployment API — shared endpoint helpers + response TTL cache.

Split out of ``api/deployment.py`` (file-size gate). Route groups live in
``api/deployment_routes_env.py`` / ``api/deployment_routes_driver.py`` /
``api/deployment_routes_tasks.py``. ``config_manager`` and
``get_remote_executor`` are read through the ``api.deployment`` facade so
tests patching those names keep working.

Renamed from ``deployment_common.py`` (audit 2026-11-04 D-17): the name
collided with ``service/deployment_common.py`` and the two files' contents
are unrelated (this one is the API-layer response cache + endpoint
helpers).
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from fastapi import HTTPException

from ..service import deployment_version_probe as version_probe
from ..service.deployment_common import (
    _CUDA_VERSIONS as _CUDA_VERSIONS,
)
from ..service.deployment_service import DeploymentError
from . import deployment as _dep


async def _cuda_versions_dynamic(executor) -> tuple[list[str], str]:
    """Live NVIDIA repo toolkit list (TTL-cached) or the static fallback.

    /cuda is polled every 5 s while the modal is open, so the repo fetch
    must not ride the poll — the probe module's cache + in-flight claim
    bound it. Any failure (stalled SSH, CDN down, unparseable index)
    degrades to the static list with source "fallback" so the tab always
    renders; the wall-clock cap keeps a wedged probe from holding the
    endpoint (same posture as _probe_in_thread).
    """
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(version_probe.probe_cuda_repo_versions, executor), 75)
    except Exception:
        return list(_CUDA_VERSIONS), "fallback"


def _error_to_http(e: DeploymentError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e))


# ---------------------------------------------------------------------------
# Short-TTL + single-flight cache for heavy deployment read endpoints.
#
# The modal fires /cuda and /vllm the moment it opens (user ruling 2026-11-03:
# "load CUDA and vLLM in the background while the driver tab is showing") and
# the 5s poll then re-requests them continuously — but /vllm costs ~10s of
# sequential SSH probes per uncached request, so every poll round re-payed
# that cost and contended with the initial load on the flaky sshd. Caching
# the full payload briefly makes tab switches instant (data is already warm
# from the open-time fetch) and collapses poll load from 12 heavy probes/min
# to a couple. While a task of the kind is in flight the cache is bypassed so
# the progress card's live log tail stays real-time.
# ---------------------------------------------------------------------------

_read_cache: dict[str, tuple[float, Any]] = {}
_read_inflight: dict[str, asyncio.Task[Any]] = {}
_read_cache_lock = threading.Lock()


def reset_read_cache() -> None:
    """Test reset hook (audit 2026-11-04 D-29 / F-QA-02a): clear the api-layer
    TTL payload cache and the single-flight dedup table. Same public posture as
    the service-layer ``deployment_version_probe.reset_caches()`` — the F-QA-02
    root cause was exactly that the api layer had no such hook, so /cuda and
    /vllm probe results leaked across tests and masked a red test for 2 days.
    """
    with _read_cache_lock:
        _read_cache.clear()
        _read_inflight.clear()


async def cached_deployment_read(key: str, ttl: float, bypass: bool, compute):
    """Serve ``compute()`` through a TTL cache with request de-duplication.

    ``bypass`` skips both lookup and store (used while an install task runs,
    so log tails stay live). Concurrent cold requests share one compute task
    (single-flight); failures are never cached, and a requester cancelling
    does not kill the shared compute (shielded await).
    """
    if bypass:
        return await compute()
    with _read_cache_lock:
        hit = _read_cache.get(key)
        if hit is not None and time.monotonic() - hit[0] < ttl:
            return hit[1]
        task = _read_inflight.get(key)
        if task is None:
            task = asyncio.create_task(compute())
            _read_inflight[key] = task

            def _settle(done: asyncio.Task[Any], k: str = key) -> None:
                with _read_cache_lock:
                    if _read_inflight.get(k) is done:
                        del _read_inflight[k]
                if done.cancelled() or done.exception() is not None:
                    return
                with _read_cache_lock:
                    _read_cache[k] = (time.monotonic(), done.result())

            task.add_done_callback(_settle)
    return await asyncio.shield(task)


async def _probe_in_thread(fn, timeout: int = 45):
    """Run a blocking SSH probe with a hard wall-clock bound.

    The executor's per-command timeout only covers opening the SSH channel —
    reading the output is unbounded, so a stalled remote (e.g. the AI server's
    sshd intermittently not sending its protocol banner) can hold a read
    endpoint, and its worker thread, indefinitely.

    audit 2026-11-26 P-07: the round runs on the dedicated bounded probe
    pool (remote_probe.probe_executor) — a wedged deployment probe
    (45-75 s) must not abandon workers on the console/business default
    to_thread pool.
    """
    from ..remote_probe import run_probe_thread
    try:
        return await asyncio.wait_for(run_probe_thread(fn), timeout=timeout)
    except TimeoutError as e:
        raise HTTPException(
            status_code=504,
            detail="Remote probe timed out — the AI server SSH is intermittently slow; retry shortly") from e


def any_task_inflight() -> bool:
    """audit 2026-11-26 P-05: True while any deployment pipeline is queued
    or running — the /state, /drivers and /preflight read caches must be
    bypassed during an install so live progress (log tails, post-reboot
    state, fresh preflight) stays real-time. The lazy ds import keeps the
    api->service import graph acyclic at module load (same pattern as
    _active_task_payload)."""
    from ..service import deployment_service as ds
    return any(
        ds.task_manager.inflight_task(kind) is not None
        for kind in ("driver", "cuda", "vllm", "rollback_vllm", "reboot")
    )


def _require_remote() -> None:
    config = _dep.config_manager.get_config()
    if not config.host or config.host in ("localhost", "127.0.0.1"):
        raise HTTPException(
            status_code=400,
            detail="Environment deployment requires a remote SSH server (set the host in Server Config)",
        )


def _disk_free_gb(disk: list[str]) -> float | None:
    if not disk:
        return None
    try:
        return int(disk[0]) / (1024 * 1024)
    except (ValueError, IndexError):
        return None


def _driver_sort_key(row: dict[str, Any]) -> tuple[bool, int, str]:
    """Newest major version first, versionless rows last, package name breaks
    ties. `ubuntu-drivers devices` output order is NOT stable run-to-run, so
    without an explicit sort the 5s polling visibly shuffles the list."""
    version = row.get("version")
    return (version is None, -(version or 0), row.get("package", ""))


def _active_task_payload(kinds: tuple[str, ...] | None = None) -> dict[str, Any] | None:
    """Latest deployment task (any status) of the given kinds, with its log
    tail attached — the payload the UI renders as an in-place progress card.

    In-memory tail first; after a dashboard restart the deque is empty, so
    fall back to the log file so finished tasks still show their last lines.
    ``kinds=None`` means "any kind" (the /state global banner); callers pass
    the kinds their tab owns (vllm + rollback_vllm, cuda, driver). The lazy
    ds import keeps the api->service import graph acyclic at module load.
    """
    from ..service import deployment_service as ds

    task = ds.task_manager.latest_task(kinds)
    if task is None:
        return None
    data = task.to_dict()
    data["log_tail"] = (
        ds.task_manager.tail(task.id, 12) or ds.task_manager.file_tail(task.id, 12)
    )
    return data
