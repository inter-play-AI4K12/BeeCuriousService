from dataclasses import dataclass
import json
import os
import ssl
from typing import Any, Protocol
from urllib import error, request

import certifi

from beecurious_service.config import Settings
from beecurious_service.models import AgentCommand, validate_commands


@dataclass(frozen=True)
class ProviderResult:
    """Commands and provider state returned by an agent provider."""
    commands: list[AgentCommand]
    response_id: str | None = None
    usage: dict[str, Any] | None = None
    model: str | None = None


class AgentProvider(Protocol):
    """Interface implemented by agent command providers."""
    def generate(
        self,
        instructions: str,
        event: dict[str, Any],
        previous_response_id: str | None,
        prior_assistant_lines: list[str] | None = None,
        timeout_seconds: float = 60,
    ) -> ProviderResult:
        """Generate commands for an event.

        ``prior_assistant_lines`` are scripted things Bip said that never went through the model
        (e.g. verbatim beats). They are injected ahead of this turn as prior assistant messages so
        the model's memory matches what the player actually heard — letting it answer follow-ups
        about lines it didn't itself generate.
        """
        ...


class MockAgentProvider:
    """Deterministic provider for local development and tests."""
    def generate(
        self,
        instructions: str,
        event: dict[str, Any],
        previous_response_id: str | None,
        prior_assistant_lines: list[str] | None = None,
        timeout_seconds: float = 60,
    ) -> ProviderResult:
        del instructions, previous_response_id, prior_assistant_lines, timeout_seconds
        event_type = event.get("event_type")

        if event_type == "observe_wording":
            raw = [{"type": "say", "args": [event["fallback"]]}]
        elif event_type == "game_start":
            raw = [
                {"type": "say", "args": ["Hi! I'm Bip. What should we explore first?"]},
                {"type": "fly_to", "args": ["player"]},
            ]
        elif event_type == "game_end":
            raw = [{"type": "say", "args": ["The garden changed a lot. What pattern did you notice?"]}]
        else:
            raw = [{"type": "say", "args": ["I heard you. Let's look around together!"]}]

        return ProviderResult(validate_commands(raw), model="mock")


class OpenAIAgentProvider:
    """OpenAI Responses API provider with verified HTTPS."""
    def __init__(self, settings: Settings):
        if not settings.openai_api_key:
            raise ValueError("OPENAI_API_KEY is required for the OpenAI provider")
        self._settings = settings
        ca_bundle = os.getenv("SSL_CERT_FILE") or certifi.where()
        self._ssl_context = ssl.create_default_context(cafile=ca_bundle)

    def generate(
        self,
        instructions: str,
        event: dict[str, Any],
        previous_response_id: str | None,
        prior_assistant_lines: list[str] | None = None,
        timeout_seconds: float = 60,
    ) -> ProviderResult:
        payload: dict[str, Any] = {
            "model": self._settings.model,
            "instructions": instructions,
            "input": self._build_input(event, prior_assistant_lines),
        }
        if previous_response_id:
            payload["previous_response_id"] = previous_response_id

        headers = {
            "Authorization": f"Bearer {self._settings.openai_api_key}",
            "Content-Type": "application/json",
        }
        if self._settings.openai_org_id:
            headers["OpenAI-Organization"] = self._settings.openai_org_id
        if self._settings.openai_project_id:
            headers["OpenAI-Project"] = self._settings.openai_project_id

        endpoint = self._settings.openai_base_url.rstrip("/") + "/responses"
        http_request = request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        try:
            with request.urlopen(
                http_request,
                timeout=timeout_seconds,
                context=self._ssl_context,
            ) as response:
                response_body = json.loads(response.read().decode("utf-8"))
        except error.HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"OpenAI request failed ({exc.code}): {details}") from exc
        except error.URLError as exc:
            raise RuntimeError(f"Could not connect securely to OpenAI: {exc.reason}") from exc

        output_text = _extract_output_text(response_body)
        parsed_output = json.loads(output_text)
        return ProviderResult(
            commands=validate_commands(parsed_output.get("commands")),
            response_id=response_body.get("id"),
            usage=response_body.get("usage")
            if isinstance(response_body.get("usage"), dict)
            else None,
            model=self._settings.model,
        )

    @staticmethod
    def _build_input(
        event: dict[str, Any],
        prior_assistant_lines: list[str] | None,
    ) -> Any:
        """Build the Responses API ``input``.

        With no scripted lines to inject this is just the event JSON string (unchanged behaviour).
        Otherwise we send a list: each scripted line as a prior assistant message (so the model
        treats it as something it said), followed by the event as the new user turn. The new
        response stores these items, so they persist in the chain for later follow-ups.
        """
        event_json = json.dumps(event)
        if not prior_assistant_lines:
            return event_json
        items: list[dict[str, Any]] = [
            {"role": "assistant", "content": [{"type": "output_text", "text": line}]}
            for line in prior_assistant_lines
        ]
        items.append({"role": "user", "content": [{"type": "input_text", "text": event_json}]})
        return items


def _extract_output_text(response_body: dict[str, Any]) -> str:
    if isinstance(response_body.get("output_text"), str):
        return response_body["output_text"]

    for output_item in response_body.get("output", []):
        for content_item in output_item.get("content", []):
            text = content_item.get("text")
            if isinstance(text, str):
                return text
    raise ValueError("OpenAI response did not contain output text")


def create_provider(settings: Settings) -> AgentProvider:
    """Create the configured agent provider."""
    if settings.provider == "mock":
        return MockAgentProvider()
    if settings.provider == "openai":
        return OpenAIAgentProvider(settings)
    raise ValueError(f"unsupported provider: {settings.provider}")
