"""Static path traversal + API 404 envelope, app-level (audit 2026-11-26 T-12).

`backend/main.py` serves the SPA through a `/assets` StaticFiles mount (when
the built bundle exists) and a `serve_spa` catch-all. Neither had an app
-level test:

* `GET /assets/../backend/main.py` (raw, un-normalized) must never return
  backend source. TestClient/httpx normalize dot segments client-side, so
  the traversal is driven through a RAW ASGI scope — the same technique the
  F-QA-05 lock uses — which is what a non-normalizing client or proxy can
  actually send. When the /assets mount exists, StaticFiles' own guard must
  404 it; without the mount the SPA catch-all must not serve source either.
* `GET /api/nonexistent` must answer the standard 404 error envelope (the
  catch-all routes the api/ prefix to the envelope, not the SPA HTML).
"""

import asyncio
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.routing import Mount

from backend.config.settings import settings
from backend.main import app

# A snippet unique to backend/main.py — any leak of source through the
# static surface contains this.
_SOURCE_MARKER = b"def check_open_auth_policy"


async def _asgi_get(app_obj, path: str):
    """Drive the app with a RAW ASGI scope (dot segments preserved) and
    return (status, body). Mirrors the F-QA-05 raw-driver in
    test_audit_2026_11_04_middleware.py."""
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

    status = None
    chunks: list[bytes] = []

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = int(message["status"])
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await app_obj(scope, receive, send)
    assert status is not None, f"no http.response.start for {path!r}"
    return status, b"".join(chunks)


def _has_assets_mount() -> bool:
    return any(isinstance(r, Mount) and r.path == "/assets" for r in app.routes)


class TestStaticTraversal:
    def test_assets_traversal_never_serves_backend_source(self):
        # audit 2026-11-26 T-12: literal ".." segments must not walk out of
        # the static surface. Non-200-or-no-source is the contract; when the
        # StaticFiles mount is present the guard must answer exactly 404.
        for path in (
            "/assets/../../backend/main.py",
            "/assets/../../../backend/main.py",
        ):
            status, body = asyncio.run(_asgi_get(app, path))
            assert _SOURCE_MARKER not in body, path
            assert b"from fastapi" not in body, path
            if _has_assets_mount():
                assert status == 404, path

    def test_percent_encoded_traversal_never_serves_backend_source(self):
        # Encoded variant (%2e%2e) through the real TestClient stack.
        client = TestClient(app)
        for path in (
            "/assets/%2e%2e/%2e%2e/backend/main.py",
            "/assets/..%2fbackend%2fmain.py",
        ):
            r = client.get(path)
            assert _SOURCE_MARKER not in r.content, path

    def test_api_nonexistent_returns_404_envelope(self):
        # audit 2026-11-26 T-12: unmatched /api/* paths get the standard
        # error envelope from serve_spa — not SPA HTML, not a raw 404.
        with patch.object(settings, "API_KEY", ""):
            client = TestClient(app)
            r = client.get("/api/nonexistent")
        assert r.status_code == 404
        body = r.json()
        assert body["error"]["code"] == "not_found"
        assert "request_id" in body["error"]
