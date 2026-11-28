"""Fixed pool of provider worker threads with a BOUNDED, cancellable backlog.

* The backlog is capped (``max_pending``) independently of the session cap: ``submit`` never blocks
  and raises ``SchedulerBusy`` when full, so callers can answer an explicit busy before accepting
  work (or fail an already accepted turn with a safe error) instead of queueing without bound.
* A ticket that has not started can be cancelled and is removed from the backlog immediately, so
  session create/delete churn while all workers are blocked cannot accumulate dead work.
* Work that is already running (a blocking provider call) cannot be stopped; it only ever occupies
  one of the fixed workers.
"""
from __future__ import annotations

from collections import deque
import logging
import threading
from typing import Callable

LOG = logging.getLogger(__name__)
DEFAULT_MAX_PENDING = 8


class SchedulerBusy(RuntimeError):
    """The bounded backlog is full; nothing was queued."""


class SchedulerClosed(RuntimeError):
    """The scheduler was shut down; nothing was queued."""


class Ticket:
    def __init__(self, fn: Callable[[], None]) -> None:
        self.fn = fn
        self.state = "pending"  # pending -> running -> done | cancelled


class GenerationScheduler:
    def __init__(self, workers: int = 2, name: str = "beecurious-provider",
                 max_pending: int = DEFAULT_MAX_PENDING) -> None:
        self._workers = max(1, int(workers))
        self._max_pending = max(1, int(max_pending))
        self._name = name
        self._pending: deque[Ticket] = deque()
        self._threads: list[threading.Thread] = []
        self._cond = threading.Condition()
        self._closed = False

    @property
    def workers(self) -> int:
        return self._workers

    @property
    def max_pending(self) -> int:
        return self._max_pending

    @property
    def pending_count(self) -> int:
        with self._cond:
            return len(self._pending)

    def has_capacity(self) -> bool:
        with self._cond:
            return not self._closed and len(self._pending) < self._max_pending

    def submit(self, fn: Callable[[], None]) -> Ticket:
        with self._cond:
            if self._closed:
                raise SchedulerClosed("scheduler is shut down")
            if len(self._pending) >= self._max_pending:
                raise SchedulerBusy("provider backlog is full")
            if not self._threads:
                for index in range(self._workers):
                    thread = threading.Thread(
                        target=self._loop, name=f"{self._name}-{index}", daemon=True)
                    self._threads.append(thread)
                    thread.start()
            ticket = Ticket(fn)
            self._pending.append(ticket)
            self._cond.notify()
            return ticket

    def cancel(self, ticket: Ticket) -> bool:
        """Remove a not-yet-started ticket. False if it already started (cannot be stopped)."""
        with self._cond:
            if ticket.state != "pending":
                return False
            ticket.state = "cancelled"
            try:
                self._pending.remove(ticket)
            except ValueError:
                pass
            return True

    def shutdown(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            for ticket in self._pending:
                ticket.state = "cancelled"
            self._pending.clear()
            self._cond.notify_all()

    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                ticket = self._pending.popleft()
                ticket.state = "running"
            try:
                ticket.fn()
            except Exception:  # a job failure must never kill a pool worker
                LOG.exception("Provider worker job crashed")
            finally:
                ticket.state = "done"
