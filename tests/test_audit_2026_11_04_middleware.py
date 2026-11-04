"""Middleware regressions (audit 2026-11-04: D-13 / D-15 / D-18 / F-QA-05 /
F-QA-08).

* D-13 (P2): backend/middleware.py body gate — a body without a parsable
  Content-Length (chunked transfer) was treated as 0 and sailed past the 64 MB
  gate. FIXED (audit round 3): the gate now rejects chunked bodies with 411;
  the chunked test below is a normal regression lock (strict-xfail removed).
  The oversized/small/GET controls lock the other branches.
* D-15 (P2): a non-ASCII API key makes hmac.compare_digest(str, str) raise
  TypeError on the first authenticated check -> every /api/* request 500s.
  xfail encodes "wrong key still returns a clean 401 envelope"; the no-header
  control locks the branch that already works.
* D-18 (P2): the log-redaction filter only covered the two literal forms
  `api_key=` / `ticket=` (F-ARCH-10). FIXED (audit round 3): three
  case-insensitive patterns now cover the query variants
  (api_key=/apikey=/api-key=/ticket=), the `x-api-key:` header form and JSON
  quoted fields — the D-18 tests below lock the new shapes; the F-QA-08
  tests lock that the original behavior survives.
* F-QA-05: the 10-23 audit manually verified that path mangling (percent-
  encoding / double slash / case) cannot bypass auth (report :113) — no test
  locked it. These are NORMAL regression tests and MUST PASS today.
* F-QA-08: the _RedactApiKeyFilter behavior (report :117) was manually
  verified, never locked. NORMAL regression tests, MUST PASS today.
"""
import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.responses import JSONResponse

from backend.config.settings import settings
from backend.middleware import (
    _RedactApiKeyFilter,
    _requires_auth,
    auth_middleware,
    body_size_gate_middleware,
)

_KEY = "unit-test-key-123"


def _request(path="/api/v1/models", method="GET", headers=None):
    state = SimpleNamespace(request_id="audit-req-1")
    return SimpleNamespace(
        url=SimpleNamespace(path=path), method=method,
        headers=headers or {}, state=state, scope={"type": "http"},
    )


async def _call_next(request):
    return "PASSED_THROUGH"


# ---------------------------------------------------------------------------
# D-15: non-ASCII API key must not TypeError the auth chain
# ---------------------------------------------------------------------------

def test_d15_non_ascii_key_no_header_returns_401():
    """Control: provided key empty -> compare_digest never runs -> 401 envelope
    (in place today; must survive the D-15 fix)."""
    with patch.object(settings, "API_KEY", "密钥-key-123"):
        resp = asyncio.run(auth_middleware(_request(), _call_next))
    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 401


def test_d15_non_ascii_key_wrong_header_returns_401():
    with patch.object(settings, "API_KEY", "密钥-key-123"):
        req = _request(headers={"X-API-Key": "ascii-wrong"})
        resp = asyncio.run(auth_middleware(req, _call_next))
    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 401
    body = json.loads(resp.body)
    assert body["error"]["code"] == "unauthorized"


# ---------------------------------------------------------------------------
# D-13: chunked bodies (no Content-Length) must not bypass the size gate
# ---------------------------------------------------------------------------

def _gate_request(method: str, headers: dict):
    # _error_response reads request.state.request_id (middleware.py:70)
    return SimpleNamespace(
        method=method, headers=headers,
        state=SimpleNamespace(request_id="gate-req-1"),
    )


def test_d13_oversized_content_length_rejected_413():
    req = _gate_request("POST",
                        {"content-length": str(70 * 1024 * 1024)})
    resp = asyncio.run(body_size_gate_middleware(req, _call_next))
    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 413
    body = json.loads(resp.body)
    assert body["error"]["code"] == "payload_too_large"


def test_d13_normal_body_passes_gate():
    req = _gate_request("POST", {"content-length": "1024"})
    assert asyncio.run(body_size_gate_middleware(req, _call_next)) == "PASSED_THROUGH"


