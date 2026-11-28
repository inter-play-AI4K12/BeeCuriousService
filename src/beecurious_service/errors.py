"""Safe, transport-independent failure classification.

Codes returned to clients never contain provider bodies, prompts or player text.
"""
from __future__ import annotations


class ProviderError(RuntimeError):
    """A model-provider failure carrying a code that is safe to show to clients.

    ``retryable`` means the client may submit the work again as a NEW event; a
    duplicate of the same event id always returns the stored terminal result.
    """

    def __init__(self, code: str, message: str | None = None, *, retryable: bool = False) -> None:
        super().__init__(message or code)
        self.code = code
        self.retryable = retryable


def classify_failure(exc: BaseException) -> tuple[str, bool]:
    """Map any generation exception to a (safe_code, retryable) pair."""
    if isinstance(exc, ProviderError):
        return exc.code, exc.retryable
    if isinstance(exc, TimeoutError):
        return "provider_timeout", True
    if isinstance(exc, OSError):
        return "provider_unavailable", True
    if isinstance(exc, ValueError):  # includes json.JSONDecodeError
        return "invalid_model_output", True
    return "generation_failed", False
