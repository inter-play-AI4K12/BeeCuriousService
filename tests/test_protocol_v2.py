"""Protocol v2 / reserve-generate-commit regressions. Fake providers only: no network, no keys.

Every audited service failure has a test here that reverses its old behaviour.
"""
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from beecurious_service.agents.registry import create_agent_registry
from beecurious_service.features import BipFeatures
from beecurious_service.ledger import EventLedger
from beecurious_service.models import AgentCommand
from beecurious_service.protocol import ProtocolError, parse_event_envelope, parse_reconcile
from beecurious_service.providers import ProviderResult
from beecurious_service.sessions import (
    MAX_NONTERMINAL_COMMANDS,
    SessionCapacityError,
    SessionStore,
)
from beecurious_service.telemetry import LokiTelemetry

FEATURES = BipFeatures(brevity=True, stay_on_task=True, llm_improv=True, tiered_hints=True,
                       interactive_qa=True, time_travel_handover=True, scripted_memory=True)
HELP_LINE = "I'm right here if you need me. Just ask."
ROUND_REACT_FALLBACK = "Ooh, let's see what changed this time."


def eid(n: int) -> str:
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
    """Controllable provider: optionally held until released; tracks concurrency."""

    def __init__(self, hold=False, error=None, commands=None):
        self.release = threading.Event()
        if not hold:
            self.release.set()
        self.entered = threading.Event()
        self.calls = []
        self.error = error
        self.commands = commands
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def generate(self, **kwargs):
        with self._lock:
            self.calls.append(kwargs)
            number = len(self.calls)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        self.entered.set()
        try:
            if not self.release.wait(5):
                raise AssertionError("test never released the provider")
            if self.error is not None:
                raise self.error
            commands = self.commands or [AgentCommand("say", [f"reply {number}"])]
            return ProviderResult(list(commands), response_id=f"response-{number}", model="fake")
        finally:
            with self._lock:
                self.active -= 1


def make_store(provider, version="4.0", **kwargs):
    return SessionStore(provider, create_agent_registry(), "bip", version,
                        LokiTelemetry(None, None, None), **kwargs)


def make_session(provider, version="4.0", **kwargs):
    store = make_store(provider, version, **kwargs)
    return store, store.create({"game_session_id": "v2-test"})


def chat_event(text="hello"):
    return {"event_type": "chat", "message": text}


def envelope(n, event=None, epoch=1, budget_ms=20000, context=""):
    return {"protocol_version": 2, "execution_epoch": epoch, "event_id": eid(n), "sequence": n,
            "budget_ms": budget_ms, "event": event or chat_event(f"m{n}"), "context": context}


def execution(**fields):
    base = {"current_command_id": None, "queued_command_ids": [], "completed_command_ids": [],
            "failed_command_ids": []}
    base.update(fields)
    return base


def snapshot(events=(), tick=20):
    return {"game_tick": tick, "current_diversity": 10.0, "player": {"position": [0, 64, 0]},
            "game_events": list(events)}


def tick_event(events=(), **execution_fields):
    return {"event_type": "agent_tick", "snapshot": snapshot(events),
            "execution": execution(**execution_fields)}


def legacy_tick(epoch=None, events=(), **execution_fields):
    payload = {"event": tick_event(events, **execution_fields)}
    if epoch is not None:
        payload["execution_epoch"] = epoch
    return payload


def reconcile_payload(epoch=1, **execution_fields):
    return {"protocol_version": 2, "execution_epoch": epoch, "snapshot": snapshot(),
            "execution": execution(**execution_fields)}


def beat(activity, name, **details):
    return {"event_type": "activity_beat", "game_tick": 1,
            "details": {"activity": activity, "beat": name, **details}}


class NoNetworkTestCase(unittest.TestCase):
    """Any attempt at a provider/network request fails the test."""

    def setUp(self):
        patcher = patch("urllib.request.urlopen", side_effect=AssertionError("network used"))
        patcher.start()
        self.addCleanup(patcher.stop)
        features = patch("beecurious_service.features.get_features", return_value=FEATURES)
        features.start()
        self.addCleanup(features.stop)

    def finish(self, status_body, session, event_id, epoch=1, timeout=3.0):
        """Poll until the event is terminal; return the body."""
        holder = {}

        def done():
            holder["status"], holder["body"] = session.poll_event(event_id, epoch)
            return holder["body"]["status"] not in ("pending", "running")

        self.assertTrue(wait_for(done, timeout), f"event never finished: {holder}")
        return holder["body"]


