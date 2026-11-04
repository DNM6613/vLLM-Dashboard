"""Per-IP aggregation of vLLM's own HTTP access log (接入 panel data source).

The panel must show who is talking to the AI server's vLLM — direct API
clients included — not just who calls the dashboard's own /api/v1 (a
browser opening the dashboard never touches vLLM; a direct client never
touches the dashboard).

Data source: vLLM's own uvicorn HTTP access log, landed on the AI server
by vLLM's native ``--logging-config.pylogging_config_file`` dictConfig (a
``RotatingFileHandler`` on the ``uvicorn.access`` logger writes
``VLLM_ACCESS_LOG``). No stdout hijacking, no proxy — the user's start
command is delivered verbatim plus that one logging flag, and vLLM's
console output is untouched (access lines still propagate to the console).
A poller thread tails the file over SSH and parses the access lines.
Instances started without the flag (e.g. a manual terminal launch) write
no such file, so the panel stays empty for them until the model is
(re)started from the dashboard.

Split per the file-size gate (<=300 lines): the constants and the
recording / session-boundary / ingest base class live in
``vllm_access_log_core.py``; this module keeps the SSH poller as
``class VllmAccessLog(VllmAccessLogCore)``, the ``vllm_access_log``
singleton, and re-exports the constants.
"""

import logging
import threading

from .vllm_access_log_core import (
    _ANSI_RE as _ANSI_RE,
)
from .vllm_access_log_core import (
    _BYTES_RE as _BYTES_RE,
)
from .vllm_access_log_core import (
    _MAX_LINE_BUF as _MAX_LINE_BUF,
)
from .vllm_access_log_core import (
    _PROBE_PATHS as _PROBE_PATHS,
)
from .vllm_access_log_core import (
    _SIZE_RE as _SIZE_RE,
)
from .vllm_access_log_core import (
    ACCESS_LINE_RE as ACCESS_LINE_RE,
)
from .vllm_access_log_core import (
    BYTES_MARKER as BYTES_MARKER,
)
from .vllm_access_log_core import (
    MAX_ENTRIES as MAX_ENTRIES,
)
from .vllm_access_log_core import (
    POLL_INTERVAL_SECONDS as POLL_INTERVAL_SECONDS,
)
from .vllm_access_log_core import (
    SESSION_FILE_NAME as SESSION_FILE_NAME,
)
from .vllm_access_log_core import (
    SIZE_MARKER as SIZE_MARKER,
)
from .vllm_access_log_core import (
    TRUNC_MARKER as TRUNC_MARKER,
)
from .vllm_access_log_core import (
    VLLM_ACCESS_LOG as VLLM_ACCESS_LOG,
)
from .vllm_access_log_core import (
    VllmAccessLogCore,
)

logger = logging.getLogger(__name__)


