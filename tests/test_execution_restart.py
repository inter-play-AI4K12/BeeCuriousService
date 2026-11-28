"""Restart regressions with controllable providers; no external requests."""
import threading
import time
import unittest

from beecurious_service.agents.registry import create_agent_registry
from beecurious_service.models import AgentCommand
from beecurious_service.providers import MockAgentProvider, ProviderResult
from beecurious_service.sessions import SessionStore
from beecurious_service.telemetry import LokiTelemetry


def chat(epoch=None):
    payload = {"event": {"event_type": "chat", "message": "hello"}, "context": ""}
    if epoch is not None:
        payload["execution_epoch"] = epoch
    return payload


def heartbeat(epoch=None, events=None):
    payload = {"event": {"event_type": "agent_tick", "snapshot": {
        "game_tick": 20, "current_diversity": 412.5, "player": {"position": [0, 64, 0]},
        "game_events": events or [],
    }, "execution": {"current_command_id": None, "queued_command_ids": [],
                       "completed_command_ids": [], "failed_command_ids": []}}}
    if epoch is not None:
        payload["execution_epoch"] = epoch
    return payload


class BlockingProvider:
    def __init__(self, fail=False):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = []
        self.fail = fail

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        first = len(self.calls) == 1
        if first:
            self.entered.set()
            if not self.release.wait(4):
                raise AssertionError("test did not release old generation")
            if self.fail:
                raise OSError("simulated old request failure")
        return ProviderResult([AgentCommand("say", ["obsolete" if first else "current"])],
                              response_id="old-response" if first else "new-response")


