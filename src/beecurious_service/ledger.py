"""Bounded per-session idempotency ledger (pure, caller provides locking).

Guarantee: within one live service process and the terminal-retention window,
the same event id returns the same pending status or stored terminal result with
the original command ids. Pending/running records are NEVER evicted. After a
terminal record is evicted, an unknown id with an old sequence is rejected (409)
instead of being regenerated. Nothing here survives a process crash.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

PENDING_STATUSES = frozenset({"pending", "running"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
DEFAULT_TERMINAL_RETENTION = 256
_EPOCH_COUNTERS_KEPT = 4


@dataclass
class EventRecord:
    event_id: str
    epoch: int
    sequence: int
    fingerprint: str
    status: str = "pending"
    commands: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    garden_revision: int | None = None  # echoed only when the client provided it

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


class EventLedger:
    def __init__(self, terminal_retention: int = DEFAULT_TERMINAL_RETENTION) -> None:
        self._records: dict[str, EventRecord] = {}
        self._terminal_order: deque[str] = deque()
        self._terminal_retention = max(1, terminal_retention)
        self._max_sequence: dict[int, int] = {}

    def get(self, event_id: str) -> EventRecord | None:
        return self._records.get(event_id)

    def max_sequence(self, epoch: int) -> int:
        return self._max_sequence.get(epoch, 0)

    def register(self, event_id: str, epoch: int, sequence: int, fingerprint: str,
                 garden_revision: int | None = None) -> EventRecord:
        record = EventRecord(event_id, epoch, sequence, fingerprint,
                             garden_revision=garden_revision)
        self._records[event_id] = record
        if sequence > self._max_sequence.get(epoch, 0):
            self._max_sequence[epoch] = sequence
        while len(self._max_sequence) > _EPOCH_COUNTERS_KEPT:
            del self._max_sequence[min(self._max_sequence)]
        return record

    def mark_running(self, record: EventRecord) -> None:
        if not record.terminal:
            record.status = "running"

    def finish(self, record: EventRecord, status: str, *,
               commands: list[dict[str, Any]] | None = None,
               error: dict[str, Any] | None = None,
               extra: dict[str, Any] | None = None) -> bool:
        """Move a record to a terminal status once. Returns False if already terminal."""
        if record.terminal:
            return False
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"not a terminal status: {status}")
        record.status = status
        record.commands = list(commands or [])
        record.error = dict(error) if error else None
        record.extra = dict(extra or {})
        self._terminal_order.append(record.event_id)
        while len(self._terminal_order) > self._terminal_retention:
            self._records.pop(self._terminal_order.popleft(), None)
        return True

    @property
    def pending_count(self) -> int:
        return len(self._records) - len(self._terminal_order)

    def pending(self) -> list[EventRecord]:
        return sorted((r for r in self._records.values() if not r.terminal),
                      key=lambda r: r.sequence)

    def __len__(self) -> int:
        return len(self._records)
