from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time

import paramiko

SERVER = os.environ.get("DEPLOY_TARGET", "")
USER = os.environ.get("DEPLOY_USER", "")
CONTAINER = os.environ.get("DEPLOY_CONTAINER", "vllm-dashboard")
API_PORT = os.environ.get("DEPLOY_API_PORT", "5174")
API = f"http://127.0.0.1:{API_PORT}"
DATA_VOL = os.environ.get(
    "DEPLOY_DATA_VOL", f"/home/{USER}/vllm-dashboard/data:/app/data")
BUILD_DIR = os.environ.get("DEPLOY_BUILD_DIR", f"/home/{USER}/vllm-dashboard-build")
# Audit 2026-12-09 O-05 follow-up: filesystem the disk watermark probes.
# ``df -P /`` used to be hardcoded — correct while BUILD_DIR and / share
# one filesystem, but wrong (measurements mean nothing) when the target's
# build dir lives on a separate mount. Override with the mount point that
# docker build actually writes to.
DISK_PROBE_PATH = os.environ.get("DEPLOY_DISK_PROBE_PATH", "/")
TAR_LOCAL = "_server_deploy.tar"
TAR_REMOTE = os.environ.get("DEPLOY_TAR_REMOTE", f"/home/{USER}/_server_deploy.tar")
API_KEY = os.environ.get("DEPLOY_API_KEY", "")
# Audit 2026-10-23 C-2: the API key lives on the server as a 0600 file
# (``VLLM_DASHBOARD_API_KEY=<key>``) that docker reads via --env-file and
# the health probes read via $(sed ...) — the key itself never appears
# in a remote command line or the container's env.
KEY_FILE = os.environ.get("DEPLOY_KEY_FILE", f"/home/{USER}/.vdb_deploy_api_key")


def _validate_env_inputs() -> None:
    """Audit 2026-11-04 D-39: fail-fast strict validation of every env
    input at module load. Before this, a value with a space / quote / `;`
    flowed straight into an unquoted remote docker/shell command string
    (self-injection surface), and a one-line typo built a garbled remote
    command with confusing failures. The threat boundary is the local
    operator's env (not externally reachable) — this is defense-in-depth,
    but invalid input must abort with the field name, not proceed.
    """
    errors = []

    def check(name: str, value: str, pattern: str,
              extra=None) -> None:
        if value and (
                not re.fullmatch(pattern, value)
                or (extra is not None and not extra(value))):
            errors.append(name)

    check("DEPLOY_TARGET", SERVER, r"[A-Za-z0-9.\-]+")
    check("DEPLOY_USER", USER, r"[A-Za-z0-9._\-]+")
    check("DEPLOY_CONTAINER", CONTAINER, r"[A-Za-z0-9][A-Za-z0-9.\-]*")
    check("DEPLOY_API_PORT", API_PORT, r"[0-9]+",
          lambda v: 1 <= int(v) <= 65535)
    # Absolute target-host paths, no spaces / shell metacharacters.
    # DATA_VOL additionally carries the host:container mount separator.
    check("DEPLOY_DATA_VOL", DATA_VOL, r"/[\w./:\-]+")
    check("DEPLOY_BUILD_DIR", BUILD_DIR, r"/[\w./\-]+")
    # Audit 2026-12-09 O-05 follow-up: the probe path flows into a remote
    # ``df -P <path>`` command — same injection/typo boundary as the other
    # path vars. The ``*`` (vs ``+`` elsewhere) additionally accepts the
    # bare ``/`` default.
    check("DEPLOY_DISK_PROBE_PATH", DISK_PROBE_PATH, r"/[\w./\-]*")
    check("DEPLOY_TAR_REMOTE", TAR_REMOTE, r"/[\w./\-]+")
    check("DEPLOY_KEY_FILE", KEY_FILE, r"/[\w./\-]+")
    # The key lands in a 0600 env-file AND is resolved into a remote
    # wget --header command — whitespace / quotes / $( ) would break or
    # inject. Restrict to URL-safe token chars (+ dot / tilde / plus).
    check("DEPLOY_API_KEY", API_KEY, r"[A-Za-z0-9._~+\-]+")
    # D-34 open-auth confirmation: strict "1" only (same semantics as
    # settings.py) — any other value is a typo, not a confirmation, and
    # would be silently dropped by the backend anyway.
    check("DEPLOY_ALLOW_OPEN_AUTH",
          os.environ.get("DEPLOY_ALLOW_OPEN_AUTH", ""), r"(1)?")
    check("DEPLOY_HEALTH_ATTEMPTS",
          os.environ.get("DEPLOY_HEALTH_ATTEMPTS", "6"), r"[0-9]+")
    check("DEPLOY_HEALTH_INTERVAL",
          os.environ.get("DEPLOY_HEALTH_INTERVAL", "5"), r"[0-9]+")
    # Audit 2026-11-26 O-05: image retention + disk watermark knobs.
    check("DEPLOY_KEEP_IMAGES",
          os.environ.get("DEPLOY_KEEP_IMAGES", "5"), r"[0-9]+")
    check("DEPLOY_MIN_FREE_PCT",
          os.environ.get("DEPLOY_MIN_FREE_PCT", "15"), r"[0-9]+",
          lambda v: int(v) <= 95)
    if errors:
        print("ENV_INVALID — refusing to deploy (audit 2026-11-04 D-39):")
        for name in errors:
            print(f"  {name}={os.environ.get(name, '')!r} fails the format "
                  "check (no whitespace or shell metacharacters; "
                  "DEPLOY_API_PORT must be 1-65535)")
        sys.exit(1)


_validate_env_inputs()


def _key_header_arg() -> str:
    """The wget --header argument that resolves the API key FROM the 0600
    key file on the server (audit 2026-10-23 C-2). The command string is
    ps-visible for the whole probe window — only the (unexpanded) file
    reference may travel over SSH."""
    if not API_KEY:
        return ""
    return (f"--header=\"X-API-Key: "
            f"$(sed -n 's/^VLLM_DASHBOARD_API_KEY=//p' {KEY_FILE})\" ")

def _write_key_file(c: paramiko.SSHClient) -> None:
    """Overwrite the 0600 API-key file on the server (audit 2026-10-23
    C-2). The key travels the SFTP channel, never a command line, and the
    file is readable by the login user only. Idempotent — called from
    deploy, probe and verify so the probes always find a fresh key."""
    if not API_KEY:
        return
    sftp = c.open_sftp()
    try:
        with sftp.open(KEY_FILE, "w") as f:
            f.write(f"VLLM_DASHBOARD_API_KEY={API_KEY}\n")
        sftp.chmod(KEY_FILE, 0o600)
    finally:
        sftp.close()

