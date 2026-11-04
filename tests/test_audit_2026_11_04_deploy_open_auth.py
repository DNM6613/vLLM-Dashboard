"""tools/server_deploy.py open-auth confirmation delivery (audit
2026-11-04 D-34 follow-up).

The new image's backend/main.py refuses to start keyless unless
DEPLOY_ALLOW_OPEN_AUTH=1 is in the container env (settings.py, strict
"1"). The deploy tool used to only PRINT advice — the operator's explicit
confirmation had no delivery path into the container, so a keyless deploy
of the new image would fail the health gate and roll back. Now: when the
operator sets DEPLOY_ALLOW_OPEN_AUTH=1 locally at deploy time and no
DEPLOY_API_KEY is configured, the docker run command carries the
confirmation into the container env. With a key the flag is a no-op
(auth is enforced) and must not be passed.
"""
import os
import unittest
from unittest import mock

from tools import server_deploy as sd


class TestOpenAuthFlagDelivery(unittest.TestCase):
    def test_keyless_and_flag_set_carries_confirmation(self):
        with mock.patch.dict(os.environ,
                             {"DEPLOY_ALLOW_OPEN_AUTH": "1"}, clear=True):
            cmd = sd.run_container_cmd("vllm-dashboard:vtest", "")
        self.assertIn("-e DEPLOY_ALLOW_OPEN_AUTH=1 ", cmd)

    def test_keyless_and_flag_unset_omits_confirmation(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            cmd = sd.run_container_cmd("vllm-dashboard:vtest", "")
        self.assertNotIn("DEPLOY_ALLOW_OPEN_AUTH", cmd)

    def test_flag_set_but_key_configured_omits_confirmation(self):
        # key present -> the container enforces auth; the flag is a no-op
        # there and must not be passed (no double posture in inspect).
        with mock.patch.dict(os.environ,
                             {"DEPLOY_ALLOW_OPEN_AUTH": "1"}, clear=True), \
                mock.patch.object(sd, "API_KEY", "test-key-123"):
            cmd = sd.run_container_cmd(
                "vllm-dashboard:vtest",
                "--env-file /home/u/.vdb_deploy_api_key ")
        self.assertNotIn("DEPLOY_ALLOW_OPEN_AUTH", cmd)

    def test_flag_must_be_strict_one(self):
        # "0"/"true"/"yes"/padded are not a confirmation (same strict
        # semantics as settings.py) — none may be delivered.
        for bad in ("0", "true", "yes", " 1"):
            with mock.patch.dict(os.environ,
                                 {"DEPLOY_ALLOW_OPEN_AUTH": bad}, clear=True):
                cmd = sd.run_container_cmd("vllm-dashboard:vtest", "")
            self.assertNotIn("DEPLOY_ALLOW_OPEN_AUTH=1", cmd, bad)


if __name__ == "__main__":
    unittest.main()
