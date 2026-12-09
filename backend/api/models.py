import logging
import posixpath
import re

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from ..config.model_launch_config import launch_config_manager
from ..config.server_config import has_parent_path_segment
from ..schemas.model import ModelInfo
from ..service import model_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/models", tags=["models"])

MAX_COMMAND_LENGTH = 2000

MAX_ENV_VARS_LENGTH = 2000

@router.get("")
async def list_models():
    return await model_service.list_models()

@router.post("/sync-status")
async def sync_model_status():
    try:
        synced_count = await model_service.sync_status()
        return {"synced": True, "synced_count": synced_count}
    except Exception as e:
        logger.warning(f"Status sync failed: {e}")
        return {"synced": False, "error": str(e)}

# Audit 2026-10-23 C-6: Query parameter length caps — FastAPI/Starlette
# accepts unbounded query strings by default (DoS surface); the caps match
# the real value ranges (ids, repo slugs, log paths).
MODEL_ID_MAX = 128
REPO_MAX = 256
PATH_MAX = 512
TOOL_MAX = 32


@router.post("/scan")
def scan_models(model_dir: str = Query("", max_length=PATH_MAX)):
    if model_dir and has_parent_path_segment(model_dir):
        raise HTTPException(status_code=400, detail="Path traversal not allowed")

    result = model_service.scan_models(model_dir)
    if not result["success"]:
        raise HTTPException(status_code=500, detail=result.get("error", "Scan failed"))

    return {
        "success": True,
        "models": result["models"],
        "model_dir": "",
        "count": result["count"],
        "removed_stale": result["removed_stale"]
    }

@router.post("/start")
async def start_model(model_id: str = Query(..., max_length=MODEL_ID_MAX)):
    return await model_service.start_model(model_id)

@router.get("/launch-config")
def get_launch_config(model_id: str = Query(..., max_length=MODEL_ID_MAX)):
    config = launch_config_manager.load_config(model_id)
    if config is None:
        return {"has_config": False, "config": None}
    return {"has_config": True, "config": config}

@router.post("/launch-config")
def save_launch_config(config: dict):
    model_id = config.get("model_id")
    # Audit 2026-10-29 P3-3: same type/length discipline as the model_id
    # query params on the other endpoints — a non-string value would reach
    # the JSON config-file write unchecked, an overlong one bypasses
    # MODEL_ID_MAX.
    if not isinstance(model_id, str) or not model_id:
        raise HTTPException(status_code=400, detail="model_id is required")
    if len(model_id) > MODEL_ID_MAX:
        raise HTTPException(status_code=400, detail=f"model_id too long (max {MODEL_ID_MAX} chars)")

    allowed_keys = {"model_id", "start_command", "env_vars"}
    extra_keys = set(config.keys()) - allowed_keys
    if extra_keys:
        raise HTTPException(status_code=400, detail=f"Unexpected fields: {extra_keys}")

    existing = launch_config_manager.load_config(model_id) if (
        config.get("start_command") is None or config.get("env_vars") is None) else None

    start_command = config.get("start_command")
    if start_command is None:
        start_command = existing.get("start_command", "") if existing else ""
    elif not isinstance(start_command, str):
        raise HTTPException(status_code=400, detail="start_command must be a string")
    elif len(start_command) > MAX_COMMAND_LENGTH:
        raise HTTPException(status_code=400, detail=f"start_command too long (max {MAX_COMMAND_LENGTH} chars)")

    env_vars = config.get("env_vars")
    if env_vars is None:
        env_vars = existing.get("env_vars", "") if existing else ""
    elif not isinstance(env_vars, str):
        raise HTTPException(status_code=400, detail="env_vars must be a string")
    elif len(env_vars) > MAX_ENV_VARS_LENGTH:
        raise HTTPException(status_code=400, detail=f"env_vars too long (max {MAX_ENV_VARS_LENGTH} chars)")

    safe_config = {"model_id": model_id, "start_command": start_command, "env_vars": env_vars}
    success = launch_config_manager.save_config(model_id, safe_config)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to save config")
    return {"success": True}

@router.get("/download/status")
def get_download_status(log_file: str = Query(..., max_length=REPO_MAX),
                        repo: str = Query("", max_length=REPO_MAX),
                        save_path: str = Query("", max_length=PATH_MAX),
                        hf_mirror: bool = Query(True)):
    if not re.fullmatch(r'/tmp/model_download_[\w.\-:@~]+\.log', log_file):
        raise HTTPException(status_code=400, detail="Invalid log file path")
    if not posixpath.normpath(log_file).startswith('/tmp/model_download_'):
        raise HTTPException(status_code=400, detail="Invalid log file path")

    # Audit 2026-10-29 P3-1: repo/save_path ride along to the same remote
    # shell commands as on /download — apply the identical whitelist here
    # (both are optional on this endpoint, so only validate when present).
    if repo:
        if not re.fullmatch(r'[\w.\-:@~/]+', repo):
            raise HTTPException(status_code=400, detail="Invalid repo")
        if repo.startswith("-"):
            raise HTTPException(status_code=400, detail="Invalid repo: must not start with '-'")
    if save_path:
        if has_parent_path_segment(save_path) or len(save_path) > 512:
            raise HTTPException(status_code=400, detail="Invalid save_path")
        if not re.fullmatch(r'[\w/\-.~:@]+', save_path):
            raise HTTPException(status_code=400, detail="Invalid save_path")

    return model_service.get_download_status(log_file, repo, save_path, hf_mirror)

