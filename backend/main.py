import contextlib
import copy
import logging
import os
import sys

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from uvicorn.config import LOGGING_CONFIG as _UVICORN_LOGGING_CONFIG

from . import __version__
from .api import (
    deployment_router,
    hardware_router,
    model_status_router,
    models_router,
    monitor_router,
    server_config_router,
    ws_auth_router,
)
from .config.connection_probes import set_remote_executor_factory
from .config.remote_client import config_manager
from .config.settings import settings
from .console.session_manager import console_session_manager, websocket_console
from .executor import remote_executor as _remote_executor_mod
from .middleware import (
    _error_response,
    _RedactApiKeyFilter,
    _RequestIdLogFilter,
    auth_middleware,
    body_size_gate_middleware,
    http_exception_handler,
    request_id_metrics_middleware,
    unhandled_exception_handler,
    validation_exception_handler,
)
from .service.deployment_service import DATA_DIR
from .service.driver_reconcile_timer import (
    start_driver_reconcile_timer,
    stop_driver_reconcile_timer,
)
from .service.model_watchdog import start_watchdog, stop_watchdog
from .service.vllm_access_log import vllm_access_log
from .ws.hardware_broadcaster import hardware_broadcaster, websocket_hardware

load_dotenv()

logger = logging.getLogger(__name__)

# audit 2026-11-04 D-15: a non-ASCII API_KEY no longer 500s the auth chain (the
# middleware compares UTF-8 bytes), but such a key cannot be transmitted
# reliably as a raw X-API-Key header value — flag it at startup so the
# misconfiguration is visible instead of a silent auth outage. Non-fatal.
if settings.API_KEY and not settings.API_KEY.isascii():
    logger.error(
        "API_KEY contains non-ASCII characters — use an ASCII API key; a "
        "non-ASCII key cannot be sent reliably in the X-API-Key header")

# audit 2026-11-04 D-34 (team-lead ruling): the dev entry (uvicorn
# backend.main:app) imports this module WITHOUT running main(), so
# check_open_auth_policy() never fires there and the keyless open-auth start
# was completely silent (middleware just passes). Flag it at import time so
# open auth is visible on that path too. Fires only keyless AND unconfirmed;
# with DEPLOY_ALLOW_OPEN_AUTH=1 it stays silent (explicit confirmation — the
# production path's main() carries the WARNING). Non-fatal by design.
if not settings.API_KEY and settings.DEPLOY_ALLOW_OPEN_AUTH != "1":
    logger.warning(
        "API_KEY is not set and DEPLOY_ALLOW_OPEN_AUTH is not \"1\" — the auth "
        "gate will run OPEN (unauthenticated) on %s. Set VLLM_DASHBOARD_API_KEY, "
        "or set DEPLOY_ALLOW_OPEN_AUTH=1 to confirm open auth explicitly "
        "(audit 2026-11-04 D-34).",
        settings.API_HOST)


# audit 2026-11-04 D-34 (user ruling): running WITHOUT an API_KEY leaves the
# auth gate open on 0.0.0.0. The 2026-10-16 B1 ruling accepted that trusted-
# LAN posture and it is recorded; this change makes the confirmation
# EXPLICIT. Startup is refused (fail-fast, sys.exit) when there is no
# API_KEY and the operator has NOT explicitly confirmed open auth via
# DEPLOY_ALLOW_OPEN_AUTH=1. Strict "1" semantics: any other value counts as
# unconfirmed. With an API_KEY set, this check is a no-op (the normal startup
# path is untouched). Called from main() — never at import time — so test
# suites that import this module are unaffected.
def check_open_auth_policy() -> None:
    if settings.API_KEY:
        # Key configured: the auth gate is enforced — nothing to confirm.
        return
    if settings.DEPLOY_ALLOW_OPEN_AUTH == "1":
        # Explicitly confirmed: allow open auth, but keep the explicit
        # reminder so the open gate stays visible in the logs.
        logger.warning(
            "API_KEY is not set and DEPLOY_ALLOW_OPEN_AUTH=1 — starting with "
            "the auth gate OPEN (all requests unauthenticated) on %s. "
            "Only appropriate on a fully trusted network.",
            settings.API_HOST)
        return
    # No key and no explicit confirmation: refuse to start.
    logger.error(
        "REFUSING TO START (audit 2026-11-04 D-34):\n"
        "  current state: API_KEY is NOT set and DEPLOY_ALLOW_OPEN_AUTH is "
        "not \"1\", so the auth gate would run OPEN (no API key) on %s\n"
        "  two ways to proceed (pick one):\n"
        "    1) set an API key:                 VLLM_DASHBOARD_API_KEY=<key> "
        "(or API_KEY=<key>)\n"
        "    2) explicitly confirm open auth:   DEPLOY_ALLOW_OPEN_AUTH=1 "
        "(trusted networks only)",
        settings.API_HOST)
    sys.exit(1)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    await start_watchdog()
    await start_driver_reconcile_timer()
    vllm_access_log.start_polling()
    try:
        yield
    finally:
        await stop_watchdog()
        await stop_driver_reconcile_timer()
        vllm_access_log.stop_polling()
        # Audit 2026-10-22 BCK-13: cancel pending start-verification probes
        # (plain 10 s delayed asyncio tasks) so they stop poking the remote
        # after the app is shutting down. Local import matches the
        # close_http_client pattern below (avoids an import at module load).
        from .service.model_service import stop_start_probes
        stop_start_probes()
        await hardware_broadcaster.shutdown()
        # audit 2026-11-26 B-06: close the console SSH PTY sessions so no
        # remote shell outlives the process.
        from .console.session_manager import console_session_manager
        console_session_manager.close_all()
        from .config.remote_client import close_http_client
        await close_http_client()

