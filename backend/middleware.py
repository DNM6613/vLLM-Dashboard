import contextvars
import hmac
import logging
import os
import re
import time
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import HTTPException, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Histogram

from .config.settings import settings
from .ws import ticket as ws_ticket

load_dotenv()

logger = logging.getLogger(__name__)

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "backend_request_id", default="-")

class _RequestIdLogFilter(logging.Filter):

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True

# audit 2026-11-04 D-18 (F-ARCH-10): the old single pattern only redacted the
# two literal query forms `api_key=` / `ticket=`, so other key spellings
# (apikey=, api-key=), the `x-api-key:` header form and JSON fields
# ("api_key": "...") leaked verbatim into uvicorn/root logs. The three
# case-insensitive patterns below cover the common shapes; each redacts the
# VALUE to a fixed `***` (the key name is kept so log lines stay readable).
_CRED_QUERY_RE = re.compile(r"(?i)((?:api[_-]?key|ticket)\s*=\s*)[^\s&\"']+")
_CRED_HEADER_RE = re.compile(r"(?i)(x-api-key\s*[:=]\s*)[^\s\"'>]+")
_CRED_JSON_RE = re.compile(r"(?i)([\"']?(?:api[_-]?key|ticket)[\"']?\s*:\s*)[\"'][^\"'\s]*[\"']")

def _redact_value(text: str) -> str:
    text = _CRED_QUERY_RE.sub(r"\1***", text)
    text = _CRED_HEADER_RE.sub(r"\1***", text)
    text = _CRED_JSON_RE.sub(r"\1***", text)
    return text

class _RedactApiKeyFilter(logging.Filter):

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if args and isinstance(args, tuple):
            record.args = tuple(
                _redact_value(a) if isinstance(a, str) else a
                for a in args
            )
        return True

log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, log_level, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s [%(request_id)s]: %(message)s"
)
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_RequestIdLogFilter())
    # Audit 2026-10-20 P2-12: the root handler previously only carried the
    # request-id filter, so every backend.* logger logged to it UNREDACTED.
    _handler.addFilter(_RedactApiKeyFilter())

logging.getLogger("paramiko").setLevel(logging.CRITICAL)

http_requests_total = Counter("http_requests_total", "Total HTTP requests", ["method", "path", "status"])
http_latency_seconds = Histogram("http_latency_seconds", "HTTP request latency in seconds", ["method", "path"])
ws_connections_total = Counter("ws_connections_total", "Total WebSocket connections", ["ws"])

_HTTP_STATUS_CODES = {
    400: "bad_request", 401: "unauthorized", 403: "forbidden", 404: "not_found",
    405: "method_not_allowed", 409: "conflict", 413: "payload_too_large",
    422: "validation_error",
    500: "internal_error", 502: "bad_gateway", 503: "service_unavailable",
}
# audit 2026-11-04 D-13: the body-size gate returns 411 for chunked bodies —
# the code is passed explicitly to _error_response, so no entry in the map
# above is needed (the map only serves http_exception_handler lookups).

def _error_response(status_code: int, code: str, message: str, request: Request, details=None) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details,
                "request_id": request_id,
            }
        },
        headers={"X-Request-ID": request_id} if request_id else {},
    )

def _normalize_metric_path(request: Request) -> str:
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    if route_path:
        return route_path
    path = request.url.path
    # Unmatched /api/ or /assets/ path (404/405): the raw path (or its first
    # segments) would become an unbounded metric label — one request per
    # unique value creates a new series that prometheus_client never
    # deletes, so a curl loop can OOM the dashboard (audit 2026-10-20
    # P2-2). Bucket by the top-level segment instead.
    if path.startswith("/api/") or path.startswith("/assets/"):
        return "/" + path.split("/", 2)[1] + "/..."
    return path

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

def _resolve_request_id(request: Request) -> str:
    client_id = request.headers.get("X-Request-ID")
    if client_id and _REQUEST_ID_PATTERN.match(client_id):
        return client_id
    return uuid4().hex[:12]

async def request_id_metrics_middleware(request: Request, call_next):
    request_id = _resolve_request_id(request)
    request.state.request_id = request_id
    request_id_var.set(request_id)
    start = time.monotonic()
    response = await call_next(request)
    elapsed = time.monotonic() - start
    path = _normalize_metric_path(request)
    http_requests_total.labels(method=request.method, path=path, status=response.status_code).inc()
    http_latency_seconds.labels(method=request.method, path=path).observe(elapsed)
    response.headers["X-Request-ID"] = request_id
    return response

