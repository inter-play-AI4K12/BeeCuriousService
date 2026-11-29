"""Agent sessions: reserve / generate / commit with a fenced, ordered, idempotent turn queue.

Locking model (read this before changing anything)
--------------------------------------------------
* ``AgentSession.lock`` is ONE short re-entrant state lock (``execution_lock`` is an alias kept
  for older callers). It is held only for in-memory state changes. It is NEVER held while the
  model provider runs and never while waiting for another thread.
* A model turn is: reserve (lock: gate check, build prompt, snapshot chain pointer + confirmed
  memory) -> provider call on a fixed worker thread (no lock) -> commit (lock: re-check the
  gate, then advance the response chain, fold memory and issue commands atomically).
* The commit gate (``Job.gate_open`` + epoch + retired flag + active token + deadline + closed)
  is closed atomically by epoch replacement, cancellation, session delete/expiry and deadline
  expiry. A provider thread that later returns is discarded and cannot touch session state.
* One provider call per session at a time: a cancelled/expired job keeps the per-session slot
  until its provider thread actually returns (urllib read limits bound that to the model
  timeout), so a restarting client cannot pile blocked calls onto the fixed worker pool.
* Lock order: store lock and session lock are never nested in that direction; the scheduler
  and ledger are only touched under the session lock and never call back into it.
"""
from collections import deque
from dataclasses import dataclass, field
import logging
from threading import Event, RLock
import time
from typing import Any, Callable
from uuid import uuid4

from beecurious_service.agents.base import AgentProfile
from beecurious_service.agents.registry import AgentProfileRegistry
from beecurious_service.errors import classify_failure
from beecurious_service.ledger import PENDING_STATUSES, EventLedger, EventRecord
from beecurious_service.models import AgentCommand
from beecurious_service.protocol import (
    PROTOCOL_VERSION,
    ProtocolError,
    canonical_event_id,
    event_response,
    parse_event_envelope,
    parse_garden_revision,
    parse_reconcile,
)
from beecurious_service.providers import GENERATION_DEADLINE, AgentProvider
from beecurious_service.scheduler import GenerationScheduler, SchedulerBusy, SchedulerClosed, Ticket
from beecurious_service.telemetry import LokiTelemetry, TelemetryEvent


LOG = logging.getLogger(__name__)
STATIONARY_SECONDS = 60.0
STATIONARY_HISTORY_SECONDS = 75.0
STATIONARY_TOLERANCE = 0.1
MAX_SNAPSHOT_HISTORY = 120
# Cap on TERMINAL command history only. Nonterminal (accepted, unacknowledged) commands are
# retained separately and are bounded by admission (MAX_NONTERMINAL_COMMANDS), never evicted.
MAX_COMMAND_HISTORY = 500
MAX_NONTERMINAL_COMMANDS = 1000
MAX_PENDING_TURNS = 4  # accepted turns WAITING behind the one active turn
# How many confirmed-heard scripted lines to carry into the next LLM call as Bip's own prior turns.
MAX_SCRIPTED_MEMORY = 20
LEGACY_BUDGET_S = 20.0  # untagged (v1) requests get the same 20 s event budget as v2
LEGACY_WAIT_GRACE_S = 5.0

TERMINAL_COMMAND_STATES = frozenset({"completed", "failed", "cancelled", "text_only", "lost"})
# Outcomes that mean the player actually received the line (audio finished, or shown as text).
DELIVERED_COMMAND_STATES = frozenset({"completed", "text_only"})

# Game events that should trigger an immediate LLM reaction when they arrive
# inside an agent_tick heartbeat (rather than being recorded silently).
# Note: player kicks are handled instantly on the mod side (no LLM), so they
# are intentionally not listed here. activity_context (improv) is gated by the
# BIP_LLM_IMPROV feature flag — see reactive_event_types().
REACTIVE_EVENT_TYPES = {"activity_narration", "activity_context"}


def reactive_event_types() -> set[str]:
    """Event types we react to, honouring the current feature flags."""
    from beecurious_service.features import get_features

    types = {"activity_narration"}
    if get_features().llm_improv:
        types.add("activity_context")
    return types


class _StaleExecution(Exception):
    """The commit gate for this job is closed (replaced, cancelled, deleted or expired)."""

    def __init__(self, reason: str = "cancelled") -> None:
        super().__init__(reason)
        self.reason = reason


class SessionCapacityError(RuntimeError):
    """The store already holds the configured maximum number of sessions."""


