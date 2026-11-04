import asyncio
import logging
import time

from fastapi import APIRouter, HTTPException

from ..config.remote_client import config_manager
from ..config.settings import settings
from ..executor.remote_executor import get_remote_executor
from ..monitor.gpu_metrics import map_nvidia_smi_gpus
from ..monitor.local_system import (
    get_cpu_info_local as get_cpu_info_local,
)
from ..monitor.local_system import (
    get_disk_info_local as get_disk_info_local,
)
from ..monitor.local_system import (
    get_gpu_info_local as get_gpu_info_local,
)
from ..monitor.local_system import (
    get_gpu_monitor as get_gpu_monitor,
)
from ..monitor.local_system import (
    get_memory_info_local as get_memory_info_local,
)
from ..remote_probe import RemoteProbeTimeout, probe_in_thread
from ..schemas.hardware import GPUInfo

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/hardware", tags=["hardware"])

_PROBE_504_DETAIL = ("Remote probe timed out — the AI server SSH is "
                     "intermittently slow; retry shortly")

def get_gpu_info_remote() -> list[GPUInfo]:
    executor = get_remote_executor()
    result = executor.get_nvidia_smi()

    if result.get("error"):
        logger.error(f"SSH nvidia-smi failed: {result['error']}")
        return []

    return [GPUInfo(**g) for g in map_nvidia_smi_gpus(result.get("gpus", []))]

@router.get("/metrics")
async def get_hardware_metrics():
    config = config_manager.get_config()

    if config.is_remote():
        executor = get_remote_executor()
        # Wall-clock bound: the executor's per-command timeout only covers
        # channel open, so a stalled sshd would otherwise hang this polling
        # endpoint (and leak a worker thread per request) indefinitely.
        try:
            sys_info = await probe_in_thread(
                executor.get_system_info_combined,
                settings.HARDWARE_PROBE_TIMEOUT, op="hardware system info")
            gpus = await probe_in_thread(
                get_gpu_info_remote,
                settings.HARDWARE_PROBE_TIMEOUT, op="hardware GPU info")
        except RemoteProbeTimeout as e:
            raise HTTPException(status_code=504, detail=_PROBE_504_DETAIL) from e
        cpu_info = sys_info.get("cpu")
        memory_info = sys_info.get("memory")
        disk_info = sys_info.get("disk")
    else:
        gpus = await asyncio.to_thread(get_gpu_info_local)
        cpu_info = await asyncio.to_thread(get_cpu_info_local)
        memory_info = await asyncio.to_thread(get_memory_info_local)
        disk_info = await asyncio.to_thread(get_disk_info_local)

    return {
        "gpus": gpus,
        "cpu": cpu_info,
        "memory": memory_info,
        "disk": disk_info,
        "timestamp": time.time()
    }

@router.get("/software")
async def get_software_info():
    config = config_manager.get_config()
    if config.is_remote():
        executor = get_remote_executor()
        try:
            return await probe_in_thread(
                executor.get_software_info,
                settings.HARDWARE_PROBE_TIMEOUT, op="hardware software info")
        except RemoteProbeTimeout as e:
            raise HTTPException(status_code=504, detail=_PROBE_504_DETAIL) from e
    return {
        "os": "Unknown", "gpu_driver": "Unknown",
        "cuda_runtime": "Unknown", "vllm": "Unknown",
    }
