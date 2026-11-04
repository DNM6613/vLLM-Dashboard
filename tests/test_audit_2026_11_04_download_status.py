"""Download status ordering regression (audit 2026-11-04, D-08 P2: failed reported complete).

10-15 audit P2-2 (confirmed at the gate as D-08): backend/service/
model_download_status.py:249-258 checks `complete_marker` BEFORE
`has_fatal_error`. HF's own failure messages carry the snapshot cache path —
`OSError: Consistency check failed: .../models--org--repo/snapshots/<sha>/...`
— so the same log line arms both the marker and the fatal-error detector, and
a failed download is reported as "complete".

The two control tests lock the branches that are currently correct
(fatal without marker -> failed; marker without fatal -> complete). The xfail
encodes the post-fix ordering invariant: a fatal error must win over the
completion marker.
"""
from unittest.mock import MagicMock, patch  # noqa: I001 (import order below is load-safe facade-first, not alphabetical)

# facade FIRST (import-order discipline — see test_audit_2026_11_04_delete_model)
from backend.service import model_service as ms
from backend.service import model_download_status as mds

_SNAP = ("/root/.cache/huggingface/hub/models--org--repo/"
         "snapshots/abc123def/model-00001-of-00010.safetensors")


def _drive(stdout: str) -> dict:
    """Drive _compute_download_status with a scripted executor (repo='' skips
    the size/total probes)."""
    ex = MagicMock()
    ex.execute.return_value = {"success": True, "stdout": stdout,
                               "stderr": "", "returncode": 0}
    with patch.object(ms, "get_remote_executor", return_value=ex):
        return mds._compute_download_status("/tmp/dl.log", repo="")


def _head() -> str:
    # SIZE/MTIME parsed, PID empty -> process NOT running (exited)
    return "SIZE=2048\nMTIME=1700000000\nPID=\n---TAIL---\n"


def test_failed_download_with_snapshot_path_must_report_failed():
    stdout = _head() + (
        "Downloading files:  50%|█████         | 5/10 [00:42<00:40]\n"
        f"  {_SNAP}\n"
        "Traceback (most recent call last):\n"
        f"OSError: Consistency check failed: {_SNAP}\n"
    )
    out = _drive(stdout)
    assert out["status"] == "failed"
    assert "OSError" in out.get("reason", "")


def test_fatal_error_without_marker_reports_failed():
    # current correct branch: fatal error, no snapshot path in the log
    stdout = _head() + (
        "Traceback (most recent call last):\n"
        "OSError: download interrupted\n"
    )
    assert _drive(stdout)["status"] == "failed"


def test_marker_without_fatal_error_reports_complete():
    # current correct branch: completion marker, no fatal keyword
    stdout = _head() + (
        "Downloading files: 100%|██████████| 10/10 [01:00<00:00]\n"
        f"  {_SNAP}\n"
        "Done. Model ready.\n"
    )
    assert _drive(stdout)["status"] == "complete"
