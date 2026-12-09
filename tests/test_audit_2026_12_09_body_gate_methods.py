"""Body-size gate method coverage (audit 2026-11-26 T-05).

`backend/middleware.py` gates POST, PUT and PATCH bodies on the
Content-Length header (`_BODY_METHODS`). Every pre-existing gate test drove
the middleware with POST only — a "simplification" that reduced the gate to
POST-only would have shipped oversized PUT/PATCH bodies straight into
FastAPI's in-memory buffering (the OOM the gate exists to prevent) with the
whole suite green.

These tests parameterize the gate over ALL THREE body methods at the
boundary values: at-limit -> 413, one byte under -> passed through. The
unit-level drive (SimpleNamespace request + `call_next` stub) mirrors the
existing D-13 gate tests in test_audit_2026_11_04_middleware.py — the gate
decision is synchronous and pure, no browser needed.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.responses import JSONResponse

from backend.middleware import (
    _BODY_METHODS,
    _BODY_SIZE_LIMIT,
    body_size_gate_middleware,
)

_BODY_METHODS_PINNED = ("POST", "PUT", "PATCH")


async def _call_next(request):
    return "PASSED_THROUGH"


def _gate_request(method: str, headers: dict):
    # _error_response reads request.state.request_id (middleware.py)
    return SimpleNamespace(
        method=method, headers=headers,
        state=SimpleNamespace(request_id="t05-gate-req"),
    )


def test_body_method_set_is_pinned():
    # audit 2026-11-26 T-05: the gate must cover exactly POST/PUT/PATCH —
    # dropping PUT or PATCH from the tuple silently re-opens the OOM path.
    assert _BODY_METHODS == _BODY_METHODS_PINNED


@pytest.mark.parametrize("method", _BODY_METHODS_PINNED)
def test_oversized_body_rejected_413(method):
    # at-limit Content-Length is "at or above" the cap (same semantics the
    # D-13 test locked for POST): 64 MB -> 413 envelope.
    req = _gate_request(method, {"content-length": str(_BODY_SIZE_LIMIT)})
    resp = asyncio.run(body_size_gate_middleware(req, _call_next))
    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 413
    body = json.loads(resp.body)
    assert body["error"]["code"] == "payload_too_large"


@pytest.mark.parametrize("method", _BODY_METHODS_PINNED)
def test_body_one_byte_under_limit_passes(method):
    req = _gate_request(method, {"content-length": str(_BODY_SIZE_LIMIT - 1)})
    assert asyncio.run(body_size_gate_middleware(req, _call_next)) == "PASSED_THROUGH"


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_non_body_methods_never_gated(method):
    # Control: the gate is method-scoped — GET/DELETE pass through even with
    # an oversized Content-Length (no body semantics to protect).
    req = _gate_request(method, {"content-length": str(_BODY_SIZE_LIMIT)})
    assert asyncio.run(body_size_gate_middleware(req, _call_next)) == "PASSED_THROUGH"
