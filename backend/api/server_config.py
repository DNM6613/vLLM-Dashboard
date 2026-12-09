import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from ..config.remote_client import config_manager
from ..config.server_config import (
    CREDENTIAL_MASK,
    DetailedConnectionStatus,
    ServerConfig,
)
from ..executor.remote.ssh_probe import check_ssh_connectivity
from ..executor.remote_executor import get_remote_executor
from ..schemas.model import ModelStatus
from ..service.model_service import state_machine

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/config", tags=["config"])

class ServerConfigUpdate(BaseModel):
    id: str | None = None
    host: str | None = None
    api_key: str | None = None
    use_auth: bool | None = None
    ssh_port: int | None = None
    ssh_username: str | None = None
    ssh_password: str | None = None
    ssh_key_path: str | None = None
    venv_name: str | None = None
    model_save_path: str | None = None
    bmc_host: str | None = None
    bmc_username: str | None = None
    bmc_password: str | None = None
    bmc_rmcp_port: int | None = None
    hf_token: str | None = None

_CREDENTIAL_FIELDS = ("ssh_password", "bmc_password", "api_key", "hf_token")

def _mask_credentials(config: ServerConfig) -> ServerConfig:
    return config.model_copy(update={
        f: (CREDENTIAL_MASK if getattr(config, f) else None)
        for f in _CREDENTIAL_FIELDS
    })

@router.get("/server", response_model=ServerConfig)
def get_server_config():
    config = config_manager.get_config()
    return _mask_credentials(config)

@router.post("/server")
def update_server_config(config_update: ServerConfigUpdate):
    update_data = config_update.model_dump(exclude_unset=True)
    for f in _CREDENTIAL_FIELDS:
        if update_data.get(f) == CREDENTIAL_MASK:
            del update_data[f]
    try:
        new_config = config_manager.merge_config(update_data)
    except ValidationError as e:
        fields = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg'].removeprefix('Value error, ')}"
            for err in e.errors()
        )
        raise HTTPException(status_code=400, detail=f"Invalid config field: {fields}") from e
    return {"status": "success", "config": _mask_credentials(new_config)}

@router.get("/server/status", response_model=DetailedConnectionStatus)
async def get_server_status(refresh: bool = False):
    return await config_manager.check_connection(refresh=refresh)

@router.get("/server/health")
async def get_server_health():
    """Always 200 with a structured payload (reachable/service_ok/error_code).

    The API light renders the *specific* error from ``error_code``; a 503
    would only tell the frontend "something failed" and force a generic
    red light.
    """
    try:
        # audit 2026-11-26 P-12: the API light reads the shared liveness
        # cache (1.5 s TTL + single-flight) instead of running its own
        # fresh TCP + GET /health round per tab per 2 s tick.
        from ..config.api_health_probe import read_api_health
        return await read_api_health()
    except Exception as e:
        # Log the real error server-side; do not echo exception text
        # (may include addresses/probe details) back to the client.
        logger.warning("Server health check failed: %s", e)
        return {"reachable": False, "service_ok": False,
                "error_code": "no_response", "error": "health probe failed",
                "latency_ms": None}

@router.get("/ssh/status")
def get_ssh_status():
    return check_ssh_connectivity()

def _reset_models_for_power_off() -> int:
    reset = 0
    for model in state_machine.get_all_models():
        if model.status in (ModelStatus.RUNNING, ModelStatus.LOADING):
            state_machine.update_model_status(model.id, ModelStatus.STOPPED)
            state_machine.clear_current_model(model.id)
            reset += 1
    return reset

class PowerActionRequest(BaseModel):
    action: Literal["off", "soft", "reset", "cycle", "reboot"]

@router.post("/server/shutdown")
async def shutdown_server(body: PowerActionRequest):
    """Dispatch a power action by channel. With a BMC configured the action
    is an IPMI chassis command (off/soft/reset/cycle). Without one there is
    no IPMI channel to drive the chassis, so only the SSH fallbacks apply:
    'soft' -> ``sudo poweroff``, 'reboot' -> ``sudo reboot`` (graceful, no
    power cut). 'reboot' is rejected when a BMC is present (IPMI reset/cycle
    cover it) and off/reset/cycle are rejected without one (IPMI-only)."""
    executor = get_remote_executor()
    bmc_configured = bool(config_manager.get_config().bmc_host)
    if bmc_configured:
        if body.action == "reboot":
            raise HTTPException(
                status_code=400,
                detail=("SSH reboot is only available without a BMC; "
                        "use the IPMI 'reset' or 'cycle' action"))
        result = await asyncio.to_thread(executor.power_off_server, body.action)
    elif body.action == "soft":
        result = await asyncio.to_thread(executor.ssh_poweroff_server)
    elif body.action == "reboot":
        result = await asyncio.to_thread(executor.reboot_server)
    else:
        raise HTTPException(
            status_code=400,
            detail=(f"Action '{body.action}' requires a BMC (IPMI); configure a BMC "
                    "address or use 'soft' (SSH graceful shutdown) / 'reboot' (SSH reboot)"))
    if not result.get("success"):
        raise HTTPException(
            status_code=500,
            detail=result.get("error") or "Power action failed",
        )

    _reset_models_for_power_off()
    logger.info("Server power action %s (%s) issued",
                body.action, "BMC IPMI" if bmc_configured else "SSH")
    return {"status": "success", "action": body.action}

@router.post("/server/poweron")
async def poweron_server():
    executor = get_remote_executor()
    result = await asyncio.to_thread(executor.power_on_server)
    if not result.get("success"):
        raise HTTPException(
            status_code=500,
            detail=result.get("error") or "Power-on command failed",
        )

    logger.info("Server power-on (BMC IPMI) command issued")
    return {"status": "success", "powered_on": True}

@router.get("/server/bmc-status")
async def get_bmc_status():
    # audit 2026-11-26 P-02: the light reads the shared background BMC
    # probe's cache (one ipmitool round per 5 s) instead of forking a
    # fresh ipmitool + ICMP per tab per 2 s tick. Power-on verification
    # and chassis actions still call the fresh instance probe directly.
    from ..executor.remote.bmc_probe import read_bmc_status
    return await asyncio.to_thread(read_bmc_status)

@router.post("/server/bmc-reset")
async def bmc_power_off_reset():
    reset = _reset_models_for_power_off()
    if reset:
        logger.info("BMC power off reset requested: %d model(s) reset to STOPPED", reset)
    return {"status": "success", "reset": reset}