class _SafeFormat(dict):
    """dict for str.format_map that leaves unknown placeholders untouched."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


@dataclass(frozen=True)
class PositionSample:
    received_at: float
    game_tick: int
    position: tuple[float, float, float]


@dataclass
class TrackedCommand:
    command: AgentCommand
    state: str = "issued"
    log_metadata: dict[str, str] = field(default_factory=dict)
    epoch: int = 0
    event_id: str | None = None
    # Verbatim scripted line awaiting delivery confirmation (memory is only fed by confirmed lines).
    line: str | None = None
    garden_revision: int = 0
    delivery_uncertain: bool = False


@dataclass(frozen=True)
class ExecutionReport:
    current: str | None
    queued: list[str]
    completed: list[str]
    failed: list[str]
    cancelled: list[str]
    text_only: list[str]


@dataclass(eq=False)
class Job:
    """One accepted semantic turn. Identity-compared; the gate flag is guarded by session.lock."""
    token: int
    epoch: int
    event: dict[str, Any]
    context: str
    deadline: float
    record: EventRecord | None = None
    legacy: bool = False
    inline: bool = False
    accepted_at: float = 0.0
    state: str = "queued"  # queued -> dispatched -> running -> done
    gate_open: bool = True
    close_reason: str | None = None
    snapshot: dict[str, Any] | None = None
    execution: dict[str, Any] | None = None
    can_nudge: bool = True
    lost: list[str] = field(default_factory=list)
    new_commands: list[dict[str, Any]] = field(default_factory=list)
    issued_command_ids: list[str] = field(default_factory=list)
    degraded: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: BaseException | None = None
    finished: Event = field(default_factory=Event)
    generation_id: str = field(default_factory=lambda: str(uuid4()))
    input_id: str | None = None
    # Garden revision this turn was built against (see AgentSession.garden_revision).
    garden_revision: int = 0
    revision_provided: bool = False
    ticket: Ticket | None = None


@dataclass
class AgentSession:
    """Agent state and telemetry correlation for one Fabric agent session."""
    agent_session_id: str
    game_session_id: str
    participant_id: str | None
    telemetry_enabled: bool
    profile: AgentProfile
    provider: AgentProvider
    telemetry: LokiTelemetry
    previous_response_id: str | None = None
    stationary_alerted: bool = False
    snapshots: deque[dict[str, Any]] = field(
        default_factory=lambda: deque(maxlen=MAX_SNAPSHOT_HISTORY),
        repr=False,
    )
    positions: deque[PositionSample] = field(
        default_factory=lambda: deque(maxlen=MAX_SNAPSHOT_HISTORY),
        repr=False,
    )
    commands: dict[str, TrackedCommand] = field(default_factory=dict, repr=False)
    command_order: deque[str] = field(default_factory=deque, repr=False)
    delivery_history: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=20), repr=False)
    # DEPRECATED legacy list of unconfirmed scripted lines. Nothing in the service writes it any
    # more (delivery-aware memory uses TrackedCommand.line + heard_scripted); it is kept so direct
    # writers keep working, is cleared on restart, and is folded like confirmed memory.
    scripted_lines_pending: list[str] = field(default_factory=list, repr=False)
    # Scripted lines CONFIRMED heard/displayed but not yet folded into the model's response chain.
    # Retained across restart; unconfirmed/cancelled/failed lines are never added.
    heard_scripted: list[tuple[int, str]] = field(default_factory=list, repr=False)
    # Activity of the most recent activity_beat (e.g. "observe", "pollinate", "recommend"); lets
    # activity-aware profiles change stance per activity within one carried session.
    current_activity: str | None = None
    lock: Any = field(default_factory=RLock, repr=False)
    execution_epoch: int = 0
    _execution_retired: bool = field(default=False, repr=False)
    _state_epoch: int = field(default=0, repr=False)

    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    scheduler: Any = field(default=None, repr=False)
    diagnostics: Any = field(default=None, repr=False)
    ledger: EventLedger = field(default_factory=EventLedger, repr=False)
    max_pending_turns: int = MAX_PENDING_TURNS
    # Garden revision (rewind/restore counter) last reported by the client. Resets to 0 with a
    # new game epoch. A change closes the commit gate of every turn built on an older revision
    # and cancels not-yet-scheduled commands; committed conversation memory is untouched.
    garden_revision: int = 0
    closed: bool = False
    last_active: float = 0.0
    _heard_seq: int = field(default=0, repr=False)
    _token_seq: int = field(default=0, repr=False)
    _queue: deque = field(default_factory=deque, repr=False)
    _active: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.last_active = self.clock()

    @property
    def session_id(self) -> str:
        """Backward-compatible alias for the public agent session identifier."""
        return self.agent_session_id

    @property
    def execution_lock(self) -> Any:
        """Backward-compatible alias: the single short state lock."""
        return self.lock

    # ------------------------------------------------------------------ plumbing

    def _touch(self) -> None:
        self.last_active = self.clock()

    def _diag(self, phase: str, job: Job | None = None, **fields: Any) -> None:
        if self.diagnostics is None:
            return
        # Explicit study/service join keys (the strict allowlist in diagnostics drops the rest).
        merged: dict[str, Any] = {
            "game_session_id": self.game_session_id,
            "agent_session_id": self.agent_session_id,
            "execution_epoch": self.execution_epoch,
        }
        if job is not None:
            merged["execution_epoch"] = job.epoch
            merged["generation_id"] = job.generation_id
            if job.input_id:
                merged["input_id"] = job.input_id
            if job.revision_provided:
                merged["garden_revision"] = job.garden_revision
            if job.record is not None:
                merged["event_id"] = job.record.event_id
                merged["seq"] = job.record.sequence
        merged.update(fields)
        self.diagnostics.record(phase, **merged)

    def _get_scheduler(self) -> GenerationScheduler:
        if self.scheduler is None:
            self.scheduler = GenerationScheduler(2)
        return self.scheduler

    @staticmethod
    def _validate_execution_epoch(epoch: object) -> None:
        if type(epoch) is not int or not 1 <= epoch <= 2**63 - 1:
            raise ValueError("execution_epoch must be a positive Java long")

    @staticmethod
    def _normalize_event(event: object) -> dict[str, Any]:
        if not isinstance(event, dict):
            raise ValueError("event must be an object")
        normalized = {str(key).lower(): value for key, value in event.items()}
        event_type = normalized.get("event_type")
        if not isinstance(event_type, str):
            raise ValueError("event.event_type must be a string")
        normalized["event_type"] = event_type.lower()
        return normalized

    # ------------------------------------------------------------------ epochs / gates

    def _admit_epoch_locked(self, epoch: int) -> bool:
        """True if work for ``epoch`` may proceed; adopts a newer epoch (never waits)."""
        if self.closed:
            return False
        if (epoch < self.execution_epoch
                or (epoch == self.execution_epoch and self._execution_retired)):
            return False
        if epoch > self.execution_epoch:
            self.execution_epoch = epoch
            self._execution_retired = False
        if epoch != self._state_epoch:
            self._reset_state_for_epoch_locked(epoch)
        return True

    def _reset_state_for_epoch_locked(self, epoch: int) -> None:
        # Close every old-game gate FIRST so a still-running provider call cannot commit.
        self._cancel_jobs_locked("epoch_replaced", below=epoch)
        self._cancel_commands_locked()
        self.delivery_history.extend(self._delivery_facts_locked())
        self.commands.clear()
        self.command_order.clear()
        self.snapshots.clear()
        self.positions.clear()
        self.stationary_alerted = False
        self.current_activity = None
        # Unconfirmed lines may have been cancelled before playback. Committed response chain and
        # CONFIRMED heard lines (heard_scripted) are conversation memory and are retained.
        self.scripted_lines_pending.clear()
        # A new game has its own garden; revisions restart at 0.
        self.garden_revision = 0
        self._state_epoch = epoch

    def _adopt_revision_locked(self, revision: int) -> bool:
        """Adopt a client garden revision. Returns False if it is older than the current one.

        A NEWER revision means the garden was rewound/restored: every turn built on an older
        revision loses its commit gate and not-yet-scheduled commands of older revisions are
        cancelled (the old model context describes a garden that no longer exists). Confirmed
        scripted memory, the response chain and the execution epoch are deliberately untouched.
        """
        if revision < self.garden_revision:
            return False
        if revision == self.garden_revision:
            return True
        self.garden_revision = revision
        jobs = list(self._queue)
        if self._active is not None:
            jobs.append(self._active)
        for job in jobs:
            if job.garden_revision < revision:
                self._close_gate_locked(job, "garden_revision_changed")
        for tracked in self.commands.values():
            if tracked.garden_revision < revision and tracked.state == "issued":
                tracked.state = "cancelled"
                tracked.delivery_uncertain = True
                tracked.line = None
        self._diag("garden_revision", reason="garden_revision_changed")
        self._pump_locked()
        return True

    def cancel_execution(self, epoch: object) -> bool:
        """Retire execution promptly, retaining its committed conversation history.

        Never waits for a provider call: the commit gate is closed atomically. A delayed old
        cancellation cannot stop a newer game.
        """
        self._validate_execution_epoch(epoch)
        with self.lock:
            self._touch()
            if epoch < self.execution_epoch:
                return False
            self.execution_epoch = epoch
            self._execution_retired = True
            self._cancel_jobs_locked("execution_cancelled", upto=epoch)
            self._cancel_commands_locked()
            self._diag("execution_cancelled")
            return True

    def close(self, reason: str = "session_closed") -> None:
        """Mark the session closed: all gates shut atomically; late results are discarded."""
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self._cancel_jobs_locked(reason)
            self._cancel_commands_locked()
            self._diag("session_closed", reason=reason)

    def _cancel_jobs_locked(self, reason: str, *, below: int | None = None,
                            upto: int | None = None) -> None:
        jobs = list(self._queue)
        if self._active is not None:
            jobs.append(self._active)
        for job in jobs:
            if below is not None and job.epoch >= below:
                continue
            if upto is not None and job.epoch > upto:
                continue
            self._close_gate_locked(job, reason)
        # A cancelled-before-start job frees the session slot at once; start the next waiter.
        self._pump_locked()

    def _cancel_commands_locked(self) -> None:
        for tracked in self.commands.values():
            if tracked.state not in TERMINAL_COMMAND_STATES:
                tracked.state = "cancelled"
                tracked.delivery_uncertain = True
            tracked.line = None

    def _cancel_job_issued_locked(self, job: Job) -> bool:
        """Never leave a failed turn's undispatched prefix available for later reconcile.

        Already scheduled or terminal actions may have reached the player; leave their final
        report authoritative. Any issued prefix makes regeneration unsafe to retry blindly.
        """
        for command_id in job.issued_command_ids:
            tracked = self.commands.get(command_id)
            if tracked is not None and tracked.state == "issued":
                tracked.state = "cancelled"
                tracked.delivery_uncertain = True
                tracked.line = None
        return bool(job.issued_command_ids)

    def _close_gate_locked(self, job: Job, reason: str) -> None:
        if not job.gate_open:
            return
        job.gate_open = False
        job.close_reason = reason
        partial = self._cancel_job_issued_locked(job)
        self._diag("gate_closed", job, reason=reason)
        record = job.record
        if record is not None and not record.terminal:
            if reason == "deadline_exceeded":
                self.ledger.finish(record, "failed",
                                   error={"code": "deadline_exceeded", "retryable": not partial,
                                          **({"partial_execution": True} if partial else {})})
            elif reason in ("service_shutdown", "server_busy"):
                self.ledger.finish(record, "failed", error={"code": reason, "retryable": True})
            else:
                self.ledger.finish(record, "cancelled", error={"code": reason, "retryable": False})
        if job.state == "queued":
            try:
                self._queue.remove(job)
            except ValueError:
                pass
            job.state = "done"
            job.finished.set()
        elif job.state == "dispatched" and job.ticket is not None:
            # Accepted by the scheduler but not started: take it back out of the bounded backlog
            # so cancelled/deleted sessions cannot accumulate dead work while workers are busy.
            if self._get_scheduler().cancel(job.ticket):
                job.state = "done"
                job.finished.set()
                if self._active is job:
                    self._active = None

    def _require_gate_locked(self, job: Job) -> None:
        """Raise _StaleExecution unless this job may still change session state."""
        if not job.gate_open:
            raise _StaleExecution(job.close_reason or "cancelled")
        if self.closed:
            self._close_gate_locked(job, "session_closed")
            raise _StaleExecution("session_closed")
        if job.epoch != self.execution_epoch or self._execution_retired:
            self._close_gate_locked(job, "epoch_replaced")
            raise _StaleExecution("epoch_replaced")
        if job.garden_revision != self.garden_revision:
            self._close_gate_locked(job, "garden_revision_changed")
            raise _StaleExecution("garden_revision_changed")
        if not job.inline:
            if self._active is not job:
                self._close_gate_locked(job, "stale_token")
                raise _StaleExecution("stale_token")
            if self.clock() >= job.deadline:
                self._close_gate_locked(job, "deadline_exceeded")
                raise _StaleExecution("deadline_exceeded")

    def _expire_due_locked(self) -> None:
        now = self.clock()
        jobs = list(self._queue)
        if self._active is not None:
            jobs.append(self._active)
        for job in jobs:
            if job.gate_open and not job.inline and now >= job.deadline:
                self._close_gate_locked(job, "deadline_exceeded")
        self._pump_locked()

    def is_idle_expired(self, now: float, ttl: float) -> bool:
        with self.lock:
            busy = self._active is not None or bool(self._queue)
            return not busy and now - self.last_active > ttl

    # ------------------------------------------------------------------ public entry points

    def handle_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Legacy (untagged, v1) synchronous event API.

        The turn still goes through the ordered, fenced queue, but the caller waits for it.
        Epochs are process-monotonic positive Java longs. Legacy callers (no epoch) remain
        supported until a session first receives an epoch; they cannot re-enter that session
        afterwards. Epoch adoption never waits for an in-flight model call.
        """
        epoch = payload.get("execution_epoch", 0)
        if "execution_epoch" in payload:
            self._validate_execution_epoch(epoch)
        event = self._normalize_event(payload.get("event"))
        context = payload.get("context", "")
        empty: dict[str, Any] = {"commands": []}
        if epoch:
            empty["execution_epoch"] = epoch
        with self.lock:
            self._touch()
            self._expire_due_locked()
            if not self._admit_epoch_locked(epoch):
                return empty
            route = self._route_event(event, context)
            if route == "queue":
                self._admit_queue_locked({})
            job = self._new_job(event, context, epoch, record=None, budget_s=LEGACY_BUDGET_S,
                                legacy=True)
            self._start_job_locked(job, route)
        if not job.finished.is_set():
            remaining = max(0.0, job.deadline - self.clock())
            if not job.finished.wait(remaining + LEGACY_WAIT_GRACE_S):
                with self.lock:
                    self._close_gate_locked(job, "deadline_exceeded")
                raise TimeoutError("generation deadline exceeded")
        if job.error is not None:
            raise job.error
        if job.result is not None and job.gate_open:
            result = dict(job.result)
            if epoch:
                result["execution_epoch"] = epoch
            return result
        return empty

    def submit_event(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Protocol v2 tagged event: idempotent, ordered, asynchronous. Returns (http, body)."""
        env = parse_event_envelope(payload)
        echo = {"execution_epoch": env.epoch, "event_id": env.event_id, "sequence": env.sequence}
        with self.lock:
            self._touch()
            self._expire_due_locked()
            if self.closed:
                raise ProtocolError(404, "session_not_found", "session is closed")
            existing = self.ledger.get(env.event_id)
            if existing is not None:
                if existing.fingerprint != env.fingerprint:
                    raise ProtocolError(
                        409, "event_id_conflict",
                        "event_id was already used for different content",
                        echo={**echo, "status": "rejected"})
                self._diag("event_duplicate", event_id=env.event_id, seq=env.sequence)
                return self._record_response_locked(existing)
            if not self._admit_epoch_locked(env.epoch):
                return 200, event_response(
                    env.epoch, env.event_id, env.sequence, "cancelled",
                    error={"code": "stale_epoch", "retryable": False})
            if env.garden_revision is not None:
                echo["garden_revision"] = env.garden_revision
                if not self._adopt_revision_locked(env.garden_revision):
                    # Built against a garden that has since been restored: never accepted.
                    return 200, event_response(
                        env.epoch, env.event_id, env.sequence, "cancelled",
                        error={"code": "stale_garden_revision", "retryable": False},
                        extra={"garden_revision": env.garden_revision})
            if env.sequence <= self.ledger.max_sequence(env.epoch):
                raise ProtocolError(
                    409, "sequence_not_increasing",
                    "unknown event_id with a sequence at or below an accepted one "
                    "(possibly evicted after the retention window); not regenerated",
                    echo={**echo, "status": "rejected"})
            event = self._normalize_event(env.event)
            route = self._route_event(event, env.context)
            if route == "queue":
                self._admit_queue_locked({**echo, "status": "rejected"})
            record = self.ledger.register(env.event_id, env.epoch, env.sequence, env.fingerprint,
                                          env.garden_revision)
            job = self._new_job(event, env.context, env.epoch, record=record,
                                budget_s=env.budget_ms / 1000.0, legacy=False,
                                revision_provided=env.garden_revision is not None)
            self._diag("event_accepted", job, route=route, budget_ms=env.budget_ms)
            self._start_job_locked(job, route)
            return self._record_response_locked(record)

    def poll_event(self, raw_event_id: str, epoch: int) -> tuple[int, dict[str, Any]]:
        """Poll an accepted event without generating anything."""
        event_id = canonical_event_id(raw_event_id)
        with self.lock:
            self._touch()
            self._expire_due_locked()
            record = self.ledger.get(event_id)
            if record is None:
                raise ProtocolError(404, "event_not_found",
                                    "unknown or expired event_id; it is not regenerated")
            if record.epoch != epoch:
                raise ProtocolError(409, "epoch_mismatch", "execution_epoch does not match event")
            return self._record_response_locked(record)

    def reconcile(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Fast, model-free status reconciliation. Safe while a provider call is blocked.

        Records the snapshot and delivery statuses and returns unacknowledged commands. It
        never generates commands (no model, no prepared beats, no stationary nudge) and it does
        not process snapshot game_events: those travel the ordered /events agent_tick lane.
        """
        epoch, snapshot, execution = parse_reconcile(payload)
        started = time.monotonic()
        base = {"protocol_version": PROTOCOL_VERSION, "execution_epoch": epoch}
        with self.lock:
            self._touch()
            self._expire_due_locked()
            if self.closed:
                raise ProtocolError(404, "session_not_found", "session is closed")
            if not self._admit_epoch_locked(epoch):
                return {**base, "status": "cancelled", "commands": [],
                        "error": {"code": "stale_epoch", "retryable": False}}
            self._validate_snapshot(snapshot, require_events=False)
            self._parse_execution(execution)
            revision_provided = snapshot.get("garden_revision") is not None
            self._record_snapshot(snapshot, require_events=False)
            failed, lost = self._reconcile_execution(execution)
            self._emit_failed(failed, snapshot)
            outstanding = self._outstanding_commands(execution)
            pending = [{"event_id": r.event_id, "sequence": r.sequence, "status": r.status}
                       for r in self.ledger.pending()]
            revision_now = self.garden_revision
            self._diag("reconcile", dur_ms=round((time.monotonic() - started) * 1000),
                       outstanding=len(outstanding), lost=len(lost), pending=len(pending))
        body: dict[str, Any] = {**base, "status": "ok", "commands": outstanding,
                                "pending_events": pending, "pending_turns": len(pending)}
        if revision_provided:
            body["garden_revision"] = revision_now
        if lost:
            body["lost_command_ids"] = lost
            body["recovery"] = "queue_lost"
        return body

    # ------------------------------------------------------------------ job planning

    def _new_job(self, event: dict[str, Any], context: str, epoch: int, *,
                 record: EventRecord | None, budget_s: float, legacy: bool,
                 revision_provided: bool = False) -> Job:
        self._token_seq += 1
        now = self.clock()
        raw_input_id = event.get("log_input_id")
        return Job(token=self._token_seq, epoch=epoch, event=event, context=context,
                   deadline=now + budget_s, record=record, legacy=legacy, accepted_at=now,
                   # Built against the garden as it is right now (adopted just before for tagged
                   # events that provided a revision).
                   garden_revision=self.garden_revision, revision_provided=revision_provided,
                   input_id=raw_input_id if isinstance(raw_input_id, str) else None)

    def _route_event(self, event: dict[str, Any], context: Any) -> str:
        """Validate and decide: 'inline' (instant, no provider) or 'queue' (ordered turn)."""
        event_type = event["event_type"]
        if event_type == "agent_tick":
            snapshot = event.get("snapshot")
            execution = event.get("execution")
            if not isinstance(snapshot, dict):
                raise ValueError("agent_tick.snapshot must be an object")
            if not isinstance(execution, dict):
                raise ValueError("agent_tick.execution must be an object")
            self._validate_snapshot(snapshot)
            self._parse_execution(execution)
            events = snapshot.get("game_events") or []
            if not any(self._is_ordered_event(e) for e in events):
                return "inline"
            busy = self._active is not None or bool(self._queue)
            if busy or any(self._event_needs_provider(e) for e in events):
                return "queue"
            return "inline"
        if event_type in ("game_start", "game_end") and self.profile.beat_driven:
            return "inline"
        if not isinstance(context, str):
            raise ValueError("context must be a string")
        return "queue"

    def _is_ordered_event(self, game_event: dict[str, Any]) -> bool:
        event_type = game_event.get("event_type")
        return event_type == "activity_beat" or event_type in reactive_event_types()

    def _event_needs_provider(self, game_event: dict[str, Any]) -> bool:
        from beecurious_service import activities
        from beecurious_service.features import get_features

        event_type = game_event.get("event_type")
        if event_type in reactive_event_types():
            return True
        if event_type != "activity_beat":
            return False
        details = game_event.get("details") or {}
        activity, beat_name = details.get("activity"), details.get("beat")
        if not isinstance(activity, str) or not isinstance(beat_name, str):
            return False
        features = get_features()
        beat = activities.resolve(activity, beat_name, features)
        return bool(beat and beat.improv and features.llm_improv and not beat.scripted_only)

    def _admit_queue_locked(self, echo: dict[str, Any]) -> None:
        # A turn that would start immediately needs room in the GLOBAL bounded backlog; reject
        # visibly now rather than accept work that cannot be scheduled.
        starts_now = self._active is None and not self._queue
        if (len(self._queue) >= self.max_pending_turns
                or self._nonterminal_command_count() >= MAX_NONTERMINAL_COMMANDS
                or (starts_now and not self._get_scheduler().has_capacity())):
            self._diag("event_rejected", code="busy", waiting=len(self._queue))
            raise ProtocolError(429, "busy", "too many turns are waiting; retry later",
                                retryable=True, echo=echo)

    def _nonterminal_command_count(self) -> int:
        return sum(1 for t in self.commands.values() if t.state not in TERMINAL_COMMAND_STATES)

    def _start_job_locked(self, job: Job, route: str) -> None:
        if route == "inline":
            job.inline = True
            job.can_nudge = self._active is None and not self._queue
            try:
                result = self._run_inline_locked(job)
            except _StaleExecution as exc:
                self._finish_stale_locked(job, exc)
            except Exception as exc:
                self._finish_error_locked(job, exc)
            else:
                self._finish_ok_locked(job, result)
            job.finished.set()
            return
        if job.event["event_type"] == "agent_tick":
            # Status reconciliation is immediate; only event reactions wait their turn.
            self._ingest_tick_locked(job)
        self._queue.append(job)
        self._pump_locked()

    def _run_inline_locked(self, job: Job) -> dict[str, Any]:
        if job.event["event_type"] == "agent_tick":
            self._ingest_tick_locked(job)
            return self._run_tick(job)
        # Beat-driven Bip greets via the scripted intro beat and says goodbye via the scripted
        # "complete"/"garden_died" beats, so the game_start/game_end LLM calls are pure dead
        # weight (and game_end would stack a second, unplanned farewell). Skip both entirely.
        return {"commands": [], "interaction_id": str(uuid4())}

    def _pump_locked(self) -> None:
        while self._active is None and self._queue and not self.closed:
            job = self._queue.popleft()
            if not job.gate_open:
                continue
            if self.clock() >= job.deadline:
                self._close_gate_locked(job, "deadline_exceeded")
                job.state = "done"
                job.finished.set()
                continue
            self._active = job
            job.state = "dispatched"
            try:
                job.ticket = self._get_scheduler().submit(lambda j=job: self._run_job(j))
            except (SchedulerBusy, SchedulerClosed) as exc:
                # The turn was already accepted: it ends in an explicit, retryable terminal
                # failure (never silently lost). Legacy callers get the same busy error.
                self._active = None
                job.state = "queued"  # let the gate close treat it as unstarted
                reason = "server_busy" if isinstance(exc, SchedulerBusy) else "service_shutdown"
                if job.legacy:
                    job.error = ProtocolError(
                        429 if reason == "server_busy" else 503, "busy" if reason == "server_busy"
                        else "service_shutdown", "provider backlog is full; retry later",
                        retryable=True)
                self._close_gate_locked(job, reason)
                job.state = "done"
                job.finished.set()
                continue
            break

    # ------------------------------------------------------------------ job execution

    def _run_job(self, job: Job) -> None:
        try:
            with self.lock:
                if not job.gate_open or self.closed:
                    raise _StaleExecution(job.close_reason or "session_closed")
                if self.clock() >= job.deadline:
                    self._close_gate_locked(job, "deadline_exceeded")
                    raise _StaleExecution("deadline_exceeded")
                job.state = "running"
                if job.record is not None:
                    self.ledger.mark_running(job.record)
                queue_ms = round((self.clock() - job.accepted_at) * 1000)
            self._diag("job_start", job, queue_ms=queue_ms)
            if job.event["event_type"] == "agent_tick":
                result = self._run_tick(job)
            else:
                result = self._run_generic(job)
            with self.lock:
                self._finish_ok_locked(job, result)
        except _StaleExecution as exc:
            with self.lock:
                self._finish_stale_locked(job, exc)
        except Exception as exc:
            with self.lock:
                self._finish_error_locked(job, exc)
        finally:
            with self.lock:
                if self._active is job:
                    self._active = None
                self._touch()
                self._pump_locked()
            self._diag("job_end", job, result=job.record.status if job.record else "done",
                       total_ms=round((self.clock() - job.accepted_at) * 1000))
            job.finished.set()

    def _finish_ok_locked(self, job: Job, result: dict[str, Any]) -> None:
        self._require_gate_locked(job)
        job.state = "done"
        if job.degraded:
            result["degraded"] = list(job.degraded)
        job.result = result
        if job.record is not None:
            extra = {key: result[key] for key in ("interaction_id", "degraded", "lost_command_ids")
                     if key in result}
            self.ledger.finish(job.record, "completed", commands=list(result["commands"]),
                               extra=extra)

    def _finish_stale_locked(self, job: Job, exc: _StaleExecution) -> None:
        job.state = "done"
        if job.record is not None and not job.record.terminal:
            self.ledger.finish(job.record, "cancelled",
                               error={"code": job.close_reason or exc.reason, "retryable": False})

    def _finish_error_locked(self, job: Job, exc: BaseException) -> None:
        job.state = "done"
        job.error = exc
        code, retryable = classify_failure(exc)
        partial = self._cancel_job_issued_locked(job)
        job.gate_open = False
        job.close_reason = code
        LOG.warning("Turn failed session=%s code=%s type=%s", self.agent_session_id, code,
                    type(exc).__name__)
        if job.record is not None and not job.record.terminal:
            self.ledger.finish(job.record, "failed", error={"code": code,
                               "retryable": retryable and not partial,
                               **({"partial_execution": True} if partial else {})})

    def _record_response_locked(self, record: EventRecord) -> tuple[int, dict[str, Any]]:
        status = record.status
        extra = dict(record.extra)
        if record.garden_revision is not None:
            extra["garden_revision"] = record.garden_revision
        body = event_response(
            record.epoch, record.event_id, record.sequence, status,
            commands=record.commands if status == "completed" else [],
            error=record.error, extra=extra)
        return (202 if status in PENDING_STATUSES else 200), body

    # ------------------------------------------------------------------ turn bodies

    def _run_generic(self, job: Job) -> dict[str, Any]:
        event = job.event
        event_type = event["event_type"]
        LOG.info("Handling event session=%s profile=%s event_type=%s",
                 self.session_id, self.profile.profile_id, event_type)
        interaction_id = str(uuid4())
        self._emit("agent_event_received", interaction_id,
                   {"event": event, "context": job.context,
                    "agent_profile": self.profile.profile_id})
        started = time.monotonic()
        provider_event = {key: value for key, value in event.items() if key != "log_input_id"}
        try:
            result, commands = self._generate_and_commit(
                job,
                lambda: self._instructions(event_type, job.context),
                provider_event,
                lambda generated: list(generated.commands),
                origin="model",
                input_id=str(event.get("log_input_id", "")),
                interaction_id=interaction_id,
            )
        except _StaleExecution:
            raise
        except Exception as exc:
            self._emit("agent_event_failed", interaction_id,
                       {"event_type": event_type, "error_type": type(exc).__name__,
                        "duration_ms": round((time.monotonic() - started) * 1000)})
            raise
        self._emit_commands(interaction_id, event_type, commands, model=result.model,
                            response_id=result.response_id, usage=result.usage,
                            duration_ms=round((time.monotonic() - started) * 1000))
        return {"commands": commands, "interaction_id": interaction_id}

    def _ingest_tick_locked(self, job: Job) -> None:
        event = job.event
        snapshot, execution = event["snapshot"], event["execution"]
        self._record_snapshot(snapshot)
        failed, lost = self._reconcile_execution(execution)
        job.snapshot, job.execution, job.lost = snapshot, execution, lost
        # The tick's own snapshot is authoritative for the garden it describes.
        job.garden_revision = self.garden_revision
        self._emit_failed(failed, snapshot)

    def _run_tick(self, job: Job) -> dict[str, Any]:
        snapshot = job.snapshot or {}
        with self.lock:
            self._require_gate_locked(job)
            if self.profile.stationary_check and job.can_nudge:
                job.new_commands.extend(self._stationary_player_commands(job))
        self._reactive_event_commands(job, snapshot)
        with self.lock:
            self._require_gate_locked(job)
            outstanding = self._outstanding_commands(job.execution or {})
        if job.new_commands:
            self._emit_commands(None, "agent_tick", job.new_commands,
                                model="bip3-stationary-memory-check")
        result: dict[str, Any] = {"commands": outstanding}
        if job.lost:
            result["lost_command_ids"] = list(job.lost)
        return result

    def _emit_failed(self, failed_ids: list[str], snapshot: dict[str, Any]) -> None:
        if failed_ids:
            self._emit("agent_commands_failed", None,
                       {"command_ids": failed_ids, "game_tick": snapshot.get("game_tick"),
                        "agent_profile": self.profile.profile_id})

    # ------------------------------------------------------------------ reserve / generate / commit

    def _generate_and_commit(
        self,
        job: Job,
        instructions_fn: Callable[[], str],
        event: dict[str, Any],
        build_commands: Callable[[Any], list[AgentCommand]],
        *,
        origin: str,
        **metadata: str,
    ) -> tuple[Any, list[dict[str, Any]]]:
        """Reserve under the lock, call the provider WITHOUT it, commit only through the fence.

        The real response chain, scripted-memory and command book are untouched until the
        commit section re-validates the gate. A failed/stale provider call leaves them as-is
        (confirmed memory is kept for the next attempt).
        """
        if job.inline:
            raise AssertionError("inline turns must never call the provider")
        reserve_started = time.monotonic()
        with self.lock:
            reserved_at = time.monotonic()
            self._require_gate_locked(job)
            instructions = instructions_fn()
            previous_response_id = self.previous_response_id
            lines, upto_seq, legacy_count = self._memory_snapshot_locked()
            delivery = (list(self.delivery_history) + self._delivery_facts_locked())[-20:]
            # Generation is not proof of playback. Carry acknowledged execution facts as event
            # data, including cancelled replies retained in previous_response_id after restart.
            # Persona prompts and the provider's response chain are deliberately unchanged.
            provider_event = {**event, "execution_delivery": delivery} if delivery else dict(event)
        self._diag("reserve", job, lock_wait_ms=round((reserved_at - reserve_started) * 1000, 3),
                   lock_hold_ms=round((time.monotonic() - reserved_at) * 1000, 3))
        started = time.monotonic()
        # Providers that honour it clamp their connect/read budget to the time this job has
        # left (a turn that waited in the queue must not start a full-length request); mocks
        # ignore it and keep the plain generate() interface.
        deadline_token = GENERATION_DEADLINE.set(
            started + max(0.0, job.deadline - self.clock()))
        try:
            result = self.provider.generate(
                instructions=instructions,
                event=provider_event,
                previous_response_id=previous_response_id,
                prior_assistant_lines=lines,
            )
        except Exception as exc:
            self._diag("provider", job, dur_ms=round((time.monotonic() - started) * 1000),
                       code=classify_failure(exc)[0])
            raise
        finally:
            GENERATION_DEADLINE.reset(deadline_token)
        self._diag("provider", job, dur_ms=round((time.monotonic() - started) * 1000), code="ok")
        built = build_commands(result)
        commit_started = time.monotonic()
        with self.lock:
            commit_acquired = time.monotonic()
            try:
                self._require_gate_locked(job)
            except _StaleExecution as exc:
                self._diag("commit", job, result="rejected", reason=exc.reason,
                           lock_wait_ms=round((commit_acquired - commit_started) * 1000, 3))
                raise
            self.previous_response_id = result.response_id
            self._fold_memory_locked(upto_seq, legacy_count)
            commands = self._issue_commands_locked(job, built, origin=origin, **metadata)
        self._diag("commit", job, result="committed", command_count=len(commands),
                   lock_wait_ms=round((commit_acquired - commit_started) * 1000, 3),
                   lock_hold_ms=round((time.monotonic() - commit_acquired) * 1000, 3),
                   command_ids=",".join(c["command_id"] for c in commands[:8]),
                   input_id=metadata.get("input_id") or job.input_id)
        return result, commands

    def _memory_snapshot_locked(self) -> tuple[list[str] | None, int, int]:
        lines = [text for _, text in self.heard_scripted] + list(self.scripted_lines_pending)
        upto = self.heard_scripted[-1][0] if self.heard_scripted else 0
        return (lines or None), upto, len(self.scripted_lines_pending)

    def _delivery_facts_locked(self) -> list[dict[str, Any]]:
        facts: list[dict[str, Any]] = []
        for command_id in reversed(self.command_order):
            tracked = self.commands.get(command_id)
            if tracked is None or tracked.command.type != "say" or not tracked.command.args:
                continue
            facts.append({"command_id": command_id, "execution_epoch": tracked.epoch,
                          "text": tracked.command.args[0],
                          "outcome": ("cancelled_unconfirmed" if tracked.delivery_uncertain
                                      and tracked.state == "cancelled" else tracked.state),
                          "audio_confirmed": tracked.state == "completed"})
            if len(facts) == 20:
                break
        return list(reversed(facts))

    def _fold_memory_locked(self, upto_seq: int, legacy_count: int) -> None:
        """Lines handed to the model are now part of its chain; keep any heard meanwhile."""
        self.heard_scripted = [(seq, text) for seq, text in self.heard_scripted if seq > upto_seq]
        del self.scripted_lines_pending[:legacy_count]

    def _confirm_line_locked(self, tracked: TrackedCommand) -> None:
        if not tracked.line:
            return
        self._heard_seq += 1
        self.heard_scripted.append((self._heard_seq, tracked.line))
        tracked.line = None
        if len(self.heard_scripted) > MAX_SCRIPTED_MEMORY:
            del self.heard_scripted[:-MAX_SCRIPTED_MEMORY]

    # ------------------------------------------------------------------ beats & reactions

    def _reactive_event_commands(self, job: Job, snapshot: dict[str, Any]) -> None:
        """React to notable game events carried by an ordered agent_tick.

        Activity beats are Python-owned choreography; verbatim narration/context events go to the
        provider. Everything issues through the commit fence and appends to job.new_commands.
        """
        game_events = snapshot.get("game_events") or []
        allowed = reactive_event_types()
        legacy: list[dict[str, Any]] = []
        for event in game_events:
            event_type = event.get("event_type")
            if event_type == "activity_beat":
                job.new_commands.extend(self._activity_beat_commands(job, event))
            elif event_type in allowed:
                legacy.append(event)
        if legacy:
            job.new_commands.extend(self._legacy_reactive_commands(job, legacy))

    def _legacy_reactive_commands(self, job: Job, reactive: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Old path: forward verbatim activity_narration / activity_context to the LLM.

        On failure no dialogue is invented: the failure is recorded as a degraded reason.
        """
        event = {"event_type": reactive[0]["event_type"], "game_events": reactive}
        try:
            _, commands = self._generate_and_commit(
                job,
                lambda: self._instructions(event["event_type"], ""),
                event,
                lambda generated: list(generated.commands),
                origin="model",
            )
        except _StaleExecution:
            raise
        except Exception as exc:
            code, _ = classify_failure(exc)
            LOG.warning("Failed to generate reactive command for %s (%s)",
                        event["event_type"], code)
            job.degraded.append({"code": code, "source": "reactive_event",
                                 "event_type": event["event_type"]})
            return []
        return commands

    def _activity_beat_commands(self, job: Job, event: dict[str, Any]) -> list[dict[str, Any]]:
        """Turn one semantic activity_beat into commands via the Python beat registry."""
        from beecurious_service import activities
        from beecurious_service.features import get_features

        details = event.get("details") or {}
        activity = details.get("activity")
        beat_name = details.get("beat")
        if not isinstance(activity, str) or not isinstance(beat_name, str):
            return []
        with self.lock:
            self._require_gate_locked(job)
            if activity != "flow":
                # "flow" lines (portals, menus) sit between stages and don't change Bip's stance.
                self.current_activity = activity

        features = get_features()
        beat = activities.resolve(activity, beat_name, features)
        if beat is None:
            return []
        input_id = str(details.get("log_input_id", ""))

        if beat.improv and features.llm_improv and not beat.scripted_only:
            description = beat.improv.format_map(_SafeFormat(details))
            improv_event = {
                "event_type": "activity_context",
                "game_events": [
                    {"event_type": "activity_context", "details": {"description": description}}
                ],
            }

            def build(generated: Any) -> list[AgentCommand]:
                improv_commands = list(generated.commands)
                if beat.look_before:
                    flower_id = details.get("flower_id")
                    if flower_id is not None:
                        # Turn to the flower before the improvised reaction, then the LLM's fly_to.
                        improv_commands.insert(
                            0, AgentCommand("look_at", ["flower", str(int(flower_id))]))
                if beat.give_clocks:
                    # Sequenced last so the items land exactly when Bip finishes the spoken hand-off.
                    improv_commands.append(AgentCommand("give_clocks", []))
                return improv_commands

            try:
                _, issued = self._generate_and_commit(
                    job,
                    lambda: self._instructions("activity_context", self._snapshot_context()),
                    improv_event, build, origin="model",
                    activity=activity, beat=beat_name, input_id=input_id)
                return issued
            except _StaleExecution:
                raise
            except Exception as exc:
                code, _ = classify_failure(exc)
                LOG.warning("Failed to improvise beat %s/%s (%s); using its prepared lines",
                            activity, beat_name, code)
                job.degraded.append({"code": code, "source": "improv_beat",
                                     "beat": f"{activity}/{beat_name}",
                                     "fallback": "prepared_lines"})
                # Fall through to this beat's EXISTING prepared lines and choreography.

        # Scripted (or prepared fallback for an improv beat that failed / has improv disabled).
        # Order: look_at -> say_before ("Oh no!") -> fly over -> say -> give_clocks (if any).
        # Scripted lines may carry live game values via {placeholders} filled from the event
        # details. Each spoken line is remembered ONLY once its delivery is confirmed.
        commands: list[AgentCommand] = []
        fly_to = self._resolve_fly_to(beat.fly_to, details)
        say_before = self._fill(beat.say_before, details)
        say = self._fill(beat.say, details)
        if beat.look_before and fly_to:
            commands.append(AgentCommand("look_at", fly_to))
        if say_before:
            commands.append(AgentCommand("say", [say_before]))
        if fly_to:
            commands.append(AgentCommand("fly_to", fly_to))
        if say:
            commands.append(AgentCommand("say", [say]))
        if beat.give_clocks:
            commands.append(AgentCommand("give_clocks", []))
        if not commands:
            return []
        with self.lock:
            return self._issue_commands_locked(
                job, commands, origin="scripted", remember=True,
                activity=activity, beat=beat_name, input_id=input_id)

    @staticmethod
    def _fill(text: str | None, details: dict[str, Any]) -> str | None:
        """Substitute {placeholders} in a scripted line from the beat details (unknown keys kept)."""
        if not text:
            return text
        return text.format_map(_SafeFormat(details))

    @staticmethod
    def _resolve_fly_to(
        fly_to: tuple[str, ...] | None,
        details: dict[str, Any],
    ) -> list[str] | None:
        """Resolve a beat's fly_to, substituting ("flower", "@id") from details.flower_id."""
        if not fly_to:
            return None
        args = list(fly_to)
        if args[:1] == ["flower"] and len(args) == 2 and args[1] == "@id":
            flower_id = details.get("flower_id")
            if flower_id is None:
                return None
            return ["flower", str(int(flower_id))]
        return args

    def _snapshot_context(self) -> str:
        """Summarize the latest heartbeat so improvised beats can see the live game state."""
        if not self.snapshots:
            return ""
        latest = self.snapshots[-1]
        lines = [
            "GAME STATE (latest heartbeat):",
            f"- Diversity score: {round(latest.get('current_diversity', 0))}",
        ]
        flowers = (latest.get("flowers") or {}).get("items") or []
        for flower in flowers:
            if not isinstance(flower, dict):
                continue
            traits = flower.get("traits") or {}
            trait_text = ", ".join(
                f"{name.replace('_', ' ')} {value:.1f}"
                for name, value in traits.items()
                if isinstance(value, int | float)
            )
            status = "withered" if flower.get("withered") else "alive"
            lines.append(
                f"- Flower {flower.get('id')}: {flower.get('color')}, {status}"
                + (f", {trait_text}" if trait_text else "")
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------ snapshots & reconcile

    @staticmethod
    def _validate_snapshot(snapshot: dict[str, Any], *, require_events: bool = True) -> None:
        game_tick = snapshot.get("game_tick")
        if not isinstance(game_tick, int):
            raise ValueError("agent_tick.snapshot.game_tick must be an integer")
        current_diversity = snapshot.get("current_diversity")
        if (
            not isinstance(current_diversity, int | float)
            or isinstance(current_diversity, bool)
        ):
            raise ValueError(
                "agent_tick.snapshot.current_diversity must be a number"
            )
        game_events = snapshot.get("game_events")
        if game_events is None and not require_events:
            game_events = []
        if not isinstance(game_events, list) or not all(
            isinstance(item, dict)
            and isinstance(item.get("event_type"), str)
            and isinstance(item.get("game_tick"), int)
            and isinstance(item.get("details"), dict)
            for item in game_events
        ):
            raise ValueError(
                "agent_tick.snapshot.game_events must be a list of game events"
            )
        player = snapshot.get("player")
        if not isinstance(player, dict):
            raise ValueError("agent_tick.snapshot.player must be an object")
        if AgentSession._parse_position(player.get("position")) is None:
            raise ValueError(
                "agent_tick.snapshot.player.position must contain three numbers"
            )
        parse_garden_revision(snapshot.get("garden_revision"), "snapshot.garden_revision")

    def _record_snapshot(self, snapshot: dict[str, Any], *, require_events: bool = True) -> None:
        self._validate_snapshot(snapshot, require_events=require_events)
        revision = parse_garden_revision(snapshot.get("garden_revision"))
        if revision is not None:
            # Fresh client state: a newer revision shuts the gate on turns built on the old
            # garden; an older (late) one is ignored and never rolls the revision back.
            self._adopt_revision_locked(revision)
        normalized = dict(snapshot)
        normalized["received_at"] = time.time()
        self.snapshots.append(normalized)

        position = self._parse_position(snapshot["player"]["position"])
        assert position is not None
        now = time.monotonic()
        self.positions.append(PositionSample(now, snapshot["game_tick"], position))
        while (
            self.positions
            and now - self.positions[0].received_at > STATIONARY_HISTORY_SECONDS
        ):
            self.positions.popleft()

    @classmethod
    def _parse_execution(cls, execution: dict[str, Any]) -> ExecutionReport:
        return ExecutionReport(
            current=cls._optional_command_id(execution.get("current_command_id")),
            queued=cls._command_id_list(execution.get("queued_command_ids"), "queued_command_ids"),
            completed=cls._command_id_list(execution.get("completed_command_ids"),
                                           "completed_command_ids"),
            failed=cls._command_id_list(execution.get("failed_command_ids"), "failed_command_ids"),
            cancelled=cls._command_id_list(execution.get("cancelled_command_ids"),
                                           "cancelled_command_ids"),
            text_only=cls._command_id_list(execution.get("text_only_command_ids"),
                                           "text_only_command_ids"),
        )

    def _reconcile_execution(self, execution: dict[str, Any]) -> tuple[list[str], list[str]]:
        """Apply delivery outcomes. Returns (failed_ids, lost_ids).

        Terminal states are final. A command the client had scheduled but that is now neither
        queued/current nor terminal means the client's queue disappeared: it is marked ``lost``
        (never re-sent, so possibly-spoken speech is not replayed) and reported explicitly.
        Only confirmed outcomes (completed audio, or text-only displayed) feed scripted memory.
        """
        report = self._parse_execution(execution)
        for ids, state in ((report.completed, "completed"), (report.failed, "failed"),
                           (report.cancelled, "cancelled"), (report.text_only, "text_only")):
            for command_id in ids:
                tracked = self.commands.get(command_id)
                if tracked is None or tracked.state in TERMINAL_COMMAND_STATES:
                    continue
                tracked.state = state
                if state in DELIVERED_COMMAND_STATES:
                    self._confirm_line_locked(tracked)
                else:
                    tracked.line = None
        active = set(report.queued) | ({report.current} if report.current else set())
        lost: list[str] = []
        for command_id, tracked in self.commands.items():
            if tracked.state in TERMINAL_COMMAND_STATES:
                continue
            if command_id in active:
                tracked.state = "scheduled"
            elif tracked.state == "scheduled":
                tracked.state = "lost"
                tracked.line = None
                lost.append(command_id)
        self._trim_command_history_locked()
        return list(report.failed), lost

    def _stationary_player_commands(self, job: Job) -> list[dict[str, Any]]:
        stationary = self._is_stationary_for_window()
        if not stationary:
            self.stationary_alerted = False
            return []
        if self.stationary_alerted:
            return []

        self.stationary_alerted = True
        return self._issue_commands_locked(
            job,
            [
                AgentCommand(
                    "say",
                    ["You've been still a while. Want to explore somewhere new?"],
                )
            ], origin="scripted", beat="stationary_nudge"
        )

    def _is_stationary_for_window(self) -> bool:
        if len(self.positions) < 2:
            return False
        samples = list(self.positions)
        if samples[-1].received_at - samples[0].received_at < STATIONARY_SECONDS:
            return False

        origin = samples[0].position
        return all(
            abs(sample.position[index] - origin[index]) <= STATIONARY_TOLERANCE
            for sample in samples
            for index in range(3)
        )

    def _instructions(self, event_type: str, context: str) -> str:
        """Build the profile's instructions, passing the current activity when it wants it."""
        if self.profile.activity_aware:
            return self.profile.build_instructions(
                event_type, context, activity=self.current_activity)
        return self.profile.build_instructions(event_type, context)

    # ------------------------------------------------------------------ command book

    def _issue_commands_locked(
        self,
        job: Job,
        commands: list[AgentCommand],
        *, origin: str = "model", remember: bool = False, **metadata: str,
    ) -> list[dict[str, Any]]:
        """Issue commands through the commit fence; caller holds the session lock."""
        from beecurious_service.features import get_features

        self._require_gate_locked(job)
        remember = remember and get_features().scripted_memory
        issued: list[dict[str, Any]] = []
        for command in commands:
            identified = command.issued()
            command_id = identified.command_id
            if command_id is None:
                raise AssertionError("issued command is missing command_id")
            # Join keys so the local viewer can correlate study (Java) and service ids.
            log_metadata = {
                "origin": origin,
                "game_session_id": self.game_session_id,
                "agent_session_id": self.agent_session_id,
                "execution_epoch": str(job.epoch),
                "generation_id": job.generation_id,
            }
            if job.record is not None:
                log_metadata["event_id"] = job.record.event_id
            if job.revision_provided or job.garden_revision:
                log_metadata["garden_revision"] = str(job.garden_revision)
            if job.input_id:
                log_metadata["input_id"] = job.input_id
            log_metadata.update(metadata)
            tracked = TrackedCommand(
                identified,
                log_metadata=log_metadata,
                epoch=job.epoch,
                event_id=job.record.event_id if job.record else None,
                garden_revision=job.garden_revision,
            )
            if remember and identified.type == "say" and identified.args:
                tracked.line = identified.args[0]
            self.commands[command_id] = tracked
            self.command_order.append(command_id)
            job.issued_command_ids.append(command_id)
            issued.append(self._wire_command(command_id))
        self._trim_command_history_locked()
        return issued

    def _wire_command(self, command_id: str) -> dict[str, Any]:
        tracked = self.commands[command_id]
        result = tracked.command.to_dict()
        result["_log"] = dict(tracked.log_metadata)
        return result

    def _outstanding_commands(self, execution: dict[str, Any]) -> list[dict[str, Any]]:
        report = self._parse_execution(execution)
        acknowledged = set(report.queued) | ({report.current} if report.current else set())
        return [
            self._wire_command(command_id)
            for command_id in self.command_order
            if command_id in self.commands
            and self.commands[command_id].state == "issued"
            and command_id not in acknowledged
        ]

    def _trim_command_history_locked(self) -> None:
        """Bound TERMINAL history only; accepted nonterminal commands are never evicted."""
        terminal = [cid for cid in self.command_order
                    if cid in self.commands
                    and self.commands[cid].state in TERMINAL_COMMAND_STATES]
        excess = len(terminal) - MAX_COMMAND_HISTORY
        if excess <= 0:
            return
        drop = set(terminal[:excess])
        for command_id in drop:
            del self.commands[command_id]
        kept = [cid for cid in self.command_order if cid not in drop]
        self.command_order.clear()
        self.command_order.extend(kept)

    # ------------------------------------------------------------------ telemetry

    def _emit_commands(
        self,
        interaction_id: str | None,
        event_type: str,
        commands: list[dict[str, Any]],
        *,
        model: str | None,
        response_id: str | None = None,
        usage: dict[str, Any] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        if not commands:
            return
        data: dict[str, Any] = {
            "event_type": event_type,
            "commands": commands,
            "model": model,
            "agent_profile": self.profile.profile_id,
        }
        if response_id:
            data["response_id"] = response_id
        if usage is not None:
            data["usage"] = usage
        if duration_ms is not None:
            data["duration_ms"] = duration_ms
        self._emit("agent_commands_generated", interaction_id, data)

    def _emit(
        self,
        event_type: str,
        interaction_id: str | None,
        data: dict[str, Any],
    ) -> None:
        if not self.telemetry_enabled:
            return
        self.telemetry.emit(
            TelemetryEvent(
                event_type=event_type,
                game_session_id=self.game_session_id,
                agent_session_id=self.agent_session_id,
                interaction_id=interaction_id,
                participant_id=self.participant_id,
                data=data,
            )
        )

    def retrieve_logs(
        self,
        *,
        event_type: str | None = None,
        interaction_id: str | None = None,
        hours: int = 24,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Retrieve Loki records correlated to this exact agent session."""
        return self.telemetry.retrieve_session_logs(
            self.agent_session_id,
            self.game_session_id,
            event_type=event_type,
            interaction_id=interaction_id,
            hours=hours,
            limit=limit,
        )

    @staticmethod
    def _parse_position(value: object) -> tuple[float, float, float] | None:
        if not isinstance(value, list) or len(value) != 3:
            return None
        if not all(isinstance(item, int | float) for item in value):
            return None
        return (float(value[0]), float(value[1]), float(value[2]))

    @staticmethod
    def _optional_command_id(value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("current_command_id must be a string or null")
        return value or None

    @staticmethod
    def _command_id_list(value: object, name: str) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list) or not all(
            isinstance(item, str) for item in value
        ):
            raise ValueError(f"{name} must be a list of strings")
        return list(dict.fromkeys(value))


class SessionStore:
    """Thread-safe in-memory store for active agent sessions (capped, idle-expiring)."""
    def __init__(
        self,
        provider: AgentProvider,
        profile_registry: AgentProfileRegistry,
        default_agent_id: str,
        default_agent_version: str,
        telemetry: LokiTelemetry,
        *,
        max_sessions: int = 16,
        idle_ttl_s: float = 1800.0,
        provider_workers: int = 2,
        provider_backlog: int = 8,
        scheduler: GenerationScheduler | None = None,
        diagnostics: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._provider = provider
        self._profile_registry = profile_registry
        self._default_agent_id = default_agent_id
        self._default_agent_version = default_agent_version
        self._telemetry = telemetry
        self._max_sessions = max(1, max_sessions)
        self._idle_ttl_s = idle_ttl_s
        self._clock = clock
        self._diagnostics = diagnostics
        self._scheduler = scheduler or GenerationScheduler(
            provider_workers, max_pending=provider_backlog)
        self._sessions: dict[str, AgentSession] = {}
        self._lock = RLock()
        self._closed = False

    def create(self, request: dict[str, Any] | None = None) -> AgentSession:
        """Resolve a profile, then create and retain a pinned agent session."""
        request = request or {}
        game_session_id = request.get("game_session_id")
        participant_id = request.get("participant_id")
        telemetry_enabled = request.get("logging_consent", False)
        requested_agent_id = request.get("agent", self._default_agent_id)
        requested_version = request.get("version", self._default_agent_version)
        if not isinstance(game_session_id, str) or not game_session_id.strip():
            raise ValueError("game_session_id must be a non-empty string")
        if participant_id is not None and not isinstance(participant_id, str):
            raise ValueError("participant_id must be a string")
        if not isinstance(telemetry_enabled, bool):
            raise ValueError("logging_consent must be a boolean")
        if not isinstance(requested_agent_id, str):
            raise ValueError("agent must be a string")
        if not isinstance(requested_version, str):
            raise ValueError("version must be a string")

        profile = self._profile_registry.resolve(
            requested_agent_id,
            requested_version,
        )
        self.sweep()
        session = AgentSession(
            agent_session_id=str(uuid4()),
            game_session_id=game_session_id.strip(),
            participant_id=participant_id.strip() if participant_id else None,
            telemetry_enabled=telemetry_enabled,
            profile=profile,
            provider=self._provider,
            telemetry=self._telemetry,
            clock=self._clock,
            scheduler=self._scheduler,
            diagnostics=self._diagnostics,
        )
        with self._lock:
            if self._closed:
                raise SessionCapacityError("service is shutting down")
            if len(self._sessions) >= self._max_sessions:
                raise SessionCapacityError("session capacity reached")
            self._sessions[session.session_id] = session
        session._emit(
            "agent_session_created",
            None,
            {"agent_profile": profile.profile_id},
        )
        return session

    def get(self, session_id: str) -> AgentSession | None:
        """Return an active session by identifier."""
        with self._lock:
            return self._sessions.get(session_id)

    def delete(self, session_id: str) -> bool:
        """Close (gate shut first) and remove a session; report whether it existed."""
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is None:
            return False
        session.close("session_closed")
        session._emit(
            "agent_session_closed",
            None,
            {"agent_profile": session.profile.profile_id},
        )
        return True

    def sweep(self) -> int:
        """Close sessions idle longer than the TTL (never one with a turn in flight)."""
        now = self._clock()
        with self._lock:
            candidates = list(self._sessions.items())
        expired = [(sid, s) for sid, s in candidates if s.is_idle_expired(now, self._idle_ttl_s)]
        removed = 0
        for session_id, session in expired:
            with self._lock:
                if self._sessions.get(session_id) is not session:
                    continue
                del self._sessions[session_id]
            session.close("session_expired")
            removed += 1
        return removed

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)

    def close_all(self) -> None:
        """Clean shutdown: shut every gate, stop the provider workers."""
        with self._lock:
            self._closed = True
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close("service_shutdown")
        self._scheduler.shutdown()
