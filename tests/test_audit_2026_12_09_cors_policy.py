"""CORS security-coupling tests (audit 2026-11-26 T-06).

`backend/main.py` assembles CORSMiddleware from the environment at import
time: the default origin list is the two localhost:5174 origins with
credentials ENABLED; `VLLM_DASHBOARD_CORS_ALL=1` switches to `allow_origins=
["*"]` and — the security coupling that had zero coverage — MUST flip
`allow_credentials` off (wildcard origin + credentials is exactly the
combination browsers reject and CSRF-threat-models forbid).

The env is read at module import, so the CORS_ALL arm reloads
`backend.main` under the env var and reloads it back afterwards (test-side
only; no src change). Middleware kwargs are asserted on the registered
CORSMiddleware entry AND behaviorally through TestClient (headers actually
served), so both the wiring and the effective policy are pinned.
"""

import importlib
import os
from unittest.mock import patch

from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

import backend.main
from backend.config.settings import settings
from backend.main import app

_DEFAULT_ORIGINS = ["http://localhost:5174", "http://127.0.0.1:5174"]
_EXTERNAL_ORIGIN = "http://evil.example"


def _cors_entry(target_app):
    for m in target_app.user_middleware:
        if m.cls is CORSMiddleware:
            return m
    raise AssertionError("CORSMiddleware is not registered on the app")


class TestDefaultCorsPolicy:
    """Default build (no VLLM_DASHBOARD_CORS_ALL): localhost-only origins."""

    def test_default_origin_list_and_credentials_pinned(self):
        mw = _cors_entry(app)
        assert mw.kwargs["allow_origins"] == _DEFAULT_ORIGINS
        # credentials stay ON for the narrow origin list — locked so a future
        # refactor cannot widen origins while silently keeping credentials.
        assert mw.kwargs["allow_credentials"] is True

    def test_allowed_origin_gets_allow_origin_header(self):
        with patch.object(settings, "API_KEY", ""):
            client = TestClient(app)
            r = client.get("/health", headers={"Origin": _DEFAULT_ORIGINS[0]})
        assert r.headers.get("access-control-allow-origin") == _DEFAULT_ORIGINS[0]

    def test_external_origin_gets_no_allow_origin_header(self):
        with patch.object(settings, "API_KEY", ""):
            client = TestClient(app)
            r = client.get("/health", headers={"Origin": _EXTERNAL_ORIGIN})
        assert "access-control-allow-origin" not in r.headers

    def test_preflight_from_allowed_origin_announces_methods_and_credentials(self):
        with patch.object(settings, "API_KEY", ""):
            client = TestClient(app)
            r = client.options(
                "/api/v1/models",
                headers={
                    "Origin": _DEFAULT_ORIGINS[0],
                    "Access-Control-Request-Method": "POST",
                },
            )
        assert r.status_code == 200
        assert r.headers.get("access-control-allow-origin") == _DEFAULT_ORIGINS[0]
        assert "POST" in r.headers.get("access-control-allow-methods", "")
        assert r.headers.get("access-control-allow-credentials") == "true"


class TestCorsAllPolicy:
    """VLLM_DASHBOARD_CORS_ALL=1: wildcard origins with credentials OFF."""

    def test_wildcard_origins_disable_credentials(self):
        os.environ["VLLM_DASHBOARD_CORS_ALL"] = "1"
        try:
            importlib.reload(backend.main)
            app_all = backend.main.app
            mw = _cors_entry(app_all)
            # audit 2026-11-26 T-06: the security coupling itself —
            # allow_origins=["*"] MUST come with allow_credentials=False.
            assert mw.kwargs["allow_origins"] == ["*"]
            assert mw.kwargs["allow_credentials"] is False

            with patch.object(settings, "API_KEY", ""):
                client = TestClient(app_all)
                r = client.get("/health", headers={"Origin": _EXTERNAL_ORIGIN})
            # wildcard origin echoed...
            assert r.headers.get("access-control-allow-origin") == "*"
            # ...but credentials must NOT be advertised.
            assert "access-control-allow-credentials" not in r.headers

            r = client.options(
                "/api/v1/models",
                headers={
                    "Origin": _EXTERNAL_ORIGIN,
                    "Access-Control-Request-Method": "POST",
                },
            )
            assert r.status_code == 200
            assert r.headers.get("access-control-allow-origin") == "*"
            assert "access-control-allow-credentials" not in r.headers
        finally:
            os.environ.pop("VLLM_DASHBOARD_CORS_ALL", None)
            # restore the module-level app for every other test module that
            # imported the default build
            importlib.reload(backend.main)

    def test_without_env_var_wildcard_never_appears(self):
        # Control: the default app (asserted above in TestDefaultCorsPolicy)
        # must never serve the wildcard; re-checked here against the restored
        # module state after the reload dance.
        assert "VLLM_DASHBOARD_CORS_ALL" not in os.environ
        mw = _cors_entry(backend.main.app)
        assert "*" not in mw.kwargs["allow_origins"]
