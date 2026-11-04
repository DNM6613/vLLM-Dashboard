"""Deployment service — shared vocabulary: errors, compat tables, validation.

Split out of ``deployment_service.py`` (file-size gate). Cross-module shared
state (path constants, singletons) stays in the ``deployment_service``
facade; submodules resolve it via that facade so existing imports and test
patches keep working.
"""

from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import urlsplit

from ..config.server_config import _check_reserved_ipv4, has_parent_path_segment

# ---- compatibility rules (spec) -------------------------------------------
# Minimum driver major per CUDA toolkit version — NVIDIA CUDA Toolkit release
# notes, "Corresponding Driver Versions" table (Linux x86_64, GA rows):
# 12.5 >= 555.42.02, 12.6 >= 560.28.03, 12.8 >= 570.26, 12.9 >= 575.51.03,
# 13.0 >= 580.65.06, 13.1 >= 590.44.01, 13.2 >= 595.45.04,
# 13.3 >= 610.43.02; CUDA 13.4 corresponds to the R615 driver branch (13.4.1
# notes). A toolkit runs on any driver at/above its minimum, so a driver's
# practical CUDA ceiling is the highest version it meets — driver 595 tops
# out at 13.2 (verified 2026-09-18: nvidia-smi reports "CUDA Version: 13.2"
# for 595.91.07).
CUDA_MIN_DRIVER: dict[str, int] = {
    "12.5": 555, "12.6": 560, "12.8": 570,
    "12.9": 575, "13.0": 580, "13.1": 590, "13.2": 595,
    "13.3": 610, "13.4": 615,
}
# Minimum driver for vLLM's default install: the PyPI wheel is compiled with
# CUDA 12.9, whose minimum driver is 575.51.03 (NVIDIA CUDA release notes);
# vLLM's docs state no independent driver floor of their own.
VLLM_MIN_DRIVER = 575
# Driver -> minimum CUDA floor. NVIDIA documents drivers as backward
# compatible with older toolkits (no maximum driver per toolkit), so this
# stays empty; the binding direction is CUDA -> driver (CUDA_MIN_DRIVER).
DRIVER_MIN_CUDA: dict[int, str] = {}

# Static CUDA toolkit list — the fallback the CUDA tab offers when the live
# NVIDIA repo probe fails (service/deployment_version_probe). Verified
# 2026-09-18: on the Ubuntu 26.04 target the ubuntu2604 repo only carries
# 13.3/13.4, the ubuntu2404 repo carries 12.9–13.4 and its toolkits install
# cleanly on 26.04 (user-verified: 12.9/13.0); the per-version keyring
# switch lives in deployment_pipelines_env._run_cuda. The CUDA tab used to
# hard-code this list (only versions with a torch wheel channel on
# download.pytorch.org were offered — no cu131/cu133 channels, cu134 ships
# no torch wheels); the live repo probe supersedes it when it succeeds.
_CUDA_VERSIONS: list[str] = ["12.9", "13.0", "13.2"]

# ---- input validation ------------------------------------------------------
DRIVER_PKG_RE = re.compile(r"^nvidia-driver-\d{3,4}(-[a-z0-9]+)*$")
CUDA_VER_RE = re.compile(r"^\d{1,2}\.\d{1,2}$")
VLLM_VER_RE = re.compile(r"^\d+\.\d+\.\d+$")
VENV_NAME_RE = re.compile(r"^[\w./\-~]{1,128}$")
PY_VER_RE = re.compile(r"^\d+\.\d{1,2}$")
# Mirror URL whitelist (audit 2026-10-20 P2-3): the old ``(/\S*)?`` path tail
# admitted shell metacharacters — ``https://pypi.org/simple/;reboot`` passed
# the "whitelist" and was then interpolated unquoted into a remote
# ``bash -c``. Path segments are now restricted to unreserved characters;
# an optional query (enterprise artifactory URLs) may use the usual query
# charset. Interpolation is additionally shlex.quote'd at the pipeline sites.
#
# Audit 2026-10-22 REM-10: the query class was written ``[^\\s]`` in a raw
# string — two backslashes — which the regex engine reads as "not (literal
# backslash, letter s)", NOT "not whitespace". Spaces / ``;`` / backticks /
# ``$()`` therefore passed the "whitelist" and only the shlex.quote at the
# interpolation sites stood between them and a remote ``bash -c``. The
# intended class is ``[^\s]`` (reject whitespace; a URL with a space is
# malformed anyway).
URL_RE = re.compile(
    r"^https?://[\w.\-]+(?::\d+)?"
    r"(?:/[\w.\-~]+)*/?"
    r"(\?[^\s]*)?$"
)

# audit 2026-11-04 D-10 (F-BE-05): URL_RE only checks the SHAPE of a mirror
# URL — the host may be a literal IPv4 in a reserved range
# (http://169.254.169.254/simple passes it), and the vLLM version probe then
# dereferences that host FROM THE DASHBOARD HOST (deployment_version_probe),
# turning an API caller into an SSRF oracle over the cloud metadata
# endpoint / internal http surface. The checks below reject reserved-range
# literal-IPv4 hosts with the same ranges server_config enforces for
# host/bmc_host (_check_reserved_ipv4: 0/8, 127/8, 169.254/16, 224/4+).
# Domain hosts are not DNS-resolved at write time (no network call); the
# probe additionally skips reserved-range hosts at fetch time so state
# written before this check is also covered.