class EnvelopeValidationTest(unittest.TestCase):
    def test_valid_envelope_parses_and_normalises_uuid(self):
        env = parse_event_envelope(envelope(1) | {"event_id": eid(1).upper()})
        self.assertEqual((env.epoch, env.event_id, env.sequence, env.budget_ms),
                         (1, eid(1), 1, 20000))

    def test_rejections(self):
        base = envelope(1)
        bad = [
            {"protocol_version": 1}, {"protocol_version": None}, {"protocol_version": True},
            {"execution_epoch": 0}, {"execution_epoch": True}, {"execution_epoch": 2**63},
            {"sequence": 0}, {"sequence": 1.0}, {"event_id": "not-a-uuid"}, {"event_id": 5},
            {"budget_ms": 0}, {"budget_ms": 20001}, {"budget_ms": True}, {"budget_ms": "9"},
            {"event": []}, {"context": 7},
        ]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(ProtocolError) as caught:
                parse_event_envelope(base | change)
            self.assertEqual(caught.exception.status, 400)

    def test_version_mismatch_names_supported_capabilities(self):
        with self.assertRaises(ProtocolError) as caught:
            parse_event_envelope(envelope(1) | {"protocol_version": 1})
        self.assertEqual(caught.exception.code, "unsupported_protocol_version")
        self.assertIn("event_idempotency", str(caught.exception))

    def test_reconcile_envelope(self):
        epoch, snap, execution_state = parse_reconcile(reconcile_payload(3))
        self.assertEqual(epoch, 3)
        self.assertIn("game_tick", snap)
        with self.assertRaises(ProtocolError):
            parse_reconcile(reconcile_payload() | {"snapshot": []})


class LedgerTest(unittest.TestCase):
    def test_pending_never_evicted_and_terminal_bounded(self):
        ledger = EventLedger(terminal_retention=2)
        pending = ledger.register(eid(1), 1, 1, "f1")
        for n in range(2, 7):
            ledger.finish(ledger.register(eid(n), 1, n, f"f{n}"), "completed")
        self.assertIs(ledger.get(eid(1)), pending)
        self.assertIsNone(ledger.get(eid(2)))
        self.assertIsNone(ledger.get(eid(4)))
        self.assertIsNotNone(ledger.get(eid(5)))
        self.assertEqual(ledger.pending_count, 1)
        self.assertEqual(ledger.max_sequence(1), 6)

    def test_finish_is_once_only(self):
        ledger = EventLedger()
        record = ledger.register(eid(1), 1, 1, "f")
        self.assertTrue(ledger.finish(record, "failed", error={"code": "x"}))
        self.assertFalse(ledger.finish(record, "completed"))
        self.assertEqual(record.status, "failed")


