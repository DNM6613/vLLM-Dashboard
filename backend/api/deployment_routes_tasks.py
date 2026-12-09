"""Deployment API — state, mirrors, rollback routes.

Split out of ``api/deployment.py`` (file-size gate). The parent router with
the ``/api/v1/deployment`` prefix lives in ``api/deployment.py`` and includes
this sub-router; all route paths are unchanged.

Audit 2026-10-20 P3-8 (user ruling): the task-center endpoints (GET /tasks,
GET /tasks/{id}, GET /tasks/{id}/log, POST /tasks/{id}/cancel) had no UI
caller since the task center was removed from the home page — deleted.
In-flight task state is still surfaced via GET /state (active_task /
pending_driver_task), which the Driver tab renders.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from ..service import deployment_service as ds
from ..service.deployment_service import DeploymentError
from . import deployment as _dep
from .deployment_cache import (
    _active_task_payload,
    _error_to_http,
    _probe_in_thread,
    _require_remote,
    any_task_inflight,
    cached_deployment_read,
)

router = APIRouter(tags=["deployment"])


# ===========================================================================
# State / mirrors / rollback
# ===========================================================================

@router.get("/state")
async def get_state():
    async def compute():
        state = ds.deployment_state.get()
        executor = _dep.get_remote_executor()
        info = await _probe_in_thread(executor.get_driver_list, 45)
        current_major = ds._major_driver_version(info.get("current_driver", ""))
        pending = ds.task_manager.pending_driver_task()
        cuda_unlocked = current_major is not None
        # Which server the modal operates on — the UI renders it as a badge so
        # an install is never triggered against the wrong (e.g. production)
        # environment unnoticed.
        config = _dep.config_manager.get_config()
        return {
            **state,
            "current_driver_major": current_major,
            "pending_driver_task": (
                {"id": pending.id, "package": pending.result.get("package", ""), "status": pending.status}
                if pending else None
            ),
            # Newest deployment task of any kind (any status) + log tail — the
            # modal renders it as a global progress banner on tabs that do not
            # surface the task themselves (audit gap: the docstring here used to
            # claim active_task was surfaced while it was not).
            "active_task": _active_task_payload(),
            "target": {
                "host": config.host,
                "ssh_port": config.ssh_port,
                "ssh_username": config.ssh_username,
            },
            "locks": {
                "cuda": not cuda_unlocked,
            },
        }

    # audit 2026-11-26 P-05: the 5s modal poll re-paid the get_driver_list
    # SSH round on every tick — collapse it through the shared TTL cache.
    # While any pipeline runs the cache is bypassed so active_task's log
    # tail and the post-reboot pending-task state stay real-time.
    return await cached_deployment_read(
        "state", ttl=10, bypass=any_task_inflight(), compute=compute)


# Audit 2026-10-22 SEC-1: these fields are stored verbatim in the deployment
# state file and re-embedded into remote shell commands (mirror URLs, pip /
# uv index flags, venv names). Cap them so a pathological client cannot
# bloat the persisted state or the command lines they flow into.
_MIRROR_URL_MAX = 300
_SELECTED_STR_MAX = 512


@router.put("/state")
async def put_state(body: dict[str, Any]):
    mirrors = body.get("mirrors")
    if isinstance(mirrors, dict):
        for key in ("pypi", "hf"):
            if key in mirrors:
                value = str(mirrors[key] or "").strip()
                if len(value) > _MIRROR_URL_MAX:
                    raise HTTPException(status_code=400, detail=f"Mirror URL too long for {key}")
                # audit 2026-11-04 D-10 (F-BE-05): format plus reserved-
                # IPv4-host rejection — a mirror host is dereferenced from
                # the dashboard host by the version probe (SSRF surface),
                # so 169.254.169.254 / 127.x / 0.x / 224+ must be refused.
                if value:
                    try:
                        ds.validate_mirror_url(value, key)
                    except ValueError as e:
                        raise HTTPException(status_code=400, detail=str(e))
        ds.deployment_state.update_section("mirrors", **{k: str(v or "") for k, v in mirrors.items() if k in ("pypi", "hf")})
    selected = body.get("selected")
    if isinstance(selected, dict):
        allowed_selected = {
            "driver": str, "cuda": str, "cuda_install_system": bool,
            "vllm_version": str, "vllm_runtime": str,
        }
        def _to_bool(key: str, raw: Any) -> bool:
            # bool("false") is True — parse explicitly instead.
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, str) and raw.strip().lower() in ("true", "1"):
                return True
            if isinstance(raw, str) and raw.strip().lower() in ("false", "0"):
                return False
            raise HTTPException(status_code=400, detail=f"Invalid boolean for {key}")

        values = {}
        for key, conv in allowed_selected.items():
            if key in selected:
                value = _to_bool(key, selected[key]) if conv is bool else conv(selected[key])
                if conv is str and len(value) > _SELECTED_STR_MAX:
                    raise HTTPException(status_code=400, detail=f"Value too long for {key}")
                values[key] = value
        if values.get("vllm_runtime") and values["vllm_runtime"] not in ("builtin", "system"):
            raise HTTPException(status_code=400, detail="Invalid vllm_runtime")
        if values:
            ds.deployment_state.update_section("selected", **values)
    return ds.deployment_state.get()


@router.post("/rollback")
async def rollback(body: dict[str, Any]):
    _require_remote()
    target = str(body.get("target") or "")
    try:
        if target == "driver":
            task = await asyncio.to_thread(ds.start_rollback_driver)
        elif target == "vllm":
            task = await asyncio.to_thread(ds.start_rollback_vllm)
        else:
            raise DeploymentError("Rollback target must be 'driver' or 'vllm'")
    except DeploymentError as e:
        raise _error_to_http(e) from e
    return {"status": "started", "task_id": task.id}
