"""Audit 2026-11-26 regression locks — probe isolation + shared reads.

* P-01 (P3): every tab's 5 s /models/runtime-status poll pulled + fully
  parsed the remote vLLM /metrics. ``fetch_model_status`` now serves the
  success payload from a 2.5 s TTL cache with single-flight; disconnected
  payloads are never cached.
* P-07 (P2): probe-class blocking work rode the default asyncio to_thread
  pool — a half-dead sshd piled abandoned probe workers onto the
  console/business pool. Probe work now runs on the dedicated bounded
  ``remote_probe.probe_executor`` (4 workers): ``probe_in_thread``,
  ``connection_probes._check_ssh`` and
  ``model_status_sync._check_vllm_present_strict``.
* P-02 (P3): the BMC light forked a fresh ipmitool + ICMP per tab per 2 s
  tick. ``/server/bmc-status`` now reads the shared background BMC probe
  (``bmc_probe.read_bmc_status``); power-on verification still uses the
  fresh instance probe.
* P-12 (P3): the API light ran its own TCP + GET /health round per tab
  per 2 s tick. ``/server/health`` now reads the shared liveness cache
  (``api_health_probe.read_api_health``, 1.5 s TTL + single-flight).
"""

import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from backend.config.remote_client import config_manager
from backend.config.server_config import ServerConfig
from backend.remote_probe import (
    PROBE_EXECUTOR_WORKERS,
    probe_executor,
    probe_in_thread,
    run_probe_thread,
)


def _parsed_metrics() -> dict:
    return {
        "models": ["m1"],
        "running_requests": 1,
        "waiting_requests": 0,
        "kv_cache_usage_pct": 10.0,
        "gen_tokens_total": 100.0,
        "prompt_tokens_total": 50.0,
        "spec_draft_tokens_total": None,
        "spec_accepted_tokens_total": None,
        "prefix_cache_queries_total": None,
        "prefix_cache_hits_total": None,
        "ttft_avg_s": None,
        "tpot_avg_s": None,
        "e2e_avg_s": None,
        "admission_rejections_total": None,
        "num_preemptions_total": None,
        "queue_avg_s": None,
        "prefill_avg_s": None,
        "decode_avg_s": None,
    }


class TestP01MetricsCache(unittest.IsolatedAsyncioTestCase):
    """/metrics reads collapse onto one shared fetch (2.5 s TTL)."""

    def _patches(self, client, fail_first: bool = False):
        target = SimpleNamespace(base_url="http://10.1.1.1:8000", port=8000,
                                 headers={}, api_key=None)
        if fail_first:
            parse_side_effect = ValueError("boom")
        else:
            # swallow the (text) argument — _parsed_metrics takes none.
            def parse_side_effect(*a, **k):
                return _parsed_metrics()
        return [
            patch("backend.monitor.model_monitor.get_http_client",
                  return_value=client),
            patch("backend.monitor.model_monitor.resolve_api_target",
                  return_value=target),
            patch("backend.monitor.model_monitor.parse_vllm_metrics",
                  side_effect=parse_side_effect),
        ]

    async def test_success_payload_cached_within_ttl(self):
        from backend.monitor import model_monitor
        model_monitor._reset_metrics_cache()
        client = MagicMock()
        calls = {"n": 0}

        async def fake_get(url, **kw):
            calls["n"] += 1
            r = MagicMock()
            r.raise_for_status.return_value = None
            r.text = "fake"
            return r

        client.get = fake_get
        cfg = ServerConfig(host="10.1.1.1")
        p_client, p_target, p_parse = self._patches(client)
        with p_client, p_target, p_parse:
            r1 = await model_monitor.fetch_model_status(cfg)
            r2 = await model_monitor.fetch_model_status(cfg)
        self.assertEqual(calls["n"], 1, "the TTL cache must serve the 2nd poll")
        self.assertIs(r1, r2)
        self.assertEqual(r1["status"], "connected")

    async def test_concurrent_calls_share_one_fetch(self):
        from backend.monitor import model_monitor
        model_monitor._reset_metrics_cache()
        client = MagicMock()
        calls = {"n": 0}

        async def fake_get(url, **kw):
            calls["n"] += 1
            await asyncio.sleep(0.05)
            r = MagicMock()
            r.raise_for_status.return_value = None
            r.text = "fake"
            return r

        client.get = fake_get
        cfg = ServerConfig(host="10.1.1.1")
        p_client, p_target, p_parse = self._patches(client)
        with p_client, p_target, p_parse:
            r1, r2 = await asyncio.gather(
                model_monitor.fetch_model_status(cfg),
                model_monitor.fetch_model_status(cfg))
        self.assertEqual(calls["n"], 1, "single-flight must collapse concurrent polls")
        self.assertIs(r1, r2)

    async def test_disconnected_payload_never_cached(self):
        from backend.monitor import model_monitor
        model_monitor._reset_metrics_cache()
        calls = {"n": 0}

        class FlakyClient:
            async def get(self, url, **kw):
                calls["n"] += 1
                raise OSError("connection refused")

        cfg = ServerConfig(host="10.1.1.1")
        with patch("backend.monitor.model_monitor.get_http_client",
                   return_value=FlakyClient()), \
                patch("backend.monitor.model_monitor.resolve_api_target",
                      return_value=SimpleNamespace(base_url="http://x", port=8000,
                                                   headers={}, api_key=None)):
            r1 = await model_monitor.fetch_model_status(cfg)
            r2 = await model_monitor.fetch_model_status(cfg)
        self.assertEqual(calls["n"], 2,
                         "a failure must never mask the next poll's fresh probe")
        self.assertEqual(r1["status"], "disconnected")
        self.assertEqual(r2["status"], "disconnected")


