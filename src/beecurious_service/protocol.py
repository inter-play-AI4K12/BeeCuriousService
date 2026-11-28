"""Protocol v2 envelope validation, semantic fingerprints and response shapes (pure)."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any
import uuid

PROTOCOL_VERSION = 2
CAPABILITIES = ["event_idempotency", "async_events", "reconcile", "execution_epoch"]
MAX_JAVA_LONG = 2**63 - 1
MAX_BUDGET_MS = 20_000
MAX_EVENT_ID_CHARS = 64


class ProtocolError(Exception):
    """A request-level protocol failure with an HTTP status and safe error code."""

    def __init__(self, status: int, code: str, message: str = "", *,
                 retryable: bool = False, echo: dict[str, Any] | None = None) -> None:
        super().__init__(message or code)
        self.status = int(status)
        self.code = code
        self.retryable = retryable
        self.echo = dict(echo or {})

    def body(self) -> dict[str, Any]:
        body: dict[str, Any] = {"protocol_version": PROTOCOL_VERSION, **self.echo}
        if "status" in body:
            body["commands"] = []
        body["error"] = {"code": self.code, "retryable": self.retryable, "message": str(self)}
        return body


@dataclass(frozen=True)
class EventEnvelope:
    epoch: int
    event_id: str
    sequence: int
    budget_ms: int
    event: dict[str, Any]
    context: str
    fingerprint: str
    # Optional non-negative Java long: the garden revision the client captured at dispatch.
    # None means "not provided" (treated as the session's current revision; not echoed).
    garden_revision: int | None = None


def parse_garden_revision(value: object, name: str = "garden_revision") -> int | None:
    """Optional non-negative Java long (bool/float/str rejected)."""
    if value is None:
        return None
    if not _is_int(value) or not 0 <= value <= MAX_JAVA_LONG:  # type: ignore[operator]
        raise ProtocolError(400, "invalid_envelope", f"{name} must be a non-negative Java long")
    return value  # type: ignore[return-value]


def is_tagged(payload: dict[str, Any]) -> bool:
    """A v2 request announces itself with any of the envelope identity fields."""
    return any(key in payload for key in ("protocol_version", "event_id", "sequence"))


def _is_int(value: object) -> bool:
    return type(value) is int


def _positive_long(value: object, name: str) -> int:
    if not _is_int(value) or not 1 <= value <= MAX_JAVA_LONG:  # type: ignore[operator]
        raise ProtocolError(400, "invalid_envelope", f"{name} must be a positive Java long")
    return value  # type: ignore[return-value]


def _check_version(payload: dict[str, Any]) -> None:
    version = payload.get("protocol_version")
    if not _is_int(version) or version != PROTOCOL_VERSION:
        raise ProtocolError(
            400, "unsupported_protocol_version",
            f"this service speaks protocol_version {PROTOCOL_VERSION} "
            f"with capabilities {','.join(CAPABILITIES)}",
        )


def semantic_fingerprint(epoch: int, sequence: int, event: Any, context: str,
                         garden_revision: int | None = None) -> str:
    """Hash of the immutable semantic envelope. budget_ms is excluded: a retry may
    legitimately carry a smaller remaining budget but keeps the original deadline.
    garden_revision is part of the identity only when provided, so envelopes without it
    keep their pre-revision fingerprint."""
    payload: dict[str, Any] = {"e": epoch, "s": sequence, "v": event, "c": context}
    if garden_revision is not None:
        payload["g"] = garden_revision
    try:
        text = json.dumps(
            payload,
            sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        )
    except (TypeError, ValueError):
        raise ProtocolError(400, "invalid_envelope", "event must be plain JSON data") from None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_event_envelope(payload: dict[str, Any]) -> EventEnvelope:
    _check_version(payload)
    epoch = _positive_long(payload.get("execution_epoch"), "execution_epoch")
    sequence = _positive_long(payload.get("sequence"), "sequence")
    raw_id = payload.get("event_id")
    if not isinstance(raw_id, str) or not raw_id or len(raw_id) > MAX_EVENT_ID_CHARS:
        raise ProtocolError(400, "invalid_envelope", "event_id must be a UUID string")
    try:
        event_id = str(uuid.UUID(raw_id))
    except ValueError:
        raise ProtocolError(400, "invalid_envelope", "event_id must be a UUID string") from None
    budget = payload.get("budget_ms")
    if not _is_int(budget) or not 1 <= budget <= MAX_BUDGET_MS:  # type: ignore[operator]
        raise ProtocolError(400, "invalid_envelope",
                            f"budget_ms must be an integer in 1..{MAX_BUDGET_MS}")
    event = payload.get("event")
    if not isinstance(event, dict):
        raise ProtocolError(400, "invalid_envelope", "event must be an object")
    context = payload.get("context", "")
    if not isinstance(context, str):
        raise ProtocolError(400, "invalid_envelope", "context must be a string")
    garden_revision = parse_garden_revision(payload.get("garden_revision"))
    return EventEnvelope(
        epoch=epoch, event_id=event_id, sequence=sequence, budget_ms=budget,  # type: ignore[arg-type]
        event=event, context=context,
        fingerprint=semantic_fingerprint(epoch, sequence, event, context, garden_revision),
        garden_revision=garden_revision,
    )


def parse_reconcile(payload: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, Any]]:
    _check_version(payload)
    epoch = _positive_long(payload.get("execution_epoch"), "execution_epoch")
    snapshot = payload.get("snapshot")
    execution = payload.get("execution")
    if not isinstance(snapshot, dict):
        raise ProtocolError(400, "invalid_envelope", "snapshot must be an object")
    if not isinstance(execution, dict):
        raise ProtocolError(400, "invalid_envelope", "execution must be an object")
    return epoch, snapshot, execution


def parse_poll_epoch(query: dict[str, list[str]]) -> int:
    values = query.get("execution_epoch")
    if not values:
        raise ProtocolError(400, "invalid_envelope", "execution_epoch query parameter is required")
    try:
        epoch = int(values[0])
    except ValueError:
        raise ProtocolError(400, "invalid_envelope", "execution_epoch must be an integer") from None
    if not 1 <= epoch <= MAX_JAVA_LONG:
        raise ProtocolError(400, "invalid_envelope", "execution_epoch must be a positive Java long")
    return epoch


def canonical_event_id(raw: str) -> str:
    """Normalise a path event id, or raise a 400 protocol error."""
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        raise ProtocolError(400, "invalid_envelope", "event_id must be a UUID string") from None


def event_response(epoch: int, event_id: str, sequence: int, status: str, *,
                   commands: list[dict[str, Any]] | None = None,
                   error: dict[str, Any] | None = None,
                   extra: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "execution_epoch": epoch,
        "event_id": event_id,
        "sequence": sequence,
        "status": status,
        "commands": list(commands or []),
    }
    if error is not None:
        body["error"] = dict(error)
    if extra:
        body.update(extra)
    return body
