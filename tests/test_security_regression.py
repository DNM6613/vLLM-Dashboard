"""Security regression tests (audit 2026-10-16: B1 / B2 / B3 locking surface).

(a) install-status log_file path validation — the endpoint must reject
    non-whitelisted paths with a 4xx (same discipline as /download/status).
    Fixed 2026-10-16 (API-layer whitelist); the former xfail marker removed.
(b) middleware auth: _auth_enabled without/with API_KEY, unauthorized
    requests get a 401 envelope, authenticated/OPTIONS pass through.
(c) /docs and /openapi.json must not exist at all — audit 2026-11-26
    T-14: the real defense is route absence (docs_url/redoc_url/openapi_url
    all None in backend/main.py); the old xfail(strict) tests pinned
    "_requires_auth('/docs') is True", a contract that was never the design.
(d) WS auth is a one-time short-lived ticket (B2, fixed 2026-10-16): the
    raw API key in the WS URL is no longer an auth path.
"""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.responses import JSONResponse

from backend.config.settings import settings
from backend.middleware import (
    _auth_enabled,
    _requires_auth,
    auth_middleware,
    ws_api_key_valid,
)
from backend.ws import ticket as ws_ticket

_KEY = "unit-test-key-123"


def _request(path="/api/v1/models", method="GET", headers=None):
    state = SimpleNamespace(request_id="sec-req-1")
    return SimpleNamespace(
        url=SimpleNamespace(path=path), method=method,
        headers=headers or {}, state=state, scope={"type": "http"},
    )


async def _call_next(request):
    return "PASSED_THROUGH"


class TestAuthEnabled(unittest.TestCase):
    def test_no_key_means_auth_disabled(self):
        with patch.object(settings, "API_KEY", ""):
            self.assertFalse(_auth_enabled())

    def test_key_set_means_auth_enabled(self):
        with patch.object(settings, "API_KEY", _KEY):
            self.assertTrue(_auth_enabled())

    def test_api_scope_requires_auth(self):
        self.assertTrue(_requires_auth("/api/v1/models"))
        self.assertTrue(_requires_auth("/ws/console"))
        self.assertTrue(_requires_auth("/health"))
        self.assertTrue(_requires_auth("/metrics"))


class TestAuthMiddleware(unittest.TestCase):
    def test_missing_key_returns_401_envelope(self):
        with patch.object(settings, "API_KEY", _KEY):
            resp = asyncio.run(auth_middleware(_request(), _call_next))
            self.assertIsInstance(resp, JSONResponse)
            self.assertEqual(resp.status_code, 401)
            body = json.loads(resp.body)
            self.assertEqual(body["error"]["code"], "unauthorized")
            self.assertIn("x-request-id", resp.headers)

    def test_wrong_key_returns_401(self):
        with patch.object(settings, "API_KEY", _KEY):
            req = _request(headers={"X-API-Key": "wrong-key"})
            resp = asyncio.run(auth_middleware(req, _call_next))
            self.assertEqual(resp.status_code, 401)

    def test_correct_key_passes_through(self):
        with patch.object(settings, "API_KEY", _KEY):
            req = _request(headers={"X-API-Key": _KEY})
            result = asyncio.run(auth_middleware(req, _call_next))
            self.assertEqual(result, "PASSED_THROUGH")

    def test_options_preflight_passes_without_key(self):
        with patch.object(settings, "API_KEY", _KEY):
            req = _request(method="OPTIONS")
            result = asyncio.run(auth_middleware(req, _call_next))
            self.assertEqual(result, "PASSED_THROUGH")

    def test_unprotected_path_passes_without_key_header(self):
        with patch.object(settings, "API_KEY", _KEY):
            req = _request(path="/favicon.ico")
            result = asyncio.run(auth_middleware(req, _call_next))
            self.assertEqual(result, "PASSED_THROUGH")

    def test_auth_disabled_passes_everything(self):
        with patch.object(settings, "API_KEY", ""):
            req = _request()
            result = asyncio.run(auth_middleware(req, _call_next))
            self.assertEqual(result, "PASSED_THROUGH")


class TestWsTicket(unittest.TestCase):
    """B2: WS auth is a one-time ticket; the key no longer travels in the URL."""

    def setUp(self):
        ws_ticket.ticket_store.reset()

    def test_no_key_configured_allows_ws(self):
        with patch.object(settings, "API_KEY", ""):
            ws = SimpleNamespace(query_params={})
            self.assertTrue(ws_api_key_valid(ws))

    def test_raw_api_key_param_rejected(self):
        # B2 regression lock: key-in-URL is no longer an auth path.
        with patch.object(settings, "API_KEY", _KEY):
            ws = SimpleNamespace(query_params={"api_key": _KEY})
            self.assertFalse(ws_api_key_valid(ws))

    def test_fresh_ticket_accepted_once(self):
        with patch.object(settings, "API_KEY", _KEY):
            t = ws_ticket.ticket_store.issue()
            ws = SimpleNamespace(query_params={"ticket": t})
            self.assertTrue(ws_api_key_valid(ws))
            self.assertFalse(ws_api_key_valid(ws))  # single-use

    def test_invalid_ticket_rejected(self):
        with patch.object(settings, "API_KEY", _KEY):
            ws = SimpleNamespace(query_params={"ticket": "bogus"})
            self.assertFalse(ws_api_key_valid(ws))


