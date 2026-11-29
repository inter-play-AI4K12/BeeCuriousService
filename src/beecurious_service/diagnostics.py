"""Bounded local diagnostic JSONL: phase ids, monotonic durations and error codes only.

Never records transcripts, prompts, commands, credentials or free text: only an explicit
allowlist of id/code/number keys (ALLOWED_KEYS) is written. Writes are
done by a daemon thread behind a bounded queue; a disabled log, a full queue or a
disk error drops records and never blocks or fails the caller.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import math
import queue
import re
import threading
import time
from typing import Any

LOG = logging.getLogger(__name__)

# STRICT ALLOWLIST. A key that is not listed here is never written, whatever its value, so an
# unknown or secret-like key (``text``, ``api_key``, ``note``...) cannot carry free text. Values
# must also match the shape of their key class; anything else is dropped, never truncated.
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,95}$")
_ID_LIST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:,\-]{0,511}$")
_CODE_RE = re.compile(r"^[A-Za-z0-9_./:\-]{1,64}$")
ID_KEYS = frozenset({"game_session_id", "agent_session_id", "event_id", "input_id",
                     "generation_id", "command_id", "interaction_id"})
ID_LIST_KEYS = frozenset({"command_ids"})
NUMBER_KEYS = frozenset({
    "execution_epoch", "garden_revision", "seq", "dur_ms", "queue_ms", "total_ms", "budget_ms",
    "waiting", "pending", "outstanding", "lost", "commands", "command_count", "status",
    "dropped_before",
    "lock_wait_ms", "lock_hold_ms",
})
CODE_KEYS = frozenset({"code", "reason", "result", "route", "method", "provider", "model",
                       "source", "origin", "activity", "beat"})
ALLOWED_KEYS = ID_KEYS | ID_LIST_KEYS | NUMBER_KEYS | CODE_KEYS
_RESERVED = frozenset({"ts", "mono_ms", "phase"})


def sanitize_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Keep only allowlisted keys whose values have the expected id/code/number shape."""
    clean: dict[str, Any] = {}
    for key, value in fields.items():
        if key not in ALLOWED_KEYS or key in _RESERVED:
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            if key in NUMBER_KEYS and (not isinstance(value, float) or math.isfinite(value)):
                clean[key] = value
        elif isinstance(value, str) and key not in NUMBER_KEYS:
            pattern = (_ID_RE if key in ID_KEYS else _ID_LIST_RE if key in ID_LIST_KEYS
                       else _CODE_RE)
            if pattern.match(value):
                clean[key] = value
    return clean


class DiagnosticLog:
    def __init__(self, path: Path | str | None, *, max_bytes: int = 2_000_000,
                 backups: int = 2, queue_size: int = 1000) -> None:
        self._path = Path(path) if path else None
        self._max_bytes = max(1024, max_bytes)
        self._backups = max(0, backups)
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=max(1, queue_size))
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._dropped = 0
        self._idle = threading.Event()
        self._idle.set()

    @property
    def enabled(self) -> bool:
        return self._path is not None and not self._closed

    @property
    def dropped(self) -> int:
        return self._dropped

    def record(self, phase: str, **fields: Any) -> None:
        if not self.enabled:
            return
        entry: dict[str, Any] = {
            "ts": round(time.time(), 3), "mono_ms": round(time.monotonic() * 1000),
            "phase": phase if _CODE_RE.match(str(phase)) else "invalid"}
        entry.update(sanitize_fields(fields))
        try:
            line = json.dumps(entry, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            return
        self._ensure_thread()
        try:
            self._idle.clear()
            self._queue.put_nowait(line)
        except queue.Full:
            self._dropped += 1
            if self._queue.empty():
                self._idle.set()

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait until everything queued so far is written (tests / shutdown)."""
        return self._idle.wait(timeout)

    def close(self, timeout: float = 2.0) -> None:
        with self._lock:
            if self._closed:
                return
            thread = self._thread
        self.flush(timeout)
        with self._lock:
            self._closed = True
        if thread is not None:
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            thread.join(timeout)

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is None and not self._closed:
                self._thread = threading.Thread(
                    target=self._writer, name="beecurious-diagnostics", daemon=True)
                self._thread.start()

    def _writer(self) -> None:
        handle = None
        size = 0
        try:
            while True:
                line = self._queue.get()
                if line is None:
                    return
                try:
                    if self._dropped:
                        line = line[:-1] + f',"dropped_before":{self._dropped}}}'
                        self._dropped = 0
                    data = (line + "\n").encode("utf-8")
                    if handle is None:
                        assert self._path is not None
                        self._path.parent.mkdir(parents=True, exist_ok=True)
                        handle = open(self._path, "ab")
                        size = handle.tell()
                    if size + len(data) > self._max_bytes:
                        handle.close()
                        handle = None
                        self._rotate()
                        handle = open(self._path, "ab")  # type: ignore[arg-type]
                        size = 0
                    handle.write(data)
                    handle.flush()
                    size += len(data)
                except Exception:  # disk problems must never reach gameplay
                    self._dropped += 1
                    if handle is not None:
                        try:
                            handle.close()
                        except Exception:
                            pass
                        handle = None
                finally:
                    if self._queue.empty():
                        self._idle.set()
        finally:
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
            self._idle.set()

    def _rotate(self) -> None:
        assert self._path is not None
        if self._backups == 0:
            self._path.unlink(missing_ok=True)
            return
        for index in range(self._backups, 0, -1):
            source = self._path if index == 1 else self._path.with_name(
                f"{self._path.name}.{index - 1}")
            target = self._path.with_name(f"{self._path.name}.{index}")
            if source.exists():
                target.unlink(missing_ok=True)
                source.replace(target)
