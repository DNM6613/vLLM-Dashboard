"""Audit 2026-11-04 round 3 — D-11 (start/stop race) + D-10 (mirror SSRF).

* D-11 (P2, F-ARCH-06): ``_start_model`` did its 409 status check, then ran
  a bounded-but-long SSH connectivity probe (up to SSH_CMD_TIMEOUT*4, ~40s)
  and transitioned to LOADING without re-reading the status. A stop issued
  during that window (stop_model does not take the start lock) could finish
  its kill while the probe was still in flight — and the in-flight start
  would then flip the just-stopped model to LOADING and re-issue the start
  command, silently undoing the user's explicit stop. The fix re-applies the
  entry predicate after the probe (and refuses while a stop is in flight);
  the tests below simulate the status flipping during the probe window via
  a get_model side_effect sequence.
* D-10 (P2, F-BE-05): the mirror URL check was shape-only (URL_RE) — a
  literal reserved-range IPv4 host (http://169.254.169.254/simple) passed
  it, and the vLLM version probe dereferences the mirror host FROM THE
  DASHBOARD HOST with follow_redirects=True: an API caller gained an SSRF
  oracle over the cloud metadata endpoint / internal http surface. The fix
  rejects reserved-range literal-IPv4 hosts at write time (validate_mirror
  _url, same ranges as server_config._check_reserved_ipv4), skips them at
  fetch time (covers pre-existing state), and disables redirects.
"""
# The import block is deliberately NOT alphabetical (ruff I001): model_service
# must be imported before model_lifecycle — the two import each other (the
# facade re-exports the lifecycle functions) and importing model_lifecycle
# first trips the circular-import guard mid-initialization.
import asyncio  # noqa: I001
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

from backend.service import deployment_version_probe as probe
from backend.service import model_service
from backend.service import model_lifecycle
from backend.service.deployment_common import (
    mirror_host_is_reserved,
    validate_mirror_url,
)
from backend.schemas.model import ModelStatus

LAUNCH_CFG = {"start_command": "vllm serve m1", "env_vars": ""}


class TestD11StartStopRace(unittest.IsolatedAsyncioTestCase):
    """The ~40s SSH probe window must not resurrect a model the user
    stopped during it (audit 2026-11-04 F-ARCH-06)."""

    def _patch_start(self, statuses):
        """Patch the start path; get_model returns one fake model per call —
        [entry-check status, post-probe status] simulates the state change
        during the probe window."""
        # last_started_at=None (audit 2026-11-26 B-03): the post-probe
        # re-check reads it; None = never started, guard is a no-op.
        fakes = [SimpleNamespace(status=s, locked=False,
                                 last_started_at=None) for s in statuses]
        patches = [
            patch.object(model_service.state_machine, "get_model",
                         side_effect=fakes),
            patch.object(model_service.state_machine, "update_model_status",
                         return_value=True),
            patch.object(model_service, "check_ssh_connectivity",
                         return_value={"connected": True}),
            patch.object(model_service.launch_config_manager, "load_config",
                         return_value=dict(LAUNCH_CFG)),
        ]
        return patches, fakes

    async def test_start_aborted_when_status_flips_running_during_probe(self):
        patches, _ = self._patch_start([ModelStatus.STOPPED, ModelStatus.RUNNING])
        with patches[0], patches[1] as upd, patches[2], patches[3], \
                patch.object(model_lifecycle, "is_stopping", return_value=False), \
                self.assertRaises(HTTPException) as ctx:
            await model_service.start_model("m1")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("during the SSH connectivity probe",
                      str(ctx.exception.detail))
        # The model must NOT have been flipped to LOADING.
        upd.assert_not_called()

    async def test_start_aborted_when_status_flips_loading_during_probe(self):
        # A different in-window writer (watchdog auto-restart of a locked
        # model) also has to abort the start.
        patches, _ = self._patch_start([ModelStatus.FAILED, ModelStatus.LOADING])
        with patches[0], patches[1] as upd, patches[2], patches[3], \
                patch.object(model_lifecycle, "is_stopping", return_value=False), \
                self.assertRaises(HTTPException) as ctx:
            await model_service.start_model("m1")
        self.assertEqual(ctx.exception.status_code, 409)
        upd.assert_not_called()

    async def test_start_aborted_when_stop_in_flight_after_probe(self):
        # The model is still STOPPED (deployment stop window flips status +
        # sets the flag together) — the is_stopping guard must catch it.
        patches, _ = self._patch_start([ModelStatus.STOPPED, ModelStatus.STOPPED])
        with patches[0], patches[1] as upd, patches[2], patches[3], \
                patch.object(model_lifecycle, "is_stopping", return_value=True), \
                self.assertRaises(HTTPException) as ctx:
            await model_service.start_model("m1")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("being stopped", str(ctx.exception.detail))
        upd.assert_not_called()

    async def test_start_proceeds_when_status_unchanged_after_probe(self):
        # Control: unchanged status (still startable) + no stop in flight
        # -> the start proceeds to LOADING exactly as before.
        from backend.config.remote_client import ApiTarget
        from backend.config.server_config import ServerConfig

        # last_started_at=None (audit 2026-11-26 B-03): never started, the
        # post-probe snapshot guard is a no-op.
        fake_model = SimpleNamespace(status=ModelStatus.STOPPED, locked=False,
                                     last_started_at=None)
        executor = MagicMock()
        executor._get_activate_cmd.return_value = ""
        server_cfg = ServerConfig(host="10.131.1.7")
        with patch.object(model_service.state_machine, "get_model",
                           return_value=fake_model), \
                patch.object(model_service.state_machine, "update_model_status",
                             return_value=True) as upd, \
                patch.object(model_service.state_machine, "set_current_model",
                             return_value=True), \
                patch.object(model_service, "check_ssh_connectivity",
                             return_value={"connected": True}), \
                patch.object(model_service.launch_config_manager, "load_config",
                             return_value=dict(LAUNCH_CFG)), \
                patch.object(model_service, "get_remote_executor",
                             return_value=executor), \
                patch.object(model_service.config_manager, "get_config",
                             return_value=server_cfg), \
                patch.object(model_service, "resolve_api_target",
                             return_value=ApiTarget(base_url="http://10.131.1.7:8000",
                                                    port=8000, headers={},
                                                    api_key=None)), \
                patch.object(model_lifecycle, "is_stopping", return_value=False), \
                patch.object(model_service, "_verify_start_probe",
                             new=AsyncMock()):
            result = await model_service.start_model("m1")
            await asyncio.sleep(0)
        self.assertEqual(result["status"], "loading")
        # LOADING transition happened exactly once.
        self.assertEqual(
            [c.args[1] for c in upd.call_args_list], [ModelStatus.LOADING])


