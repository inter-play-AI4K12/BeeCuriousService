"""Scheduler admission/churn, remaining-deadline clamp, garden_revision and id-join tests.

Fake providers only: no network, no keys, no paid requests.
"""
import json
import threading
import time
import unittest
from unittest.mock import patch
from urllib import error
import uuid

from beecurious_service.agents.registry import create_agent_registry
from beecurious_service.config import Settings
from beecurious_service.features import BipFeatures
from beecurious_service.models import AgentCommand
from beecurious_service.protocol import ProtocolError, parse_event_envelope
from beecurious_service.providers import GENERATION_DEADLINE, OpenAIAgentProvider, ProviderResult
from beecurious_service.errors import ProviderError
from beecurious_service.scheduler import GenerationScheduler, SchedulerBusy
from beecurious_service.server import BeeCuriousRequestHandler
from beecurious_service.sessions import SessionStore
from beecurious_service.telemetry import LokiTelemetry

FEATURES = BipFeatures(brevity=True, stay_on_task=True, llm_improv=True, tiered_hints=True,
                       interactive_qa=True, time_travel_handover=True, scripted_memory=True)
HELP_LINE = "I'm right here if you need me. Just ask."


def eid(n):
    return str(uuid.UUID(int=n))


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeProvider:
    def __init__(self, hold=False, error=None):
        self.release = threading.Event()
        if not hold:
            self.release.set()
        self.entered = threading.Event()
        self.calls = []
        self.remaining = []
        self.error = error
        self._lock = threading.Lock()
        self.active = 0

    def generate(self, **kwargs):
        deadline = GENERATION_DEADLINE.get()
        with self._lock:
            self.calls.append(kwargs)
            number = len(self.calls)
            self.active += 1
            self.remaining.append(None if deadline is None else deadline - time.monotonic())
        self.entered.set()
        try:
            if not self.release.wait(5):
                raise AssertionError("never released")
            if self.error is not None:
                raise self.error
            return ProviderResult([AgentCommand("say", [f"reply {number}"])],
                                  response_id=f"response-{number}", model="fake")
        finally:
            with self._lock:
                self.active -= 1


def make_store(provider, version="4.0", **kwargs):
    return SessionStore(provider, create_agent_registry(), "bip", version,
                        LokiTelemetry(None, None, None), **kwargs)


def envelope(n, event=None, epoch=1, budget_ms=20000, **extra):
    return {"protocol_version": 2, "execution_epoch": epoch, "event_id": eid(n), "sequence": n,
            "budget_ms": budget_ms, "event": event or {"event_type": "chat", "message": f"m{n}"},
            "context": "", **extra}


def reconcile_payload(epoch=1, revision=None, **execution_fields):
    snapshot = {"game_tick": 5, "current_diversity": 1.0, "player": {"position": [0, 0, 0]},
                "game_events": []}
    if revision is not None:
        snapshot["garden_revision"] = revision
    execution = {"current_command_id": None, "queued_command_ids": [],
                 "completed_command_ids": [], "failed_command_ids": []}
    execution.update(execution_fields)
    return {"protocol_version": 2, "execution_epoch": epoch, "snapshot": snapshot,
            "execution": execution}


def legacy_tick(epoch, events=(), **execution_fields):
    execution = {"current_command_id": None, "queued_command_ids": [],
                 "completed_command_ids": [], "failed_command_ids": []}
    execution.update(execution_fields)
    return {"execution_epoch": epoch, "event": {
        "event_type": "agent_tick", "execution": execution,
        "snapshot": {"game_tick": 1, "current_diversity": 1.0,
                     "player": {"position": [0, 0, 0]}, "game_events": list(events)}}}


def finish(session, event_id, epoch=1, timeout=3.0):
    holder = {}

    def done():
        holder["body"] = session.poll_event(event_id, epoch)[1]
        return holder["body"]["status"] not in ("pending", "running")

    assert wait_for(done, timeout), holder
    return holder["body"]


class Base(unittest.TestCase):
    def setUp(self):
        for target, kwargs in (("urllib.request.urlopen", {"side_effect": AssertionError("net")}),
                               ("beecurious_service.features.get_features",
                                {"return_value": FEATURES})):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)