@router.post("/stop")
async def stop_model(model_id: str = Query(..., max_length=MODEL_ID_MAX)):
    return await model_service.stop_model(model_id)

@router.post("/lock")
async def set_model_lock(model_id: str = Query(..., max_length=MODEL_ID_MAX),
                         locked: bool = Query(True)):
    # audit 2026-11-26 B-05: async on purpose — the unlock path cancels a
    # pending watchdog restart Task, which must happen on the event-loop
    # thread (a sync route would call Task.cancel from a worker thread).
    return model_service.apply_model_lock(model_id, locked)

@router.post("/benchmark")
async def benchmark_model(model_id: str = Query(..., max_length=MODEL_ID_MAX)):
    return await model_service.benchmark_model(model_id)

CHAT_ROLES = {"system", "user", "assistant"}
CHAT_MAX_MESSAGES = 20
CHAT_MAX_MESSAGE_CHARS = 8192
CHAT_MAX_TOKENS_CAP = 131072


@router.post("/chat")
async def chat_model(body: dict):
    """SSE passthrough proxy to vLLM's /v1/chat/completions (see model_chat)."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid request body")
    model_id = body.get("model_id")
    if not isinstance(model_id, str) or not model_id or len(model_id) > 512:
        raise HTTPException(status_code=400, detail="model_id is required")
    messages = body.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= CHAT_MAX_MESSAGES:
        raise HTTPException(status_code=400, detail=f"messages must be a list of 1..{CHAT_MAX_MESSAGES} items")
    clean: list[dict[str, str]] = []
    for m in messages:
        if (
            not isinstance(m, dict)
            or m.get("role") not in CHAT_ROLES
            or not isinstance(m.get("content"), str)
            or not m["content"].strip()
            or len(m["content"]) > CHAT_MAX_MESSAGE_CHARS
        ):
            raise HTTPException(
                status_code=400,
                detail="Each message requires {role: system|user|assistant, content: non-empty string}",
            )
        clean.append({"role": m["role"], "content": m["content"]})
    max_tokens = body.get("max_tokens", CHAT_MAX_TOKENS_CAP)
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not 1 <= max_tokens <= CHAT_MAX_TOKENS_CAP:
        raise HTTPException(status_code=400, detail=f"max_tokens must be an integer in 1..{CHAT_MAX_TOKENS_CAP}")

    client, target, vllm_model_id = await model_service.chat_precheck(model_id)
    return StreamingResponse(
        model_service.stream_chat(client, target, vllm_model_id, clean, max_tokens),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

@router.post("/download")
def download_model(model_repo: str = Query(..., max_length=REPO_MAX),
                   model_save_path: str = Query("", max_length=PATH_MAX),
                   hf_mirror: bool = Query(True)):
    if not re.fullmatch(r'[\w.\-:@~/]+', model_repo):
        raise HTTPException(status_code=400, detail="Invalid model_repo")
    if model_repo.startswith("-"):
        raise HTTPException(status_code=400, detail="Invalid model_repo: must not start with '-'")

    if model_save_path:
        if has_parent_path_segment(model_save_path) or len(model_save_path) > 512:
            raise HTTPException(status_code=400, detail="Invalid model_save_path")
        if not re.fullmatch(r'[\w/\-.~:@]+', model_save_path):
            raise HTTPException(status_code=400, detail="Invalid model_save_path")

    return model_service.download_model(model_repo, model_save_path, hf_mirror)

@router.post("/download/stop")
def stop_download(model_repo: str = Query(..., max_length=REPO_MAX)):
    if not re.fullmatch(r'[\w.\-:@~/]+', model_repo):
        raise HTTPException(status_code=400, detail="Invalid model_repo")
    # Audit 2026-10-29 P3-2: align with /download — the char class allows a
    # leading '-', which would surface as a CLI option downstream.
    if model_repo.startswith("-"):
        raise HTTPException(status_code=400, detail="Invalid model_repo: must not start with '-'")
    return model_service.stop_download(model_repo)

@router.get("/cli-status")
def check_cli_tools():
    return model_service.check_cli_tools()

@router.post("/install-cli")
def install_cli_tool(tool: str = Query(..., max_length=TOOL_MAX)):
    if tool != "hf":
        raise HTTPException(status_code=400, detail="Invalid tool name, must be 'hf'")

    return model_service.install_cli_tool(tool)

@router.get("/install-status")
def get_install_status(tool: str = Query(..., max_length=TOOL_MAX),
                       log_file: str = Query(..., max_length=REPO_MAX)):
    if tool != "hf":
        raise HTTPException(status_code=400, detail="Invalid tool name, must be 'hf'")
    if not re.fullmatch(r'/tmp/cli_install_hf\.log', log_file):
        raise HTTPException(status_code=400, detail="Invalid log file path")

    return model_service.get_install_status(tool, log_file)

@router.post("/ensure-hf-mirror")
def ensure_hf_mirror():
    return model_service.ensure_hf_mirror()

@router.get("/{model_id:path}", response_model=ModelInfo | None)
def get_model(model_id: str):
    return model_service.get_model(model_id)

@router.delete("/{model_id:path}")
async def delete_model(model_id: str):
    return await model_service.delete_model(model_id)
