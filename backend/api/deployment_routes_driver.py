"""Deployment API — GPU driver tab routes.

Split out of ``deployment_routes_env.py`` (file-size gate). The parent
router with the ``/api/v1/deployment`` prefix lives in ``api/deployment.py``
and includes this sub-router; all route paths are unchanged.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from ..service import deployment_service as ds
from ..service.deployment_service import (
    DRIVER_MIN_CUDA,
    VLLM_MIN_DRIVER,
    DeploymentError,
)
from . import deployment as _dep
from .deployment_cache import (
    _driver_sort_key,
    _error_to_http,
    _probe_in_thread,
    _require_remote,
    any_task_inflight,
    cached_deployment_read,
)

router = APIRouter(tags=["deployment"])


@router.get("/drivers")
async def get_drivers():
    _require_remote()

    async def compute():
        # Audit 2026-10-22 BCK-6: reconcile does a remote SSH probe — the old
        # synchronous call ran it in the event loop, stalling every in-flight
        # request for the probe's duration while the frontend polls /drivers.
        # The 30 s reconcile timer already runs it off-loop; this read
        # endpoint must not block the loop either. complete_driver is
        # idempotent, so a timer and a read-endpoint reconcile racing is safe.
        await asyncio.to_thread(ds.reconcile_driver_task)
        executor = _dep.get_remote_executor()
        info = await _probe_in_thread(executor.get_driver_list, 45)
        if not info.get("success"):
            raise HTTPException(status_code=500, detail=info.get("error") or "Driver query failed")
        current = info.get("current_driver", "")
        major = ds._major_driver_version(current)
        # dpkg gives the exact apt package(s) installed — mark only those rows.
        # No version-number fallback: an out-of-band (.run) driver leaves no apt
        # record, and flagging every variant that shares the major version
        # (server / open / …) is exactly the over-marking to avoid.
        installed_packages = set(info.get("installed_packages") or [])
        rows = []
        for row in info["drivers"]:
            row = dict(row)
            row["installed"] = row["package"] in installed_packages
            rows.append(row)
        rows.sort(key=_driver_sort_key)
        pending = ds.task_manager.pending_driver_task()
        # Latest driver-kind task (any status) with its log tail — the driver
        # tab renders live progress and outcomes in place of a manual trip to
        # the task center.
        active = next((t for t in ds.task_manager.list(50) if t.kind == "driver"), None)
        active_data = None
        if active is not None:
            active_data = active.to_dict()
            # In-memory tail first; after a dashboard restart the deque is empty,
            # so fall back to the log file so finished tasks still show their
            # last lines in the driver tab panel.
            active_data["log_tail"] = (
                ds.task_manager.tail(active.id, 12) or ds.task_manager.file_tail(active.id, 12)
            )
        return {
            "gpu_models": info.get("gpu_models", []),
            "drivers": rows,
            "current_driver": current,
            "current_major": major,
            "min_driver": VLLM_MIN_DRIVER,
            "driver_min_cuda": {str(k): v for k, v in DRIVER_MIN_CUDA.items()},
            "pending_task": (
                {"id": pending.id, "package": pending.result.get("package", ""), "status": pending.status}
                if pending else None
            ),
            "active_task": active_data,
        }

    # audit 2026-11-26 P-05: the 5s driver-tab poll re-paid the
    # reconcile + get_driver_list SSH rounds on every tick — collapse it
    # through the shared TTL cache. Any in-flight pipeline bypasses it so
    # the progress card's log tail stays live.
    return await cached_deployment_read(
        "drivers", ttl=10, bypass=any_task_inflight(), compute=compute)


@router.post("/drivers/apply")
async def apply_driver(body: dict[str, Any]):
    _require_remote()
    package = str(body.get("package") or "")
    try:
        task = await asyncio.to_thread(ds.start_driver_task, package)
    except DeploymentError as e:
        raise _error_to_http(e) from e
    return {"status": "started", "task_id": task.id}


@router.post("/reboot")
async def reboot_server():
    _require_remote()
    try:
        task = await asyncio.to_thread(ds.start_reboot_task)
    except DeploymentError as e:
        raise _error_to_http(e) from e
    return {"status": "started", "task_id": task.id}