class SchedulerTest(unittest.TestCase):
    def test_backlog_is_bounded_and_submit_never_blocks(self):
        gate = threading.Event()
        scheduler = GenerationScheduler(workers=1, max_pending=2)
        self.addCleanup(gate.set)
        self.addCleanup(scheduler.shutdown)
        running = threading.Event()
        scheduler.submit(lambda: (running.set(), gate.wait(5)))
        self.assertTrue(running.wait(2))
        scheduler.submit(lambda: None)
        scheduler.submit(lambda: None)
        started = time.monotonic()
        with self.assertRaises(SchedulerBusy):
            scheduler.submit(lambda: None)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(scheduler.pending_count, 2)
        self.assertFalse(scheduler.has_capacity())

    def test_cancel_removes_pending_but_not_running_work(self):
        gate = threading.Event()
        scheduler = GenerationScheduler(workers=1, max_pending=1)
        self.addCleanup(gate.set)
        self.addCleanup(scheduler.shutdown)
        running = threading.Event()
        first = scheduler.submit(lambda: (running.set(), gate.wait(5)))
        self.assertTrue(running.wait(2))
        second = scheduler.submit(lambda: None)
        self.assertFalse(scheduler.cancel(first))
        self.assertTrue(scheduler.cancel(second))
        self.assertEqual(scheduler.pending_count, 0)
        self.assertTrue(scheduler.has_capacity())
        scheduler.submit(lambda: None)


class SchedulerAdmissionThroughSessionsTest(Base):
    def test_create_delete_churn_cannot_grow_backlog_while_workers_are_blocked(self):
        provider = FakeProvider(hold=True)
        store = make_store(provider, provider_workers=2, provider_backlog=2, max_sessions=1000)
        scheduler = store._scheduler
        blockers = [store.create({"game_session_id": f"b{i}"}) for i in range(2)]
        for blocker in blockers:
            blocker.submit_event(envelope(1))
        self.assertTrue(wait_for(lambda: provider.active == 2))
        accepted = rejected = 0
        for index in range(60):
            session = store.create({"game_session_id": f"churn{index}"})
            try:
                session.submit_event(envelope(1))
                accepted += 1
            except ProtocolError as exc:
                self.assertEqual((exc.status, exc.code), (429, "busy"))
                self.assertEqual(exc.body()["status"], "rejected")
                self.assertIsNone(session.ledger.get(eid(1)))
                rejected += 1
            self.assertLessEqual(scheduler.pending_count, 2)
            store.delete(session.session_id)
            self.assertEqual(scheduler.pending_count, 0, "deleted session left work queued")
        self.assertEqual(accepted, 60, "freed backlog must admit new work again")
        self.assertEqual(provider.active, 2)
        self.assertEqual(len(provider.calls), 2)
        provider.release.set()
        store.close_all()

    def test_full_backlog_is_explicit_busy_before_accept(self):
        provider = FakeProvider(hold=True)
        store = make_store(provider, provider_workers=1, provider_backlog=1)
        sessions = [store.create({"game_session_id": f"s{i}"}) for i in range(3)]
        sessions[0].submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        sessions[1].submit_event(envelope(1))  # fills the single backlog slot
        with self.assertRaises(ProtocolError) as caught:
            sessions[2].submit_event(envelope(1))
        self.assertEqual((caught.exception.status, caught.exception.code), (429, "busy"))
        self.assertIsNone(sessions[2].ledger.get(eid(1)))
        provider.release.set()
        finish(sessions[1], eid(1))
        store.close_all()

    def test_accepted_turn_that_cannot_be_scheduled_ends_in_safe_terminal_failure(self):
        """An accepted turn is never silently lost when the backlog fills before it can start."""
        provider = FakeProvider(hold=True)
        store = make_store(provider, provider_workers=1, provider_backlog=1)
        first, other = (store.create({"game_session_id": f"s{i}"}) for i in range(2))
        first.submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        first.submit_event(envelope(2))      # accepted, waiting behind its own session's turn
        other.submit_event(envelope(1))      # takes the only backlog slot
        provider.release.set()               # first turn finishes; its follow-up cannot be queued
        self.assertEqual(finish(first, eid(1))["status"], "completed")
        lost = finish(first, eid(2))
        self.assertEqual((lost["status"], lost["error"]), (
            "failed", {"code": "server_busy", "retryable": True}))
        self.assertEqual(lost["commands"], [])
        self.assertEqual(finish(other, eid(1))["status"], "completed")
        self.assertEqual(first.submit_event(envelope(2))[1]["status"], "failed")  # stored
        store.close_all()

    def test_cancelled_pending_turn_frees_session_slot_for_next_waiter(self):
        provider = FakeProvider(hold=True)
        store = make_store(provider, provider_workers=1, provider_backlog=4)
        blocker, session = (store.create({"game_session_id": f"s{i}"}) for i in range(2))
        blocker.submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        session.submit_event(envelope(1, epoch=1))          # dispatched, pending in scheduler
        session.submit_event(envelope(2, epoch=2))          # new epoch cancels it; own turn queued
        self.assertEqual(store._scheduler.pending_count, 1)
        self.assertEqual(session.poll_event(eid(1), 1)[1]["status"], "cancelled")
        provider.release.set()
        self.assertEqual(finish(session, eid(2), epoch=2)["status"], "completed")
        self.assertEqual(len(provider.calls), 2, "cancelled turn must never reach the provider")
        store.close_all()