class IdempotentAsyncEventsTest(NoNetworkTestCase):
    def test_async_pending_then_polled_completion_with_stable_ids(self):
        provider = FakeProvider(hold=True)
        _, session = make_session(provider)
        http, body = session.submit_event(envelope(1))
        self.assertEqual(http, 202)
        self.assertIn(body["status"], ("pending", "running"))
        self.assertEqual(body["commands"], [])
        self.assertEqual((body["protocol_version"], body["execution_epoch"], body["event_id"],
                          body["sequence"]), (2, 1, eid(1), 1))
        self.assertTrue(provider.entered.wait(2))
        self.assertEqual(session.poll_event(eid(1), 1)[0], 202)
        provider.release.set()
        done = self.finish(None, session, eid(1))
        self.assertEqual(done["status"], "completed")
        http, polled = session.poll_event(eid(1), 1)
        self.assertEqual(http, 200)
        self.assertEqual(polled["commands"], done["commands"])
        self.assertTrue(done["commands"][0]["command_id"])
        self.assertEqual(len(provider.calls), 1)

    def test_same_id_replay_returns_same_result_and_command_ids(self):
        """Audit: identical_event_replay_gets_new_command_ids."""
        provider = FakeProvider()
        _, session = make_session(provider)
        session.submit_event(envelope(1))
        first = self.finish(None, session, eid(1))
        http, replay = session.submit_event(envelope(1))
        self.assertEqual(http, 200)
        self.assertEqual(replay["commands"], first["commands"])
        self.assertEqual(replay["status"], "completed")
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(len(session.commands), 1)

    def test_replay_while_pending_returns_pending_without_second_generation(self):
        provider = FakeProvider(hold=True)
        _, session = make_session(provider)
        self.assertEqual(session.submit_event(envelope(1))[0], 202)
        self.assertEqual(session.submit_event(envelope(1))[0], 202)
        provider.release.set()
        self.finish(None, session, eid(1))
        self.assertEqual(len(provider.calls), 1)

    def test_replay_may_carry_smaller_remaining_budget(self):
        _, session = make_session(FakeProvider())
        session.submit_event(envelope(1, budget_ms=20000))
        self.finish(None, session, eid(1))
        self.assertEqual(session.submit_event(envelope(1, budget_ms=3000))[0], 200)

    def test_conflicting_reuse_is_409(self):
        _, session = make_session(FakeProvider())
        session.submit_event(envelope(1))
        for changed in (envelope(1, event=chat_event("different")),
                        envelope(1, context="other context"),
                        envelope(1, epoch=2)):
            with self.subTest(changed=changed["event"]), self.assertRaises(ProtocolError) as caught:
                session.submit_event(changed)
            self.assertEqual((caught.exception.status, caught.exception.code),
                             (409, "event_id_conflict"))

    def test_new_ids_need_increasing_sequence_duplicates_allowed(self):
        _, session = make_session(FakeProvider())
        session.submit_event(envelope(5))
        self.finish(None, session, eid(5))
        for sequence in (5, 4):
            bad = envelope(sequence) | {"event_id": eid(100 + sequence)}
            with self.subTest(sequence=sequence), self.assertRaises(ProtocolError) as caught:
                session.submit_event(bad)
            self.assertEqual((caught.exception.status, caught.exception.code),
                             (409, "sequence_not_increasing"))
        self.assertEqual(session.submit_event(envelope(5))[0], 200)
        self.assertEqual(session.submit_event(envelope(6))[0], 202)

    def test_evicted_old_event_is_409_not_regenerated(self):
        provider = FakeProvider()
        _, session = make_session(provider)
        session.ledger = EventLedger(terminal_retention=2)
        for n in range(1, 5):
            session.submit_event(envelope(n))
            self.finish(None, session, eid(n))
        self.assertEqual(len(provider.calls), 4)
        with self.assertRaises(ProtocolError) as caught:
            session.submit_event(envelope(1))
        self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(ProtocolError) as polled:
            session.poll_event(eid(1), 1)
        self.assertEqual(polled.exception.status, 404)
        self.assertEqual(len(provider.calls), 4)

    def test_pending_events_are_never_evicted_by_retention(self):
        provider = FakeProvider(hold=True)
        _, session = make_session(provider)
        session.ledger = EventLedger(terminal_retention=1)
        for n in range(1, 6):
            session.submit_event(envelope(n))
        for n in range(1, 6):
            self.assertIsNotNone(session.ledger.get(eid(n)))
        provider.release.set()
        self.finish(None, session, eid(5))

    def test_poll_unknown_event_and_wrong_epoch(self):
        _, session = make_session(FakeProvider())
        with self.assertRaises(ProtocolError) as unknown:
            session.poll_event(eid(9), 1)
        self.assertEqual(unknown.exception.status, 404)
        session.submit_event(envelope(1))
        with self.assertRaises(ProtocolError) as mismatch:
            session.poll_event(eid(1), 2)
        self.assertEqual(mismatch.exception.status, 409)

    def test_overcapacity_is_rejected_before_accepting_and_order_is_preserved(self):
        """<=4 waiting turns plus one active; a sixth is a visible 429 and is never recorded."""
        provider = FakeProvider(hold=True)
        _, session = make_session(provider)
        for n in range(1, 6):
            self.assertEqual(session.submit_event(envelope(n))[0], 202)
        with self.assertRaises(ProtocolError) as caught:
            session.submit_event(envelope(6))
        self.assertEqual((caught.exception.status, caught.exception.code), (429, "busy"))
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(caught.exception.body()["status"], "rejected")
        self.assertIsNone(session.ledger.get(eid(6)))
        provider.release.set()
        self.finish(None, session, eid(5))
        self.assertEqual([c["event"]["message"] for c in provider.calls],
                         ["m1", "m2", "m3", "m4", "m5"])
        self.assertEqual(provider.max_active, 1, "one active generation per session")
        self.assertEqual(session.submit_event(envelope(6))[0], 202)

    def test_stale_epoch_event_is_cancelled_not_generated(self):
        provider = FakeProvider()
        _, session = make_session(provider)
        session.submit_event(envelope(1, epoch=5))
        self.finish(None, session, eid(1), epoch=5)
        http, body = session.submit_event(envelope(2, epoch=4))
        self.assertEqual((http, body["status"], body["error"]["code"]),
                         (200, "cancelled", "stale_epoch"))
        self.assertEqual(len(provider.calls), 1)

    def test_generic_chat_failure_is_failed_status_without_invented_dialogue(self):
        provider = FakeProvider(error=OSError("socket exploded with SECRET-DETAIL"))
        _, session = make_session(provider)
        session.submit_event(envelope(1))
        body = self.finish(None, session, eid(1))
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["commands"], [])
        self.assertEqual(body["error"], {"code": "provider_unavailable", "retryable": True})
        self.assertNotIn("SECRET-DETAIL", str(body))
        self.assertFalse(session.commands)
        self.assertIsNone(session.previous_response_id)
        # the stored terminal failure is returned for the same id; it is not regenerated
        self.assertEqual(session.submit_event(envelope(1))[1]["status"], "failed")
        self.assertEqual(len(provider.calls), 1)

    def test_tagged_tick_is_idempotent_and_returns_outstanding_commands(self):
        provider = FakeProvider()
        _, session = make_session(provider)
        session.submit_event(envelope(1))
        reply = self.finish(None, session, eid(1))
        http, body = session.submit_event(envelope(2, event=tick_event()))
        self.assertEqual(http, 200)
        self.assertEqual(body["commands"], reply["commands"])
        self.assertEqual(session.submit_event(envelope(2, event=tick_event()))[1], body)


