"""Credential persistence regression (audit 2026-11-04, D-01 P1: credential wipe chain).

Chain (10-15 audit P2-1, confirmed at the gate as D-01):
  decrypt failure / missing key -> _migrate_legacy_encrypted returns ""
  (backend/config/credentials.py:31-35 / :41-45) -> user saves any config field ->
  _save_config's encrypt loop skips empty values (backend/config/remote_client.py:162-165)
  -> the on-disk `enc:` ciphertext is overwritten with "" -> a recoverable state
  (re-mount the key volume and everything decrypts again) becomes permanent loss.
  `_fernet()` (credentials.py:59-62) compounds it: a missing key file triggers
  auto-generation of a NEW key, so old ciphertext can never decrypt again.

The round-trip test is a normal lock (MUST PASS today). The decrypt-failure
data-preservation test encodes the expected post-fix behavior (xfail strict: D-01).
"""
import json

from cryptography.fernet import Fernet

from backend.config import credentials as cred
from backend.config.remote_client import ConfigManager


def _encrypted(secret: str) -> tuple[bytes, str]:
    key = Fernet.generate_key()
    return key, "enc:" + Fernet(key).encrypt(secret.encode("utf-8")).decode("utf-8")


def _load(config_file: str) -> ConfigManager:
    mgr = ConfigManager()
    mgr.config_file = config_file
    mgr.config = mgr._load_config()
    return mgr


def test_credential_roundtrip_with_key_present(tmp_path, monkeypatch):
    """Control: key present -> load decrypts, save re-encrypts (never plaintext),
    reload decrypts again. MUST PASS today."""
    key, stored = _encrypted("ssh-pw-roundtrip")
    cfg = tmp_path / "server_config.json"
    key_file = tmp_path / ".secret_key"
    key_file.write_bytes(key)
    cfg.write_text(json.dumps({"host": "1.2.3.4", "ssh_password": stored}))
    monkeypatch.setattr(cred, "_get_legacy_secret_key_file", lambda: str(key_file))

    mgr = _load(str(cfg))
    assert mgr.config.ssh_password == "ssh-pw-roundtrip"

    # user changes an unrelated field and triggers a save
    mgr.update_config(mgr.config.model_copy(update={"ssh_port": 2222}))
    disk = json.loads(cfg.read_text())
    assert disk["ssh_password"] != "ssh-pw-roundtrip"  # never plaintext on disk
    assert disk["ssh_password"].startswith("enc:")     # still ciphertext
    assert disk["ssh_port"] == 2222

    # reload decrypts the re-encrypted value
    mgr2 = _load(str(cfg))
    assert mgr2.config.ssh_password == "ssh-pw-roundtrip"


def test_decrypt_failure_must_not_permanently_wipe_ciphertext(tmp_path, monkeypatch):
    """D-01 expected behavior (post-fix): key lost -> in-memory credential is
    unavailable, but a subsequent save must NOT destroy the on-disk ciphertext."""
    key, stored = _encrypted("ssh-pw-precious")
    cfg = tmp_path / "server_config.json"
    key_file = tmp_path / ".secret_key"
    key_file.write_bytes(key)
    cfg.write_text(json.dumps({"host": "1.2.3.4", "ssh_password": stored}))
    monkeypatch.setattr(cred, "_get_legacy_secret_key_file", lambda: str(key_file))

    # phase 1: key present — control, decrypt works
    mgr = _load(str(cfg))
    assert mgr.config.ssh_password == "ssh-pw-precious"

    # phase 2: the key disappears (volume not mounted / transient loss).
    # The on-disk ciphertext itself is still recoverable — the key file is
    # what's missing, not the data.
    key_file.unlink()
    mgr2 = _load(str(cfg))

    # phase 3: the user edits ANY field and triggers a save
    mgr2.update_config(mgr2.config)

    # expected (post-fix): the original ciphertext survives on disk; re-mounting
    # the key makes the credential readable again. Today the empty in-memory
    # value overwrites the ciphertext — permanent loss.
    disk = json.loads(cfg.read_text())
    assert disk["ssh_password"] == stored
