"""ConfigManager connection / health probes (HTTP, SSH, TCP reach).

Split out of ``remote_client.py`` (file-size gate). Mixed into
``ConfigManager`` (see ``remote_client.py``); every method expects ``self``
to be the ConfigManager instance.
"""

from __future__ import annotations

import asyncio
import logging
import shlex
import socket
import time
from collections.abc import Callable
from typing import Any

import httpx

from ..remote_probe import run_probe_thread
from . import remote_client as _rc
from .server_config import ConnectionDetail, DetailedConnectionStatus, ServerStatus
from .settings import settings

logger = logging.getLogger(__name__)

HEALTH_REACH_PROBE_TIMEOUT = 2

# Audit 2026-11-04 D-17: the SSH probe needs the remote executor, but the
# config layer must not depend on the executor layer. The factory is
# injected at composition time (``main.py`` wiring) instead of importing
# the executor here; the lazy-import fallback keeps the old behavior when
# no factory was injected (tests, standalone use).
_executor_factory: Callable[[], Any] | None = None


def set_remote_executor_factory(factory: Callable[[], Any]) -> None:
    """Composition-time injection: how the SSH probe reaches the executor."""
    global _executor_factory
    _executor_factory = factory


def _get_remote_executor() -> Any:
    if _executor_factory is not None:
        return _executor_factory()
    from ..executor.remote_executor import get_remote_executor
    return get_remote_executor()