class BlockedProviderAvailabilityTest(NoNetworkTestCase):
    def run_with_timeout(self, fn, seconds=1.0):
        out = {}
        thread = threading.Thread(target=lambda: out.update(value=fn()), daemon=True)
        started = time.monotonic()
        thread.start()
        thread.join(seconds)
        self.assertFalse(thread.is_alive(), "call blocked behind the provider")
        return out["value"], time.monotonic() - started

    def test_heartbeat_and_reconcile_complete_while_provider_is_held(self):
        """Audit: heartbeat_waits_for_model_lock."""
        provider = FakeProvider(hold=True)
        _, session = make_session(provider)
        session.submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        legacy, _ = self.run_with_timeout(lambda: session.handle_event(legacy_tick(1)))
        self.assertEqual(legacy["commands"], [])
        body, elapsed = self.run_with_timeout(lambda: session.reconcile(reconcile_payload(1)))
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["pending_turns"], 1)
        self.assertLess(elapsed, 0.5)
        self.assertEqual(len(provider.calls), 1)
        provider.release.set()
        self.finish(None, session, eid(1))

    def test_reconcile_never_generates_or_runs_beats(self):
        provider = FakeProvider(error=AssertionError("provider must not be called"))
        _, session = make_session(provider)
        payload = reconcile_payload(1)
        payload["snapshot"]["game_events"] = [beat("actual", "help"), beat("actual", "round_react")]
        body = session.reconcile(payload)
        self.assertEqual(body["commands"], [])
        self.assertFalse(provider.calls)
        self.assertFalse(session.commands)

    def test_reconcile_reports_stale_epoch_as_cancelled(self):
        _, session = make_session(FakeProvider())
        session.reconcile(reconcile_payload(5))
        body = session.reconcile(reconcile_payload(4))
        self.assertEqual((body["status"], body["error"]["code"]), ("cancelled", "stale_epoch"))
        self.assertEqual(body["commands"], [])

    def test_scheduled_game_events_travel_the_ordered_lane_behind_pending_turns(self):
        provider = FakeProvider(hold=True)
        _, session = make_session(provider)
        session.submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        # A scripted beat must not overtake the earlier pending turn.
        http, body = session.submit_event(envelope(2, event=tick_event([beat("actual", "help")])))
        self.assertEqual((http, body["status"]), (202, "pending"))
        self.assertFalse(session.commands)
        provider.release.set()
        done = self.finish(None, session, eid(2))
        self.assertEqual([c["args"] for c in done["commands"] if c["type"] == "say"],
                         [["reply 1"], [HELP_LINE]])