class RemainingDeadlineClampTest(Base):
    @staticmethod
    def provider_with_fake_urlopen(outcome=None, **settings_overrides):
        values = dict(host="127.0.0.1", port=0, provider="openai", model="m",
                      default_agent_id="bip", default_agent_version="1.0",
                      openai_api_key="test-key-not-real", openai_base_url="http://127.0.0.1:9/v1",
                      openai_org_id=None, openai_project_id=None, loki_url="", loki_username="",
                      loki_password=None)
        values.update(settings_overrides)
        return OpenAIAgentProvider(Settings(**values))

    def run_provider(self, provider, outcome):
        seen = {}

        def fake_urlopen(http_request, timeout=None, context=None):
            seen["timeout"] = timeout
            return outcome

        class Response:
            def __init__(self, body):
                self.body = body

            def read(self, size=-1):
                data, self.body = self.body, b""
                return data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        text = json.dumps({"commands": [{"type": "say", "args": ["hi"]}]})
        body = json.dumps({"status": "completed", "output_text": text}).encode()
        with patch("beecurious_service.providers.DeadlineTransport.open",
                   side_effect=lambda *a, **k: (fake_urlopen(*a, **k), Response(body))[1]):
            provider.generate("i", {"event_type": "chat"}, None)
        return seen["timeout"]

    def test_provider_budget_is_clamped_to_remaining_job_deadline(self):
        provider = self.provider_with_fake_urlopen()
        self.assertEqual(self.run_provider(provider, None), 15.0)
        token = GENERATION_DEADLINE.set(time.monotonic() + 1.0)
        try:
            timeout = self.run_provider(provider, None)
        finally:
            GENERATION_DEADLINE.reset(token)
        self.assertLessEqual(timeout, 1.0)
        self.assertGreater(timeout, 0.5)

    def test_longer_remaining_time_never_raises_the_provider_cap(self):
        provider = self.provider_with_fake_urlopen()
        token = GENERATION_DEADLINE.set(time.monotonic() + 100.0)
        try:
            self.assertEqual(self.run_provider(provider, None), 15.0)
        finally:
            GENERATION_DEADLINE.reset(token)

    def test_expired_deadline_does_not_start_a_request(self):
        provider = self.provider_with_fake_urlopen()
        token = GENERATION_DEADLINE.set(time.monotonic() - 1.0)
        try:
            with patch("beecurious_service.providers.DeadlineTransport.open",
                       side_effect=AssertionError("request started")):
                with self.assertRaises(ProviderError) as caught:
                    provider.generate("i", {"event_type": "chat"}, None)
        finally:
            GENERATION_DEADLINE.reset(token)
        self.assertEqual((caught.exception.code, caught.exception.retryable),
                         ("provider_timeout", True))

    def test_session_publishes_remaining_time_to_mock_compatible_providers(self):
        clock = FakeClock()
        provider = FakeProvider(hold=True)
        store = make_store(provider, clock=clock)
        session = store.create({"game_session_id": "clamp"})
        session.submit_event(envelope(1, budget_ms=20000))
        self.assertTrue(provider.entered.wait(2))
        session.submit_event(envelope(2, budget_ms=5000))   # waits behind turn 1
        clock.advance(4.0)                                   # 1 s of its 5 s budget remains
        provider.release.set()
        finish(session, eid(2))
        self.assertEqual(len(provider.calls), 2)
        self.assertGreater(provider.remaining[0], 10.0)
        self.assertLessEqual(provider.remaining[1], 1.0)
        self.assertGreater(provider.remaining[1], 0.0)
        store.close_all()

    def test_legacy_mock_without_context_support_still_works(self):
        class PlainMock:
            def generate(self, instructions, event, previous_response_id,
                         prior_assistant_lines=None):
                return ProviderResult([AgentCommand("say", ["ok"])], response_id="r")

        store = make_store(PlainMock())
        session = store.create({"game_session_id": "plain"})
        self.assertEqual(session.handle_event({"event": {"event_type": "chat"}})["commands"][0]
                         ["args"], ["ok"])
        store.close_all()


