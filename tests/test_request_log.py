"""Monitor-panel + notes + metrics-label tests.

audit 2026-11-04 D-14 (F-ARCH-05): the request_log service
(backend/service/request_log.py) and the request_log_middleware that fed it
were deleted — no endpoint consumed the ring, and the connections panel is
served by vllm_access_log. This file used to host the request_log unit tests
as well; only the locks for functionality that SURVIVED the deletion are
kept here (P2-2 metrics label cardinality, connection notes, monitor
endpoints). The dead middleware/service test classes were removed wholesale —
nothing was weakened or skipped.
"""
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from backend.main import app
from backend.service import vllm_access_log as val


class TestMonitorEndpoints(unittest.TestCase):
    """The monitor endpoints read vllm_access_log (not the deleted
    request_log ring) — these endpoint locks survive D-14."""

    def setUp(self):
        val.vllm_access_log.reset()
        self.client = TestClient(app)

    def tearDown(self):
        val.vllm_access_log.reset()

    def test_connections_endpoint_shape(self):
        r = self.client.get("/api/v1/monitor/connections")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"connections": []})

    def test_requests_endpoint_filters_by_ip(self):
        # /requests reads the vLLM access log — seed a vLLM row directly.
        val.vllm_access_log.record("testclient", "GET", "/v1/chat/completions", 200)
        ip = self.client_ip()
        r = self.client.get(f"/api/v1/monitor/requests?ip={ip}")
        self.assertEqual(r.status_code, 200)
        rows = r.json()["requests"]
        self.assertTrue(rows)
        self.assertTrue(all(e["ip"] == ip for e in rows))

    @staticmethod
    def client_ip() -> str:
        return "testclient"


class TestNormalizeMetricPath(unittest.TestCase):
    """Audit 2026-10-20 P2-2: unmatched /api/ or /assets/ paths must be
    bucketed into a fixed label set — a raw (or first-4-segment) label is
    unbounded and a crafted-request loop can OOM the dashboard."""

    @staticmethod
    def _req(path: str):
        from starlette.requests import Request
        # Minimal scope: starlette's URL property needs the headers key.
        return Request({
            "type": "http", "method": "GET", "path": path,
            "headers": [], "query_string": b"",
        })

    def test_unmatched_api_path_bucketed(self):
        from backend.middleware import _normalize_metric_path
        self.assertEqual(
            _normalize_metric_path(self._req("/api/v1/does/not/exist")),
            "/api/...")

    def test_unmatched_assets_path_bucketed(self):
        from backend.middleware import _normalize_metric_path
        self.assertEqual(
            _normalize_metric_path(self._req("/assets/garbage-abc123.js")),
            "/assets/...")

    def test_matched_route_uses_route_path(self):
        from backend.middleware import _normalize_metric_path

        class _Route:
            path = "/api/v1/{model_id:path}"

        req = self._req("/api/v1/some/model")
        req.scope["route"] = _Route()
        self.assertEqual(_normalize_metric_path(req), "/api/v1/{model_id:path}")


class TestConnectionNotesService(unittest.TestCase):
    """Per-IP notes persist to disk: a fresh instance reading the same
    file must see what was stored (survives restarts/redeploys)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, "notes.json")
        from backend.service import connection_notes as cn
        cn.connection_notes.reset(self.path)

    def tearDown(self):
        from backend.service import connection_notes as cn
        cn.connection_notes.reset()
        self._tmp.cleanup()

    def test_set_strips_and_persists_to_file(self):
        from backend.service import connection_notes as cn
        cn.connection_notes.set("1.1.1.1", "  my box  ")
        self.assertEqual(cn.connection_notes.all(), {"1.1.1.1": "my box"})
        fresh = cn.ConnectionNotes(path=self.path)
        self.assertEqual(fresh.all(), {"1.1.1.1": "my box"})

    def test_blank_note_clears(self):
        from backend.service import connection_notes as cn
        cn.connection_notes.set("1.1.1.1", "x")
        cn.connection_notes.set("1.1.1.1", "   ")
        self.assertEqual(cn.connection_notes.all(), {})
        self.assertEqual(cn.ConnectionNotes(path=self.path).all(), {})

    def test_malformed_file_yields_empty(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("not json")
        from backend.service import connection_notes as cn
        cn.connection_notes.reset(self.path)
        self.assertEqual(cn.connection_notes.all(), {})


class TestNotesEndpoints(unittest.TestCase):
    """PUT /monitor/notes/{ip} persists; /connections rows carry the note."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, "notes.json")
        from backend.service import connection_notes as cn
        cn.connection_notes.reset(self.path)
        val.vllm_access_log.reset()
        self.client = TestClient(app)

    def tearDown(self):
        from backend.service import connection_notes as cn
        cn.connection_notes.reset()
        val.vllm_access_log.reset()
        self._tmp.cleanup()

    def test_put_note_then_connections_row_carries_it(self):
        # The panel rows come from the vLLM access log (not the dashboard's
        # own /api/v1 middleware) — seed a vLLM row directly.
        val.vllm_access_log.record("testclient", "GET", "/v1/chat/completions", 200)
        ip = "testclient"
        r = self.client.put(f"/api/v1/monitor/notes/{ip}", json={"note": "my box"})
        self.assertEqual(r.status_code, 200)
        rows = self.client.get("/api/v1/monitor/connections").json()["connections"]
        self.assertEqual(next(row for row in rows if row["ip"] == ip)["note"], "my box")

    def test_put_blank_note_clears(self):
        val.vllm_access_log.record("testclient", "GET", "/v1/chat/completions", 200)
        ip = "testclient"
        self.client.put(f"/api/v1/monitor/notes/{ip}", json={"note": "my box"})
        self.client.put(f"/api/v1/monitor/notes/{ip}", json={"note": ""})
        rows = self.client.get("/api/v1/monitor/connections").json()["connections"]
        self.assertEqual(next(row for row in rows if row["ip"] == ip)["note"], "")

    def test_note_over_limit_rejected(self):
        r = self.client.put(
            "/api/v1/monitor/notes/8.8.8.8", json={"note": "x" * 300})
        self.assertEqual(r.status_code, 422)

    def test_ip_over_limit_rejected(self):
        r = self.client.put(
            f"/api/v1/monitor/notes/{'9' * 80}", json={"note": "x"})
        self.assertEqual(r.status_code, 422)