class FencedCommitTest(NoNetworkTestCase):
    def test_delete_marks_session_closed_and_late_result_issues_nothing(self):
        """Audit: deleted_inflight_session_still_issues_commands."""
        provider = FakeProvider(hold=True)
        store, session = make_session(provider)
        session.previous_response_id = "committed"
        session.submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        self.assertTrue(store.delete(session.session_id))
        self.assertTrue(session.closed)
        self.assertIsNone(store.get(session.session_id))
        self.assertEqual(session.poll_event(eid(1), 1)[1]["status"], "cancelled")
        provider.release.set()
        self.assertTrue(wait_for(lambda: provider.active == 0 and session._active is None))
        self.assertFalse(session.commands)
        self.assertEqual(session.previous_response_id, "committed")
        with self.assertRaises(ProtocolError) as caught:
            session.submit_event(envelope(2))
        self.assertEqual(caught.exception.status, 404)

    def test_deadline_expiry_closes_gate_even_if_provider_continues(self):
        """Late result after the deadline cannot issue commands or advance chain/memory."""
        clock = FakeClock()
        provider = FakeProvider(hold=True)
        _, session = make_session(provider, clock=clock)
        session.previous_response_id = "committed"
        with session.lock:
            session.heard_scripted.append((1, "heard line"))
        session._heard_seq = 1
        session.submit_event(envelope(1, budget_ms=1000))
        self.assertTrue(provider.entered.wait(2))
        clock.advance(2.0)
        body = session.poll_event(eid(1), 1)[1]
        self.assertEqual((body["status"], body["error"]),
                         ("failed", {"code": "deadline_exceeded", "retryable": True}))
        provider.release.set()
        self.assertTrue(wait_for(lambda: provider.active == 0 and session._active is None))
        self.assertFalse(session.commands)
        self.assertEqual(session.previous_response_id, "committed")
        self.assertEqual(session.heard_scripted, [(1, "heard line")])
        self.assertEqual(session.poll_event(eid(1), 1)[1]["status"], "failed")

    def test_waiting_turn_expires_while_provider_slot_is_occupied(self):
        clock = FakeClock()
        provider = FakeProvider(hold=True)
        _, session = make_session(provider, clock=clock)
        session.submit_event(envelope(1))
        session.submit_event(envelope(2, budget_ms=500))
        clock.advance(1.0)
        self.assertEqual(session.poll_event(eid(2), 1)[1]["error"]["code"], "deadline_exceeded")
        provider.release.set()
        self.finish(None, session, eid(1))
        self.assertEqual(len(provider.calls), 1)

    def test_new_epoch_cancels_old_job_and_preserves_committed_memory(self):
        provider = FakeProvider(hold=True)
        _, session = make_session(provider)
        session.previous_response_id = "committed"
        session.submit_event(envelope(1, epoch=1))
        self.assertTrue(provider.entered.wait(2))
        http, body = session.submit_event(envelope(2, epoch=2))
        self.assertEqual(http, 202)
        old = session.poll_event(eid(1), 1)[1]
        self.assertEqual((old["status"], old["error"]["code"]), ("cancelled", "epoch_replaced"))
        self.assertEqual(session.previous_response_id, "committed")
        provider.release.set()
        done = self.finish(None, session, eid(2), epoch=2)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(provider.calls[-1]["previous_response_id"], "committed")
        self.assertEqual(session.previous_response_id, "response-2")
        self.assertTrue(all(t.epoch == 2 for t in session.commands.values()))

    def test_execution_cancel_closes_gate_for_tagged_job(self):
        provider = FakeProvider(hold=True)
        _, session = make_session(provider)
        session.submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        self.assertTrue(session.cancel_execution(1))
        self.assertEqual(session.poll_event(eid(1), 1)[1]["status"], "cancelled")
        provider.release.set()
        self.assertTrue(wait_for(lambda: session._active is None))
        self.assertFalse(session.commands)
        self.assertIsNone(session.previous_response_id)