def health_wget() -> str:
    # /health is behind the API-key gate when the container runs with a
    # key — the key itself is resolved on the server from the 0600 key
    # file (audit 2026-10-23 C-2), never inlined into the command.
    return f"wget -qO- {_key_header_arg()}{API}/health"

def _api_get_cmd(path: str) -> str:
    # Audit 2026-10-23 E-7: the report-only probes [5/7][6/7] must carry
    # the same key header as the health probes — with a key configured an
    # unauthenticated wget gets 401 and prints an empty body that looks
    # like "the API is down" during a manual verify.
    return f"wget -qO- {_key_header_arg()}{API}{path} 2>/dev/null | head -c 400"

# Audit 2026-10-23 E-8: process-level deploy mutex, held for the whole
# run. Two concurrent runs share the build dir / tar name / container,
# and a same-second tag let one run's rollback clobber the other's image;
# the lock makes the second process fail fast instead of corrupting
# state. The tag embeds the wall clock (v{git-short-hash}-YYYYMMDD-HHMMSS,
# audit 2026-11-04 D-06) so same-second tags stay distinct — the lock
# already excludes the race a PID suffix would only paper over.
_deploy_lock_fh = None

def _acquire_deploy_lock() -> None:
    global _deploy_lock_fh
    lock_path = os.path.join(REPO_ROOT, ".deploy.lock")
    # The handle is held for the whole process run (global
    # _deploy_lock_fh); a `with` would release the mutex on return.
    fh = open(lock_path, "w")  # noqa: SIM115
    try:
        import msvcrt
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except ImportError:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        print("ERROR: 另一个部署进程正在运行（.deploy.lock 被占用）——退出")
        sys.exit(1)
    _deploy_lock_fh = fh

SHIP_FILES = ["Dockerfile", ".dockerignore", "requirements-lock.txt"]
SHIP_DIRS = ["backend", "frontend"]
SKIP_DIRS = {
    "node_modules", "dist", "__pycache__", ".git", ".vscode", ".idea",
    "venv", "data", ".qwen", ".ruff_cache", ".pytest_cache",
}

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def local_version() -> str:
    path = os.path.join(REPO_ROOT, "backend", "__init__.py")
    with open(path, encoding="utf-8") as f:
        m = re.search(r'__version__\s*=\s*"([^"]+)"', f.read())
    return m.group(1) if m else "?"

def _known_hosts_path() -> str:
    # The SAME file the backend executor verifies against
    # (backend/executor/remote/ssh.py, data/ssh_known_hosts) — one
    # TOFU'd fleet, not two. This script is standalone and does not
    # import backend (audit 2026-11-04 D-07).
    return os.path.join(REPO_ROOT, "data", "ssh_known_hosts")


def _host_key_fingerprint(key) -> str:
    """``SHA256:<base64>`` fingerprint of a paramiko PKey — the same
    format ``ssh-keygen -lf`` prints, so an operator can compare it
    out-of-band (audit 2026-11-04 D-07 TOFU)."""
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii")


class _DeployHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """Missing-host-key policy for the deploy channel — audit 2026-11-04
    D-07 replaces AutoAddPolicy (the first connect accepted ANY host key
    and wrote it nowhere: an in-LAN MITM got RCE on the target + the
    full source tree over SFTP).

    strict: the key must already be in the shared known_hosts file.
           A CHANGED key raises BadHostKeyException inside paramiko
           before this method runs; this method is reached only for
           UNKNOWN keys and always refuses.
    tofu:  first deploy — persist the presented key to the shared file
           and print its fingerprint for manual out-of-band
           verification. Only installed when the operator explicitly
           set DEPLOY_SSH_TRUST_FIRST=1."""

    def __init__(self, mode: str, kh_path: str) -> None:
        self._mode = mode
        self._kh_path = kh_path

    # paramiko 5.x invokes the policy as missing_host_key(client,
    # hostkey_name, key) (paramiko/client.py L448, verified on 5.1.0) —
    # the legacy 2.x check_host_key(hostname, key) callback is GONE; a
    # policy defining only the legacy name is silently inert (the base
    # class accepts every unknown key), which is exactly the D-07 hole
    # this policy exists to close.
    def missing_host_key(self, client, hostname, key) -> None:
        fp = _host_key_fingerprint(key)
        if self._mode == "strict":
            raise paramiko.SSHException(
                f"Unknown host key for {hostname}: {fp} — refusing to connect. "
                "Possible MITM, or the target was re-imaged (new sshd host key). "
                f"Verify the fingerprint out-of-band, then update {self._kh_path} "
                "(SSH known_hosts format) and retry.")
        # tofu
        try:
            os.makedirs(os.path.dirname(self._kh_path), exist_ok=True)
            hk = paramiko.hostkeys.HostKeys()
            # paramiko >= 5 signature: add(hostname, keytype, key) — same
            # call shape the backend executor uses (ssh.py missing_host_key).
            hk.add(hostname, key.get_name(), key)
            hk.save(self._kh_path)
            with contextlib.suppress(OSError):
                os.chmod(self._kh_path, 0o600)  # best effort (Windows)
        except OSError as e:
            raise paramiko.SSHException(
                f"TOFU: host key of {hostname} accepted but NOT persisted to "
                f"{self._kh_path} ({e}) — the next deploy will treat this as "
                "first contact again")
        print(f"  WARNING: first contact — host key of {hostname} ACCEPTED (TOFU, DEPLOY_SSH_TRUST_FIRST=1)")
        print(f"  WARNING: {fp}")
        print(f"  WARNING: persisted to {self._kh_path} — verify this fingerprint out-of-band NOW")


