"""Audit 2026-11-26 deploy-chain hardening:

- T-01 (P1): the health-gate「new image unhealthy → roll the previous
  image back」branch had ZERO coverage — the batch1 ``_fake_remote``
  answered every ``wget`` with ``status: healthy`` so the rollback path
  was never executed, and ``health_gate()``'s own polling judgement
  (retry-until-healthy substring, degraded body = negative) had no unit
  test either. Covered here: health_gate unit tests (healthy on attempt 2
  → True; always degraded → False after HEALTH_ATTEMPTS) + the integration
  case (run rc=0 + wget ``status: degraded`` → ROLLED_BACK printed and the
  OLD image ``docker run`` executed exactly once).
- O-05: disk watermark fail-fast (``_check_disk_watermark``) and post-
  success image retention pruning (``_prune_old_images``).

All remote behaviour is faked (``sd.remote`` patched) — no SSH, no docker.
"""

import io
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

from tools import server_deploy as sd


class TestHealthGateUnit(unittest.TestCase):
    """health_gate() polling judgement, isolated from the deploy sequence."""

    def _gate(self, responses):
        """Run health_gate against a scripted list of wget bodies."""
        calls = []

        def fake_remote(c, cmd, timeout=120):
            calls.append(cmd)
            body = responses[min(len(calls) - 1, len(responses) - 1)]
            return 0, body, ""

        buf = io.StringIO()
        with mock.patch.object(sd, "remote", fake_remote), \
                mock.patch.object(sd, "HEALTH_INTERVAL", 0), \
                mock.patch.object(sd.time, "sleep"), \
                redirect_stdout(buf):
            result = sd.health_gate(mock.MagicMock())
        return result, calls, buf.getvalue()

    def test_healthy_on_second_attempt_returns_true(self):
        # attempt 1 degraded (body must NOT count), attempt 2 healthy.
        result, calls, text = self._gate(
            ["status: degraded", "status: healthy"])
        self.assertTrue(result)
        self.assertEqual(len(calls), 2)
        self.assertIn("HEALTHY: status: healthy", text)

    def test_always_degraded_returns_false_after_all_attempts(self):
        result, calls, _ = self._gate(["status: degraded"])
        self.assertFalse(result)
        self.assertEqual(len(calls), sd.HEALTH_ATTEMPTS)

    def test_always_empty_body_returns_false(self):
        # connection failure prints an empty body + stderr excerpt — the
        # gate must stay negative, not latch on the error text.
        result, calls, _ = self._gate([""])
        self.assertFalse(result)
        self.assertEqual(len(calls), sd.HEALTH_ATTEMPTS)


class _FakeDeployRemote:
    """Shared fake for the full _run_deploy sequence (batch1 pattern).

    The wget body is scripted: the NEW image's health gate consumes
    HEALTH_ATTEMPTS probes of ``gate_body``; once exhausted (the rollback
    gate re-verifying the OLD image, which was healthy before the deploy)
    every further probe answers ``status: healthy``.
    """

    _FAKE_SHA = "f" * 64

    def __init__(self, run_rc=0, gate_body="status: healthy"):
        self.calls = []
        self.wget_calls = 0
        self.run_rc = run_rc
        self.gate_body = gate_body

    def __call__(self, c, cmd, timeout=120):
        self.calls.append(cmd)
        if cmd.startswith("docker inspect"):
            return 0, "vllm-dashboard:OLD\n", ""
        if cmd.startswith("df -P"):  # O-05 watermark probe
            return 0, "42%\n", ""
        if "sha256sum" in cmd:
            return 0, self._FAKE_SHA + "\n", ""
        if "docker images" in cmd:  # O-05 retention prune listing
            return 0, "", ""
        if ("docker build" in cmd or cmd.startswith("rm -rf")
                or "mkdir -p" in cmd):
            return 0, "built\n", ""
        if "docker stop" in cmd or "docker ps -a --filter" in cmd:
            return 0, "", ""
        if "docker run" in cmd:
            if "vllm-dashboard:NEW" in cmd:
                return self.run_rc, "run out", "run err"
            # the rollback run restarts the previous image
            return 0, "rolled-back-container-id", ""
        if "wget" in cmd:
            self.wget_calls += 1
            if self.wget_calls <= sd.HEALTH_ATTEMPTS:
                return 0, self.gate_body, ""
            return 0, "status: healthy", ""
        return 0, "", ""


