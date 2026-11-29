from contextvars import ContextVar
from dataclasses import dataclass
from http.client import HTTPException
import json
import os
import ssl
import time
from typing import Any, Protocol
from urllib import error, request

import certifi

from beecurious_service.config import Settings
from beecurious_service.errors import ProviderError
from beecurious_service.models import AgentCommand, validate_commands
from beecurious_service.http_deadline import DeadlineTransport

# Model budget: strictly inside the 20 s event budget the game waits for.
DEFAULT_MODEL_TIMEOUT_S = 15.0
DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# Absolute time.monotonic() deadline of the job currently being generated, set by the session in
# the worker thread around provider.generate(). Providers that honour it clamp their connect/read
# budget to the time actually left; providers that ignore it (mocks) keep the plain interface.
GENERATION_DEADLINE: ContextVar[float | None] = ContextVar(
    "beecurious_generation_deadline", default=None)
MIN_USEFUL_BUDGET_S = 0.05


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
    ) -> ProviderResult:
        del instructions, previous_response_id, prior_assistant_lines
        event_type = event.get("event_type")

        if event_type == "game_start":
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
        self._timeout_s = float(getattr(settings, "model_timeout_s", DEFAULT_MODEL_TIMEOUT_S))
        self._max_response_bytes = DEFAULT_MAX_RESPONSE_BYTES
        ca_bundle = os.getenv("SSL_CERT_FILE") or certifi.where()
        self._ssl_context = ssl.create_default_context(cafile=ca_bundle)

    def generate(
        self,
        instructions: str,
        event: dict[str, Any],
        previous_response_id: str | None,
        prior_assistant_lines: list[str] | None = None,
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

        budget_s = self._timeout_s
        job_deadline = GENERATION_DEADLINE.get()
        if job_deadline is not None:
            budget_s = min(budget_s, job_deadline - time.monotonic())
        if budget_s < MIN_USEFUL_BUDGET_S:
            # Do not start a request that cannot finish inside the job's remaining budget.
            raise ProviderError("provider_timeout", "no time left for a model request",
                                retryable=True)
        deadline = time.monotonic() + budget_s
        try:
            with DeadlineTransport(deadline) as transport:
                with transport.open(http_request, timeout=budget_s,
                                    context=self._ssl_context) as response:
                    raw_body = self._read_limited(response, deadline)
        except error.HTTPError as exc:
            # Never echo provider bodies: they can contain request content.
            status = exc.code
            exc.close()
            raise _http_status_error(status) from None
        except ProviderError:
            raise
        except error.URLError as exc:
            if isinstance(exc.reason, TimeoutError) or time.monotonic() >= deadline:
                raise ProviderError("provider_timeout", "model request timed out",
                                    retryable=True) from None
            raise ProviderError("provider_unavailable", "could not reach the model service",
                                retryable=True) from None
        except TimeoutError:
            raise ProviderError("provider_timeout", "model request timed out",
                                retryable=True) from None
        except (OSError, HTTPException):
            if time.monotonic() >= deadline:
                raise ProviderError("provider_timeout", "model request timed out",
                                    retryable=True) from None
            raise ProviderError("provider_unavailable", "could not reach the model service",
                                retryable=True) from None

        return self._parse_response(raw_body)

    def _read_limited(self, response: Any, deadline: float) -> bytes:
        """Bound size and check the shared transport deadline between available chunks."""
        chunks: list[bytes] = []
        total = 0
        read = getattr(response, "read1", response.read)
        while True:
            if time.monotonic() >= deadline:
                raise ProviderError("provider_timeout", "model response timed out", retryable=True)
            chunk = read(65536)
            if time.monotonic() >= deadline:
                raise ProviderError("provider_timeout", "model response timed out", retryable=True)
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            if total > self._max_response_bytes:
                raise ProviderError("provider_response_too_large", "model response too large")
            chunks.append(chunk)

    def _parse_response(self, raw_body: bytes) -> ProviderResult:
        try:
            response_body = json.loads(raw_body.decode("utf-8"))
        except ValueError:
            raise ProviderError("invalid_provider_response",
                                "model response was not JSON", retryable=True) from None
        if not isinstance(response_body, dict):
            raise ProviderError("invalid_provider_response", "model response was not an object",
                                retryable=True)
        if response_body.get("error"):
            raise ProviderError("provider_error", "model service reported an error", retryable=True)
        status = response_body.get("status")
        if status is not None and status != "completed":
            if status == "incomplete":
                raise ProviderError("incomplete_output", "model output was incomplete",
                                    retryable=True)
            if status in ("failed", "cancelled"):
                raise ProviderError("provider_failed", "model generation failed", retryable=True)
            raise ProviderError("provider_unexpected_status",
                                "model response was not completed", retryable=True)

        output_text = _extract_output_text(response_body)
        try:
            parsed_output = json.loads(output_text)
        except ValueError:
            raise ProviderError("invalid_model_output", "model output was not valid JSON",
                                retryable=True) from None
        if not isinstance(parsed_output, dict) or "commands" not in parsed_output:
            raise ProviderError("invalid_model_output", "model output had no commands",
                                retryable=True)
        try:
            commands = validate_commands(parsed_output["commands"], strict=True)
        except ValueError:
            raise ProviderError("invalid_model_output", "model output failed command validation",
                                retryable=True) from None
        usage = response_body.get("usage")
        return ProviderResult(
            commands=commands,
            response_id=response_body.get("id")
            if isinstance(response_body.get("id"), str) else None,
            usage=usage if isinstance(usage, dict) else None,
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


def _http_status_error(status: int) -> ProviderError:
    if status == 429:
        return ProviderError("provider_rate_limited", "model service rate limited", retryable=True)
    if status in (401, 403):
        return ProviderError("provider_auth_failed", "model service rejected credentials")
    if status == 408 or status >= 500:
        return ProviderError("provider_server_error", "model service error", retryable=True)
    return ProviderError("provider_request_rejected", "model service rejected the request")


def _extract_output_text(response_body: dict[str, Any]) -> str:
    """Return the model's text; refusals and empty output are explicit failures."""
    output = response_body.get("output")
    items = [item for item in output if isinstance(item, dict)] if isinstance(output, list) else []
    for output_item in items:
        content = output_item.get("content")
        for content_item in content if isinstance(content, list) else []:
            if isinstance(content_item, dict) and content_item.get("type") == "refusal":
                raise ProviderError("model_refusal", "the model refused the request")
    if isinstance(response_body.get("output_text"), str) and response_body["output_text"].strip():
        return response_body["output_text"]
    for output_item in items:
        content = output_item.get("content")
        for content_item in content if isinstance(content, list) else []:
            if not isinstance(content_item, dict):
                continue
            text = content_item.get("text")
            if isinstance(text, str) and text.strip():
                return text
    raise ProviderError("empty_model_output", "the model returned no output text", retryable=True)


def create_provider(settings: Settings) -> AgentProvider:
    """Create the configured agent provider."""
    if settings.provider == "mock":
        return MockAgentProvider()
    if settings.provider == "openai":
        return OpenAIAgentProvider(settings)
    raise ValueError(f"unsupported provider: {settings.provider}")