def test_d13_get_without_body_passes_gate():
    req = _gate_request("GET", {})
    assert asyncio.run(body_size_gate_middleware(req, _call_next)) == "PASSED_THROUGH"


def test_d13_chunked_body_must_not_bypass_gate():
    # D-13 (fixed, audit round 3): an unknown-length (chunked) body is
    # rejected (411) instead of being treated as 0 bytes and reaching the
    # handler unchecked.
    req = _gate_request("POST", {"transfer-encoding": "chunked"})
    resp = asyncio.run(body_size_gate_middleware(req, _call_next))
    assert isinstance(resp, JSONResponse)
    assert resp.status_code in (411, 413)


# ---------------------------------------------------------------------------
# F-QA-05: auth path-mangling lock (10-23 audit :113, never test-locked)
# ---------------------------------------------------------------------------

def test_fqa05_unit_mangled_paths_require_auth_decision():
    # double slash: lstrip("/") -> "api/v1/models" -> must require auth
    assert _requires_auth("//api/v1/models") is True
    assert _requires_auth("/api/v1/models") is True
    assert _requires_auth("/ws/console") is True


def test_fqa05_unit_case_variant_is_not_an_auth_target():
    # case-mangled path is not an auth target at the unit level — it must
    # therefore die at routing (404), never reach a handler
    assert _requires_auth("/API/v1/models") is False