class BoundedWorkersTest(NoNetworkTestCase):
    def test_global_provider_workers_are_bounded_across_sessions(self):
        provider = FakeProvider(hold=True)
        store = make_store(provider, provider_workers=2, max_sessions=8)
        sessions = [store.create({"game_session_id": f"s{i}"}) for i in range(4)]
        for index, session in enumerate(sessions):
            session.submit_event(envelope(1, event=chat_event(f"s{index}")))
        self.assertTrue(wait_for(lambda: provider.active == 2))
        time.sleep(0.15)
        self.assertEqual((provider.active, provider.max_active), (2, 2))
        provider.release.set()
        for session in sessions:
            self.finish(None, session, eid(1))
        self.assertEqual(provider.max_active, 2)
        self.assertEqual(len(provider.calls), 4)
        store.close_all()

    def test_session_cap_and_idle_ttl(self):
        clock = FakeClock()
        store = make_store(FakeProvider(), max_sessions=2, idle_ttl_s=10, clock=clock)
        first = store.create({"game_session_id": "a"})
        store.create({"game_session_id": "b"})
        with self.assertRaises(SessionCapacityError):
            store.create({"game_session_id": "c"})
        clock.advance(11)
        third = store.create({"game_session_id": "c"})
        self.assertTrue(first.closed)
        self.assertIsNone(store.get(first.session_id))
        self.assertEqual(len(store), 1)
        self.assertIsNotNone(store.get(third.session_id))

    def test_idle_ttl_spares_session_with_turn_in_flight(self):
        clock = FakeClock()
        provider = FakeProvider(hold=True)
        store = make_store(provider, idle_ttl_s=10, clock=clock)
        session = store.create({"game_session_id": "busy"})
        session.submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        clock.advance(100)
        self.assertEqual(store.sweep(), 0)
        provider.release.set()
        self.finish(None, session, eid(1))
        store.close_all()

    def test_close_all_shuts_every_gate(self):
        provider = FakeProvider(hold=True)
        store, session = make_session(provider)
        session.submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        store.close_all()
        body = session.poll_event(eid(1), 1)[1]
        self.assertEqual((body["status"], body["error"]["code"]), ("failed", "service_shutdown"))
        provider.release.set()
        with self.assertRaises(SessionCapacityError):
            store.create({"game_session_id": "late"})


class CommandRetentionAndQueueLossTest(NoNetworkTestCase):
    def test_more_than_500_unacknowledged_commands_are_all_retained(self):
        """Audit: unacknowledged_command_evicted_at501."""
        commands = [AgentCommand("say", [f"line {i}"]) for i in range(600)]
        _, session = make_session(FakeProvider(commands=commands))
        reply = session.handle_event({"event": chat_event(), "execution_epoch": 1})
        ids = [c["command_id"] for c in reply["commands"]]
        self.assertEqual(len(ids), 600)
        self.assertEqual(len(session.commands), 600)
        resent = session.handle_event(legacy_tick(1))["commands"]
        self.assertEqual([c["command_id"] for c in resent], ids)
        # terminal history is bounded separately and never evicts the unacknowledged tail
        session.handle_event(legacy_tick(1, completed_command_ids=ids[:550]))
        self.assertEqual(len(session.commands), 500 + 50)
        remaining = session.handle_event(legacy_tick(1))["commands"]
        self.assertEqual([c["command_id"] for c in remaining], ids[550:])
        self.assertTrue(all(i in session.commands for i in ids[550:]))

    def test_admission_rejects_instead_of_evicting_when_nonterminal_backlog_is_full(self):
        commands = [AgentCommand("say", [f"l{i}"]) for i in range(MAX_NONTERMINAL_COMMANDS)]
        provider = FakeProvider(commands=commands)
        _, session = make_session(provider)
        session.submit_event(envelope(1))
        self.finish(None, session, eid(1))
        with self.assertRaises(ProtocolError) as caught:
            session.submit_event(envelope(2))
        self.assertEqual((caught.exception.status, caught.exception.code), (429, "busy"))
        self.assertEqual(len(session.commands), MAX_NONTERMINAL_COMMANDS)

    def test_scheduled_commands_are_not_reissued_after_client_queue_loss(self):
        """Audit: scheduled_commands_not_resent_after_queue_disappears."""
        commands = [AgentCommand("say", ["one"]), AgentCommand("say", ["two"])]
        _, session = make_session(FakeProvider(commands=commands))
        reply = session.handle_event({"event": chat_event(), "execution_epoch": 1})
        first, second = [c["command_id"] for c in reply["commands"]]
        body = session.reconcile(reconcile_payload(1, current_command_id=first,
                                                   queued_command_ids=[second]))
        self.assertEqual(body["commands"], [])
        self.assertNotIn("lost_command_ids", body)
        # the client queue disappears (e.g. reconnect): nothing is replayed, loss is explicit
        body = session.reconcile(reconcile_payload(1))
        self.assertEqual(body["commands"], [])
        self.assertEqual(sorted(body["lost_command_ids"]), sorted([first, second]))
        self.assertEqual(body["recovery"], "queue_lost")
        self.assertEqual(session.commands[first].state, "lost")
        again = session.reconcile(reconcile_payload(1))
        self.assertNotIn("lost_command_ids", again)
        self.assertEqual(again["commands"], [])

    def test_never_scheduled_commands_are_still_resent(self):
        _, session = make_session(FakeProvider())
        reply = session.handle_event({"event": chat_event(), "execution_epoch": 1})
        body = session.reconcile(reconcile_payload(1))
        self.assertEqual(body["commands"], reply["commands"])

    def test_terminal_outcomes_cancelled_and_text_only_are_final(self):
        commands = [AgentCommand("say", [f"l{i}"]) for i in range(3)]
        _, session = make_session(FakeProvider(commands=commands))
        ids = [c["command_id"] for c in
               session.handle_event({"event": chat_event(), "execution_epoch": 1})["commands"]]
        session.reconcile(reconcile_payload(1, cancelled_command_ids=[ids[0]],
                                            text_only_command_ids=[ids[1]],
                                            completed_command_ids=[ids[2]]))
        self.assertEqual([session.commands[i].state for i in ids],
                         ["cancelled", "text_only", "completed"])
        session.reconcile(reconcile_payload(1, failed_command_ids=ids))
        self.assertEqual([session.commands[i].state for i in ids],
                         ["cancelled", "text_only", "completed"])


