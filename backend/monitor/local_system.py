"""Local (client-machine) hardware probes.

Split out of ``api/hardware.py`` (layering fix, audit 2026-11-04 D-17):
the GPU monitor singleton and the local CPU / memory / disk getters are
monitoring-layer concerns, not API-layer ones — the WebSocket broadcaster
(``ws/hardware_broadcaster.py``) needs them and previously reached across
the api package for them. ``api/hardware.py`` re-exports the names, so
existing imports keep working.
"""

import logging
import os
import threading
from typing import Any

from ..schemas.hardware import GPUInfo
from .gpu_monitor import GPUMonitor

logger = logging.getLogger(__name__)

_gpu_monitor = None
_gpu_monitor_lock = threading.Lock()

def get_gpu_monitor():
    global _gpu_monitor
    if _gpu_monitor is None:
        with _gpu_monitor_lock:
            if _gpu_monitor is None:
                try:
                    _gpu_monitor = GPUMonitor()
                    _gpu_monitor.start()
                except Exception as e:
                    logger.warning(f"Local GPU monitor init failed (expected on client machines): {e}")
                    _gpu_monitor = None
    return _gpu_monitor

def get_gpu_info_local() -> list[GPUInfo]:
    monitor = get_gpu_monitor()
    if monitor is None:
        return []
    monitor.update_all_gpus()
    return monitor.gpu_info

def get_cpu_info_local() -> dict[str, Any]:
    try:
        import platform

        import psutil
        cpu_count = psutil.cpu_count(logical=True) or 0
        cpu_usage = psutil.cpu_percent(interval=0.1)
        cpu_model = "Unknown"

        try:
            if os.name == "nt":
                model = platform.processor()
                if model:
                    cpu_model = model
            else:
                with open("/proc/cpuinfo", encoding="utf-8") as f:
                    for line in f:
                        if line.lower().startswith("model name"):
                            cpu_model = line.split(":", 1)[1].strip()
                            break
        except Exception:
            pass

        return {
            "model": cpu_model,
            "count": cpu_count,
            "usage": cpu_usage
        }
    except Exception:
        return {"model": "Unknown", "count": 0, "usage": 0.0}

def get_memory_info_local() -> dict[str, Any]:
    try:
        import psutil
        mem = psutil.virtual_memory()
        return {
            "total": mem.total,
            "used": mem.used,
            "free": mem.available,
            "usage": mem.percent
        }
    except Exception:
        return {"total": 0, "used": 0, "free": 0, "usage": 0.0}

def get_disk_info_local() -> dict[str, Any]:
    try:
        import psutil
        if os.name == "nt":
            disk_path = os.path.splitdrive(os.getcwd())[0] + "\\"
        else:
            disk_path = "/"
        disk = psutil.disk_usage(disk_path)
        return {
            "total": disk.total,
            "used": disk.used,
            "free": disk.free,
            "usage": disk.percent
        }
    except Exception:
        return {"total": 0, "used": 0, "free": 0, "usage": 0.0}