class GardenRevisionTest(Base):
    def make(self, provider=None, **kwargs):
        provider = provider or FakeProvider()
        store = make_store(provider, **kwargs)
        return provider, store, store.create({"game_session_id": "garden"})

    def test_envelope_accepts_optional_non_negative_long(self):
        self.assertIsNone(parse_event_envelope(envelope(1)).garden_revision)
        self.assertEqual(parse_event_envelope(envelope(1, garden_revision=0)).garden_revision, 0)
        self.assertEqual(parse_event_envelope(envelope(1, garden_revision=2**63 - 1))
                         .garden_revision, 2**63 - 1)
        for bad in (-1, True, 1.5, "1", 2**63, [1]):
            with self.subTest(bad=bad), self.assertRaises(ProtocolError) as caught:
                parse_event_envelope(envelope(1, garden_revision=bad))
            self.assertEqual(caught.exception.status, 400)

    def test_revision_is_part_of_identity_only_when_provided(self):
        without = parse_event_envelope(envelope(1)).fingerprint
        self.assertEqual(without, parse_event_envelope(envelope(1)).fingerprint)
        self.assertNotEqual(without, parse_event_envelope(envelope(1, garden_revision=0)).fingerprint)
        _, _, session = self.make()
        session.submit_event(envelope(1, garden_revision=3))
        finish(session, eid(1))
        with self.assertRaises(ProtocolError) as caught:
            session.submit_event(envelope(1, garden_revision=4))
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(session.submit_event(envelope(1, garden_revision=3))[0], 200)

    def test_echo_only_when_provided_and_default_is_compatible(self):
        _, _, session = self.make()
        session.submit_event(envelope(1))
        plain = finish(session, eid(1))
        self.assertNotIn("garden_revision", plain)
        self.assertNotIn("garden_revision", plain["commands"][0]["_log"])
        self.assertEqual(session.garden_revision, 0)
        session.submit_event(envelope(2, garden_revision=0))
        tagged = finish(session, eid(2))
        self.assertEqual(tagged["garden_revision"], 0)
        self.assertEqual(session.poll_event(eid(2), 1)[1]["garden_revision"], 0)
        self.assertEqual(tagged["commands"][0]["_log"]["garden_revision"], "0")

    def test_newer_revision_closes_gate_of_inflight_and_waiting_turns(self):
        provider = FakeProvider(hold=True)
        _, store, session = self.make(provider)
        session.previous_response_id = "committed"
        session.submit_event(envelope(1, garden_revision=0))
        self.assertTrue(provider.entered.wait(2))
        session.submit_event(envelope(2, garden_revision=0))        # waiting, same revision
        http, body = session.submit_event(envelope(3, garden_revision=1))   # restore happened
        self.assertEqual(http, 202)
        for old in (1, 2):
            polled = session.poll_event(eid(old), 1)[1]
            self.assertEqual((polled["status"], polled["error"]["code"]),
                             ("cancelled", "garden_revision_changed"))
        self.assertEqual(session.previous_response_id, "committed")
        provider.release.set()
        done = finish(session, eid(3))
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["garden_revision"], 1)
        self.assertEqual(provider.calls[-1]["previous_response_id"], "committed")
        self.assertEqual(session.previous_response_id, "response-2")
        self.assertEqual(len(provider.calls), 2, "stale waiting turn must never be generated")
        self.assertEqual(session.execution_epoch, 1, "execution epoch is untouched")
        store.close_all()

    def test_turn_without_revision_follows_current_and_is_fenced_by_a_later_bump(self):
        provider = FakeProvider(hold=True)
        _, store, session = self.make(provider)
        session.submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        session.reconcile(reconcile_payload(1, revision=1))
        self.assertEqual(session.poll_event(eid(1), 1)[1]["error"]["code"],
                         "garden_revision_changed")
        provider.release.set()
        self.assertTrue(wait_for(lambda: session._active is None))
        self.assertFalse(session.commands)
        self.assertIsNone(session.previous_response_id)
        store.close_all()

    def test_event_built_on_older_revision_is_cancelled_and_not_recorded(self):
        provider, _, session = self.make()
        session.reconcile(reconcile_payload(1, revision=2))
        http, body = session.submit_event(envelope(1, garden_revision=1))
        self.assertEqual((http, body["status"], body["error"]["code"], body["garden_revision"]),
                         (200, "cancelled", "stale_garden_revision", 1))
        self.assertIsNone(session.ledger.get(eid(1)))
        self.assertFalse(provider.calls)
        self.assertEqual(session.garden_revision, 2)

    def test_reconcile_updates_revision_echoes_it_and_never_rolls_back(self):
        _, _, session = self.make()
        body = session.reconcile(reconcile_payload(1, revision=3))
        self.assertEqual((body["garden_revision"], session.garden_revision), (3, 3))
        body = session.reconcile(reconcile_payload(1, revision=1))
        self.assertEqual((body["garden_revision"], session.garden_revision), (3, 3))
        self.assertNotIn("garden_revision", session.reconcile(reconcile_payload(1)))
        for bad in (-1, True, 1.5, "2"):
            with self.subTest(bad=bad), self.assertRaises(ProtocolError):
                session.reconcile(reconcile_payload(1, revision=bad))

    def test_unscheduled_old_revision_commands_are_cancelled_scheduled_ones_kept(self):
        provider = FakeProvider()
        provider.commands = None
        _, store, session = self.make(provider)
        first = session.handle_event({"event": {"event_type": "chat"}, "execution_epoch": 1})
        second = session.handle_event({"event": {"event_type": "chat"}, "execution_epoch": 1})
        scheduled = first["commands"][0]["command_id"]
        unscheduled = second["commands"][0]["command_id"] if second["commands"] else None
        session.reconcile(reconcile_payload(1, current_command_id=scheduled))
        body = session.reconcile(reconcile_payload(1, revision=1, current_command_id=scheduled))
        self.assertEqual(body["commands"], [], "old-garden commands must not be re-sent")
        self.assertEqual(session.commands[scheduled].state, "scheduled")
        for command_id, tracked in session.commands.items():
            if command_id != scheduled:
                self.assertEqual(tracked.state, "cancelled")
        self.assertIsNotNone(unscheduled)

    def test_confirmed_memory_survives_rewind(self):
        provider = FakeProvider()
        _, store, session = self.make(provider)
        reply = session.handle_event(legacy_tick(1, [{
            "event_type": "activity_beat", "game_tick": 1,
            "details": {"activity": "actual", "beat": "help"}}]))
        command_id = [c for c in reply["commands"] if c["type"] == "say"][-1]["command_id"]
        session.handle_event(legacy_tick(1, completed_command_ids=[command_id]))
        self.assertEqual([t for _, t in session.heard_scripted], [HELP_LINE])
        session.reconcile(reconcile_payload(1, revision=1))
        self.assertEqual([t for _, t in session.heard_scripted], [HELP_LINE])
        session.submit_event(envelope(1, garden_revision=1))
        finish(session, eid(1))
        self.assertEqual(provider.calls[-1]["prior_assistant_lines"], [HELP_LINE])

    def test_new_game_epoch_resets_revision_to_zero(self):
        _, _, session = self.make()
        session.reconcile(reconcile_payload(1, revision=5))
        self.assertEqual(session.garden_revision, 5)
        session.submit_event(envelope(1, epoch=2))
        self.assertEqual(session.garden_revision, 0)
        finish(session, eid(1), epoch=2)
        session.submit_event(envelope(2, epoch=2, garden_revision=0))
        self.assertEqual(finish(session, eid(2), epoch=2)["garden_revision"], 0)

    def test_legacy_untagged_events_are_unaffected(self):
        _, _, session = self.make()
        self.assertTrue(session.handle_event({"event": {"event_type": "chat"}})["commands"])
        self.assertEqual(session.garden_revision, 0)