class ExecutionRestartTest(unittest.TestCase):
    def session(self, provider=None, version="1.0"):
        return SessionStore(provider or MockAgentProvider(), create_agent_registry(),
                            "bip", version, LokiTelemetry(None, None, None)).create(
                                {"game_session_id": "restart-test"})

    def test_same_epoch_keeps_unacknowledged_retry(self):
        session = self.session()
        generated = session.handle_event(chat(1))
        retried = session.handle_event(heartbeat(1))
        self.assertEqual(generated["commands"], retried["commands"])
        self.assertEqual(retried["execution_epoch"], 1)

    def test_restart_does_not_replay_old_issued_commands(self):
        session = self.session()
        old = session.handle_event(chat(1))["commands"]
        session.previous_response_id = "committed-history"
        session.scripted_lines_pending.append("queued but never heard")
        session.current_activity = "old activity"
        session.handle_event(heartbeat(1))
        self.assertEqual(session.handle_event(heartbeat(2))["commands"], [])
        self.assertTrue(old)
        self.assertFalse(session.commands)
        self.assertEqual(len(session.positions), 1)
        self.assertIsNone(session.current_activity)
        self.assertEqual(session.scripted_lines_pending, [])
        self.assertEqual(session.previous_response_id, "committed-history")

    def test_late_old_chat_and_heartbeat_cannot_reactivate_game(self):
        session = self.session()
        session.handle_event(heartbeat(7))
        for payload in (chat(1), heartbeat(6), chat(), heartbeat()):
            self.assertEqual(session.handle_event(payload)["commands"], [])
        self.assertEqual(session.execution_epoch, 7)
        self.assertFalse(session.commands)
        self.assertEqual(len(session.snapshots), 1)

    def test_legacy_sessions_still_work_before_first_binding(self):
        session = self.session()
        result = session.handle_event(chat())
        self.assertTrue(result["commands"])
        self.assertNotIn("execution_epoch", result)
        self.assertEqual(session.execution_epoch, 0)

    def test_epoch_validation_rejects_bool_float_zero_negative_and_overflow(self):
        for epoch in (True, False, 1.0, "1", None, 0, -1, 2**63):
            with self.subTest(epoch=epoch), self.assertRaises(ValueError):
                self.session().handle_event(chat(epoch) | {"execution_epoch": epoch})

    def test_multiple_restarts_and_out_of_order_arrival(self):
        session = self.session()
        session.handle_event(chat(1))
        session.handle_event(heartbeat(3))
        self.assertFalse(session.handle_event(chat(2))["commands"])
        session.handle_event(chat(3))
        self.assertFalse(session.handle_event(heartbeat(4))["commands"])
        self.assertFalse(session.handle_event(chat(1))["commands"])
        self.assertEqual(session.execution_epoch, 4)

    def run_blocked_restart(self, old_payload, fail=False):
        provider = BlockingProvider(fail)
        session = self.session(provider)
        session.previous_response_id = "committed-history"
        session.scripted_lines_pending.append("pending old line")
        results, errors = {}, {}
        def request(key, payload):
            try:
                results[key] = session.handle_event(payload)
            except Exception as exc:
                errors[key] = exc
        old = threading.Thread(target=request, args=("old", old_payload), daemon=True)
        new = threading.Thread(target=request, args=("new", chat(2)), daemon=True)
        old.start()
        try:
            self.assertTrue(provider.entered.wait(2), "old provider never started")
            new.start()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with session.execution_lock:
                    adopted = session.execution_epoch == 2
                if adopted:
                    break
                threading.Event().wait(0.001)
            self.assertTrue(adopted, "restart waited for old provider before fencing it")
            self.assertTrue(old.is_alive(), "provider should still be blocked")
            self.assertEqual(session.previous_response_id, "committed-history")
            # Even a late lower-epoch request must return without entering provider lock.
            self.assertEqual(session.handle_event(chat(1))["commands"], [])
        finally:
            provider.release.set()
            old.join(2)
            if new.ident is not None:
                new.join(2)
        self.assertFalse(old.is_alive())
        self.assertFalse(new.is_alive())
        self.assertNotIn("new", errors)
        self.assertEqual(provider.calls[-1]["previous_response_id"], "committed-history")
        self.assertIsNone(provider.calls[-1]["prior_assistant_lines"])
        self.assertEqual(session.previous_response_id, "new-response")
        self.assertEqual(results["new"]["commands"][0]["args"], ["current"])
        self.assertTrue(all(t.command.args != ["obsolete"] for t in session.commands.values()))
        if not fail:
            self.assertEqual(results["old"]["commands"], [])
        else:
            self.assertIsInstance(errors.get("old"), OSError)
        return session

    def test_late_model_reply_cannot_commit_commands_or_response_memory(self):
        self.run_blocked_restart(chat(1))

    def test_old_provider_failure_cannot_damage_new_execution(self):
        self.run_blocked_restart(chat(1), fail=True)

    def test_reactive_heartbeat_generation_also_has_commit_fence(self):
        self.run_blocked_restart(heartbeat(1, [
            {"event_type": "activity_narration", "game_tick": 19, "details": {"description": "old"}}]))

    def test_cancellation_retires_before_replacement_sends_any_event(self):
        provider = BlockingProvider()
        session = self.session(provider)
        session.previous_response_id = "committed-history"
        result = []
        worker = threading.Thread(target=lambda: result.append(session.handle_event(chat(1))), daemon=True)
        worker.start()
        try:
            self.assertTrue(provider.entered.wait(2))
            self.assertTrue(session.cancel_execution(1))
            self.assertTrue(worker.is_alive())
            self.assertEqual(session.handle_event(chat(1))["commands"], [])
        finally:
            provider.release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result[0]["commands"], [])
        self.assertEqual(session.previous_response_id, "committed-history")
        self.assertFalse(session.commands)
        self.assertEqual(session.handle_event(chat(2))["commands"][0]["args"], ["current"])

    def test_late_cancellation_cannot_stop_replacement(self):
        session = self.session()
        session.handle_event(chat(2))
        self.assertFalse(session.cancel_execution(1))
        self.assertTrue(session.handle_event(chat(2))["commands"])
        self.assertTrue(session.cancel_execution(2))
        self.assertTrue(session.cancel_execution(2))
        self.assertEqual(session.handle_event(chat(2))["commands"], [])
        self.assertTrue(session.handle_event(chat(3))["commands"])

    def test_cancel_before_first_event_fences_late_startup(self):
        session = self.session()
        self.assertTrue(session.cancel_execution(4))
        self.assertEqual(session.handle_event(chat(4))["commands"], [])
        self.assertEqual(session.handle_event(chat(3))["commands"], [])
        self.assertTrue(session.handle_event(chat(5))["commands"])

    def test_cancel_rejects_invalid_epochs_without_retiring_session(self):
        for epoch in (None, 0, -1, True, 1.0, "1", 2**63):
            session = self.session()
            with self.subTest(epoch=epoch), self.assertRaises(ValueError):
                session.cancel_execution(epoch)
            self.assertTrue(session.handle_event(chat())["commands"])

    def test_cancel_during_restart_with_old_provider_blocked(self):
        provider = BlockingProvider()
        session = self.session(provider)
        session.previous_response_id = "committed-history"
        results = {}
        old = threading.Thread(target=lambda: results.update(old=session.handle_event(chat(1))), daemon=True)
        waiting = threading.Thread(target=lambda: results.update(waiting=session.handle_event(chat(2))), daemon=True)
        old.start()
        try:
            self.assertTrue(provider.entered.wait(2))
            waiting.start()
            deadline = time.monotonic() + 2
            while session.execution_epoch != 2 and time.monotonic() < deadline:
                threading.Event().wait(0.001)
            self.assertEqual(session.execution_epoch, 2)
            self.assertFalse(session.cancel_execution(1))
            self.assertTrue(session.cancel_execution(2))
        finally:
            provider.release.set()
            old.join(2)
            if waiting.ident is not None:
                waiting.join(2)
        self.assertFalse(old.is_alive() or waiting.is_alive())
        self.assertEqual(results["old"]["commands"], [])
        self.assertEqual(results["waiting"]["commands"], [])
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(session.previous_response_id, "committed-history")
        self.assertTrue(session.handle_event(chat(3))["commands"])
        self.assertEqual(provider.calls[-1]["previous_response_id"], "committed-history")

    def test_old_cancel_racing_new_adoption_never_retires_replacement(self):
        for _ in range(40):
            session = self.session()
            session.handle_event(heartbeat(1))
            go = threading.Event()
            errors = []
            def request():
                try:
                    go.wait(2)
                    session.handle_event(chat(2))
                except Exception as exc:
                    errors.append(exc)
            def cancel():
                go.wait(2)
                session.cancel_execution(1)
            new = threading.Thread(target=request, daemon=True)
            old = threading.Thread(target=cancel, daemon=True)
            new.start()
            old.start()
            go.set()
            new.join(2)
            old.join(2)
            self.assertFalse(new.is_alive() or old.is_alive())
            self.assertEqual(errors, [])
            self.assertTrue(session.handle_event(chat(2))["commands"])

    def test_restart_retains_session_identity_and_profile(self):
        session = self.session()
        identity = session.agent_session_id, session.game_session_id, session.profile
        session.handle_event(chat(1))
        session.handle_event(heartbeat(2))
        self.assertEqual((session.agent_session_id, session.game_session_id, session.profile), identity)


if __name__ == "__main__":
    unittest.main()