class TestP07ProbePoolIsolation(unittest.IsolatedAsyncioTestCase):
    """Probe-class blocking work must run on the dedicated bounded pool."""

    async def test_probe_in_thread_runs_on_probe_pool(self):
        name = await probe_in_thread(lambda: threading.current_thread().name, 5)
        self.assertTrue(name.startswith("remote-probe"),
                        f"expected a remote-probe worker, got {name!r}")
        self.assertEqual(PROBE_EXECUTOR_WORKERS, 4)
        self.assertEqual(probe_executor._max_workers, 4)

    async def test_run_probe_thread_carries_args(self):
        def add(a, b):
            return a + b

        self.assertEqual(await run_probe_thread(add, 2, 3), 5)

    async def test_check_vllm_present_strict_uses_probe_pool(self):
        from backend.service import model_status_sync
        worker_threads = []

        class FakeExecutor:
            def execute(self, cmd):
                worker_threads.append(threading.current_thread().name)
                return {"success": True, "stdout": "vllm serve\n", "stderr": ""}

        with patch("socket.create_connection",
                   side_effect=OSError("refused")), \
                patch.object(model_status_sync._ms, "get_remote_executor",
                             return_value=FakeExecutor()):
            present = await model_status_sync._check_vllm_present_strict(
                "10.1.1.1", 8000)
        self.assertTrue(present)
        self.assertTrue(
            all(n.startswith("remote-probe") for n in worker_threads),
            f"probe legs must run on the probe pool, got {worker_threads}")

    async def test_check_ssh_uses_probe_pool(self):
        from backend.config import connection_probes
        worker_threads = []

        class FakeExecutor:
            def execute(self, cmd):
                worker_threads.append(threading.current_thread().name)
                return {"success": True, "stdout": "ok\n0.10.0", "stderr": ""}

        with patch.object(connection_probes, "_get_remote_executor",
                           return_value=FakeExecutor()), \
                patch.object(config_manager, "config",
                             ServerConfig(host="10.1.1.1",
                                          ssh_username="uforce")):
            await config_manager._check_ssh()
        self.assertEqual(len(worker_threads), 1)
        self.assertTrue(worker_threads[0].startswith("remote-probe"),
                        f"SSH exec probe must run on the probe pool, "
                        f"got {worker_threads[0]!r}")