def connect(password: str) -> paramiko.SSHClient:
    # Audit 2026-11-04 D-07: strict host-key verification on the
    # highest-privilege channel in the system (was AutoAddPolicy).
    #   known_hosts present + non-empty -> strict (RejectPolicy): the
    #   key must already be known; unknown/changed keys abort.
    #   known_hosts missing/empty (first deploy) -> TOFU: the presented
    #   key is accepted + persisted ONLY when DEPLOY_SSH_TRUST_FIRST=1,
    #   with its fingerprint printed for manual verification.
    # Password auth is unchanged (key auth is a mid-term item, F-OPS-04).
    kh_path = _known_hosts_path()
    have_keys = os.path.isfile(kh_path) and os.path.getsize(kh_path) > 0
    c = paramiko.SSHClient()
    if have_keys:
        try:
            c.load_host_keys(kh_path)
        # paramiko 5.x: InvalidHostKey is a plain Exception (NOT an
        # SSHException subclass) — a corrupt file must fail closed, not
        # leak out of connect().
        except (paramiko.SSHException, paramiko.hostkeys.InvalidHostKey) as e:
            print(f"ERROR: cannot parse {kh_path}: {e} — refusing to deploy with a corrupt known_hosts file.")
            sys.exit(1)
        c.set_missing_host_key_policy(_DeployHostKeyPolicy("strict", kh_path))
    elif os.environ.get("DEPLOY_SSH_TRUST_FIRST") == "1":
        c.set_missing_host_key_policy(_DeployHostKeyPolicy("tofu", kh_path))
        print(f"  WARNING: {kh_path} is missing/empty (first deploy) — TOFU mode (DEPLOY_SSH_TRUST_FIRST=1):")
        print(f"  WARNING: the host key presented by {SERVER} will be accepted and persisted. Verify the printed")
        print("  WARNING: fingerprint out-of-band (e.g. on the console of the target) immediately.")
    else:
        print("ERROR: first contact with the deploy target — refusing to accept the host key silently (audit 2026-11-04 D-07).")
        print(f"  known_hosts file: {kh_path} (missing or empty)")
        print("  Options:")
        print("   1) obtain the real host-key fingerprint out-of-band (target console / known-good copy),")
        print(f"      add the verified line to {kh_path} (SSH known_hosts format), then rerun; or")
        print("   2) set DEPLOY_SSH_TRUST_FIRST=1 for this run to accept + persist the presented key (TOFU).")
        sys.exit(1)
    try:
        c.connect(SERVER, username=USER, password=password, timeout=15)
    except paramiko.BadHostKeyException as e:
        print(f"HOST_KEY_CHANGED: {SERVER} presented a host key that differs from {kh_path}:")
        print(f"  {e}")
        print("  Possible MITM, or the target was re-imaged (e.g. .9 reinstall). Verify the new key out-of-band")
        print(f"  BEFORE updating {kh_path} — never trust a changed key silently.")
        sys.exit(1)
    except paramiko.SSHException as e:
        print(f"CONNECT_FAILED: {e}")
        sys.exit(1)
    return c

def remote(c: paramiko.SSHClient, cmd: str, timeout: int = 120) -> tuple[int, str, str]:
    _, out, err = c.exec_command(cmd, timeout=timeout)
    rc = out.channel.recv_exit_status()
    return rc, out.read().decode("utf-8", "replace"), err.read().decode("utf-8", "replace")

def remote_with_rc(c: paramiko.SSHClient, cmd: str, timeout: int = 900) -> tuple[int, str, str]:
    rc, o, e = remote(c, cmd, timeout=timeout)
    if e.strip():
        print("[stderr]", e.strip()[-1500:])
    return rc, o, e