async def _asgi_get_status(app, path: str) -> int:
    """Drive the app with a RAW ASGI scope so the exact — possibly mangled —
    path reaches the middleware stack unchanged. TestClient/httpx re-parse
    request URLs (a '//api/...' double slash is a network-path reference: the
    host becomes 'api' and the path becomes '/v1/models'), which would hide
    exactly the mangling this lock covers."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 54321),
        "server": ("testserver", 80),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    seen: list = []

    async def send(message):
        seen.append(message)

    await app(scope, receive, send)
    for m in seen:
        if m["type"] == "http.response.start":
            return int(m["status"])
    raise AssertionError(f"no http.response.start for {path!r}")


def test_fqa05_app_unauthenticated_mangled_paths_never_200():
    """App-level lock: with auth enabled, NO unauthenticated path variant that
    could resolve to /api/* may reach a handler (200). The 10-23 audit
    verified this manually (report :113) — it was never test-locked."""
    from backend.main import app

    with patch.object(settings, "API_KEY", _KEY):
        plain = asyncio.run(_asgi_get_status(app, "/api/v1/models"))
        double = asyncio.run(_asgi_get_status(app, "//api/v1/models"))
        pct = asyncio.run(_asgi_get_status(app, "/%61pi/v1/models"))
        case = asyncio.run(_asgi_get_status(app, "/API/v1/models"))
    # control: plain path is an auth target -> 401 envelope
    assert plain == 401
    # double slash: the middleware lstrips the leading slashes before the
    # prefix check, so "api/v1/models" still requires auth -> 401 pre-routing
    assert double == 401
    # percent-encoded / case-mangled: either the middleware sees an
    # auth-target path -> 401, or routing (case-sensitive, raw path) has no
    # matching route -> 404. Neither may be 200.
    assert pct in (401, 404)
    assert case in (401, 404)


# ---------------------------------------------------------------------------
# F-QA-08: log redaction filter behavior lock (10-23 audit :117)
# ---------------------------------------------------------------------------

def _record(args):
    return logging.LogRecord("audit", logging.INFO, "f.py", 1, "msg", args, None)


def test_fqa08_redact_replaces_api_key_in_tuple_args():
    f = _RedactApiKeyFilter()
    rec = _record(("GET /api?api_key=SECRET123&x=1", "plain-line"))
    assert f.filter(rec) is True
    assert "SECRET123" not in rec.args[0]
    assert "api_key=***" in rec.args[0]
    assert rec.args[1] == "plain-line"


def test_fqa08_redact_replaces_ticket_and_keeps_non_strings():
    f = _RedactApiKeyFilter()
    rec = _record(("ws?ticket=abc123&y=2", 42, b"api_key=binsecret"))
    f.filter(rec)
    assert "abc123" not in rec.args[0]
    assert "ticket=***" in rec.args[0]
    assert rec.args[1] == 42
    assert rec.args[2] == b"api_key=binsecret"  # non-str args untouched


def test_fqa08_redact_untouched_without_key_patterns():
    f = _RedactApiKeyFilter()
    rec = _record(("GET /api/v1/models?x=1",))
    f.filter(rec)
    assert rec.args[0] == "GET /api/v1/models?x=1"


def test_fqa08_redact_filter_wired_to_root_handlers():
    # uvicorn/access logs ride the root handlers — the redaction filter must
    # be wired there (backend/middleware.py:50-54)
    filters = [f for h in logging.getLogger().handlers for f in h.filters]
    assert any(isinstance(f, _RedactApiKeyFilter) for f in filters)


# ---------------------------------------------------------------------------
# D-18: redaction must cover more than the two literal `api_key=`/`ticket=`
# query forms (audit 2026-11-04 F-ARCH-10). The F-QA-08 tests above lock the
# ORIGINAL behavior; these lock the widened coverage.
# ---------------------------------------------------------------------------

def test_d18_redact_query_key_spelling_variants():
    # apikey= / api-key= (no/with separator) must be redacted too, case
    # insensitive.
    f = _RedactApiKeyFilter()
    rec = _record(("POST /api?apikey=SECRET1&API-KEY=SECRET2&x=1",))
    f.filter(rec)
    assert "SECRET1" not in rec.args[0]
    assert "SECRET2" not in rec.args[0]
    assert "apikey=***" in rec.args[0]
    assert "API-KEY=***" in rec.args[0]


def test_d18_redact_header_form_colon_and_equals():
    # `x-api-key:` (header dump) and `x-api-key=` (form-encoded) value
    # shapes.
    f = _RedactApiKeyFilter()
    rec = _record(("headers X-Api-Key: SuperSecret123", "X-API-KEY=Sup3rS3cret"))
    f.filter(rec)
    assert "SuperSecret123" not in rec.args[0]
    assert "X-Api-Key: ***" in rec.args[0]
    assert "Sup3rS3cret" not in rec.args[1]


def test_d18_redact_json_field_forms():
    # JSON-quoted field shapes (single- and double-quoted keys) — e.g. a
    # future endpoint logging a full request body.
    f = _RedactApiKeyFilter()
    rec = _record(
        ('body {"api_key": "json-secret-1", "ticket": "json-ticket-2"}',
         "dict {'api_key': 'py-secret-3'}"))
    f.filter(rec)
    assert "json-secret-1" not in rec.args[0]
    assert "json-ticket-2" not in rec.args[0]
    assert '"api_key": ***' in rec.args[0]
    assert '"ticket": ***' in rec.args[0]
    assert "py-secret-3" not in rec.args[1]
    assert "'api_key': ***" in rec.args[1]


def test_d13_gate_rejects_chunked_with_length_required_envelope():
    # The D-13 rejection carries a proper error envelope (code
    # length_required) so API clients get a machine-readable reason.
    # (Header case-insensitivity on the wire is handled by starlette's
    # Headers object; the fake dict here mirrors it with lowercase keys.)
    req = _gate_request("POST", {"transfer-encoding": "chunked"})
    resp = asyncio.run(body_size_gate_middleware(req, _call_next))
    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 411
    body = json.loads(resp.body)
    assert body["error"]["code"] == "length_required"


def test_d13_no_body_post_still_passes_gate():
    # Control: a bodyless POST (no Content-Length, no Transfer-Encoding) is
    # legitimate and must NOT be rejected by the D-13 chunked branch.
    req = _gate_request("POST", {})
    assert asyncio.run(body_size_gate_middleware(req, _call_next)) == "PASSED_THROUGH"