def _run_deploy(fake, image="vllm-dashboard:NEW"):
    c = mock.MagicMock()
    c.open_sftp.return_value.stat.return_value.st_size = 290688
    buf = io.StringIO()
    with mock.patch.object(sd, "remote", fake), \
            mock.patch.object(sd, "build_tar"), \
            mock.patch.object(sd, "_sha256_file", return_value="f" * 64), \
            mock.patch.object(sd.os.path, "getsize", return_value=290688), \
            mock.patch.object(sd.time, "sleep"), \
            redirect_stdout(buf):
        sd._run_deploy(c, image)
    return buf.getvalue()


class TestUnhealthyNewImageRollsBack(unittest.TestCase):
    """T-01: run rc=0 but the health gate never goes healthy → the OLD
    image must be rolled back (this branch had zero coverage)."""

    def test_degraded_gate_rolls_back_previous_image(self):
        fake = _FakeDeployRemote(run_rc=0, gate_body="status: degraded")
        text = _run_deploy(fake)
        self.assertIn("HEALTH GATE FAILED", text)
        self.assertIn("ROLLED_BACK vllm-dashboard:OLD", text)
        # the NEW image ran once and failed its gate ...
        run_new = [c for c in fake.calls
                   if "docker run" in c and "vllm-dashboard:NEW" in c]
        self.assertEqual(len(run_new), 1)
        # ... and the rollback re-ran the OLD image EXACTLY once.
        run_old = [c for c in fake.calls
                   if "docker run" in c and "vllm-dashboard:OLD" in c]
        self.assertEqual(len(run_old), 1)
        # the gate really polled the NEW image HEALTH_ATTEMPTS times before
        # judging negative (not a short-circuit).
        self.assertGreaterEqual(fake.wget_calls, sd.HEALTH_ATTEMPTS)

    def test_healthy_gate_deploys_and_prunes(self):
        # control: healthy gate → DEPLOY_OK, no OLD-image run, and the
        # O-05 retention prune fires exactly once (success path only).
        fake = _FakeDeployRemote(run_rc=0, gate_body="status: healthy")
        text = _run_deploy(fake)
        self.assertIn("DEPLOY_OK vllm-dashboard:NEW", text)
        self.assertNotIn("ROLLED_BACK", text)
        run_old = [c for c in fake.calls
                   if "docker run" in c and "vllm-dashboard:OLD" in c]
        self.assertEqual(run_old, [])
        prune = [c for c in fake.calls if "docker rmi" in c]
        self.assertEqual(len(prune), 1)


class TestDiskWatermark(unittest.TestCase):
    """O-05: df watermark fail-fast before the build."""

    def _check(self, df_out, rc=0, min_free=15):
        calls = []

        def fake_remote(c, cmd, timeout=120):
            calls.append(cmd)
            if cmd.startswith("df -P"):
                return rc, df_out, ""
            return 0, "", ""

        buf = io.StringIO()
        with mock.patch.object(sd, "remote", fake_remote), \
                mock.patch.object(sd, "DEPLOY_MIN_FREE_PCT", min_free), \
                redirect_stdout(buf):
            sd._check_disk_watermark(mock.MagicMock())
        return calls, buf.getvalue()

    def test_low_free_space_fails_fast(self):
        buf = io.StringIO()
        with mock.patch.object(sd, "remote", lambda c, cmd, timeout=120: (0, "90%\n", "")), \
                mock.patch.object(sd, "DEPLOY_MIN_FREE_PCT", 15), \
                redirect_stdout(buf), mock.patch.object(sys, "exit") as ex:
            sd._check_disk_watermark(mock.MagicMock())
        self.assertEqual(ex.call_args.args[0], 1)
        self.assertIn("DISK_WATERMARK_FAILED", buf.getvalue())

    def test_enough_free_space_passes(self):
        calls, text = self._check("10%\n")
        self.assertEqual(len(calls), 1)
        self.assertIn("[OK] disk watermark", text)

    def test_unreadable_probe_warns_and_continues(self):
        # a probe that cannot be parsed must NOT block the deploy — the
        # guard is defense-in-depth, not a new single point of failure.
        calls, text = self._check("garbage\n")
        self.assertIn("WARNING: df watermark probe unreadable", text)
        self.assertEqual(len(calls), 1)

    def test_zero_disables_check(self):
        calls, _ = self._check("99%\n", min_free=0)
        self.assertEqual(calls, [])  # no remote probe at all

    def test_default_probe_path_is_root(self):
        # audit 2026-12-09 O-05 follow-up: the default must stay "/" —
        # zero behavior change vs the previous hardcoded probe.
        calls, text = self._check("10%\n")
        self.assertTrue(calls[0].startswith("df -P / "))
        self.assertIn(": / is 10% used", text)

    def test_custom_probe_path_is_used(self):
        # BUILD_DIR on a separate filesystem: DEPLOY_DISK_PROBE_PATH must
        # move BOTH the df probe and the log/error wording.
        calls = []

        def fake_remote(c, cmd, timeout=120):
            calls.append(cmd)
            if cmd.startswith("df -P"):
                return 0, "10%\n", ""
            return 0, "", ""

        buf = io.StringIO()
        with mock.patch.object(sd, "remote", fake_remote), \
                mock.patch.object(sd, "DISK_PROBE_PATH", "/var"), \
                mock.patch.object(sd, "DEPLOY_MIN_FREE_PCT", 15), \
                redirect_stdout(buf):
            sd._check_disk_watermark(mock.MagicMock())
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith("df -P /var "))
        self.assertIn("/var is 10% used", buf.getvalue())

    def test_custom_probe_path_low_watermark_reports_custom_path(self):
        buf = io.StringIO()
        with mock.patch.object(
                sd, "remote",
                lambda c, cmd, timeout=120: (0, "90%\n", "")), \
                mock.patch.object(sd, "DISK_PROBE_PATH", "/var"), \
                mock.patch.object(sd, "DEPLOY_MIN_FREE_PCT", 15), \
                redirect_stdout(buf), mock.patch.object(sys, "exit") as ex:
            sd._check_disk_watermark(mock.MagicMock())
        self.assertEqual(ex.call_args.args[0], 1)
        text = buf.getvalue()
        self.assertIn("DISK_WATERMARK_FAILED", text)
        self.assertIn("target /var is 90% used", text)


