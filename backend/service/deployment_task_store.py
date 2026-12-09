"""Persistence + log storage for DeploymentTaskManager.

Split out of ``deployment_task_manager.py`` (file-size gate): the task
record persistence (recover / persist / log pruning) and the per-task log
storage (append / tails / incremental read) live here as a mixin. Every
method operates on the instance state set up by
``DeploymentTaskManager.__init__`` (``_lock`` / ``_tasks`` / ``_tails``)
and reads the path constants through the ``deployment_service`` facade,
so the split does not move any state.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections import deque
from datetime import datetime

from . import deployment_service as _ds
from .deployment_common import TERMINAL_STATUSES, _now_iso
from .deployment_task_ctx import Task

logger = logging.getLogger(__name__)


class TaskStoreMixin:

    # ---- persistence ------------------------------------------------------
    def _prune_old_logs(self) -> None:
        """Audit 2026-10-23 B-4: keep only the LOG_KEEP newest task logs."""
        try:
            files = [
                os.path.join(_ds.LOG_DIR, name)
                for name in os.listdir(_ds.LOG_DIR)
                if name.endswith(".log")
            ]
        except OSError:
            return
        if len(files) <= self.LOG_KEEP:
            return

        def _mtime(path: str) -> float:
            try:
                return os.path.getmtime(path)
            except OSError:
                return 0.0

        files.sort(key=_mtime, reverse=True)
        for path in files[self.LOG_KEEP:]:
            with contextlib.suppress(OSError):
                os.remove(path)

    def _recover(self) -> None:
        if not os.path.exists(_ds.TASKS_FILE):
            return
        try:
            with open(_ds.TASKS_FILE, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("deployment tasks file unreadable (%s); starting fresh", e)
            return
        if not isinstance(data, list):
            return
        for entry in reversed(data[-self.MAX_TASKS:]):
            try:
                task = Task.from_dict(entry)
            except (KeyError, TypeError, ValueError) as e:
                logger.warning("dropping malformed task record: %s", e)
                continue
            if task.status in ("queued", "running"):
                task.status = "interrupted"
                task.error = task.error or "Interrupted by dashboard restart"
                task.finished_at = task.finished_at or _now_iso()
            self._tasks[task.id] = task
        self._reattach_interrupted()

    def _prune_locked(self) -> None:
        """audit 2026-11-26 P-08: keep the in-memory tables bounded the way
        the task file is bounded. _persist_locked already writes only the
        newest MAX_TASKS records, but finished tasks accumulated in _tasks
        (and their _tails/_cancel/_threads entries) grew without bound over
        a long-running dashboard process. Evict oldest-first among TERMINAL
        tasks only — queued/running/awaiting_reboot tasks are never pruned,
        so a pending post-reboot verify cannot be dropped. Call with the
        lock held."""
        if len(self._tasks) <= self.MAX_TASKS:
            return
        terminal = sorted(
            (t for t in self._tasks.values() if t.status in TERMINAL_STATUSES),
            key=lambda t: t.created_at)
        for task in terminal:
            if len(self._tasks) <= self.MAX_TASKS:
                break
            del self._tasks[task.id]
            self._tails.pop(task.id, None)
            self._cancel.pop(task.id, None)
            self._threads.pop(task.id, None)

    def _persist_locked(self) -> None:
        self._prune_locked()
        entries = [t.to_dict() for t in list(self._tasks.values())[-self.MAX_TASKS:]]
        os.makedirs(_ds.DATA_DIR, exist_ok=True)
        tmp = _ds.TASKS_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(entries, f, indent=2, ensure_ascii=False)
            os.replace(tmp, _ds.TASKS_FILE)
        except OSError as e:
            logger.warning("failed to persist deployment tasks: %s", e)

    # ---- logs ----------------------------------------------------------------
    def log(self, task_id: str, message: str) -> None:
        with self._lock:
            if task_id not in self._tasks:
                return
            line = f"[{datetime.now().strftime('%H:%M:%S')}] {message}"
            tail = self._tails.setdefault(task_id, deque(maxlen=self.TAIL_LINES))
            tail.append(line)
        try:
            os.makedirs(_ds.LOG_DIR, exist_ok=True)
            with open(os.path.join(_ds.LOG_DIR, f"{task_id}.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as e:
            logger.warning("failed to append deployment log for %s: %s", task_id, e)

    def tail(self, task_id: str, n: int = 200) -> list[str]:
        with self._lock:
            tail = self._tails.get(task_id)
            return list(tail)[-n:] if tail else []

    def file_tail(self, task_id: str, n: int = 12) -> list[str]:
        """Last n log lines from the log file (in-memory tail is empty after restarts)."""
        path = os.path.join(_ds.LOG_DIR, f"{task_id}.log")
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 8192))
                data = f.read()
        except OSError:
            return []
        lines = data.decode("utf-8", "replace").splitlines()
        if size > 8192 and lines:
            lines = lines[1:]  # drop the possibly truncated first line
        return lines[-n:]

    def read_log(self, task_id: str, offset: int = 0) -> tuple[str, int]:
        """Log content from byte ``offset`` (incremental fetch) + new offset."""
        with self._lock:
            if task_id not in self._tasks:
                return "", offset
        path = os.path.join(_ds.LOG_DIR, f"{task_id}.log")
        try:
            with open(path, "rb") as f:
                f.seek(max(0, offset))
                data = f.read(self.LOG_CHUNK)
        except OSError:
            return "", offset
        return data.decode("utf-8", "replace"), max(0, offset) + len(data)