class TestD10MirrorSSRF(unittest.TestCase):
    """Mirror hosts are dereferenced from the dashboard host by the version
    probe — reserved-range literal-IPv4 hosts must be refused (audit
    2026-11-04 F-BE-05)."""

    def test_validate_mirror_url_rejects_reserved_ipv4_hosts(self):
        for host in ("169.254.169.254", "127.0.0.1", "0.0.0.0",
                     "224.0.0.1", "255.255.255.255"):
            with self.subTest(host=host), \
                    self.assertRaises(ValueError) as ctx:
                validate_mirror_url(f"http://{host}/simple", "pypi")
            self.assertIn("reserved range", str(ctx.exception))

    def test_validate_mirror_url_accepts_routable_and_domain_hosts(self):
        # Domain hosts (no DNS resolution at write time) and routable
        # literal IPs — including private LAN addresses, matching the
        # threat-model ruling that only reserved ranges are refused.
        for value in ("https://pypi.org/simple",
                      "http://10.1.2.3:8080/pypi",
                      "https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple"):
            with self.subTest(value=value):
                self.assertEqual(validate_mirror_url(value, "pypi"), value)

    def test_validate_mirror_url_rejects_malformed_shapes(self):
        for value in ("ftp://pypi.org/simple",
                      "https://pypi.org/simple;reboot",
                      "https://pypi.org/simple bad"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_mirror_url(value, "pypi")

    def test_validate_mirror_url_empty_passthrough(self):
        # Empty mirrors are a valid "use default" state — no check needed.
        self.assertEqual(validate_mirror_url("", "pypi"), "")

    def test_mirror_host_is_reserved_predicate(self):
        self.assertTrue(mirror_host_is_reserved("http://169.254.169.254/pypi/vllm/json"))
        self.assertTrue(mirror_host_is_reserved("http://127.0.0.1:8000/x"))
        self.assertFalse(mirror_host_is_reserved("https://pypi.org/pypi/vllm/json"))
        self.assertFalse(mirror_host_is_reserved("http://10.1.2.3:8080/simple"))

    def test_probe_skips_reserved_host_and_never_follows_redirects(self):
        probe.reset_caches()
        try:
            calls = []

            def fake_get(url, **kw):
                calls.append((url, kw))
                if "169.254" in url:
                    raise AssertionError("reserved host must never be fetched")
                r = MagicMock()
                r.raise_for_status.return_value = None
                r.json.return_value = {"releases": {}}
                return r

            with patch.object(probe.httpx, "get", side_effect=fake_get):
                versions = probe.get_vllm_available_versions(
                    "http://169.254.169.254/simple")
            # Only the pypi.org URL was fetched (the derived mirror URL is
            # reserved-range and skipped); no versions -> [].
            self.assertEqual(versions, [])
            self.assertEqual([c[0] for c in calls], [probe.PYPI_JSON_URL])
            for _url, kw in calls:
                self.assertFalse(kw.get("follow_redirects", True))
        finally:
            probe.reset_caches()

    def test_probe_fetches_regular_mirror_with_redirects_off(self):
        probe.reset_caches()
        try:
            def fake_get(url, **kw):
                self.assertFalse(kw.get("follow_redirects", True))
                r = MagicMock()
                r.raise_for_status.return_value = None
                if url == probe.PYPI_JSON_URL:
                    r.json.return_value = {"releases": {}}
                else:
                    r.json.return_value = {
                        "releases": {"0.9.0": {}, "0.10.1": {},
                                     "0.10.2rc1": {}}}
                return r

            with patch.object(probe.httpx, "get", side_effect=fake_get):
                versions = probe.get_vllm_available_versions(
                    "https://mirrors.example.com/simple")
            # pypi.org empty -> the derived mirror URL is fetched; rc
            # excluded, newest first.
            self.assertEqual(versions, ["0.10.1", "0.9.0"])
        finally:
            probe.reset_caches()


if __name__ == "__main__":
    unittest.main()
