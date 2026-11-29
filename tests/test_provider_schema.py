"""OpenAI provider hardening against a fake urlopen: no sockets, no keys, no paid requests."""
import io
import json
import time
import unittest
from unittest.mock import patch
from urllib import error

from beecurious_service.config import Settings
from beecurious_service.errors import ProviderError, classify_failure
from beecurious_service.models import validate_commands
from beecurious_service.providers import OpenAIAgentProvider

SECRET = "super-secret-provider-body"


def settings(**overrides):
    values = dict(host="127.0.0.1", port=0, provider="openai", model="test-model",
                  default_agent_id="bip", default_agent_version="1.0",
                  openai_api_key="test-key-not-real", openai_base_url="http://127.0.0.1:9/v1",
                  openai_org_id=None, openai_project_id=None, loki_url="", loki_username="",
                  loki_password=None)
    values.update(overrides)
    return Settings(**values)


class FakeResponse:
    def __init__(self, body: bytes, delay=0.0):
        self._stream = io.BytesIO(body)
        self._delay = delay

    def read(self, size=-1):
        if self._delay:
            time.sleep(self._delay)
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def reply(commands=None, **top):
    text = json.dumps({"commands": commands if commands is not None
                       else [{"type": "say", "args": ["hello"]}]})
    body = {"id": "resp-1", "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
            "usage": {"total_tokens": 3}}
    body.update(top)
    return json.dumps(body).encode()


class OpenAIProviderTest(unittest.TestCase):
    def generate(self, outcome, provider=None):
        provider = provider or OpenAIAgentProvider(settings())

        def fake_urlopen(http_request, timeout=None, context=None):
            fake_urlopen.timeout = timeout
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with patch("beecurious_service.providers.DeadlineTransport.open", side_effect=fake_urlopen):
            result = provider.generate("instr", {"event_type": "chat"}, None)
        self.generated_timeout = fake_urlopen.timeout
        return result

    def failure(self, outcome, **kwargs):
        with self.assertRaises(ProviderError) as caught:
            self.generate(outcome, **kwargs)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertNotIn("test-key-not-real", str(caught.exception))
        return caught.exception

    def test_success_uses_15_second_timeout_and_returns_commands(self):
        result = self.generate(FakeResponse(reply()))
        self.assertEqual(self.generated_timeout, 15.0)
        self.assertEqual([(c.type, c.args) for c in result.commands], [("say", ["hello"])])
        self.assertEqual((result.response_id, result.model), ("resp-1", "test-model"))

    def test_refusal_is_explicit_non_retryable_failure(self):
        body = {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "refusal", "refusal": SECRET}]}]}
        exc = self.failure(FakeResponse(json.dumps(body).encode()))
        self.assertEqual((exc.code, exc.retryable), ("model_refusal", False))

    def test_incomplete_failed_and_error_statuses(self):
        cases = [
            ("incomplete_output", reply(status="incomplete", incomplete_details={"reason": SECRET})),
            ("provider_failed", reply(status="failed")),
            ("provider_error", reply(error={"message": SECRET})),
        ]
        for code, body in cases:
            with self.subTest(code=code):
                exc = self.failure(FakeResponse(body))
                self.assertEqual(exc.code, code)
                self.assertTrue(exc.retryable)

    def test_empty_output_and_malformed_model_json(self):
        empty = json.dumps({"status": "completed", "output": []}).encode()
        self.assertEqual(self.failure(FakeResponse(empty)).code, "empty_model_output")
        truncated = json.dumps({"status": "completed",
                                "output_text": '{"commands": [{"type"'}).encode()
        self.assertEqual(self.failure(FakeResponse(truncated)).code, "invalid_model_output")
        self.assertEqual(self.failure(FakeResponse(b"<html>nope")).code, "invalid_provider_response")
        self.assertEqual(self.failure(FakeResponse(b"[1]")).code, "invalid_provider_response")

    def test_schema_violations_are_rejected_entirely(self):
        bad_replies = [
            json.dumps({"output_text": json.dumps({"nope": []})}),
            json.dumps({"output_text": json.dumps([])}),
            json.dumps({"output_text": json.dumps({"commands": "say hi"})}),
            json.dumps({"output_text": json.dumps({"commands": []})}),
            json.dumps({"output_text": json.dumps({"commands": [{"type": "teleport", "args": []}]})}),
        ]
        for body in bad_replies:
            with self.subTest(body=body):
                self.assertEqual(self.failure(FakeResponse(body.encode())).code,
                                 "invalid_model_output")

    def test_one_invalid_command_rejects_the_whole_response(self):
        commands = [{"type": "say", "args": ["fine"]}, {"type": "say", "args": [3]}]
        self.assertEqual(self.failure(FakeResponse(reply(commands))).code, "invalid_model_output")
        commands = [{"type": "say", "args": ["fine"]}, {"type": "explode", "args": []}]
        self.assertEqual(self.failure(FakeResponse(reply(commands))).code, "invalid_model_output")
        commands = [{"type": "say", "args": ["fine"]}, {"type": "fly_to", "args": ["moon"]}]
        self.assertEqual(self.failure(FakeResponse(reply(commands))).code, "invalid_model_output")
        # legacy lenient behaviour of validate_commands itself is unchanged
        self.assertEqual(len(validate_commands(commands)), 1)

    def test_allowlisted_commands_pass_strict_validation(self):
        commands = [{"type": "say", "args": ["a"]}, {"type": "fly_to", "args": ["flower", "4"]},
                    {"type": "fly_to", "args": ["player"]}, {"type": "done", "args": []}]
        result = self.generate(FakeResponse(reply(commands)))
        self.assertEqual([c.type for c in result.commands], ["say", "fly_to", "fly_to", "done"])

    def test_http_errors_are_safe_codes_without_provider_body(self):
        expected = {429: ("provider_rate_limited", True), 401: ("provider_auth_failed", False),
                    403: ("provider_auth_failed", False), 500: ("provider_server_error", True),
                    503: ("provider_server_error", True), 400: ("provider_request_rejected", False)}
        for status, (code, retryable) in expected.items():
            with self.subTest(status=status):
                http_error = error.HTTPError("http://x", status, "msg", {},
                                             io.BytesIO(SECRET.encode()))
                exc = self.failure(http_error)
                self.assertEqual((exc.code, exc.retryable), (code, retryable))

    def test_timeouts_and_connection_failures(self):
        self.assertEqual(self.failure(TimeoutError("timed out")).code, "provider_timeout")
        self.assertEqual(self.failure(error.URLError(TimeoutError("slow"))).code,
                         "provider_timeout")
        unreachable = self.failure(error.URLError(OSError(SECRET)))
        self.assertEqual((unreachable.code, unreachable.retryable), ("provider_unavailable", True))
        self.assertEqual(self.failure(ConnectionResetError(SECRET)).code, "provider_unavailable")

    def test_oversized_response_is_rejected(self):
        provider = OpenAIAgentProvider(settings())
        provider._max_response_bytes = 1024
        exc = self.failure(FakeResponse(b"x" * 5000), provider=provider)
        self.assertEqual(exc.code, "provider_response_too_large")

    def test_slow_drip_response_hits_total_deadline(self):
        provider = OpenAIAgentProvider(settings(model_timeout_s=0.05))
        exc = self.failure(FakeResponse(reply(), delay=0.08), provider=provider)
        self.assertEqual((exc.code, exc.retryable), ("provider_timeout", True))

    def test_classification_of_non_provider_errors(self):
        self.assertEqual(classify_failure(TimeoutError()), ("provider_timeout", True))
        self.assertEqual(classify_failure(OSError()), ("provider_unavailable", True))
        self.assertEqual(classify_failure(ValueError()), ("invalid_model_output", True))
        self.assertEqual(classify_failure(RuntimeError()), ("generation_failed", False))

    def test_missing_key_is_configuration_error(self):
        with self.assertRaises(ValueError):
            OpenAIAgentProvider(settings(openai_api_key=None))