class VllmAccessLog(VllmAccessLogCore):
    """Thread-safe ring of recent vLLM HTTP requests + per-IP aggregates,
    fed by the SSH poller below. Mirrors the RequestLog public API so the
    /api/v1/monitor endpoints stay source-agnostic."""

    # ---- poller (tail the remote log file over SSH) ----

    def start_polling(self) -> None:
        # 2026-10-24: a dashboard (re)start must not re-read the whole file
        # — resume from the persisted vLLM session start point when present.
        self._load_session_offset()
        with self._lock:
            if self._poll_thread is not None and self._poll_thread.is_alive():
                return
            self._stop.clear()
            self._poll_thread = threading.Thread(
                target=self._loop, name="vllm-access-log", daemon=True)
            self._poll_thread.start()

    def stop_polling(self) -> None:
        self._stop.set()
        # Audit 2026-10-23 A-8: wait for the poller to actually exit — the
        # set()-only version could still be inside an in-flight SSH round
        # (up to 15 s) when shutdown returned, racing the next start or the
        # process exit.
        t = self._poll_thread
        if t is not None and t.is_alive():
            t.join(timeout=20)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception as e:
                logger.warning(f"[VllmAccessLog] poll failed: {e}")
            self._stop.wait(POLL_INTERVAL_SECONDS)

    def _build_poll_command(self, offset: int) -> str:
        # Marker line when the file shrank below the PREVIOUS read position
        # (the RotatingFileHandler rolled it over, or the file was deleted).
        # The threshold is offset-1, NOT offset (2026-10-24): after every
        # poll the offset sits one past the file end (offset = size+1), so
        # `S < offset` fired on every quiet poll where the file simply has
        # not grown — e.g. the minutes-long vLLM reload window — and the
        # reset re-aggregated the FULL historical file, defeating the
        # session-boundary stats. `; true` keeps the round a success even
        # when the file is missing so the (marker-only) output is consumed.
        # Audit 2026-10-23 A-4: the chunk is captured into $T ONCE and its
        # raw byte count reported (wc -c under LC_ALL=C — bytes, not
        # locale-dependent characters) on the VDB_BYTES line at the front of
        # the output, so the reader advances the offset by the bytes actually
        # read instead of re-encoding the decoded text. The raw `printf '%s'`
        # (no added trailing newline) keeps a mid-line chunk tail-able
        # across polls.
        # 2026-10-24: the VDB_SIZE line reports the file's TOTAL size — a
        # pending session start (mark_session_start) uses it to jump the
        # tail past the pre-restart data.
        return (
            f"S=$(stat -c %s {VLLM_ACCESS_LOG} 2>/dev/null || echo 0); "
            f'[ "$S" -lt {offset - 1} ] && echo {TRUNC_MARKER}; '
            f"echo {SIZE_MARKER}$"
            f"{{S}}; "
            f"T=$(LC_ALL=C tail -c +{offset} {VLLM_ACCESS_LOG} 2>/dev/null); "
            f"printf '{BYTES_MARKER}%s\\n' \"$(printf '%s' \"$T\" | LC_ALL=C wc -c)\"; "
            f"printf '%s' \"$T\"; true"
        )

    def _poll_once(self) -> None:
        from ..config.remote_client import config_manager
        from ..executor.remote_executor import get_remote_executor
        if not config_manager.get_config().is_remote():
            return
        with self._lock:
            offset = self._offset
        res = get_remote_executor().execute(
            self._build_poll_command(offset), timeout=15)
        if not res.get("success"):
            return
        self._consume_poll_output(res.get("stdout") or "")

    def _consume_poll_output(self, out: str) -> None:
        """Feed one poll's raw output (optional truncation marker, the
        VDB_SIZE / VDB_BYTES marker lines, and the tailed chunk)."""
        truncated = out.startswith(TRUNC_MARKER)
        if truncated:
            out = out[len(TRUNC_MARKER):].lstrip("\n")
            self.reset()
        m = _SIZE_RE.match(out)
        file_size: int | None = None
        if m:
            out = out[m.end():]
            file_size = int(m.group(1))
        m = _BYTES_RE.match(out)
        if m:
            out = out[m.end():]
            # Audit 2026-10-23 A-4: advance by the RAW byte count the remote
            # reported — the re-encoded text length is wrong whenever the
            # chunk contained invalid UTF-8 (U+FFFD: 1 byte -> 3), drifting
            # the offset forward and dropping the next poll's lines.
            byte_len = int(m.group(1))
        else:
            # No marker (malformed round / pre-A-4 executor output): fall
            # back to the old estimate — exact for valid-UTF-8 chunks.
            byte_len = len(out.encode("utf-8", errors="replace"))
        with self._lock:
            skip = self._skip_to_end
        if skip and file_size is not None:
            with self._lock:
                self._skip_to_end = False
            if truncated:
                # A rotation happened meanwhile: the fresh file's beginning
                # IS the session boundary (reset() already rewound the
                # offset to 1) — persist it; the fresh tail is counted.
                self._persist_session_start(0)
            else:
                # The tailed chunk still begins at the OLD offset — it is
                # the PRE-restart tail; drop it and jump the tail to the
                # file's current end so only fresh-session lines count.
                self._offset = file_size + 1
                self._persist_session_start(file_size)
                return
        elif skip:
            # Malformed round (no size marker): drop the stale chunk and
            # keep the flag pending WITHOUT advancing the offset — the next
            # poll re-tails from the same offset, so its VDB_SIZE still
            # reports the true file end and the skip then lands exactly.
            return
        if out:
            self.ingest(out)
        if byte_len:
            with self._lock:
                self._offset += byte_len
        if truncated and not skip:
            # A rotation without a pending session start invalidates the
            # persisted start point (it referenced the pre-rotation file).
            self._invalidate_session_start()


vllm_access_log = VllmAccessLog()