class ConnectionProbeMixin:
    async def check_connection(self, refresh: bool = False):
        if refresh:
            self.invalidate_ssh_version()

        tasks = []

        if self.config.host:
            tasks.append(self._check_http())

        if self.config.host and self.config.ssh_username:
            tasks.append(self._check_ssh())

        results = await asyncio.gather(*tasks, return_exceptions=True)

        http_status = None
        ssh_status = None
        overall = ServerStatus.UNKNOWN

        for result in results:
            if isinstance(result, Exception):
                continue
            if isinstance(result, tuple):
                method, detail = result
                if method == "http":
                    http_status = detail
                elif method == "ssh":
                    ssh_status = detail

        if (http_status and http_status.status == ServerStatus.CONNECTED) or \
           (ssh_status and ssh_status.status == ServerStatus.CONNECTED):
            overall = ServerStatus.CONNECTED
        elif (http_status and http_status.status == ServerStatus.DISCONNECTED) or \
             (ssh_status and ssh_status.status == ServerStatus.DISCONNECTED):
            overall = ServerStatus.DISCONNECTED
        elif http_status or ssh_status:
            overall = ServerStatus.ERROR

        return DetailedConnectionStatus(
            http=http_status,
            ssh=ssh_status,
            overall=overall
        )

    async def _check_http(self) -> tuple[str, ConnectionDetail]:
        start = time.time()
        try:
            client = _rc.get_http_client()
            target = _rc.resolve_api_target(self.config)
            response = await client.get(
                f"{target.base_url}/v1/models",
                timeout=3.0,
                headers=target.headers,
            )

            if response.status_code == 200:
                latency_ms = round((time.time() - start) * 1000, 2)
                version = "unknown"
                try:
                    models_data = response.json()
                    model_list = models_data.get("data", [])
                    version = f"{len(model_list)} 个模型已加载" if model_list else "vLLM 运行中 (无模型)"
                except Exception:
                    pass

                return "http", ConnectionDetail(
                    status=ServerStatus.CONNECTED,
                    latency_ms=latency_ms,
                    version=version
                )
            else:
                return "http", ConnectionDetail(
                    status=ServerStatus.DISCONNECTED,
                    error=f"HTTP {response.status_code}"
                )
        except httpx.ConnectError:
            return "http", ConnectionDetail(
                status=ServerStatus.DISCONNECTED,
                error="vLLM 未启动或无法连接"
            )
        except httpx.TimeoutException:
            return "http", ConnectionDetail(
                status=ServerStatus.DISCONNECTED,
                error="连接超时"
            )
        except Exception as e:
            return "http", ConnectionDetail(
                status=ServerStatus.DISCONNECTED,
                error=str(e)
            )

    def _build_version_probe_cmd(self) -> str:
        if settings.VLLM_PYTHON_PATH:
            return (
                "echo ok && "
                f"{shlex.quote(settings.VLLM_PYTHON_PATH)} -c \"import vllm; print(vllm.__version__)\" "
                "2>/dev/null || echo unknown"
            )
        return (
            "echo ok && "
            "VLLM_PY=$(which python3 2>/dev/null || which python 2>/dev/null) && "
            "$VLLM_PY -c \"import vllm; print(vllm.__version__)\" 2>/dev/null || echo unknown"
        )

    async def _check_ssh(self) -> tuple[str, ConnectionDetail]:
        try:
            executor = _get_remote_executor()

            with self._lock:
                cached_version = self._ssh_version
            # "unknown" means the probe ran but vLLM's python was absent — do
            # not cache that; vLLM may be installed later, so re-probe.
            cmd = ("echo ok"
                   if (cached_version is not None and cached_version != "unknown")
                   else self._build_version_probe_cmd())

            ssh_start = time.time()
            # audit 2026-11-26 P-07: the SSH exec probe runs on the
            # dedicated bounded probe pool — a half-dead sshd must not pile
            # hung workers onto the console/business default to_thread pool.
            result = await run_probe_thread(executor.execute, cmd)
            ssh_latency_ms = round((time.time() - ssh_start) * 1000, 2)

            if result["success"]:
                version = cached_version
                if version is None or version == "unknown":
                    lines = result["stdout"].strip().split('\n')
                    version = "unknown"
                    if len(lines) >= 2:
                        version = lines[1].strip() or "unknown"
                    if version != "unknown":
                        with self._lock:
                            self._ssh_version = version

                return "ssh", ConnectionDetail(
                    status=ServerStatus.CONNECTED,
                    latency_ms=ssh_latency_ms,
                    version=version
                )
            else:
                self.invalidate_ssh_version()
                return "ssh", ConnectionDetail(
                    status=ServerStatus.DISCONNECTED,
                    error=result['stderr'] or "Connection failed"
                )
        except Exception as e:
            self.invalidate_ssh_version()
            return "ssh", ConnectionDetail(
                status=ServerStatus.DISCONNECTED,
                error=str(e)
            )

    async def get_health(self) -> dict[str, Any]:
        """vLLM API light probe: TCP reach, then ``GET /health``.

        Always returns a structured dict (the endpoint stays 200) so the
        frontend can render the light's *specific* error instead of a
        generic 503: ``reachable`` = TCP answered, ``service_ok`` = /health
        returned 2xx, ``error_code`` = ``refused`` / ``timeout`` /
        ``http:<status>`` / ``no_response``.
        """
        if not self.config.host or self.config.host in ("localhost", "127.0.0.1"):
            return {"reachable": True, "service_ok": True,
                    "error_code": None, "status": "no server configured"}
        target = _rc.resolve_api_target(self.config)

        def _tcp_probe() -> str:
            # Distinguish refused (machine up, vLLM down) from timeout
            # (machine down / network cut) — the light shows a different
            # specific error for each.
            try:
                with socket.create_connection(
                        (self.config.host, target.port),
                        timeout=HEALTH_REACH_PROBE_TIMEOUT):
                    return "ok"
            except ConnectionRefusedError:
                return "refused"
            except OSError:
                return "timeout"

        t0 = time.monotonic()
        probe = await asyncio.to_thread(_tcp_probe)
        latency_ms = round((time.monotonic() - t0) * 1000, 2)
        if probe != "ok":
            return {
                "reachable": False,
                "service_ok": False,
                "error_code": probe,
                "error": ("connection refused" if probe == "refused"
                          else "connection timeout"),
                "latency_ms": latency_ms,
            }
        client = _rc.get_http_client()
        try:
            response = await client.get(
                f"{target.base_url}/health",
                timeout=httpx.Timeout(5.0, connect=3.0),
                headers=target.headers,
            )
        except httpx.TimeoutException:
            return {"reachable": True, "service_ok": False,
                    "error_code": "no_response",
                    "error": "vLLM /health request timed out",
                    "latency_ms": round((time.monotonic() - t0) * 1000, 2)}
        except httpx.HTTPError as e:
            return {"reachable": True, "service_ok": False,
                    "error_code": "no_response",
                    "error": str(e)[:200],
                    "latency_ms": round((time.monotonic() - t0) * 1000, 2)}
        latency_ms = round((time.monotonic() - t0) * 1000, 2)
        if 200 <= response.status_code < 300:
            try:
                data = response.json()
            except Exception:
                data = {"status": "healthy"}
            return {"reachable": True, "service_ok": True,
                    "error_code": None, "latency_ms": latency_ms, **data}
        return {"reachable": True, "service_ok": False,
                "error_code": f"http:{response.status_code}",
                "error": f"vLLM /health returned HTTP {response.status_code}",
                "latency_ms": latency_ms}
