import os
import threading
import unittest
from unittest.mock import patch
from beecurious_service.telemetry import LokiTelemetry, TelemetryEvent

class DisabledLokiTest(unittest.TestCase):
    def test_credentials_cannot_enable_sender(self):
        with patch("urllib.request.urlopen", side_effect=AssertionError("Unexpected network")):
            before = set(threading.enumerate())
            telemetry = LokiTelemetry("https://unused.invalid", "old-user", "old-password")
            for _ in range(2000):
                telemetry.emit(TelemetryEvent("test", "session"))
            self.assertFalse(telemetry.enabled)
            self.assertIsNone(telemetry._worker)
            self.assertEqual(set(threading.enumerate()), before)
            self.assertEqual(telemetry.retrieve_session_logs("agent", "game"), [])
            self.assertEqual(telemetry.retrieve_game_logs("game", source="fabricmc", event_type="game_state"), [])

    def test_disabled_without_credentials_or_certificate_file(self):
        with patch.dict(os.environ, {"SSL_CERT_FILE": "missing-certificate-file"}):
            telemetry = LokiTelemetry("not-a-url", "user", None)
            self.assertFalse(telemetry.enabled)
            telemetry.emit(TelemetryEvent("test", "session"))

if __name__ == "__main__":
    unittest.main()
