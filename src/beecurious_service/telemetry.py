"""Compatibility adapter for retired Loki telemetry. Never creates workers or network requests.

Player study logs are recorded by the Minecraft host's central JSONL writer.
"""
from dataclasses import dataclass
from typing import Any


class PermanentLokiError(OSError):
    pass


class LokiNotConfiguredError(RuntimeError):
    pass


@dataclass(frozen=True)
class TelemetryEvent:
    event_type: str
    game_session_id: str
    agent_session_id: str | None = None
    interaction_id: str | None = None
    participant_id: str | None = None
    data: dict[str, Any] | None = None


class LokiTelemetry:
    """Disabled even if legacy credentials remain in .env. Keeps callers compatible."""
    def __init__(self, url: str, username: str, password: str | None,
                 queue_size: int = 1000, timeout_seconds: float = 5.0):
        self._worker = None

    @property
    def enabled(self) -> bool:
        return False

    def emit(self, event: TelemetryEvent) -> None:
        pass

    def retrieve_session_logs(self, *args, **kwargs) -> list[dict[str, Any]]:
        return []

    def retrieve_game_logs(self, *args, **kwargs) -> list[dict[str, Any]]:
        return []
