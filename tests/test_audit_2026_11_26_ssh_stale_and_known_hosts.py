"""Audit 2026-11-26 regression locks.

B-01: the pool's stale-eviction branch must not close a still-alive client
held by an in-flight command (refcount guard, mirroring _evict_oldest_idle).
S-01: a corrupted data/ssh_known_hosts must fail closed with an actionable
SSHException (not an opaque InvalidHostKey traceback), and TOFU host-key
persistence must be atomic (no truncated file on save).
"""

import time
from unittest import mock

import paramiko
import pytest

from backend.executor.remote import ssh as ssh_mod
from backend.executor.remote.ssh import SSHConnectionPool


class FakeTransport:
    def __init__(self, active=True):
        self._active = active

    def is_active(self):
        return self._active


class FakeClient:
    def __init__(self, active=True):
        self._transport = FakeTransport(active)
        self.closed = False

    def get_transport(self):
        return self._transport

    def close(self):
        self.closed = True

    def kill(self):
        self._transport._active = False


def _pool_with_fakes(max_idle_time=0.05):
    pool = SSHConnectionPool(max_idle_time=max_idle_time)

    def create(host, port, username, password="", key_path=""):
        return FakeClient()

    pool._create_client = create
    return pool


def test_stale_but_in_flight_client_is_not_closed():
    """B-01: holder A is mid-command on a client that just crossed the
    idle timeout; a second get must not close A's transport."""
    pool = _pool_with_fakes(max_idle_time=0.05)
    a = pool.get("h", 22, "u")
    time.sleep(0.1)  # entry is now stale (idle > max_idle_time)
    b = pool.get("h", 22, "u")
    assert b is not a
    assert a.closed is False, "in-flight transport must not be closed"
    # The superseded client is closed by its holder's release().
    pool.release(a, "h", 22, "u")
    assert a.closed is True
    pool.release(b, "h", 22, "u")


def test_stale_dead_client_is_still_closed():
    """B-01: a client that DIED while in flight cannot be saved — the
    legacy close behavior must be preserved."""
    pool = _pool_with_fakes(max_idle_time=0.05)
    a = pool.get("h", 22, "u")
    a.kill()
    time.sleep(0.1)
    b = pool.get("h", 22, "u")
    assert b is not a
    assert a.closed is True
    pool.release(a, "h", 22, "u")
    pool.release(b, "h", 22, "u")


def test_corrupted_known_hosts_fails_closed_with_actionable_error(tmp_path, monkeypatch):
    """S-01: a corrupted line in known_hosts (bad base64) used to escape as
    a raw paramiko.hostkeys.InvalidHostKey (not an SSHException) — now the
    caller gets an actionable SSHException naming the file."""
    kh = tmp_path / "known_hosts"
    kh.write_text("1.2.3.4 ssh-ed25519 AAAAnot-valid-base64!!\n")
    monkeypatch.setattr(ssh_mod, "_known_hosts_path", lambda: str(kh))
    monkeypatch.setattr(ssh_mod.settings, "SSH_STRICT_HOST_KEY", True)
    dummy_sock = mock.Mock()
    monkeypatch.setattr(ssh_mod.socket, "create_connection", lambda *a, **k: dummy_sock)
    with pytest.raises(paramiko.SSHException, match="corrupted"):
        ssh_mod.build_ssh_client("1.2.3.4", 22, "root", "pw")


def test_missing_known_hosts_file_still_loads(tmp_path, monkeypatch):
    """S-01: an absent known_hosts file is created empty by build_ssh_client
    (first-TOFU state) and must not be treated as corrupted."""
    kh = tmp_path / "does_not_exist_yet"
    monkeypatch.setattr(ssh_mod, "_known_hosts_path", lambda: str(kh))
    monkeypatch.setattr(ssh_mod.settings, "SSH_STRICT_HOST_KEY", True)
    dummy_sock = mock.Mock()
    monkeypatch.setattr(ssh_mod.socket, "create_connection", lambda *a, **k: dummy_sock)
    with mock.patch.object(paramiko.SSHClient, "connect") as connect:
        connect.return_value = None
        client = ssh_mod.build_ssh_client("1.2.3.4", 22, "root", "pw")
    assert kh.exists()
    assert client is not None


def test_host_key_persist_is_atomic_and_loadable(tmp_path, monkeypatch):
    """S-01: TOFU persistence writes via tmp + os.replace — the result must
    be a parseable known_hosts with no leftover tmp file."""
    kh = tmp_path / "known_hosts"
    monkeypatch.setattr(ssh_mod, "_known_hosts_path", lambda: str(kh))
    key = paramiko.RSAKey.generate(2048)
    host_keys = paramiko.HostKeys()
    host_keys.add("10.0.0.9", key.get_name(), key)
    ssh_mod._persist_host_keys_atomic(host_keys)
    assert kh.exists()
    loaded = paramiko.HostKeys()
    loaded.load(str(kh))
    stored = loaded.get("10.0.0.9")[key.get_name()]
    assert stored.get_base64() == key.get_base64()
    assert not list(tmp_path.glob("*.tmp*"))


def test_host_key_persist_failure_leaves_previous_file_intact(tmp_path, monkeypatch):
    """S-01: a save failure must not truncate the existing known_hosts
    (the pre-fix save() truncated first, so a mid-write crash corrupted it)."""
    kh = tmp_path / "known_hosts"
    kh.write_text("10.0.0.9 ssh-ed25519 AAAAexisting==\n")
    monkeypatch.setattr(ssh_mod, "_known_hosts_path", lambda: str(kh))

    def boom(path):
        raise OSError("disk full")

    with mock.patch.object(paramiko.HostKeys, "save", side_effect=boom):
        ssh_mod._persist_host_keys_atomic(paramiko.HostKeys())
    # Previous content intact, no tmp file leaked.
    assert kh.read_text() == "10.0.0.9 ssh-ed25519 AAAAexisting==\n"
    assert not list(tmp_path.glob("*.tmp*"))