class PreparedFallbackTest(NoNetworkTestCase):
    def test_improv_error_uses_existing_prepared_beat_lines(self):
        """Audit: improv_error_skips_existing_prepared_line."""
        provider = FakeProvider(error=OSError("provider down"))
        _, session = make_session(provider)
        http, body = session.submit_event(envelope(1, event=tick_event([beat("actual", "round_react")])))
        done = self.finish(None, session, eid(1))
        self.assertEqual(done["status"], "completed")
        self.assertEqual([(c["type"], c["args"]) for c in done["commands"]],
                         [("say", [ROUND_REACT_FALLBACK])])
        self.assertEqual(done["commands"][0]["_log"]["origin"], "scripted")
        self.assertEqual(done["degraded"][0]["code"], "provider_unavailable")
        self.assertEqual(done["degraded"][0]["fallback"], "prepared_lines")
        self.assertEqual(len(provider.calls), 1)

    def test_improv_success_uses_model_not_prepared_line(self):
        _, session = make_session(FakeProvider())
        session.submit_event(envelope(1, event=tick_event([beat("actual", "round_react")])))
        done = self.finish(None, session, eid(1))
        self.assertEqual(done["commands"][0]["args"], ["reply 1"])
        self.assertEqual(done["commands"][0]["_log"]["origin"], "model")
        self.assertNotIn("degraded", done)

    def test_legacy_reactive_failure_invents_no_dialogue_and_is_recorded(self):
        provider = FakeProvider(error=OSError("down"))
        _, session = make_session(provider)
        event = {"event_type": "activity_narration", "game_tick": 1,
                 "details": {"description": "a bee"}}
        session.submit_event(envelope(1, event=tick_event([event])))
        done = self.finish(None, session, eid(1))
        self.assertEqual(done["commands"], [])
        self.assertEqual(done["degraded"][0]["source"], "reactive_event")

    def test_improv_failure_after_gate_closed_issues_nothing(self):
        provider = FakeProvider(hold=True, error=OSError("down"))
        _, session = make_session(provider)
        session.submit_event(envelope(1, event=tick_event([beat("actual", "round_react")])))
        self.assertTrue(provider.entered.wait(2))
        session.cancel_execution(1)
        provider.release.set()
        self.assertTrue(wait_for(lambda: session._active is None))
        self.assertFalse(session.commands)


