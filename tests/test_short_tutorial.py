import unittest
from unittest.mock import patch

from beecurious_service import activities
from beecurious_service.agents.registry import create_agent_registry
from beecurious_service.providers import MockAgentProvider
from beecurious_service.sessions import SessionStore
from beecurious_service.telemetry import LokiTelemetry


class ShortTutorialTest(unittest.TestCase):
    def setUp(self):
        self.provider = MockAgentProvider()
        self.session = SessionStore(self.provider, create_agent_registry(), "bip", "4.0",
                                    LokiTelemetry("unused", "unused", None)).create(
                                        {"game_session_id": "short-tutorial", "logging_consent": False})

    def beat(self, beat, flower_id=17):
        return self.session.handle_event({"event": {
            "event_type": "agent_tick",
            "snapshot": {"game_tick": 1, "current_diversity": 100.0,
                         "player": {"position": [0, 0, 0]},
                         "game_events": [{"event_type": "activity_beat", "game_tick": 1,
                                          "details": {"activity": "pollinate", "beat": beat,
                                                      "flower_id": flower_id}}]},
            "execution": {"current_command_id": None, "queued_command_ids": [],
                          "completed_command_ids": [], "failed_command_ids": []}}})

    def test_demo_is_scripted_without_model_calls(self):
        with patch.object(self.provider, "generate", side_effect=AssertionError("Unexpected model call")):
            for beat in ("demo_flower", "demo_stats", "demo_finish"):
                response = self.beat(beat)
                commands = [c for c in response["commands"] if c["_log"].get("beat") == beat]
                self.assertTrue(commands)
                self.assertTrue(all(c["_log"]["origin"] == "scripted" for c in commands))
                self.assertEqual(self.session.current_activity, "pollinate")

    def test_demo_flies_to_the_actual_flower_before_speaking(self):
        commands = self.beat("demo_flower", 42)["commands"]
        self.assertEqual([c["type"] for c in commands], ["fly_to", "say"])
        self.assertEqual(commands[0]["args"], ["flower", "42"])

    def test_actual_id_is_spoken_and_preserved_in_metadata(self):
        command = self.beat("demo_stats", 42)["commands"][0]
        self.assertIn("42", command["args"][0])
        self.assertNotIn("{", command["args"][0])
        self.assertEqual(command["_log"]["beat"], "demo_stats")

    def test_visible_script_uses_no_obsolete_stage_numbers(self):
        for activity, beat in (("intro", "plan"), ("pollinate", "welcome"), ("recommend", "intro")):
            self.assertNotIn("stage ", activities.ACTIVITIES[activity][beat].say.lower())


if __name__ == "__main__":
    unittest.main()