# Audit 2026-10-22 SEC-3 (user ruling: close all three): the interactive
# docs / OpenAPI schema endpoints serve the full route listing and are an
# information-leak surface on a LAN dashboard — the deploy verify now probes
# a concrete API route instead of /openapi.json (tools/server_deploy.py).
app = FastAPI(title="vLLM-Dashboard", version=__version__, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)

app.middleware("http")(auth_middleware)
app.middleware("http")(request_id_metrics_middleware)
# Outermost of all: reject oversized bodies on the Content-Length header
# (and unknown-length chunked bodies — audit 2026-11-04 D-13) before
# anything reads them (audit 2026-10-23 C-1).
app.middleware("http")(body_size_gate_middleware)
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)
app.add_exception_handler(Exception, unhandled_exception_handler)

# Production is the single 5174 container (statics served by the backend;
# there is no vite dev server in the container). The 5173 dev origins were
# leftover dev-proxy entries (audit 2026-10-20 P3-13); dev machines running
# the vite proxy flow talk same-origin and need no CORS entry — set
# VLLM_DASHBOARD_CORS_ALL if a custom dev origin ever becomes necessary.
_cors_origins = [
    "http://localhost:5174",
    "http://127.0.0.1:5174",
]
if os.environ.get("VLLM_DASHBOARD_CORS_ALL"):
    _cors_origins = ["*"]
    logger.warning(
        "VLLM_DASHBOARD_CORS_ALL is set: CORS now allows ALL origins "
        "(allow_credentials disabled). Only appropriate for a fully "
        "trusted network.")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_origins[0] != "*",
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

app.include_router(model_status_router)
app.include_router(models_router)
app.include_router(hardware_router)
app.include_router(monitor_router)
app.include_router(server_config_router)
app.include_router(deployment_router)
app.include_router(ws_auth_router)

app.add_api_websocket_route("/ws/hardware", websocket_hardware)
app.add_api_websocket_route("/ws/console", websocket_console)

# Audit 2026-11-04 D-17: composition-time injection — the config layer's
# SSH probe reaches the remote executor through a factory wired here
# instead of importing the executor layer (config must not depend on
# executor). The lambda resolves the module attribute at CALL time, so
# test patches on the executor module stay visible.
set_remote_executor_factory(
    lambda: _remote_executor_mod.get_remote_executor())

@app.get("/health")
def health_check():
    # Audit 2026-10-22 INF-3: readiness probe — the deploy pipeline's health
    # gate (tools/server_deploy.py) treats any non-"healthy" body as a
    # failure and rolls back to the previous image (INF-2), so a container
    # that is up but broken (frontend bundle missing, data dir not
    # writable) must not pass the gate and only 404 for users.
    problems: list[str] = []
    # Static-file serving is only declared via the STATIC_DIR env var (the
    # deploy script always sets it in the container); local dev serves the
    # frontend via vite and must not be judged degraded.
    if os.environ.get("STATIC_DIR") and not os.path.exists(
            os.path.join(_STATIC_DIR, "index.html")):
        problems.append("static index.html missing")
    if not (os.path.isdir(DATA_DIR) and os.access(DATA_DIR, os.W_OK)):
        problems.append("data dir missing or not writable")
    if problems:
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "version": __version__, "problems": problems},
        )
    config = config_manager.get_config()
    return {
        "status": "healthy",
        "version": __version__,
        "mode": "remote" if config.is_remote() else "local",
        "console_sessions": console_session_manager.active_session_count(),
    }

@app.get("/metrics")
def metrics_endpoint():
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

_STATIC_DIR = os.environ.get("STATIC_DIR", os.path.join(os.getcwd(), "static"))

_assets_dir = os.path.join(_STATIC_DIR, "assets")
if os.path.isdir(_assets_dir):
    app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

@app.get("/{full_path:path}")
async def serve_spa(full_path: str, request: Request):
    if full_path in ("api", "ws", "health") or full_path.startswith(("api/", "ws/")):
        return _error_response(404, "not_found", "Not Found", request)
    index_path = os.path.join(_STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        with open(index_path, encoding="utf-8") as f:
            return HTMLResponse(f.read())
    return _error_response(404, "not_found", "Frontend not built", request)

def _build_log_config() -> dict:
    cfg = copy.deepcopy(_UVICORN_LOGGING_CONFIG)
    cfg["filters"] = {"redact_api_key": {"()": "backend.middleware._RedactApiKeyFilter"}}
    for _handler in cfg["handlers"].values():
        _handler["filters"] = ["redact_api_key"]
    return cfg

def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s [%(request_id)s]: %(message)s")
    for _handler in logging.getLogger().handlers:
        _handler.addFilter(_RequestIdLogFilter())
        # Audit 2026-10-20 P2-12: uvicorn's log_config reconfigures only the
        # uvicorn.* loggers — backend.* records still flow through this root
        # handler, so it must redact api_key=/ticket= like the uvicorn side.
        _handler.addFilter(_RedactApiKeyFilter())
    # audit 2026-11-04 D-34: fail-fast — refuse to start with an open auth
    # gate unless the operator explicitly confirmed it (see
    # check_open_auth_policy above). Runs here (startup path) so it is
    # enforced for real runs but not for modules that merely import app.
    check_open_auth_policy()
    logger.info("Starting vLLM-Dashboard API Server")

    uvicorn.run(
        app,
        host=settings.API_HOST,
        port=settings.API_PORT,
        reload=False,
        log_config=_build_log_config()
    )

if __name__ == "__main__":
    main()
