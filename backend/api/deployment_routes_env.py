"""Deployment API — preflight / CUDA / vLLM routes.

Split out of ``api/deployment.py`` (file-size gate). The parent router with
the ``/api/v1/deployment`` prefix lives in ``api/deployment.py`` and includes
this sub-router; all route paths are unchanged. The GPU driver tab routes
live in ``deployment_routes_driver.py`` (file-size gate).
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from fastapi import APIRouter, HTTPException

from ..executor.remote.deployment_ops import CUDA_VERSION_PROBE
from ..service import deployment_service as ds
from ..service import deployment_version_probe as version_probe
from ..service.deployment_service import (
    VLLM_MIN_DRIVER,
    DeploymentError,
)
from . import deployment as _dep
from .deployment_cache import (
    _active_task_payload,
    _cuda_versions_dynamic,
    _disk_free_gb,
    _error_to_http,
    _probe_in_thread,
    _require_remote,
    any_task_inflight,
    cached_deployment_read,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["deployment"])


@router.get("/preflight")
async def get_preflight():
    _require_remote()

    async def compute():
        executor = _dep.get_remote_executor()
        result = await _probe_in_thread(executor.get_preflight, 75)
        if not result.get("success"):
            raise HTTPException(status_code=500, detail=result.get("error") or "Preflight failed")

        items: list[dict[str, Any]] = []

        def add(key: str, label: str, status: str, value: str = "", detail: str = "") -> None:
            items.append({"key": key, "label": label, "status": status, "value": value, "detail": detail})

        add("os", "OS", "ok" if result.get("os") else "fail", result.get("os") or "unknown")
        add("kernel", "Kernel", "ok" if result.get("kernel") else "fail",
            result.get("kernel") or "unknown",
            "Open kernel modules need a recent kernel; on Blackwell GPUs the open kernel module is the only supported one."
            if not result.get("kernel") else "")

        if result.get("gpu_missing"):
            add("gpu", "GPU driver", "warn", "driver not installed",
                "No working NVIDIA driver detected — apply one in the GPU Driver tab.")
        else:
            gpus = result.get("gpus") or []
            names = ", ".join(dict.fromkeys(g.get("name", "") for g in gpus if g.get("name")))
            driver = gpus[0].get("driver", "") if gpus else ""
            major = ds._major_driver_version(driver)
            status = "ok"
            detail = ""
            if major is not None and major < VLLM_MIN_DRIVER:
                status = "warn"
                detail = f"Below the vLLM recommended minimum driver {VLLM_MIN_DRIVER}."
            add("gpu", "GPU driver", status,
                f"{names or 'NVIDIA GPU'} · driver {driver or 'unknown'}", detail)

        add("cuda", "CUDA toolkit", "ok",
            result.get("cuda") or "not installed (optional — vLLM ships its own runtime)")

        python = (result.get("python") or "").strip()
        py_major = None
        if python:
            m = re.match(r"^(\d+)\.(\d+)", python)
            if m:
                py_major = (int(m.group(1)), int(m.group(2)))
        # vLLM 0.29.0 requires_python: >=3.10,<3.15 (PyPI metadata).
        py_ok = bool(py_major) and (3, 10) <= py_major < (3, 15)
        add("python", "Python", "ok" if py_ok else "fail", python or "not found",
            "" if py_ok else "Python 3.10+ (<3.15) is required for vLLM.")

        uv_ok = not result.get("uv_missing", False)
        add("uv", "uv", "ok" if uv_ok else "fail", result.get("uv") or "not found",
            "" if uv_ok else "Install uv first: curl -LsSf https://astral.sh/uv/install.sh | sh")

        free_gb = _disk_free_gb(result.get("disk") or [])
        disk_ok = free_gb is not None and free_gb >= 5
        add("disk", "Disk", "ok" if disk_ok else "fail",
            f"{free_gb:.1f} GB free" if free_gb is not None else "unknown",
            "" if disk_ok else "5 GB free space is the minimum for driver/CUDA/vLLM packages.")

        tool_ok = result.get("driver_tool", False)
        add("driver_tool", "ubuntu-drivers", "ok" if tool_ok else "fail",
            "available" if tool_ok else "not found",
            "" if tool_ok else "The GPU Driver tab requires ubuntu-drivers (Ubuntu only).")

        net = result.get("net") or {}
        pypi_sources = ("https://pypi.org/simple/",
                        "https://pypi.tuna.tsinghua.edu.cn/simple/",
                        "https://mirrors.aliyun.com/pypi/simple/")
        reachable = [u for u in pypi_sources if (net.get(u) or "").isdigit() and int(net[u]) < 500]
        net_ok = bool(reachable)
        add("network", "Network", "ok" if net_ok else "fail",
            "reachable: " + ", ".join(u.split("//")[1].split("/")[0] for u in reachable) if net_ok
            else "no PyPI source reachable",
            "" if net_ok else "Configure a reachable mirror in the Mirror Sources panel.")
        hf_code = net.get("https://hf-mirror.com/", "")
        add("hf_mirror", "HF mirror", "ok" if hf_code.isdigit() and int(hf_code) < 500 else "warn",
            "reachable" if hf_code.isdigit() and int(hf_code) < 500 else "unreachable",
            "" if hf_code.isdigit() and int(hf_code) < 500 else "Model downloads may be slow/blocked.")

        blocking = any(i["status"] == "fail" for i in items if i["key"] in ("disk", "python", "uv"))
        return {"ok": True, "blocking": blocking, "items": items, "checked_at": ds._now_iso()}

    # audit 2026-11-26 P-05: preflight is the modal's heaviest read (75 s
    # probe budget) and is re-requested on tab open — collapse repeats
    # through the shared TTL cache; an in-flight pipeline bypasses it so
    # the post-install state is never shown stale.
    return await cached_deployment_read(
        "preflight", ttl=10, bypass=any_task_inflight(), compute=compute)


# ===========================================================================
# Tab 2 — CUDA toolkit
# ===========================================================================

@router.get("/cuda")
async def get_cuda():
    _require_remote()
    executor = _dep.get_remote_executor()

    async def compute() -> dict[str, Any]:
        info = await _probe_in_thread(executor.get_driver_list, 45)
        driver_major = ds._major_driver_version(info.get("current_driver", ""))
        state = ds.deployment_state.get()
        result = await _probe_in_thread(
            lambda: executor.execute(CUDA_VERSION_PROBE, 20),
            30,
        )
        toolkit = (result.get("stdout") or "").strip()
        if toolkit == "NO_NVCC":
            toolkit = ""
        selected_pkg = state["selected"].get("driver", "")
        selected_major = ds._driver_pkg_major(selected_pkg)
        # Live NVIDIA repo toolkit list (TTL-cached); the static list only on
        # probe failure, flagged by versions_source so the UI can say so.
        versions, versions_source = await _cuda_versions_dynamic(executor)
        return {
            "versions": versions,
            "versions_source": versions_source,
            "min_driver": ds.CUDA_MIN_DRIVER,
            "selected": state["selected"].get("cuda", ""),
            "install_system": bool(state["selected"].get("cuda_install_system", False)),
            "driver_major": driver_major,
            "selected_driver_major": selected_major,
            "driver_max_cuda": ds.driver_max_cuda(driver_major),
            "selected_driver_max_cuda": ds.driver_max_cuda(selected_major),
            "current_toolkit": toolkit,
            "installed_toolkit": state["snapshots"]["cuda"].get("installed_version", ""),
            # Latest cuda-kind task (any status) + log tail — the tab renders
            # install progress / outcome in place of a manual trip to the logs.
            "active_task": _active_task_payload(("cuda",)),
        }

    # Short-TTL cache: the modal prefetches this tab at open and the 5s poll
    # re-requests it continuously; an in-flight cuda install bypasses the
    # cache so the progress card's log tail stays live.
    return await cached_deployment_read(
        "cuda", ttl=10, bypass=ds.task_manager.inflight_task("cuda") is not None,
        compute=compute,
    )


@router.post("/cuda/apply")
async def apply_cuda(body: dict[str, Any]):
    _require_remote()
    version = str(body.get("version") or "")
    install_system = bool(body.get("install_system", True))
    try:
        task = await asyncio.to_thread(ds.start_cuda_task, version, install_system)
    except DeploymentError as e:
        raise _error_to_http(e) from e
    if task is None:
        return {"status": "saved", "task_id": None,
                "message": "Selection saved — no system CUDA install requested"}
    return {"status": "started", "task_id": task.id}


# ===========================================================================
# Tab 3 — vLLM
# ===========================================================================

@router.get("/vllm")
async def get_vllm():
    _require_remote()
    executor = _dep.get_remote_executor()

    async def compute() -> dict[str, Any]:
        env_info = await _probe_in_thread(executor.get_vllm_env, 45)
        if not env_info.get("success"):
            raise HTTPException(status_code=500, detail=env_info.get("error") or "vLLM env query failed")
        state = ds.deployment_state.get()
        # PyPI release list for the version picker (TTL-cached; [] offline —
        # the UI keeps the manual version input). cuda_versions rides the
        # CUDA repo probe's cache — never forces a probe of its own.
        available = await asyncio.to_thread(
            version_probe.get_vllm_available_versions,
            state["mirrors"].get("pypi", ""))
        cuda_versions = await asyncio.to_thread(version_probe.cached_cuda_versions_or_fallback)
        return {
            **env_info,
            "venv_name": _dep.config_manager.get_config().venv_name,
            "cuda_versions": cuda_versions,
            "available_versions": available,
            "latest_version": available[0] if available else "",
            "selected": {
                "version": state["selected"].get("vllm_version", ""),
                "runtime": state["selected"].get("vllm_runtime", "builtin"),
                "cuda": state["selected"].get("cuda", ""),
            },
            "snapshot": state["snapshots"]["vllm"],
            # Latest vllm-kind task, rollbacks included (they write the same
            # venv) — install progress / outcome rendered in place.
            "active_task": _active_task_payload(("vllm", "rollback_vllm")),
        }

    # Short-TTL cache keyed by the PyPI mirror (the mirror decides the
    # available-version list): the modal prefetches this tab at open — the
    # most expensive read (~10s of sequential SSH probes) — and the 5s poll
    # keeps it warm, so switching here is instant. An in-flight vllm install
    # or rollback bypasses the cache for live log tails.
    mirror = ds.deployment_state.get()["mirrors"].get("pypi", "")
    inflight = any(
        ds.task_manager.inflight_task(kind) is not None
        for kind in ("vllm", "rollback_vllm")
    )
    return await cached_deployment_read(
        f"vllm:{mirror}", ttl=15, bypass=inflight, compute=compute,
    )


@router.post("/vllm/apply")
async def apply_vllm(body: dict[str, Any]):
    _require_remote()
    allowed = {
        "version", "runtime_mode", "env_mode", "venv_name", "python_version",
        "source_build", "auto_register_service", "cuda_version",
    }
    payload = {k: body[k] for k in allowed if k in body}
    try:
        task = await asyncio.to_thread(ds.start_vllm_task, payload)
    except DeploymentError as e:
        raise _error_to_http(e) from e
    return {"status": "started", "task_id": task.id}