def _mirror_host_octets(value: str) -> list[int] | None:
    """Literal-IPv4 host of a URL as octets; None for domain / IPv6 /
    unparsable hosts."""
    try:
        host = urlsplit(value).hostname or ""
    except ValueError:
        return None
    parts = host.split(".")
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return None
    octets = [int(p) for p in parts]
    if any(o > 255 for o in octets):
        return None
    return octets


def mirror_host_is_reserved(value: str) -> bool:
    """True when a URL's host is a literal IPv4 in a reserved range (same
    ranges as ``server_config._check_reserved_ipv4``)."""
    octets = _mirror_host_octets(value)
    if octets is None:
        return False
    try:
        _check_reserved_ipv4(octets, "mirror host")
    except ValueError:
        return True
    return False


def validate_mirror_url(value: str, field: str) -> str:
    """Mirror URL ingress check (audit 2026-11-04 D-10, F-BE-05): URL_RE
    format plus the reserved-IP-host rejection above. Raises ValueError
    (the API layer maps it to 400)."""
    if not value:
        return value
    if not URL_RE.fullmatch(value):
        raise ValueError(f"Invalid mirror URL for {field}")
    if mirror_host_is_reserved(value):
        raise ValueError(
            f"Mirror host for {field} is in a reserved range (0.0.0.0/8, "
            "127.0.0.0/8, 169.254.0.0/16, or 224.0.0.0/4+); a routable "
            "host is required")
    return value


TASK_STATUSES = ("queued", "running", "success", "failed",
                 "cancelled", "awaiting_reboot", "interrupted")
TERMINAL_STATUSES = ("success", "failed", "cancelled", "interrupted")

# Audit 2026-10-22 REM-5 / 2026-10-23 B-2: pipelines that write the same
# system state must refuse each other — driver and CUDA installs both
# write apt/kernel state, and a vLLM install and a vLLM rollback both
# rewrite the same venv (concurrent `uv pip install` leaves site-packages
# half-written and the final version indeterminate). The same-kind check
# alone let the two vLLM pipelines run side by side.
INFLIGHT_DOMAINS: dict[str, tuple[str, ...]] = {
    "driver": ("driver", "cuda"),
    "cuda": ("driver", "cuda"),
    "vllm": ("vllm", "rollback_vllm"),
    "rollback_vllm": ("vllm", "rollback_vllm"),
    # audit 2026-10-23 B-5: one-way — a reboot must not hit the machine
    # mid apt/uv install (the nohup job dies and dpkg is left half-
    # configured); a pending reboot never blocks a pipeline.
    "reboot": ("driver", "cuda", "vllm", "rollback_vllm"),
}


def inflight_domain(kind: str) -> tuple[str, ...]:
    """All task kinds that must not run concurrently with ``kind``."""
    return INFLIGHT_DOMAINS.get(kind, (kind,))


class DeploymentError(Exception):
    """Fatal pipeline failure with a user-facing message."""


class TaskCancelled(Exception):
    """Raised between steps when the user cancels a task."""


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def tail_offset(content: str) -> int:
    """Byte advance for a ``tail -c +N`` cursor over decoded output.

    The poll decodes with a replace fallback (audit 2026-10-20 P2-7): a read
    boundary that split a multibyte character yields U+FFFD, which re-encodes
    to 3 bytes for 1 raw byte. Subtracting the excess keeps the byte cursor
    exact (a plain ``len(content.encode("utf-8"))`` would skip bytes and
    re-trip the boundary on every poll).
    """
    return len(content.encode("utf-8")) - 2 * content.count("\ufffd")


def _major_driver_version(version: str) -> int | None:
    m = re.match(r"^(\d{3,4})\.", (version or "").strip())
    return int(m.group(1)) if m else None


def _validate_venv_name(venv_name: str) -> None:
    if not VENV_NAME_RE.fullmatch(venv_name or "") or has_parent_path_segment(venv_name):
        raise DeploymentError(f"Invalid venv name: {venv_name}")


def _resolve_venv_path(venv_name: str) -> str:
    """Remote shell path for the venv (same semantics as RemoteExecutor
    ``_get_activate_cmd``): bare name under $HOME, ``~/...`` and ``/abs``."""
    if venv_name.startswith("/"):
        return venv_name
    if venv_name == "~":
        return "$HOME"
    if venv_name.startswith("~/"):
        return f"$HOME/{venv_name[2:]}"
    return f"$HOME/{venv_name}"


def _suggest_error(message: str) -> str:
    m = message.lower()
    if "timed out" in m or "timeout" in m:
        return "Network or package repository is slow. Try switching the mirror source (Mirror Sources panel) and retry."
    if "unable to locate package" in m or "no candidate" in m:
        return "Package not found in the configured repositories. Check the selected version."
    if "could not get lock" in m or "dpkg lock" in m:
        return "Another apt/dpkg process is running. Wait for it to finish, then retry."
    if "no space left" in m:
        return "Insufficient disk space. Free up space and retry."
    if "password" in m or "authentication" in m or "sudo" in m:
        return "sudo authentication failed. The SSH password must match the sudo password."
    if "could not resolve" in m or "unreachable" in m or "curl" in m:
        return "Network unreachable from the target server. Check its egress / mirror configuration."
    return ""
