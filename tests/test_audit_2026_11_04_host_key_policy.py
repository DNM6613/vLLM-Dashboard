"""Deploy-tool host-key policy (tools/server_deploy.py
_DeployHostKeyPolicy) — audit 2026-11-04 D-07, regression lock for the
paramiko 5.x policy API.

paramiko 5.x invokes a MissingHostKeyPolicy as
missing_host_key(client, hostkey_name, key) (paramiko/client.py L448,
verified on 5.1.0). The legacy 2.x callback check_host_key(hostname, key)
no longer exists — a policy defining only the legacy name is silently
inert (the base class accepts every unknown key), reopening exactly the
AutoAddPolicy-class hole D-07 closed (in-LAN MITM -> RCE on the deploy
target + full source tree over SFTP). These tests pin the paramiko 5
calling convention AND the strict/TOFU behavior:

* strict: an unknown key is REFUSED (never silently accepted);
* TOFU (explicit DEPLOY_SSH_TRUST_FIRST=1 only): the presented key is
  persisted to the shared known_hosts file and its SHA256 fingerprint is
  printed for out-of-band verification; a persistence failure raises
  instead of pretending the key was recorded.
"""
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace

import paramiko

from tools import server_deploy as sd

_KEY_CACHE = None


def _make_key():
    # A real PKey so HostKeys.add / asbytes (fingerprint) behave exactly
    # as on the wire. paramiko 5.1.0 has no Ed25519Key.generate;
    # RSAKey.generate is the supported factory (cryptography-backed).
    # Generated once and shared — the policy only reads the key
    # (asbytes / get_name / get_fingerprint), never mutates it.
    global _KEY_CACHE
    if _KEY_CACHE is None:
        _KEY_CACHE = paramiko.RSAKey.generate(2048)
    return _KEY_CACHE


class TestDeployHostKeyPolicy(unittest.TestCase):
    def test_strict_refuses_unknown_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            kh = os.path.join(tmp, "ssh_known_hosts")
            policy = sd._DeployHostKeyPolicy("strict", kh)
            # paramiko 5 calling convention (client.py L448):
            # missing_host_key(client, hostkey_name, key)
            with self.assertRaises(paramiko.SSHException) as cm:
                policy.missing_host_key(SimpleNamespace(), "10.0.0.1",
                                        _make_key())
            self.assertIn("10.0.0.1", str(cm.exception))
            self.assertFalse(os.path.exists(kh))

    def test_tofu_persists_key_and_prints_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            kh = os.path.join(tmp, "ssh_known_hosts")
            policy = sd._DeployHostKeyPolicy("tofu", kh)
            buf = StringIO()
            with redirect_stdout(buf):
                policy.missing_host_key(SimpleNamespace(), "10.0.0.2",
                                        _make_key())
            out = buf.getvalue()
            # persisted under the presented hostname, parseable by paramiko
            saved = paramiko.hostkeys.HostKeys()
            saved.load(kh)
            self.assertIn("10.0.0.2", saved)
            # fingerprint printed for out-of-band verification
            self.assertIn("SHA256:", out)
            self.assertIn("10.0.0.2", out)

    def test_tofu_persistence_failure_raises(self):
        # the "file" location sits inside a regular file -> makedirs fails,
        # and the policy must raise instead of pretending the key was
        # recorded (the next deploy would then treat it as verified).
        with tempfile.TemporaryDirectory() as tmp:
            blocker = os.path.join(tmp, "blocker")
            with open(blocker, "w", encoding="utf-8"):
                pass
            kh = os.path.join(blocker, "sub", "ssh_known_hosts")
            policy = sd._DeployHostKeyPolicy("tofu", kh)
            with self.assertRaises(paramiko.SSHException) as cm:
                policy.missing_host_key(SimpleNamespace(), "10.0.0.3",
                                        _make_key())
            self.assertIn("NOT persisted", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