def _tracked_files() -> list[str] | None:
    """Tracked files under SHIP_FILES + SHIP_DIRS (git ls-files, i.e. the
    working-tree content including uncommitted edits). Audit 2026-10-22
    INF-6 — the filesystem walk used to ship untracked junk (build output,
    caches, editor files) into the tar. ``git archive HEAD`` is NOT used
    because the release flow deploys BEFORE committing, so archiving HEAD
    would drop the very changes being deployed. Returns None when git is
    unavailable (the caller falls back to the walk)."""
    git = shutil.which("git")
    if not git:
        return None
    try:
        r = subprocess.run([git, "ls-files", "-z", "--",
                            *(SHIP_FILES + SHIP_DIRS)],
                           capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return [p for p in r.stdout.decode("utf-8", "replace").split("\0") if p]


def _untracked_ship_files() -> list[str]:
    """Untracked (but not git-ignored) files under SHIP_FILES + SHIP_DIRS.
    Audit 2026-10-23 E-2: build_tar ships ONLY tracked files, so a NEW
    source file that was never ``git add``ed is silently missing from the
    image (incident 2026-10-23: a fresh backend module was absent and the
    container crashed at startup). Returns [] when git is unavailable."""
    git = shutil.which("git")
    if not git:
        return []
    try:
        r = subprocess.run([git, "ls-files", "--others", "--exclude-standard",
                            "-z", "--", *(SHIP_FILES + SHIP_DIRS)],
                           capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    return [p for p in r.stdout.decode("utf-8", "replace").split("\0") if p]


def _git_short_head() -> str | None:
    """Short ``git rev-parse --short HEAD`` of REPO_ROOT, or None when the
    tree is not a git checkout / git is unavailable. Audit 2026-11-04
    D-06: the image tag must carry the git ref so a production image is
    reproducible from the repo (a pure wall-clock tag was not)."""
    if not os.path.isdir(os.path.join(REPO_ROOT, ".git")):
        return None
    git = shutil.which("git")
    if not git:
        return None
    try:
        r = subprocess.run([git, "rev-parse", "--short", "HEAD"],
                           cwd=REPO_ROOT, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    out = r.stdout.decode("utf-8", "replace").strip()
    return out or None


def _uncommitted_ship_changes(git: str) -> list[str] | None:
    """``git status --porcelain`` lines under the paths build_tar ships
    (SHIP_FILES + SHIP_DIRS). Audit 2026-11-04 D-06: the tar ships
    WORKTREE content, so any uncommitted change under those paths makes
    the deployed image differ from what a subsequent ``git push`` would
    publish. Returns [] for a clean worktree, None when git itself
    failed (the caller must refuse the push rather than guess)."""
    try:
        r = subprocess.run([git, "status", "--porcelain", "--",
                            *(SHIP_FILES + SHIP_DIRS)],
                           cwd=REPO_ROOT, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return [ln for ln in r.stdout.decode("utf-8", "replace").splitlines()
            if ln.strip()]


# Audit 2026-11-04 D-16: the 300-line file-size gate (facade + re-export
# splits keep every backend module splittable). Pure-Python equivalent of
#   find backend -name '*.py' | xargs wc -l | awk '$1>300{exit 1}'
# (the awk one-liner is not portable to Windows).
LINE_GATE_MAX = 300


def check_line_gate() -> None:
    """Refuse to ship/push any backend file longer than LINE_GATE_MAX lines.

    LOCAL preflight (no SSH involved): the gate blocks the deploy before
    the tar is even built and the push before the repo is published, so an
    over-limit file can never land in an image or the remote branch."""
    offenders = []
    for root, _dirs, files in os.walk(os.path.join(REPO_ROOT, "backend")):
        for name in files:
            if not name.endswith(".py"):
                continue
            try:
                with open(os.path.join(root, name),
                          encoding="utf-8", errors="replace") as f:
                    n = sum(1 for _ in f)
            except OSError:
                continue
            if n > LINE_GATE_MAX:
                offenders.append((os.path.relpath(os.path.join(root, name), REPO_ROOT), n))
    if offenders:
        for path, n in sorted(offenders):
            print(f"      [FAIL] {path} is {n} lines (limit {LINE_GATE_MAX})")
        print("LINE_GATE_FAILED — split the offenders (facade + re-export) and retry")
        sys.exit(1)
    print(f"      [OK] line gate: every backend .py file <= {LINE_GATE_MAX} lines")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_tar(path: str) -> None:
    tracked = _tracked_files()
    if tracked is not None:
        # Audit 2026-10-23 E-2: new files never reach the image unless they
        # are tracked — surface them loudly instead of silently dropping
        # them (the release flow deploys before committing, so this is
        # expected to happen and must not block the deploy).
        untracked = _untracked_ship_files()
        for p in untracked:
            print(f"      WARNING: untracked file NOT shipped: {p}")
        if untracked:
            print("      -> git add the new files first or they will be "
                  "missing from the image")
    with tarfile.open(path, "w:gz") as tf:
        if tracked is not None:
            # Ship exactly the tracked files (worktree content) — the
            # Dockerfile / .dockerignore / requirements-lock.txt plus the
            # backend/ + frontend/ trees, with none of the untracked junk.
            for f in tracked:
                if os.path.isfile(f):
                    tf.add(f)
            return
        # Fallback (no git available): the original filesystem walk.
        for f in SHIP_FILES:
            if os.path.isfile(f):
                tf.add(f)
        for d in SHIP_DIRS:
            for root, dirs, files in os.walk(d):
                dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
                for name in files:
                    full = os.path.join(root, name)
                    tf.add(full, arcname=full)

def probe(c: paramiko.SSHClient) -> None:
    # Audit 2026-10-23 C-2: the health line resolves the key from the 0600
    # file — land a fresh one first (idempotent SFTP overwrite).
    _write_key_file(c)
    fmt = "'{{.Names}} | {{.Image}} | {{.Status}}'"
    _, o, e = remote(
        c,
        "docker images vllm-dashboard 2>/dev/null | head -5; echo ---; "
        + f"docker ps -a --format {fmt} | grep {CONTAINER}; echo ---; "
        + f"{health_wget()} 2>&1 | head -c 300",
    )
    print(o, e)

def run_container_cmd(image: str, api_key_arg: str) -> str:
    # Single source for the docker run args so the INF-2 rollback reruns
    # the previous image with the EXACT same parameters.
    # HF/pip mirrors are explicit opt-ins here (settings.py defaults are now
    # empty = official sources). The intranet dev host needs the mirrors.
    # Audit 2026-10-23 E-4: cap the container log (it was unbounded — the
    # rollback path reruns this same command, so it is covered too).
    # Audit 2026-11-04 D-34 (follow-up): the new image's main() refuses to
    # start keyless unless DEPLOY_ALLOW_OPEN_AUTH=1 is in the container
    # env. The tool used to only PRINT advice — the operator's explicit
    # confirmation had no delivery path into the container. Now it is
    # carried when set locally at deploy time and no key is configured.
    # With a key the flag is a no-op (auth is enforced) and must not be
    # passed — no confusing double posture in docker inspect.
    open_auth_arg = (
        "-e DEPLOY_ALLOW_OPEN_AUTH=1 "
        if not API_KEY
        and os.environ.get("DEPLOY_ALLOW_OPEN_AUTH") == "1" else ""
    )
    return (
        f"docker run -d --name {CONTAINER} --network host --restart always "
        f"--log-opt max-size=50m --log-opt max-file=5 "
        f"-v {DATA_VOL} {api_key_arg}{open_auth_arg}"
        f"-e API_HOST=0.0.0.0 -e API_PORT={API_PORT} "
        f"-e STATIC_DIR=/app/static "
        f"-e HF_ENDPOINT=https://hf-mirror.com "
        f"-e PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ {image}"
    )

# Audit 2026-10-22 INF-11: the health-gate window is configurable via env —
# a large image on a slow disk can take longer than the fixed 6 x 5s to
# report healthy. Defaults preserve the original 6 x 5s behavior.
HEALTH_ATTEMPTS = int(os.environ.get("DEPLOY_HEALTH_ATTEMPTS", "6"))
HEALTH_INTERVAL = int(os.environ.get("DEPLOY_HEALTH_INTERVAL", "5"))

# Audit 2026-11-26 O-05: unique-per-deploy tags (v{git}-{timestamp}) used to
# accumulate forever on the target (hundreds of MB each) — a full disk
# during "rollback = stop+rm old container first" takes the panel down and
# makes manual recovery need disk space first. Two guards: after a
# SUCCESSFUL deploy keep only the newest DEPLOY_KEEP_IMAGES tags (0 disables
# pruning), and refuse to start a deploy when the target disk (probe path:
# DEPLOY_DISK_PROBE_PATH, default "/") has less than DEPLOY_MIN_FREE_PCT
# free (fail-fast BEFORE tar/build, never mid-failure).
DEPLOY_KEEP_IMAGES = int(os.environ.get("DEPLOY_KEEP_IMAGES", "5"))
DEPLOY_MIN_FREE_PCT = int(os.environ.get("DEPLOY_MIN_FREE_PCT", "15"))


def health_gate(c: paramiko.SSHClient) -> bool:
    """Poll /health up to HEALTH_ATTEMPTS x HEALTH_INTERVAL s."""
    for i in range(HEALTH_ATTEMPTS):
        time.sleep(HEALTH_INTERVAL)
        _, o, e = remote(c, f"{health_wget()} 2>&1")
        body = (o or "").strip()
        if "healthy" in body:
            print(f"      HEALTHY: {body[:300]}")
            return True
        print(f"      attempt {i + 1}: {body[:160] or e.strip()[:160]}")
    return False


def _stop_and_remove(c: paramiko.SSHClient) -> None:
    """Stop + remove the running container, then VERIFY it is gone (audit
    2026-10-22 INF-11). The old ``2>/dev/null; true`` swallowed every
    failure — a container stuck in "removing" (busy / OOM-killing) would then
    leave a name conflict that the next ``docker run`` trips on. Now a
    non-empty ``docker ps -a`` result raises so the deploy stops instead of
    silently misbehaving."""
    remote(c, f"docker stop {CONTAINER} 2>/dev/null; "
              f"docker rm {CONTAINER} 2>/dev/null; true", timeout=120)
    fmt = "'{{.Names}}'"
    _, o, _ = remote(c, f"docker ps -a --filter 'name=^{CONTAINER}$' "
                        f"--format {fmt}")
    if o.strip():
        raise RuntimeError(
            f"container {CONTAINER} is still present after stop/rm "
            f"({o.strip()!r}) — aborting to avoid a name conflict on docker run")

def _roll_back(c: paramiko.SSHClient, old_image: str, api_key_arg: str) -> None:
    """Restart the previous image after the old container is already gone
    (audit 2026-10-22 INF-2 health-gate failure; 2026-10-23 E-1 run
    failure / SSH break): the only way back is the previous image with the
    exact same run parameters, re-verified by the health gate. The stop/rm
    first clears a half-started new container so its name cannot conflict.
    Every terminal path exits the script; on ROLLED_BACK the caller
    returns (production is back — this deployment is not)."""
    print(f"      rolling back to {old_image} ...")
    _stop_and_remove(c)
    rc, _, _ = remote(c, run_container_cmd(old_image, api_key_arg), timeout=90)
    if rc != 0:
        print(f"ROLLBACK RUN FAILED (rc={rc}) — start the previous image manually:")
        print(f"  {run_container_cmd(old_image, api_key_arg)}")
        sys.exit(1)
    print(f"      rollback health gate (up to {HEALTH_ATTEMPTS} x {HEALTH_INTERVAL}s) ...")
    if health_gate(c):
        print(f"ROLLED_BACK {old_image}")
        return
    print("ROLLBACK_FAILED — both new and previous image unhealthy")
    sys.exit(1)

def _check_disk_watermark(c: paramiko.SSHClient) -> None:
    """Audit 2026-11-26 O-05: fail-fast disk watermark check BEFORE the tar
    is built/uploaded/built-remotely. A target that is already near-full
    would otherwise die mid-build (or worse — full disk × the rollback
    stop+rm sequence = panel down AND no room to recover manually).
    Unreadable probe = warn-and-continue (this guard must not itself be a
    single point of deploy failure); a MEASURED low watermark is fatal."""
    if DEPLOY_MIN_FREE_PCT <= 0:
        return  # 0 = watermark check disabled (explicit opt-out)
    # Audit 2026-12-09 O-05 follow-up: probe the configurable path
    # (DEPLOY_DISK_PROBE_PATH, default "/") instead of a hardcoded "/" —
    # a separate build-dir filesystem must be measured where the build
    # actually lands.
    rc, o, _ = remote(c, f"df -P {DISK_PROBE_PATH} | awk 'NR==2{{print $5}}'",
                      timeout=30)
    used = (o or "").strip().rstrip("%")
    if rc != 0 or not used.isdigit():
        print(f"      WARNING: df watermark probe unreadable (rc={rc}, "
              f"out={o.strip()[:80]!r}) — proceeding without the check "
              "(audit 2026-11-26 O-05)")
        return
    max_used = 100 - DEPLOY_MIN_FREE_PCT
    if int(used) >= max_used:
        print(f"DISK_WATERMARK_FAILED — target {DISK_PROBE_PATH} is {used}% used "
              f"(refusing to deploy with < {DEPLOY_MIN_FREE_PCT}% free; "
              "audit 2026-11-26 O-05). Free space on the target first "
              f"(e.g. prune old images: DEPLOY_KEEP_IMAGES, or "
              "`docker image prune -a`), then rerun.")
        sys.exit(1)
    print(f"      [OK] disk watermark: {DISK_PROBE_PATH} is {used}% used "
          f"(< {max_used}% required)")

def _prune_old_images(c: paramiko.SSHClient) -> None:
    """Audit 2026-11-26 O-05: after a SUCCESSFUL deploy keep only the newest
    DEPLOY_KEEP_IMAGES ``vllm-dashboard`` tags (default 5, env-overridable;
    0 disables). Ordering is by ``docker images`` CreatedAt (tags are
    chronological by construction, but CreatedAt is the robust key across
    git/legacy tag formats). Best-effort by design: pruning must never fail
    a deploy that already succeeded — the current tag is the newest and
    always inside the keep window, and the rollback target (the previous
    image) sits right behind it."""
    if DEPLOY_KEEP_IMAGES <= 0:
        return
    cmd = (f"docker images {CONTAINER} --format '{{{{.CreatedAt}}}}\\t{{{{.ID}}}}' "
           f"| sort -r | tail -n +{DEPLOY_KEEP_IMAGES + 1} "
           "| cut -f2 | sort -u | xargs -r docker rmi 2>/dev/null; true")
    try:
        remote(c, cmd, timeout=120)
        print(f"      [OK] image retention: keeping newest "
              f"{DEPLOY_KEEP_IMAGES} {CONTAINER} tags")
    except Exception as e:
        print(f"      WARNING: image pruning failed (non-fatal): {e}")

def deploy(c: paramiko.SSHClient) -> None:
    # Audit 2026-11-04 D-16: the 300-line file-size gate is a local
    # preflight — an over-limit backend file must not even be shipped.
    check_line_gate()
    # Audit 2026-11-04 D-06: tag = v{git-short-hash}-{wall clock}. The
    # git ref makes the deployed content reproducible from the repo; the
    # wall clock stays as a secondary label so two deploys of the SAME
    # commit still yield distinct image names (the rollback path relies
    # on the previous tag pointing at a truly previous image — see E-8
    # above). Non-git checkouts keep the legacy pure wall-clock tag.
    short = _git_short_head()
    if short:
        tag = f"v{short}-{time.strftime('%Y%m%d-%H%M%S')}"
    else:
        tag = time.strftime("v%Y%m%d-%H%M%S")
        print("      [WARN] not a git checkout (or git unavailable) — image tag carries no git ref; this deploy is NOT reproducible from the repo")
    image = f"vllm-dashboard:{tag}"
    try:
        _run_deploy(c, image)
    finally:
        # Audit 2026-10-22 INF-10: remove the local tarball (it holds the
        # full source tree and leaked on every deploy) and the remote
        # upload/build artifacts on EVERY terminal path — success or
        # failure. The built docker image is intentionally kept (forensics
        # / rollback source).
        try:
            if os.path.exists(TAR_LOCAL):
                os.remove(TAR_LOCAL)
        except OSError as e:
            print(f"      WARNING: could not remove local {TAR_LOCAL}: {e}")
        try:
            remote(c, f"rm -rf {TAR_REMOTE} {BUILD_DIR}", timeout=60)
            # Audit 2026-11-04 D-38: the 0600 API-key file used to persist
            # on the target FOREVER (re-written on every probe/deploy, never
            # deleted) — a standing plaintext credential readable by any
            # local escalation. Safe to delete at every terminal path: the
            # running container captured the key at docker run (--env-file
            # is read once at start); the next probe/verify re-lands it.
            remote(c, f"rm -f {KEY_FILE}", timeout=30)
        except Exception as e:
            print(f"      WARNING: could not clean remote artifacts: {e}")


def _run_deploy(c: paramiko.SSHClient, image: str) -> None:
    # Audit 2026-11-26 O-05: disk watermark first — refuse to start before
    # any local work when the target cannot hold the build.
    _check_disk_watermark(c)
    print(f"[1/5] Building local tar {TAR_LOCAL} ...")
    build_tar(TAR_LOCAL)
    print(f"      tar size = {os.path.getsize(TAR_LOCAL) // 1024} KB")

    print("[2/5] SFTP upload ...")
    # Audit 2026-11-04 D-33: hash the tar BEFORE uploading — a truncated
    # SFTP transfer used to slide silently into docker build (empty or
    # partial build dir -> a confusing BUILD FAILED minutes later, or a
    # broken image). Size + sha256 are verified on both ends.
    tar_sha = _sha256_file(TAR_LOCAL)
    local_size = os.path.getsize(TAR_LOCAL)
    sftp = c.open_sftp()
    sftp.put(TAR_LOCAL, TAR_REMOTE)
    uploaded = sftp.stat(TAR_REMOTE).st_size
    sftp.close()
    if uploaded != local_size:
        print(f"TAR_UPLOAD_MISMATCH — local {local_size}B vs remote {uploaded}B; aborting before build")
        sys.exit(1)
    _, o, _ = remote(c, f"sha256sum {TAR_REMOTE} | awk '{{print $1}}'")
    if o.strip() != tar_sha:
        print(f"TAR_HASH_MISMATCH — local {tar_sha} vs remote {o.strip()}; aborting before build")
        sys.exit(1)
    print(f"      upload verified: sha256 {tar_sha[:16]}… ({local_size // 1024} KB)")

    print("[3/5] Extract + docker build on server (this takes a few minutes) ...")
    rc, _, _ = remote_with_rc(c, f"rm -rf {BUILD_DIR} && mkdir -p {BUILD_DIR} && "
                                 f"tar xzf {TAR_REMOTE} -C {BUILD_DIR}", timeout=180)
    # Audit 2026-11-04 D-33: a failed extraction (disk full, corrupt tar)
    # used to be ignored and the build ran against an empty/partial tree.
    if rc != 0:
        print("EXTRACT FAILED (rc!=0) — remote tar/disk problem; the build is not attempted")
        sys.exit(1)
    # Audit 2026-11-04 D-41: the tar's sha256 becomes the image's build
    # fingerprint (vite define bakes it into the bundle; the runtime stage
    # carries it in the image env for verify to read back).
    rc, o, e = remote_with_rc(
        c, f"cd {BUILD_DIR} && docker build -t {image} "
           f"--build-arg VDB_BUILD_HASH={tar_sha} .", timeout=1200)
    if rc != 0:
        print(f"BUILD FAILED (rc={rc})")
        sys.exit(1)
    print("      build tail:\n", o[-2000:])

    print("[4/5] stop/rm old container + run new ...")
    host_data_dir = DATA_VOL.split(":")[0]
    remote(c, f"mkdir -p {host_data_dir}")
    # Audit 2026-11-04 D-43: the container writes /app/data as appuser —
    # uid 1000 (Dockerfile `useradd appuser` is the first regular user in
    # python:3.12-slim). A host dir owned by a DIFFERENT uid makes the
    # volume read-only for the container: /health degrades (a fresh deploy
    # is then refused by the health gate), or an existing panel silently
    # loses every state write after a host-side ownership change.
    APPUSER_UID = 1000
    rc, o, _ = remote(c, f"stat -c %u {host_data_dir}")
    dir_uid = o.strip()
    if dir_uid and dir_uid != str(APPUSER_UID):
        print(f"      data dir uid {dir_uid} != appuser uid {APPUSER_UID} — attempting chown ...")
        rc2, _, e2 = remote(c, f"chown {APPUSER_UID}:{APPUSER_UID} {host_data_dir}")
        if rc2 != 0:
            print(f"DATA_UID_MISMATCH — {host_data_dir} is owned by uid {dir_uid} and chown failed "
                  f"({e2.strip()[:200] or 'rc=' + str(rc2)}) — the container (uid {APPUSER_UID}) cannot "
                  "write its data volume; fix ownership manually and redeploy")
            sys.exit(1)
        print(f"      chowned {host_data_dir} to {APPUSER_UID}:{APPUSER_UID}")
    # Audit 2026-10-22 INF-2 (user ruling): remember the image currently
    # running so a failed health gate can roll back to it automatically.
    rc, o, e = remote(c, f"docker inspect --format '{{{{.Image}}}}' {CONTAINER} 2>/dev/null")
    old_image = (o or "").strip()
    if old_image:
        print(f"      previous image: {old_image}")
    # Audit 2026-10-22 INF-1: the container enforces auth when a key is
    # configured (settings.py reads VLLM_DASHBOARD_API_KEY). Without a key
    # the auth gate stays silently open.
    # Audit 2026-10-23 C-2: the key enters via a 0600 --env-file (landed
    # over SFTP) instead of -e — the docker run command line and
    # `docker inspect` must not carry the key.
    if API_KEY:
        _write_key_file(c)
    api_key_arg = f"--env-file {KEY_FILE} " if API_KEY else ""
    if not API_KEY:
        print("      WARNING: DEPLOY_API_KEY not set — the container will run WITHOUT an API key (auth open)")
        # audit 2026-11-04 D-34: open auth now requires EXPLICIT confirmation —
        # backend/main.py refuses to start keyless unless the container carries
        # DEPLOY_ALLOW_OPEN_AUTH=1. run_container_cmd() forwards that var from
        # THIS machine's environment into the container via -e (D-34
        # follow-up, f3b8cad). Setting it on the target host has no effect —
        # docker does not inherit host shell env (audit 2026-11-26 O-02: the
        # old NOTE pointed at the wrong machine and the stale
        # "deliberately not injecting" comment contradicted the code).
        if os.environ.get("DEPLOY_ALLOW_OPEN_AUTH") == "1":
            print("      NOTE: DEPLOY_ALLOW_OPEN_AUTH=1 set locally — it will be forwarded into the container via -e (audit 2026-11-04 D-34)")
        else:
            print("      NOTE: to start keyless, set DEPLOY_ALLOW_OPEN_AUTH=1 on THIS machine (the one running this tool) — it is forwarded into the container via -e. Otherwise the container refuses to start (audit 2026-11-04 D-34, 2026-11-26 O-02)")
    _stop_and_remove(c)
    try:
        rc, o, e = remote(c, run_container_cmd(image, api_key_arg), timeout=90)
    except Exception as ex:
        # Audit 2026-10-23 E-1: an SSH break mid-run leaves the old
        # container gone and the new one absent — treat it as a failed run
        # and roll back instead of leaving the port dark.
        print(f"RUN INTERRUPTED ({type(ex).__name__}: {ex})")
        rc, o, e = 1, "", ""
    print(o, e)
    if rc != 0:
        print(f"RUN FAILED (rc={rc})")
        if old_image:
            _roll_back(c, old_image, api_key_arg)
            return
        print("ROLLBACK_IMPOSSIBLE — no previous image recorded; start a known-good image manually:")
        print(f"  {run_container_cmd('<image>', api_key_arg)}")
        sys.exit(1)

    print(f"[5/5] Health gate (up to {HEALTH_ATTEMPTS} x {HEALTH_INTERVAL}s) ...")
    try:
        healthy = health_gate(c)
    except Exception as ex:
        # Audit 2026-10-23 E-1: an SSH break mid-gate leaves the new
        # container unverified — roll back rather than guess.
        print(f"HEALTH GATE INTERRUPTED ({type(ex).__name__}: {ex})")
        healthy = False
    if healthy:
        sync_health_watch(c)
        # Audit 2026-11-26 O-05: only on success — prune the ever-growing
        # unique-tag pile now that this deploy is verified.
        _prune_old_images(c)
        print(f"DEPLOY_OK {image}")
        return

    # Audit 2026-10-22 INF-2 (user ruling): the new image never became
    # healthy — roll back to the previous image with the same run
    # parameters and re-verify. The built docker image stays on the server
    # (forensics); the uploaded tar / build dir are cleaned by deploy().
    if old_image:
        print("      HEALTH GATE FAILED")
        _roll_back(c, old_image, api_key_arg)
        return

    print("DEPLOY_FAILED (never became healthy, no previous image to roll back to)")
    sys.exit(1)

def sync_health_watch(c: paramiko.SSHClient) -> None:
    """Audit 2026-11-04 D-42: ship the health watcher through the deploy
    chain. The on-host copy was a MANUAL install (2026-10-20) and could
    drift from the repo — the new consecutive-failure escalation logic
    would never reach a host that was not re-installed by hand. Upload +
    sha256 verify; the crontab is ADVISORY only (never modified silently).
    """
    local = os.path.join(REPO_ROOT, "tools", "health_watch.sh")
    if not os.path.isfile(local):
        return
    sha = _sha256_file(local)
    remote_path = f"/home/{USER}/bin/vdb-health-watch.sh"
    rc, _, _ = remote(c, f"mkdir -p /home/{USER}/bin")
    if rc != 0:
        print("      WARNING: could not create the watcher dir — watcher sync skipped")
        return
    sftp = c.open_sftp()
    try:
        sftp.put(local, remote_path)
        sftp.chmod(remote_path, 0o755)
    finally:
        sftp.close()
    _, o, _ = remote(c, f"sha256sum {remote_path} | awk '{{print $1}}'")
    if o.strip() != sha:
        print(f"      WARNING: watcher sha mismatch after sync (local {sha[:12]}… vs remote {o.strip()[:12]}…) — fix manually")
        return
    # Audit 2026-12-09 O-04 follow-up: the watcher's escalation signal is
    # a host-local marker + log line unless an out-of-band webhook is
    # configured ON THE TARGET (a config file the deploy chain deliberately
    # does not manage — no URL may travel through this machine's env into
    # the target without an operator decision).
    print("      NOTE: watcher escalation = local marker + log only unless configured —")
    print("        to get an out-of-band POST on ESCALATED/recovery, write a webhook URL")
    print(f"        (single line) to /home/{USER}/.vdb-health-watch.webhook on the target.")
    print("        Limitation: panel container absent + no webhook = no out-of-band")
    print("        channel (the panel API is unreachable exactly when it is needed).")
    _, o, _ = remote(c, "crontab -l 2>/dev/null | grep -F vdb-health-watch.sh")
    if o.strip():
        print(f"      health watcher synced + verified ({remote_path}, crontab entry present)")
    else:
        print(f"      health watcher synced + verified ({remote_path})")
        print("      NOTE: no crontab entry found — install (keep the log redirect):")
        print(f"        (crontab -l 2>/dev/null; echo '* * * * * {remote_path} >> /home/{USER}/.vdb-health-watch.log 2>&1') | crontab -")


def verify(c: paramiko.SSHClient) -> None:
    # Audit 2026-10-23 C-2: probes [2/7] and [3/7] resolve the key from the
    # 0600 file — land a fresh one first (idempotent SFTP overwrite).
    _write_key_file(c)
    ok = True

    print("=== [1/7] container ===")
    fmt = "'{{.Names}} | {{.Image}} | {{.Status}}'"
    # Audit 2026-11-04 D-41: ANCHORED name match — the unanchored substring
    # filter would report a container like `vllm-dashboard-backup` as the
    # dashboard (stop/rm already anchors with name=^...$; verify must use
    # the same semantic).
    _, o, _ = remote(c, f"docker ps --filter name=^{CONTAINER}$ --format {fmt}")
    print(o.strip() or "(empty)")

    print("=== [2/7] /health + version match ===")
    _, o, _ = remote(c, health_wget())
    body = o.strip()
    print(body[:300])
    if "healthy" not in body:
        ok = False
        print("  FAIL: not healthy")
    m = re.search(r'"version"\s*:\s*"([^"]+)"', body)
    prod_ver = m.group(1) if m else "?"
    local = local_version()
    print(f"  local={local} prod={prod_ver}")
    if prod_ver != local:
        ok = False
        print("  FAIL: version mismatch")

    print("=== [3/7] config-server API alive ===")
    # Audit 2026-10-22 SEC-3: /openapi.json is now closed (docs_url /
    # redoc_url / openapi_url = None in main.py), so a live-API check must use
    # a real business route. We probe GET /api/v1/config/server — NOT the
    # POST-only /server/shutdown: a probe (2026-10-22, prod) showed a GET on a
    # POST-only route returns 404, IDENTICAL to an absent path, because the
    # SPA static fallback (mounted after the API routers) swallows every
    # unmatched GET before FastAPI can answer 405. Presence of a POST route is
    # therefore NOT distinguishable via GET; a GET route in the same router
    # (200) is the reliable liveness signal. The probe carries the API key
    # when configured (resolved from the 0600 file — audit 2026-10-23
    # C-2): auth_middleware rejects every /api/v1 path BEFORE routing, so
    # an unauthenticated probe would see 401 for every route.
    header = _key_header_arg()
    _, o, _ = remote(c, f"wget -S -O /dev/null {header}{API}/api/v1/config/server 2>&1 "
                        f"| grep -oE 'HTTP/[0-9.]+ [0-9][0-9][0-9]' | head -1")
    line = o.strip()
    print(line or "(no status line — probe failed)")
    status = line.rsplit(" ", 1)[-1] if line else ""
    if status == "200":
        print("  OK: config-server route group is live")
    elif status == "401":
        ok = False
        print("  FAIL: 401 — API key mismatch (check DEPLOY_API_KEY)")
    else:
        ok = False
        print(f"  FAIL: unexpected status {status or '(none)'}")

    print("=== [4/7] bundle marker ===")
    # Audit 2026-11-04 D-41: the fingerprint used to be the i18n string
    # 'Server Config' — one rename in the high-churn i18n layer would have
    # failed EVERY verify forever (false failure, wrong diagnosis). Now the
    # image carries its own build hash (VDB_BUILD_HASH env, baked into the
    # bundle by vite define) and the deployed bundle must contain it.
    _, o, _ = remote(c, f"docker inspect --format '{{{{.Config.Env}}}}' {CONTAINER} 2>/dev/null "
                       f"| tr ' ' '\\n' | grep '^VDB_BUILD_HASH=' | cut -d= -f2-")
    build_hash = o.strip()
    if not build_hash:
        ok = False
        print("  FAIL: image carries no VDB_BUILD_HASH (image predates the D-41 fingerprint)")
    else:
        _, o, _ = remote(c, f"docker exec {CONTAINER} sh -c "
                            f"\"grep -rlF '{build_hash}' /app/static/assets/ 2>/dev/null | head -1\"")
        print(o.strip() or "(none)")
        if not o.strip():
            ok = False
            print(f"  FAIL: bundle does not contain build hash {build_hash[:16]}…")
        else:
            print(f"  OK: bundle carries build hash {build_hash[:16]}…")

    print("=== [5/7] model status (report only) ===")
    _, o, _ = remote(c, _api_get_cmd("/api/v1/models"))
    print(o.strip() or "(empty)")

    print("=== [6/7] server status (report only) ===")
    _, o, _ = remote(c, _api_get_cmd("/api/v1/config/server/status"))
    print(o.strip() or "(empty)")

    print("=== [7/7] log error count ===")
    # Audit 2026-11-04 D-41: a traceback in the new container's logs is a
    # HARD verify failure (before: counted and printed, VERIFY_OK anyway —
    # the exact 'silently failed' failure mode the 11-03 incident exposed).
    # Plain 'error' lines stay report-only (false-positive friendly).
    _, o, _ = remote(c, f"docker logs {CONTAINER} 2>&1 | grep -ic 'traceback'")
    tb = o.strip()
    _, o, _ = remote(c, f"docker logs {CONTAINER} 2>&1 | grep -ic 'error'")
    er = o.strip()
    print(f"  traceback={tb or 0} error={er or 0}")
    if tb and int(tb) > 0:
        ok = False
        print("  FAIL: traceback present in container logs")
    elif er and int(er) > 0:
        print("  NOTE: 'error' lines present (report-only by audit ruling)")

    print("VERIFY_OK" if ok else "VERIFY_FAILED")
    sys.exit(0 if ok else 1)

def push() -> None:
    # Audit 2026-11-04 D-16: same gate as deploy — the published content
    # must pass the file-size limit too.
    check_line_gate()
    git = shutil.which("git")
    if not git:
        print("PUSH_FAILED (git not found on PATH)")
        sys.exit(1)
    # Audit 2026-11-04 D-06: assert the worktree matches HEAD under the
    # paths build_tar ships (SHIP_FILES + SHIP_DIRS) BEFORE pushing —
    # the deploy ships worktree content, so uncommitted changes under
    # those paths would make the pushed content differ from the
    # deployed one. Non-git checkouts keep the legacy warn-and-continue
    # behavior.
    if os.path.isdir(os.path.join(REPO_ROOT, ".git")):
        dirty = _uncommitted_ship_changes(git)
        if dirty is None:
            print("PUSH_FAILED (git status failed — cannot verify the worktree is clean; refusing to push)")
            sys.exit(1)
        if dirty:
            for ln in dirty:
                print(f"      [FAIL] uncommitted change under shipped paths: {ln}")
            print("      the deployed content (worktree) differs from what this push would publish.")
            print("      commit first (git add + git commit), then run push again — keep the pushed")
            print("      content identical to the deployed content (audit 2026-11-04 D-06).")
            print("PUSH_FAILED (uncommitted changes under shipped paths)")
            sys.exit(1)
        print("      [OK] worktree clean under shipped paths — pushed == deployed")
    else:
        print("      [WARN] not a git checkout — cannot verify pushed == deployed; pushing anyway (legacy non-git behavior)")
    # Audit 2026-10-22 INF-7: Gitea is the default remote (user ruling
    # 2026-09-10); pushing to "origin" (GitHub) is on-request only.
    print("git push gitea master ...")
    r = subprocess.run([git, "push", "gitea", "master"])
    if r.returncode != 0:
        print(f"PUSH_FAILED (exit {r.returncode})")
        sys.exit(1)
    print("PUSH_OK")

def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "probe"
    os.chdir(REPO_ROOT)
    if mode == "push":
        push()
        return
    if not SERVER:
        print("ERROR: DEPLOY_TARGET 环境变量未设置（set DEPLOY_TARGET=<服务器IP>& python ...）")
        sys.exit(1)
    if not USER:
        print("ERROR: DEPLOY_USER 环境变量未设置（set DEPLOY_USER=<用户名>& python ...）")
        sys.exit(1)
    password = os.environ.get("SERVER_PASS", "")
    if not password:
        # Audit 2026-11-04 D-38: do NOT document the `set SERVER_PASS=x &`
        # inline pattern — the password then sits on a cmd.exe process
        # command line that other local users can read (WMI /
        # Get-CimInstance Win32_Process) for the whole deploy window, and
        # bash `export SERVER_PASS=x` lands it in shell history.
        print("ERROR: SERVER_PASS 环境变量未设置。")
        print("  从安全终端/密钥管理器注入，不要内联到可见命令行（会留在进程命令行/shell history 里）：")
        print("    PowerShell:  $env:SERVER_PASS='<密码>' ; python tools/server_deploy.py deploy")
        print("    bash:        read -rs SERVER_PASS; export SERVER_PASS; python tools/server_deploy.py deploy")
        sys.exit(1)
    _acquire_deploy_lock()
    c = connect(password)
    try:
        if mode == "probe":
            probe(c)
        elif mode == "deploy":
            deploy(c)
        elif mode == "verify":
            verify(c)
        else:
            print(__doc__)
            sys.exit(1)
    finally:
        c.close()

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    main()