class TestP02BmcSharedProbe(unittest.IsolatedAsyncioTestCase):
    """/server/bmc-status reads the shared background probe's cache."""

    def _stop_probe_thread(self):
        """Tear the background probe thread down (test hygiene): the stop
        event stays set so the dying thread exits at its next loop check,
        and no later round runs against the real (unpatched) config."""
        from backend.executor.remote import bmc_probe
        with bmc_probe._bmc_probe_lock:
            thread = bmc_probe._bmc_probe_thread
            bmc_probe._bmc_probe_thread = None
        if thread is not None:
            bmc_probe._bmc_probe_stop.set()
            thread.join(timeout=6.0)

    def tearDown(self):
        self._stop_probe_thread()
        super().tearDown()

    def _config(self, bmc_host="192.168.1.100"):
        return ServerConfig(host="10.1.1.1", bmc_host=bmc_host,
                            bmc_password="secret")

    async def test_not_configured_fast_path(self):
        from backend.executor.remote import bmc_probe
        with patch.object(config_manager, "config", ServerConfig(host="10.1.1.1")):
            result = bmc_probe.read_bmc_status()
        self.assertEqual(result["error_code"], "not_configured")

    async def test_second_read_serves_cache(self):
        from backend.executor.remote import bmc_probe
        bmc_probe.reset_bmc_probe_cache()
        calls = {"n": 0}

        class FakeExecutor:
            def check_bmc_status(self):
                calls["n"] += 1
                return {"configured": True, "connected": True, "power": "on",
                        "error": None, "error_code": None,
                        "net_state": "up", "ping_rtt_ms": 1.5}

        with patch.object(config_manager, "config", self._config()), \
                patch("backend.executor.remote_executor.get_remote_executor",
                      return_value=FakeExecutor()):
            r1 = bmc_probe.read_bmc_status()
            r2 = bmc_probe.read_bmc_status()
        self.assertEqual(calls["n"], 1, "the cache must serve the 2nd read")
        self.assertEqual(r1["power"], "on")
        self.assertEqual(r2["power"], "on")

    async def test_config_change_reprobes(self):
        from backend.executor.remote import bmc_probe
        bmc_probe.reset_bmc_probe_cache()
        calls = {"n": 0}

        class FakeExecutor:
            def check_bmc_status(self):
                calls["n"] += 1
                return {"configured": True, "connected": True, "power": "on",
                        "error": None, "error_code": None,
                        "net_state": "up", "ping_rtt_ms": 1.5}

        with patch.object(config_manager, "config", self._config("192.168.1.100")), \
                patch("backend.executor.remote_executor.get_remote_executor",
                      return_value=FakeExecutor()):
            bmc_probe.read_bmc_status()
            with patch.object(config_manager, "config",
                              self._config("192.168.1.200")):
                bmc_probe.read_bmc_status()
        self.assertEqual(calls["n"], 2,
                         "a changed BMC config must trigger a fresh round")

    async def test_password_missing_fast_path(self):
        from backend.executor.remote import bmc_probe
        cfg = ServerConfig(host="10.1.1.1", bmc_host="192.168.1.100")
        with patch.object(config_manager, "config", cfg):
            result = bmc_probe.read_bmc_status()
        self.assertEqual(result["error_code"], "not_configured")
        self.assertIn("password", (result.get("error") or "").lower())


class TestP12ApiHealthSharedRead(unittest.IsolatedAsyncioTestCase):
    """/server/health reads the shared liveness cache (TTL + single-flight)."""

    async def test_second_read_serves_cache(self):
        from backend.config import api_health_probe
        api_health_probe.reset_api_health_cache()
        calls = {"n": 0}

        async def fake_get_health():
            calls["n"] += 1
            return {"reachable": True, "service_ok": True, "error_code": None,
                    "latency_ms": 3.2}

        with patch.object(config_manager, "config", ServerConfig(host="10.1.1.1")), \
                patch.object(config_manager, "get_health", fake_get_health):
            r1 = await api_health_probe.read_api_health()
            r2 = await api_health_probe.read_api_health()
        self.assertEqual(calls["n"], 1)
        self.assertEqual(r1["service_ok"], True)
        self.assertIs(r1, r2, "the TTL cache must serve the same payload")

    async def test_concurrent_reads_share_one_probe(self):
        from backend.config import api_health_probe
        api_health_probe.reset_api_health_cache()
        calls = {"n": 0}

        async def fake_get_health():
            calls["n"] += 1
            await asyncio.sleep(0.05)
            return {"reachable": True, "service_ok": False,
                    "error_code": "refused", "latency_ms": 2.0}

        with patch.object(config_manager, "config", ServerConfig(host="10.1.1.1")), \
                patch.object(config_manager, "get_health", fake_get_health):
            await asyncio.gather(api_health_probe.read_api_health(),
                                 api_health_probe.read_api_health())
        self.assertEqual(calls["n"], 1, "single-flight must collapse the poll storm")

    async def test_failure_result_cached_within_ttl(self):
        # The light's value is a pure liveness bit — caching a failure for
        # the TTL is the rate-limit (no re-storming a refused port 30/min).
        from backend.config import api_health_probe
        api_health_probe.reset_api_health_cache()
        calls = {"n": 0}

        async def fake_get_health():
            calls["n"] += 1
            return {"reachable": False, "service_ok": False,
                    "error_code": "refused", "latency_ms": 1.0}

        with patch.object(config_manager, "config", ServerConfig(host="10.1.1.1")), \
                patch.object(config_manager, "get_health", fake_get_health):
            r1 = await api_health_probe.read_api_health()
            r2 = await api_health_probe.read_api_health()
        self.assertEqual(calls["n"], 1)
        self.assertEqual(r1["error_code"], "refused")
        self.assertEqual(r2["error_code"], "refused")

    async def test_no_server_configured_bypasses_cache(self):
        from backend.config import api_health_probe
        api_health_probe.reset_api_health_cache()
        with patch.object(config_manager, "config", ServerConfig(host="")):
            result = await api_health_probe.read_api_health()
        self.assertEqual(result["status"], "no server configured")


if __name__ == "__main__":
    unittest.main()