# --- Request body handling ---------------------------------------------
# audit 2026-11-04 D-14 (F-ARCH-05): the request_log middleware that used to
# preview request bodies (with a credential-path exclusion list) was deleted
# — no endpoint consumed its ring (the connections panel is served by
# vllm_access_log). With no consumer, NO request body is captured into any
# log: the credential-body leak surface (audit 2026-10-20 P2-1 / 2026-10-22
# SEC-2) is closed structurally, not by per-path exclusion.

_BODY_METHODS = ("POST", "PUT", "PATCH")
# Audit 2026-10-23 C-1: FastAPI/Pydantic buffer the whole request body in
# memory — a multi-GB JSON from an (authenticated) LAN client would OOM
# the container. Gate on the Content-Length header at the outermost layer
# (registered last in main.py), before any body is read. Chunked bodies
# carry no parsable Content-Length, so the gate rejects them outright
# (audit 2026-11-04 D-13): none of the dashboard's endpoints need chunked
# uploads, and an unknown-length stream must not reach a handler unchecked.
_BODY_SIZE_LIMIT = 64 * 1024 * 1024

async def body_size_gate_middleware(request: Request, call_next):
    if request.method in _BODY_METHODS:
        try:
            content_length = int(request.headers.get("content-length") or 0)
        except ValueError:
            content_length = 0
        if content_length >= _BODY_SIZE_LIMIT:
            return _error_response(
                413, "payload_too_large",
                f"Request body exceeds the {_BODY_SIZE_LIMIT // (1024 * 1024)} MB limit",
                request)
        # audit 2026-11-04 D-13 (F-ARCH-04): a chunked body has no parsable
        # Content-Length (parsed as 0 above) and previously sailed past the
        # gate unchecked — a multi-GB chunked stream would OOM the container
        # exactly like an oversized fixed-length body. Reject it (411): the
        # dashboard's endpoints (server config, launch config, deploy
        # payloads) only accept JSON with a known length.
        if content_length == 0 and "chunked" in (
                request.headers.get("transfer-encoding") or "").lower():
            return _error_response(
                411, "length_required",
                "Chunked request bodies are not accepted — send the body "
                "with a Content-Length header",
                request)
    return await call_next(request)


def _auth_enabled() -> bool:
    return bool(settings.API_KEY)

def _requires_auth(path: str) -> bool:
    p = path.lstrip("/")
    if p in ("health", "metrics", "api", "ws"):
        return True
    return p.startswith(("api/", "ws/"))

async def auth_middleware(request: Request, call_next):
    if not _auth_enabled() or not _requires_auth(request.url.path):
        return await call_next(request)
    if request.method == "OPTIONS":
        return await call_next(request)
    provided = request.headers.get("X-API-Key", "")
    # audit 2026-11-04 D-15: compare_digest on two str args requires both to be
    # pure ASCII — a non-ASCII API key raised TypeError and 500'd every /api/*.
    # Encode both sides to UTF-8 bytes first (still constant-time via
    # compare_digest on bytes) so a non-ASCII key yields a clean 401.
    if provided and hmac.compare_digest(
            provided.encode("utf-8"), settings.API_KEY.encode("utf-8")):
        return await call_next(request)
    return _error_response(401, "unauthorized", "Invalid or missing API key", request)

def ws_api_key_valid(websocket: WebSocket) -> bool:
    """WS auth is a one-time ticket (B2): the API key no longer travels in
    the WS URL, so it can no longer leak via access logs / proxy logs."""
    if not _auth_enabled():
        return True
    provided = websocket.query_params.get("ticket", "")
    return bool(provided) and ws_ticket.ticket_store.consume(provided)

async def http_exception_handler(request: Request, exc: HTTPException):
    if isinstance(exc.detail, str):
        message, details = exc.detail, None
    else:
        message, details = str(exc.detail), exc.detail
    code = _HTTP_STATUS_CODES.get(exc.status_code, f"http_{exc.status_code}")
    return _error_response(exc.status_code, code, message, request, details)

async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return _error_response(422, "validation_error", "Request validation failed", request, {"errors": exc.errors()})

async def unhandled_exception_handler(request: Request, exc: Exception):
    method = getattr(request, "method", None)
    if method is None:
        method = "WS" if request.scope.get("type") == "websocket" else "?"
    logger.exception(f"Unhandled exception {method} {request.url.path}: {exc}")
    return _error_response(500, "internal_error", "Internal server error", request)