class StrictValidationTest(unittest.TestCase):
    def test_flower_ids_are_bounded_ascii_decimal_java_integers(self):
        for flower_id in ("²", "٣", "", "9" * 10000, "2147483648", "-1", "1.0"):
            with self.subTest(flower_id=flower_id[:20]), self.assertRaises(ValueError):
                validate_commands([{"type": "fly_to", "args": ["flower", flower_id]}], strict=True)
        for flower_id in ("0", "4", "999999999"):
            self.assertEqual(len(validate_commands([{"type": "fly_to", "args": ["flower", flower_id]}], strict=True)), 1)
    def test_long_speech_and_large_command_batches_fail_as_a_whole(self):
        with self.assertRaises(ValueError):
            validate_commands([{"type": "say", "args": ["x" * 2001]}], strict=True)
        with self.assertRaises(ValueError):
            validate_commands([{"type": "done", "args": []}] * 33, strict=True)
        self.assertEqual(len(validate_commands([{"type": "say", "args": ["x" * 2000]}], strict=True)), 1)

    def test_strict_rejects_what_lenient_skips(self):
        mixed = [{"type": "say", "args": ["ok"]}, "junk", {"type": "say", "args": []}]
        self.assertEqual(len(validate_commands(mixed)), 1)
        with self.assertRaises(ValueError):
            validate_commands(mixed, strict=True)
        with self.assertRaises(ValueError):
            validate_commands([{"type": "done", "args": ["extra"]}], strict=True)
        self.assertEqual(validate_commands([{"type": "done", "args": ["extra"]}])[0].args, [])


if __name__ == "__main__":
    unittest.main()