class IdJoinMetadataTest(Base):
    def test_command_log_metadata_carries_join_ids(self):
        provider = FakeProvider()
        store = make_store(provider)
        session = store.create({"game_session_id": "study-game-7"})
        session.submit_event(envelope(1, event={"event_type": "chat", "message": "hi",
                                                "log_input_id": "utterance-9"}))
        done = finish(session, eid(1))
        log = done["commands"][0]["_log"]
        self.assertEqual((log["game_session_id"], log["agent_session_id"], log["execution_epoch"],
                          log["event_id"], log["input_id"], log["origin"]),
                         ("study-game-7", session.agent_session_id, "1", eid(1), "utterance-9",
                          "model"))
        self.assertTrue(log["generation_id"])
        self.assertEqual(log["interaction_id"], done["interaction_id"])
        store.close_all()

    def test_scripted_beat_metadata_keeps_beat_and_adds_ids(self):
        store = make_store(FakeProvider())
        session = store.create({"game_session_id": "g"})
        reply = session.handle_event(legacy_tick(1, [{
            "event_type": "activity_beat", "game_tick": 1,
            "details": {"activity": "actual", "beat": "help", "log_input_id": "ready-1"}}]))
        log = reply["commands"][-1]["_log"]
        self.assertEqual((log["origin"], log["beat"], log["input_id"], log["game_session_id"],
                          log["agent_session_id"], log["execution_epoch"]),
                         ("scripted", "help", "ready-1", "g", session.agent_session_id, "1"))
        store.close_all()


