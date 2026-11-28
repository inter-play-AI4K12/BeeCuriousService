"""Loopback HTTP tests for protocol v2 and server limits. Mock/fake providers only."""
from http.client import HTTPConnection
import json
import socket
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
import uuid

from beecurious_service.agents.registry import create_agent_registry
from beecurious_service.models import AgentCommand
from beecurious_service.providers import MockAgentProvider, ProviderResult
from beecurious_service.server import BeeCuriousRequestHandler, BoundedHTTPServer
from beecurious_service.sessions import SessionStore
from beecurious_service.telemetry import LokiTelemetry


def eid(n):
    return str(uuid.UUID(int=n))


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class HeldProvider:
    def __init__(self, hold=False):
        self.release = Event()
        if not hold:
            self.release.set()
        self.entered = Event()
        self.calls = 0

    def generate(self, **kwargs):
        self.calls += 1
        self.entered.set()
        if not self.release.wait(5):
            raise AssertionError("never released")
        return ProviderResult([AgentCommand("say", [f"hi {self.calls}"])],
                              response_id=f"r{self.calls}", model="fake")


class Harness:
    def __init__(self, provider=None, *, max_handlers=8, max_body=4096, body_timeout=0.4,
                 **store_kwargs):
        self.provider = provider or MockAgentProvider()
        self.store = SessionStore(self.provider, create_agent_registry(), "bip", "1.0",
                                  LokiTelemetry(None, None, None), **store_kwargs)

        def quiet(handler, *args):
            pass

        handler = type("TestHandler", (BeeCuriousRequestHandler,), {
            "store": self.store, "max_body_bytes": max_body,
            "body_read_timeout_s": body_timeout, "timeout": 3.0, "log_message": quiet})
        self.server = BoundedHTTPServer(("127.0.0.1", 0), handler, max_handlers=max_handlers)
        self.server.service_store = self.store
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.address = self.server.server_address

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.server.close_service()
        self.thread.join(2)

    def call(self, method, path, payload=None):
        connection = HTTPConnection(*self.address, timeout=5)
        try:
            body = json.dumps(payload) if payload is not None else None
            connection.request(method, path, body, {"Content-Type": "application/json"})
            response = connection.getresponse()
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
        finally:
            connection.close()

    def raw(self, data, *, read=True, timeout=5):
        sock = socket.create_connection(self.address, timeout=timeout)
        sock.sendall(data)
        if not read:
            return sock
        try:
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            sock.close()
        return b"".join(chunks)

    def create_session(self):
        status, body = self.call("POST", "/v1/sessions", {"game_session_id": "http-test"})
        assert status == 201, (status, body)
        return body["agent_session_id"]


def envelope(n, event=None, epoch=1):
    return {"protocol_version": 2, "execution_epoch": epoch, "event_id": eid(n), "sequence": n,
            "budget_ms": 20000, "event": event or {"event_type": "chat", "message": f"m{n}"},
            "context": ""}


def reconcile_body(epoch=1):
    return {"protocol_version": 2, "execution_epoch": epoch,
            "snapshot": {"game_tick": 5, "current_diversity": 1.0,
                         "player": {"position": [0, 0, 0]}, "game_events": []},
            "execution": {"current_command_id": None, "queued_command_ids": [],
                          "completed_command_ids": [], "failed_command_ids": []}}


