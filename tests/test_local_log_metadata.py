import unittest
from unittest.mock import patch
from beecurious_service.agents.registry import create_agent_registry
from beecurious_service.providers import MockAgentProvider
from beecurious_service.sessions import SessionStore
from beecurious_service.telemetry import LokiTelemetry


class LogMetadataTest(unittest.TestCase):
    def setUp(self):
        self.session = SessionStore(MockAgentProvider(), create_agent_registry(), "bip", "4.0",
                                    LokiTelemetry("unused", "unused", "old-key")).create(
                                        {"game_session_id": "test", "logging_consent": False})

    def heartbeat(self, events=(), **execution):
        return self.session.handle_event({"event": {"event_type": "agent_tick", "snapshot": {
            "game_tick": 1, "current_diversity": 100.0, "player": {"position": [0, 0, 0]}, "game_events": list(events)},
            "execution": {"current_command_id": None, "queued_command_ids": [],
                          "completed_command_ids": [], "failed_command_ids": [], **execution}}})

    def test_model_reply_retains_input_and_interaction(self):
        with patch.object(self.session.provider, "generate", wraps=self.session.provider.generate) as provider:
            response = self.session.handle_event({"event": {"event_type": "chat", "message": "Hi",
                                                           "log_input_id": "utterance-17"}, "context": ""})
            self.assertNotIn("log_input_id", provider.call_args.kwargs["event"])
        command = response["commands"][0]
        self.assertEqual(command["_log"]["origin"], "model")
        self.assertEqual(command["_log"]["input_id"], "utterance-17")
        self.assertEqual(command["_log"]["interaction_id"], response["interaction_id"])
        self.assertEqual(command, self.heartbeat()["commands"][0])

    def test_readiness_script_metadata_survives_resend(self):
        for beat in ("encourage", "go"):
            response = self.heartbeat([{"event_type": "activity_beat", "game_tick": 0, "details": {
                "activity": "intro", "beat": beat, "log_input_id": "ready-answer"}}])
            found = [c for c in response["commands"] if c["_log"].get("beat") == beat]
            self.assertTrue(found)
            self.assertEqual(found[0]["_log"]["origin"], "scripted")
            self.assertEqual(found[0]["_log"]["input_id"], "ready-answer")
            resent = {c["command_id"]: c for c in self.heartbeat()["commands"]}
            self.assertEqual(found[0], resent[found[0]["command_id"]])

    def test_completed_commands_are_not_reissued(self):
        first = self.session.handle_event({"event": {"event_type": "chat", "message": "hi"}})
        ids = [c["command_id"] for c in first["commands"]]
        self.assertEqual(self.heartbeat(completed_command_ids=ids)["commands"], [])


if __name__ == "__main__":
    unittest.main()
