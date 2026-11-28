"""The real HTTP router with a mock provider on an ephemeral loopback port."""
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from threading import Thread
import unittest

from beecurious_service.agents.registry import create_agent_registry
from beecurious_service.providers import MockAgentProvider
from beecurious_service.server import BeeCuriousRequestHandler
from beecurious_service.sessions import SessionStore
from beecurious_service.telemetry import LokiTelemetry


class ExecutionHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BeeCuriousRequestHandler):
            store = SessionStore(MockAgentProvider(), create_agent_registry(),
                                 "bip", "1.0", LokiTelemetry(None, None, None))
            def log_message(self, *args):
                pass
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(2)

    def post(self, path, payload):
        connection = HTTPConnection(*self.server.server_address, timeout=2)
        try:
            connection.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_epoch_roundtrip_and_cancellation_endpoint(self):
        status, created = self.post("/v1/sessions", {"game_session_id": "loopback-test"})
        self.assertEqual(status, 201)
        base = "/v1/sessions/" + created["agent_session_id"]
        payload = {"execution_epoch": 1, "event": {"event_type": "chat", "message": "hello"}}
        status, reply = self.post(base + "/events", payload)
        self.assertEqual((status, reply["execution_epoch"]), (200, 1))
        self.assertTrue(reply["commands"])
        status, cancelled = self.post(base + "/execution/cancel", {"execution_epoch": 1})
        self.assertEqual((status, cancelled), (200, {"execution_epoch": 1, "cancelled": True}))
        self.assertEqual(self.post(base + "/events", payload)[1]["commands"], [])
        payload["execution_epoch"] = 2
        self.assertTrue(self.post(base + "/events", payload)[1]["commands"])
        self.assertFalse(self.post(base + "/execution/cancel", {"execution_epoch": 1})[1]["cancelled"])
        self.assertTrue(self.post(base + "/events", payload)[1]["commands"])

    def test_cancel_missing_session_and_malformed_epoch(self):
        self.assertEqual(self.post("/v1/sessions/absent/execution/cancel", {"execution_epoch": 1})[0], 404)
        _, created = self.post("/v1/sessions", {"game_session_id": "invalid-cancel"})
        base = "/v1/sessions/" + created["agent_session_id"]
        self.assertEqual(self.post(base + "/execution/cancel", {"execution_epoch": True})[0], 400)
        self.assertEqual(self.post(base + "/execution/cancel", {})[0], 400)

    def test_cancel_after_delete_is_404_and_new_session_is_independent(self):
        _, created = self.post("/v1/sessions", {"game_session_id": "deleted-cancel"})
        base = "/v1/sessions/" + created["agent_session_id"]
        connection = HTTPConnection(*self.server.server_address, timeout=2)
        try:
            connection.request("DELETE", base)
            response = connection.getresponse()
            self.assertEqual(response.status, 204)
            response.read()
        finally:
            connection.close()
        self.assertEqual(self.post(base + "/execution/cancel", {"execution_epoch": 1})[0], 404)
        _, fresh = self.post("/v1/sessions", {"game_session_id": "deleted-cancel"})
        self.assertNotEqual(fresh["agent_session_id"], created["agent_session_id"])
        payload = {"execution_epoch": 1, "event": {"event_type": "chat", "message": "hello"}}
        self.assertTrue(self.post("/v1/sessions/" + fresh["agent_session_id"] + "/events", payload)[1]["commands"])