class ProtocolHttpTest(unittest.TestCase):
    def setUp(self):
        patcher = patch("urllib.request.urlopen", side_effect=AssertionError("network used"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def harness(self, *args, **kwargs):
        harness = Harness(*args, **kwargs)
        self.addCleanup(harness.close)
        return harness

    def test_health_and_session_create_advertise_protocol_and_capabilities(self):
        h = self.harness()
        status, health = h.call("GET", "/health")
        self.assertEqual(status, 200)
        expected = ["event_idempotency", "async_events", "reconcile", "execution_epoch"]
        self.assertEqual((health["protocol_version"], health["capabilities"]), (2, expected))
        status, created = h.call("POST", "/v1/sessions", {"game_session_id": "g"})
        self.assertEqual((status, created["protocol_version"], created["capabilities"]),
                         (201, 2, expected))

    def test_async_event_poll_replay_and_conflict(self):
        provider = HeldProvider(hold=True)
        h = self.harness(provider)
        base = "/v1/sessions/" + h.create_session()
        status, body = h.call("POST", base + "/events", envelope(1))
        self.assertEqual(status, 202)
        self.assertEqual((body["status"] in ("pending", "running"), body["commands"],
                          body["event_id"], body["sequence"], body["execution_epoch"],
                          body["protocol_version"]), (True, [], eid(1), 1, 1, 2))
        self.assertEqual(h.call("GET", f"{base}/events/{eid(1)}?execution_epoch=1")[0], 202)
        self.assertEqual(h.call("POST", base + "/events", envelope(1))[0], 202)
        status, conflict = h.call("POST", base + "/events",
                                  envelope(1, {"event_type": "chat", "message": "other"}))
        self.assertEqual((status, conflict["error"]["code"]), (409, "event_id_conflict"))
        provider.release.set()

        def completed():
            return h.call("GET", f"{base}/events/{eid(1)}?execution_epoch=1")[1]["status"] \
                == "completed"
        self.assertTrue(wait_for(completed))
        status, done = h.call("GET", f"{base}/events/{eid(1)}?execution_epoch=1")
        self.assertEqual(status, 200)
        status, replay = h.call("POST", base + "/events", envelope(1))
        self.assertEqual((status, replay["commands"]), (200, done["commands"]))
        self.assertEqual(provider.calls, 1)

    def test_poll_errors(self):
        h = self.harness()
        base = "/v1/sessions/" + h.create_session()
        self.assertEqual(h.call("GET", f"{base}/events/{eid(7)}?execution_epoch=1")[0], 404)
        self.assertEqual(h.call("GET", f"{base}/events/{eid(7)}")[0], 400)
        self.assertEqual(h.call("GET", f"{base}/events/not-a-uuid?execution_epoch=1")[0], 400)
        self.assertEqual(h.call("GET", f"/v1/sessions/nope/events/{eid(7)}?execution_epoch=1")[0], 404)

    def test_overcapacity_returns_visible_429_before_accepting(self):
        provider = HeldProvider(hold=True)
        h = self.harness(provider)
        base = "/v1/sessions/" + h.create_session()
        for n in range(1, 6):
            self.assertEqual(h.call("POST", base + "/events", envelope(n))[0], 202)
        status, body = h.call("POST", base + "/events", envelope(6))
        self.assertEqual((status, body["status"], body["error"]["code"], body["error"]["retryable"]),
                         (429, "rejected", "busy", True))
        provider.release.set()

    def test_version_mismatch_and_bad_envelope_are_400(self):
        h = self.harness()
        base = "/v1/sessions/" + h.create_session()
        status, body = h.call("POST", base + "/events", envelope(1) | {"protocol_version": 3})
        self.assertEqual((status, body["error"]["code"]), (400, "unsupported_protocol_version"))
        self.assertEqual(h.call("POST", base + "/events", envelope(1) | {"event_id": "x"})[0], 400)
        self.assertEqual(h.call("POST", base + "/events", envelope(1) | {"budget_ms": 30000})[0], 400)

    def test_reconcile_endpoint_is_fast_while_provider_is_blocked(self):
        provider = HeldProvider(hold=True)
        h = self.harness(provider)
        base = "/v1/sessions/" + h.create_session()
        h.call("POST", base + "/events", envelope(1))
        self.assertTrue(provider.entered.wait(2))
        started = time.monotonic()
        status, body = h.call("POST", base + "/reconcile", reconcile_body())
        self.assertEqual(status, 200)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual((body["protocol_version"], body["execution_epoch"], body["commands"]),
                         (2, 1, []))
        self.assertEqual(body["pending_turns"], 1)
        self.assertEqual(h.call("POST", base + "/reconcile", {"protocol_version": 2})[0], 400)
        provider.release.set()

    def test_legacy_untagged_events_still_work_synchronously(self):
        h = self.harness()
        base = "/v1/sessions/" + h.create_session()
        status, reply = h.call("POST", base + "/events",
                               {"execution_epoch": 1, "event": {"event_type": "chat", "message": "x"}})
        self.assertEqual(status, 200)
        self.assertEqual(reply["execution_epoch"], 1)
        self.assertTrue(reply["commands"])

    def test_delete_closes_session_and_late_poll_is_404(self):
        provider = HeldProvider(hold=True)
        h = self.harness(provider)
        session_id = h.create_session()
        base = "/v1/sessions/" + session_id
        h.call("POST", base + "/events", envelope(1))
        self.assertTrue(provider.entered.wait(2))
        session = h.store.get(session_id)
        self.assertEqual(h.call("DELETE", base)[0], 204)
        self.assertTrue(session.closed)
        provider.release.set()
        self.assertEqual(h.call("GET", f"{base}/events/{eid(1)}?execution_epoch=1")[0], 404)
        self.assertEqual(h.call("DELETE", base)[0], 404)

    def test_session_cap_is_explicit_429(self):
        h = self.harness(max_sessions=1)
        h.create_session()
        status, body = h.call("POST", "/v1/sessions", {"game_session_id": "second"})
        self.assertEqual((status, body["error"]["code"]), (429, "session_capacity"))

    def test_oversized_body_is_413_without_reading_it(self):
        h = self.harness(max_body=1024)
        reply = h.raw(b"POST /v1/sessions HTTP/1.0\r\nContent-Length: 999999\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.0 413"), reply[:60])

    def test_body_just_under_limit_is_accepted(self):
        h = self.harness(max_body=4096)
        padding = "x" * 2000
        status, _ = h.call("POST", "/v1/sessions", {"game_session_id": "g", "pad": padding})
        self.assertEqual(status, 201)

    def test_slow_body_gets_408_after_read_deadline(self):
        h = self.harness(body_timeout=0.3)
        sock = h.raw(b"POST /v1/sessions HTTP/1.0\r\nContent-Length: 100\r\n\r\n{\"a\":", read=False)
        try:
            started = time.monotonic()
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.assertLess(time.monotonic() - started, 3.0)
        finally:
            sock.close()
        self.assertTrue(data.startswith(b"HTTP/1.0 408"), data[:60])

    def test_malformed_and_non_object_bodies_are_400(self):
        h = self.harness()
        for body in (b"{not json", b"[1,2]", b"\xff\xfe"):
            request = (b"POST /v1/sessions HTTP/1.0\r\nContent-Length: " + str(len(body)).encode()
                       + b"\r\n\r\n" + body)
            self.assertTrue(h.raw(request).startswith(b"HTTP/1.0 400"), body)

    def test_handler_admission_is_bounded_with_explicit_503(self):
        h = self.harness(max_handlers=1, body_timeout=1.5)
        stuck = h.raw(b"POST /v1/sessions HTTP/1.0\r\nContent-Length: 50\r\n\r\n", read=False)
        try:
            time.sleep(0.25)
            reply = h.raw(b"GET /health HTTP/1.0\r\n\r\n")
            self.assertTrue(reply.startswith(b"HTTP/1.0 503"), reply[:60])
            self.assertIn(b"server_busy", reply)
            self.assertGreaterEqual(h.server.rejected_connections, 1)
        finally:
            stuck.close()
        self.assertTrue(wait_for(lambda: h.call("GET", "/health")[0] == 200, 5))

    def test_clean_shutdown_closes_sessions_and_workers(self):
        provider = HeldProvider(hold=True)
        h = Harness(provider)
        session_id = h.create_session()
        session = h.store.get(session_id)
        h.call("POST", f"/v1/sessions/{session_id}/events", envelope(1))
        self.assertTrue(provider.entered.wait(2))
        h.close()
        self.assertTrue(session.closed)
        self.assertEqual(len(h.store), 0)
        provider.release.set()
        self.assertEqual(session.poll_event(eid(1), 1)[1]["error"]["code"], "service_shutdown")


if __name__ == "__main__":
    unittest.main()