class ClientDisconnectTest(unittest.TestCase):
    class Aborted:
        def write(self, data):
            raise ConnectionAbortedError(10053, "software caused connection abort")

        def flush(self):
            raise BrokenPipeError()

    def handler(self):
        handler = BeeCuriousRequestHandler.__new__(BeeCuriousRequestHandler)
        handler.wfile = self.Aborted()
        handler.command = "POST"
        handler.path = "/v1/sessions/x/events"
        handler.request_version = "HTTP/1.0"
        handler.requestline = "POST /v1/sessions/x/events HTTP/1.0"
        handler.client_address = ("127.0.0.1", 1)
        handler.close_connection = False
        return handler

    def test_aborted_write_is_expected_not_a_second_failure(self):
        handler = self.handler()
        with self.assertNoLogs("beecurious_service.server", level="WARNING"):
            handler._write_json(200, {"ok": True})  # must not raise
        self.assertTrue(handler.close_connection)

    def test_failure_response_to_vanished_client_does_not_raise(self):
        handler = self.handler()
        # The real handler failure remains observable; only the expected aborted response is quiet.
        with self.assertLogs("beecurious_service.server", level="ERROR") as captured:
            handler._guarded(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertEqual(len(captured.records), 1)
        self.assertIn("Request failed", captured.records[0].getMessage())
        self.assertTrue(handler.close_connection)


if __name__ == "__main__":
    unittest.main()