class DeliveryAwareMemoryTest(NoNetworkTestCase):
    def issue_help(self, session, epoch=1):
        reply = session.handle_event(legacy_tick(epoch, [beat("actual", "help")]))
        # Earlier unacknowledged commands are re-sent too; the newest is last.
        say = [c for c in reply["commands"] if c["type"] == "say"]
        self.assertEqual(say[-1]["args"], [HELP_LINE])
        return say[-1]["command_id"]

    def chat_lines(self, session, provider, epoch=1):
        session.handle_event({"event": chat_event("what did you say"), "execution_epoch": epoch})
        return provider.calls[-1]["prior_assistant_lines"]

    def test_issuance_alone_is_not_memory(self):
        provider = FakeProvider()
        _, session = make_session(provider)
        self.issue_help(session)
        self.assertEqual(session.heard_scripted, [])
        self.assertIsNone(self.chat_lines(session, provider))

    def test_completed_or_text_only_line_is_injected_once_then_folded(self):
        provider = FakeProvider()
        _, session = make_session(provider)
        command_id = self.issue_help(session)
        session.handle_event(legacy_tick(1, completed_command_ids=[command_id]))
        self.assertEqual(self.chat_lines(session, provider), [HELP_LINE])
        self.assertEqual(session.heard_scripted, [])
        self.assertIsNone(self.chat_lines(session, provider))
        displayed = self.issue_help(session)
        session.reconcile(reconcile_payload(1, text_only_command_ids=[displayed]))
        self.assertEqual(self.chat_lines(session, provider), [HELP_LINE])

    def test_failed_cancelled_and_lost_lines_are_dropped(self):
        provider = FakeProvider()
        _, session = make_session(provider)
        failed = self.issue_help(session)
        cancelled = self.issue_help(session)
        scheduled = self.issue_help(session)
        session.reconcile(reconcile_payload(1, queued_command_ids=[scheduled]))
        session.reconcile(reconcile_payload(1, failed_command_ids=[failed],
                                            cancelled_command_ids=[cancelled]))
        self.assertEqual(session.commands[scheduled].state, "lost")
        session.reconcile(reconcile_payload(1, completed_command_ids=[scheduled]))
        self.assertEqual(session.heard_scripted, [])
        self.assertIsNone(self.chat_lines(session, provider))

    def test_restart_keeps_heard_lines_and_discards_unsaid_ones(self):
        provider = FakeProvider()
        _, session = make_session(provider)
        heard = self.issue_help(session)
        self.issue_help(session)  # issued but never confirmed: unsaid
        session.handle_event(legacy_tick(1, completed_command_ids=[heard]))
        self.assertEqual(len(session.heard_scripted), 1)
        session.handle_event(legacy_tick(2))  # restart
        self.assertFalse(session.commands)
        self.assertEqual([t for _, t in session.heard_scripted], [HELP_LINE])
        self.assertEqual(self.chat_lines(session, provider, epoch=2), [HELP_LINE])

    def test_failed_provider_keeps_confirmed_memory_for_next_attempt(self):
        provider = FakeProvider(error=OSError("down"))
        _, session = make_session(provider)
        command_id = self.issue_help(session)
        session.handle_event(legacy_tick(1, completed_command_ids=[command_id]))
        with self.assertRaises(OSError):
            session.handle_event({"event": chat_event(), "execution_epoch": 1})
        self.assertEqual([t for _, t in session.heard_scripted], [HELP_LINE])
        provider.error = None
        self.assertEqual(self.chat_lines(session, provider), [HELP_LINE])

    def test_line_heard_during_generation_is_not_folded_early(self):
        provider = FakeProvider(hold=True)
        _, session = make_session(provider)
        first = self.issue_help(session)
        session.handle_event(legacy_tick(1, completed_command_ids=[first]))
        second = self.issue_help(session)
        session.submit_event(envelope(1))
        self.assertTrue(provider.entered.wait(2))
        self.assertEqual(provider.calls[0]["prior_assistant_lines"], [HELP_LINE])
        session.reconcile(reconcile_payload(1, completed_command_ids=[second]))
        provider.release.set()
        self.finish(None, session, eid(1))
        self.assertEqual(len(session.heard_scripted), 1)  # only the line heard mid-generation

    def test_memory_disabled_flag_records_nothing(self):
        off = BipFeatures(brevity=True, stay_on_task=True, llm_improv=True, tiered_hints=True,
                          interactive_qa=True, time_travel_handover=True, scripted_memory=False)
        provider = FakeProvider()
        _, session = make_session(provider)
        with patch("beecurious_service.features.get_features", return_value=off):
            command_id = self.issue_help(session)
            session.handle_event(legacy_tick(1, completed_command_ids=[command_id]))
        self.assertEqual(session.heard_scripted, [])


class LegacyCompatibilityTest(NoNetworkTestCase):
    def test_legacy_event_waits_for_fenced_turn_and_reraises_provider_failure(self):
        provider = FakeProvider(error=OSError("down"))
        _, session = make_session(provider)
        with self.assertRaises(OSError):
            session.handle_event({"event": chat_event()})
        self.assertFalse(session.commands)

    def test_untagged_overcapacity_raises_busy(self):
        provider = FakeProvider(hold=True)
        _, session = make_session(provider)
        threads = [threading.Thread(target=lambda n=n: session.handle_event(
            {"event": chat_event(f"l{n}")}), daemon=True) for n in range(5)]
        for thread in threads:
            thread.start()
            time.sleep(0.05)
        with self.assertRaises(ProtocolError) as caught:
            session.handle_event({"event": chat_event("one too many")})
        self.assertEqual(caught.exception.status, 429)
        provider.release.set()
        for thread in threads:
            thread.join(3)


if __name__ == "__main__":
    unittest.main()