class TestDiskProbePathEnvValidation(unittest.TestCase):
    """Audit 2026-12-09 O-05 follow-up: DEPLOY_DISK_PROBE_PATH joins the
    D-39 import-strict validation — the value flows into a remote
    ``df -P <path>`` command, so a space / metacharacter / relative path
    must abort with the field name before any deploy work."""

    def _validate(self, value):
        buf = io.StringIO()
        with mock.patch.object(sd, "DISK_PROBE_PATH", value), \
                mock.patch.object(sys, "exit") as ex, \
                redirect_stdout(buf):
            sd._validate_env_inputs()
        return ex, buf.getvalue()

    def test_path_with_space_rejected(self):
        ex, text = self._validate("/bad path")
        self.assertEqual(ex.call_args.args[0], 1)
        self.assertIn("ENV_INVALID", text)
        self.assertIn("DEPLOY_DISK_PROBE_PATH", text)

    def test_shell_metachar_rejected(self):
        ex, _ = self._validate("/tmp;rm -rf /")
        self.assertEqual(ex.call_args.args[0], 1)

    def test_relative_path_rejected(self):
        ex, _ = self._validate("var/log")
        self.assertEqual(ex.call_args.args[0], 1)

    def test_root_default_accepted(self):
        ex, _ = self._validate("/")
        ex.assert_not_called()

    def test_custom_absolute_path_accepted(self):
        ex, _ = self._validate("/home/uforce/vllm-dashboard-build")
        ex.assert_not_called()


class TestImageRetention(unittest.TestCase):
    """O-05: keep the newest N tags after a successful deploy."""

    def _prune(self, keep=5, raises=False):
        calls = []

        def fake_remote(c, cmd, timeout=120):
            calls.append(cmd)
            if raises:
                raise RuntimeError("SSH connection lost")
            return 0, "", ""

        buf = io.StringIO()
        with mock.patch.object(sd, "remote", fake_remote), \
                mock.patch.object(sd, "DEPLOY_KEEP_IMAGES", keep), \
                redirect_stdout(buf):
            sd._prune_old_images(mock.MagicMock())
        return calls, buf.getvalue()

    def test_prunes_beyond_keep_window(self):
        calls, text = self._prune(keep=5)
        self.assertEqual(len(calls), 1)
        self.assertIn("docker images vllm-dashboard", calls[0])
        # keep newest 5 → drop from the 6th onwards
        self.assertIn("tail -n +6", calls[0])
        self.assertIn("docker rmi", calls[0])
        self.assertIn("[OK] image retention", text)

    def test_zero_disables_pruning(self):
        calls, _ = self._prune(keep=0)
        self.assertEqual(calls, [])

    def test_prune_failure_is_non_fatal(self):
        # pruning runs AFTER the deploy succeeded — an SSH break there must
        # only warn, never turn a successful deploy into a failure.
        _, text = self._prune(keep=5, raises=True)
        self.assertIn("WARNING: image pruning failed", text)


if __name__ == "__main__":
    unittest.main()