class TestInstallStatusPathValidation(unittest.TestCase):
    """B3: install-status must whitelist log_file like /download/status does."""

    def test_download_status_whitelist_rejects_traversal(self):
        from fastapi.testclient import TestClient

        from backend.main import app
        client = TestClient(app)
        r = client.get("/api/v1/models/download/status",
                       params={"log_file": "/etc/passwd"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.json())

    def test_install_status_rejects_non_whitelisted_path(self):
        from fastapi.testclient import TestClient

        from backend.main import app
        client = TestClient(app)
        r = client.get("/api/v1/models/install-status",
                       params={"tool": "hf", "log_file": "/etc/passwd"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.json())

    def test_install_status_rejects_unknown_tool(self):
        from fastapi.testclient import TestClient

        from backend.main import app
        client = TestClient(app)
        r = client.get("/api/v1/models/install-status",
                       params={"tool": "git", "log_file": "/tmp/cli_install_hf.log"})
        self.assertEqual(r.status_code, 400)

    def test_install_status_allows_whitelisted_path(self):
        from unittest.mock import MagicMock, patch

        from fastapi.testclient import TestClient

        from backend.main import app
        from backend.service import model_service
        executor = MagicMock()
        executor.get_install_status.return_value = {"status": "running", "message": "installing"}
        with patch.object(model_service, "get_remote_executor", return_value=executor):
            client = TestClient(app)
            r = client.get("/api/v1/models/install-status",
                           params={"tool": "hf", "log_file": "/tmp/cli_install_hf.log"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "running")
        executor.get_install_status.assert_called_once_with("hf", "/tmp/cli_install_hf.log")


class TestDownloadParamValidation(unittest.TestCase):
    """Audit 2026-10-29 P3-1/P3-2: /download/status and /download/stop must
    apply the same repo/save_path whitelist as /download — the values ride
    along to the same remote shell commands."""

    def setUp(self):
        from fastapi.testclient import TestClient

        from backend.main import app
        self.client = TestClient(app)
        self.log = "/tmp/model_download_x.log"

    def test_status_rejects_bad_repo_chars(self):
        r = self.client.get("/api/v1/models/download/status",
                            params={"log_file": self.log, "repo": "a b;rm"})
        self.assertEqual(r.status_code, 400)

    def test_status_rejects_dash_repo(self):
        r = self.client.get("/api/v1/models/download/status",
                            params={"log_file": self.log, "repo": "--help"})
        self.assertEqual(r.status_code, 400)

    def test_status_rejects_traversal_save_path(self):
        r = self.client.get("/api/v1/models/download/status",
                            params={"log_file": self.log, "repo": "org/m",
                                    "save_path": "../etc"})
        self.assertEqual(r.status_code, 400)

    def test_status_rejects_bad_save_path_chars(self):
        r = self.client.get("/api/v1/models/download/status",
                            params={"log_file": self.log,
                                    "save_path": "/home/x;rm"})
        self.assertEqual(r.status_code, 400)

    def test_status_allows_valid_params(self):
        from unittest.mock import patch

        from backend.service import model_service
        with patch.object(model_service, "get_download_status",
                          return_value={"status": "running"}) as m:
            r = self.client.get("/api/v1/models/download/status",
                                params={"log_file": self.log,
                                        "repo": "org/model-1",
                                        "save_path": "/home/uforce/models/m1"})
        self.assertEqual(r.status_code, 200)
        m.assert_called_once_with(self.log, "org/model-1",
                                  "/home/uforce/models/m1", True)

    def test_stop_rejects_dash_repo(self):
        r = self.client.post("/api/v1/models/download/stop",
                             params={"model_repo": "--help"})
        self.assertEqual(r.status_code, 400)

    def test_stop_rejects_bad_repo_chars(self):
        r = self.client.post("/api/v1/models/download/stop",
                             params={"model_repo": "a b"})
        self.assertEqual(r.status_code, 400)


class TestLaunchConfigModelIdValidation(unittest.TestCase):
    """Audit 2026-10-29 P3-3: the launch-config body's model_id gets the
    same type/length discipline as the model_id query params."""

    def setUp(self):
        from fastapi.testclient import TestClient

        from backend.main import app
        self.client = TestClient(app)

    def test_non_string_model_id_400(self):
        r = self.client.post("/api/v1/models/launch-config",
                             json={"model_id": ["not", "a", "string"]})
        self.assertEqual(r.status_code, 400)

    def test_overlong_model_id_400(self):
        r = self.client.post("/api/v1/models/launch-config",
                             json={"model_id": "m" * 129})
        self.assertEqual(r.status_code, 400)


class TestDocsRoutesAbsent(unittest.TestCase):
    """B1: docs/openapi must not leak the API attack surface map.

    audit 2026-11-26 T-14: the actual defense is that the routes DO NOT
    EXIST (backend/main.py builds the app with docs_url=None,
    redoc_url=None, openapi_url=None). The previous xfail(strict) pair
    asserted `_requires_auth("/docs") is True` — a contract that was never
    the design (the middleware never sees those paths; they 404 at routing),
    so the xfail stayed "correct" forever while pinning the wrong thing.
    These tests pin the real defense: route absence, asserted both on the
    FastAPI construction attributes and on the registered route table.
    """

    @classmethod
    def setUpClass(cls):
        from backend.main import app
        cls.app = app

    def _route_paths(self):
        return {getattr(r, "path", None) for r in self.app.routes}

    def test_docs_and_reoc_routes_not_registered(self):
        self.assertIsNone(self.app.docs_url)
        self.assertIsNone(self.app.redoc_url)
        paths = self._route_paths()
        self.assertNotIn("/docs", paths)
        self.assertNotIn("/redoc", paths)

    def test_openapi_json_route_not_registered(self):
        self.assertIsNone(self.app.openapi_url)
        self.assertNotIn("/openapi.json", self._route_paths())


if __name__ == "__main__":
    unittest.main()
