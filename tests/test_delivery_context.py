"""Generated text in the response chain is distinct from acknowledged speech delivery."""
import unittest
from beecurious_service.agents.registry import create_agent_registry
from beecurious_service.models import AgentCommand
from beecurious_service.providers import ProviderResult
from beecurious_service.sessions import SessionStore
from beecurious_service.telemetry import LokiTelemetry


class CaptureProvider:
    def __init__(self):
        self.calls = []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        number = len(self.calls)
        return ProviderResult([AgentCommand("say", [f"fixture {number}"])],
                              response_id=f"response-{number}", model="fake")


class DeliveryContextTest(unittest.TestCase):
    def setUp(self):
        self.provider = CaptureProvider()
        self.store = SessionStore(self.provider, create_agent_registry(), "bip", "1.0",
                                  LokiTelemetry(None, None, None))
        self.session = self.store.create({"game_session_id": "synthetic"})

    def tearDown(self):
        self.store.close_all()

    def chat(self, epoch=1):
        return self.session.handle_event({"execution_epoch": epoch, "context": "",
                                          "event": {"event_type": "chat", "message": "fixture"}})

    def acknowledge(self, command, outcome):
        self.session.reconcile({"protocol_version": 2, "execution_epoch": 1,
            "snapshot": {"game_tick": 1, "current_diversity": 0.5,
                         "player": {"position": [0, 0, 0]}, "game_events": []},
            "execution": {f"{outcome}_command_ids": [command]}})

    def test_retired_unacknowledged_reply_has_uncertain_delivery(self):
        self.chat()
        self.chat(epoch=2)
        call = self.provider.calls[-1]
        facts = call["event"]["execution_delivery"]
        self.assertEqual(facts[0]["text"], "fixture 1")
        self.assertEqual(facts[0]["outcome"], "cancelled_unconfirmed")
        self.assertFalse(facts[0]["audio_confirmed"])
        self.assertEqual(call["previous_response_id"], "response-1")
        self.assertEqual(call["instructions"], self.provider.calls[0]["instructions"])

    def test_text_only_is_not_audio_confirmation(self):
        reply = self.chat()
        self.acknowledge(reply["commands"][0]["command_id"], "text_only")
        self.chat()
        fact = self.provider.calls[-1]["event"]["execution_delivery"][0]
        self.assertEqual(fact["outcome"], "text_only")
        self.assertFalse(fact["audio_confirmed"])

    def test_completed_speech_has_audio_confirmation(self):
        reply = self.chat()
        self.acknowledge(reply["commands"][0]["command_id"], "completed")
        self.chat()
        self.assertTrue(self.provider.calls[-1]["event"]["execution_delivery"][0]["audio_confirmed"])

    def test_retired_delivery_context_is_bounded(self):
        for epoch in range(1, 26):
            self.chat(epoch)
        self.assertLessEqual(len(self.provider.calls[-1]["event"]["execution_delivery"]), 20)


if __name__ == "__main__":
    unittest.main()
