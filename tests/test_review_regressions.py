"""Independent-review regressions, using only synthetic input and loopback sockets."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPConnection
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

from beecurious_service.errors import ProviderError
from beecurious_service.providers import OpenAIAgentProvider
from beecurious_service.server import BeeCuriousRequestHandler, BoundedHTTPServer
from beecurious_service.http_deadline import BoundedResolver, DeadlineTransport
from test_provider_schema import reply, settings
from test_hardening_v2 import (FEATURES, FakeClock, FakeProvider, envelope, eid,
                               finish, make_store, reconcile_payload, wait_for)
from test_protocol_v2 import beat


class SocketDeadlineTest(unittest.TestCase):
    def provider_server(self, chunked=False, header_mode=None):
        stop = Event()
        count = [0]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                count[0] += 1
                body = reply()
                if header_mode in ("silent", "drip") and count[0] == 1:
                    try:
                        if header_mode == "drip":
                            self.wfile.write(b"HTTP/1.0 200 OK\r\nX-Slow: ")
                            self.wfile.flush()
                        end = time.monotonic() + 0.8
                        while time.monotonic() < end and not stop.wait(0.025):
                            if header_mode == "drip":
                                self.wfile.write(b"x")
                                self.wfile.flush()
                    except OSError:
                        pass
                    return
                self.send_response(200)
                self.send_header("Transfer-Encoding" if chunked else "Content-Length",
                                 "chunked" if chunked else str(len(body)))
                self.end_headers()
                try:
                    if count[0] > 1 or header_mode == "normal":
                        self.wfile.write((f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")
                                         if chunked else body)
                        self.wfile.flush()
                        return
                    if chunked:
                        # A single read1 can keep reading the final chunk's trailers.
                        self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\nX-Slow: ")
                        self.wfile.flush()
                    end = time.monotonic() + 0.8
                    while time.monotonic() < end and not stop.wait(0.025):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                except OSError:
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()

        def close():
            stop.set()
            server.shutdown()
            server.server_close()
            thread.join(1)

        self.addCleanup(close)
        return OpenAIAgentProvider(settings(model_timeout_s=0.15,
            openai_base_url=f"http://127.0.0.1:{server.server_port}/v1"))

    def check_body_deadline(self, chunked):
        provider = self.provider_server(chunked)
        started = time.monotonic()
        with self.assertRaises(ProviderError) as caught:
            provider.generate("synthetic", {"event_type": "chat"}, None)
        self.assertEqual(caught.exception.code, "provider_timeout")
        self.assertLess(time.monotonic() - started, 0.5,
                        "slow body/trailers retained the caller beyond its total budget")
        # The failed connection is closed; the next request still works.
        self.assertEqual(provider.generate("synthetic", {"event_type": "chat"}, None).response_id,
                         "resp-1")

    def test_real_socket_slow_drip_body_obeys_total_deadline(self):
        self.check_body_deadline(False)

    def test_real_socket_slow_chunk_trailers_obey_total_deadline(self):
        self.check_body_deadline(True)

    def check_header_deadline(self, mode):
        provider = self.provider_server(header_mode=mode)
        started = time.monotonic()
        with self.assertRaises(ProviderError) as caught:
            provider.generate("synthetic", {"event_type": "chat"}, None)
        self.assertEqual(caught.exception.code, "provider_timeout")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(provider.generate("synthetic", {"event_type": "chat"}, None).response_id,
                         "resp-1")

    def test_real_socket_no_response_headers_hits_total_deadline(self):
        self.check_header_deadline("silent")

    def test_real_socket_trickled_response_headers_hit_total_deadline(self):
        self.check_header_deadline("drip")

    def test_os_dns_stall_does_not_hold_model_caller_or_grow_resolver_threads(self):
        release = Event()
        finished = Event()
        resolver = BoundedResolver(2)
        original = socket.getaddrinfo
        running = [0]

        def held(*args, **kwargs):
            running[0] += 1
            try:
                release.wait(2)
                return original(*args, **kwargs)
            finally:
                running[0] -= 1
                if running[0] == 0:
                    finished.set()

        provider = self.provider_server(header_mode="normal")
        with patch("beecurious_service.http_deadline._RESOLVER", resolver), patch(
                "beecurious_service.http_deadline.socket.getaddrinfo", side_effect=held):
            try:
                for _ in range(2):
                    started = time.monotonic()
                    with self.assertRaises(ProviderError) as caught:
                        provider.generate("synthetic", {"event_type": "chat"}, None)
                    self.assertEqual(caught.exception.code, "provider_timeout")
                    self.assertLess(time.monotonic() - started, 0.5)
                self.assertEqual(running[0], 2)
                started = time.monotonic()
                with self.assertRaises(ProviderError) as caught:
                    provider.generate("synthetic", {"event_type": "chat"}, None)
                self.assertEqual(caught.exception.code, "provider_unavailable")
                self.assertLess(time.monotonic() - started, 0.1)
                self.assertEqual(running[0], 2, "DNS stalls created unbounded background threads")
            finally:
                release.set()
                self.assertTrue(finished.wait(1))
        with patch("beecurious_service.http_deadline._RESOLVER", resolver):
            self.assertEqual(provider.generate("synthetic", {"event_type": "chat"}, None).response_id,
                             "resp-1")

    def test_real_socket_tls_handshake_stall_hits_total_deadline(self):
        stop = Event()

        class Handler(BaseRequestHandler):
            def handle(self):
                self.request.settimeout(1)
                try:
                    self.request.recv(4096)  # accept ClientHello; never answer it
                    stop.wait(0.8)
                except OSError:
                    pass

        server = ThreadingTCPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(stop.set)
        provider = OpenAIAgentProvider(settings(model_timeout_s=0.15,
            openai_base_url=f"https://127.0.0.1:{server.server_address[1]}/v1"))
        started = time.monotonic()
        with self.assertRaises(ProviderError) as caught:
            provider.generate("synthetic", {"event_type": "chat"}, None)
        self.assertEqual(caught.exception.code, "provider_timeout")
        self.assertLess(time.monotonic() - started, 0.5)

    def test_each_resolved_address_uses_remaining_connect_budget(self):
        timeouts = []

        class Socket:
            def settimeout(self, timeout):
                timeouts.append(timeout)

            def connect(self, address):
                time.sleep(0.06)
                raise OSError("synthetic connect failure")

            def close(self):
                pass

            def shutdown(self, how):
                pass

        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 1))] * 2
        with patch("beecurious_service.http_deadline._RESOLVER.resolve", return_value=addresses), patch(
                "beecurious_service.http_deadline.socket.socket", return_value=Socket()):
            with DeadlineTransport(time.monotonic() + 0.1) as transport:
                with self.assertRaises(TimeoutError):
                    transport.connect(("synthetic.invalid", 80))
        self.assertEqual(len(timeouts), 2)
        self.assertLess(timeouts[1], timeouts[0] - 0.04)

    def test_total_header_deadline_frees_handler_while_client_keeps_trickling(self):
        entered = Event()

        class Handler(BeeCuriousRequestHandler):
            header_timeout_s = 0.15

            def log_message(self, *args):
                pass

            def handle_one_request(self):
                entered.set()
                super().handle_one_request()

        server = BoundedHTTPServer(("127.0.0.1", 0), Handler, max_handlers=1)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        sock = socket.create_connection(server.server_address, timeout=1)
        self.addCleanup(sock.close)
        sock.sendall(b"GET /health HTTP/1.0\r\nX-Trickle: ")
        self.assertTrue(entered.wait(1))

        def trickle():
            for _ in range(40):
                time.sleep(0.025)
                try:
                    sock.sendall(b"x")
                except OSError:
                    return

        sender = Thread(target=trickle, daemon=True)
        sender.start()
        self.addCleanup(sender.join, 1.5)
        statuses = []
        end = time.monotonic() + 0.6
        while time.monotonic() < end:
            conn = HTTPConnection(*server.server_address, timeout=0.4)
            try:
                conn.request("GET", "/health")
                response = conn.getresponse()
                statuses.append(response.status)
                response.read()
                if response.status == 200:
                    break
            finally:
                conn.close()
            time.sleep(0.025)
        self.assertIn(200, statuses, "trickled headers never released the sole handler")


class PartialTickFailureTest(unittest.TestCase):
    def session(self, provider, **kwargs):
        store = make_store(provider, **kwargs)
        self.addCleanup(store.close_all)
        return store.create({"game_session_id": "synthetic"})

    @staticmethod
    def tick():
        event = reconcile_payload()["snapshot"]
        event["game_events"] = [
            beat("actual", "help"), beat("actual", "round_react"),
        ]
        return {"event_type": "agent_tick", "snapshot": event,
                "execution": reconcile_payload()["execution"]}

    def test_deadline_cancels_issued_prefix_without_blind_retry(self):
        clock = FakeClock()
        provider = FakeProvider(hold=True)
        self.addCleanup(provider.release.set)
        session = self.session(provider, clock=clock)
        with patch("beecurious_service.features.get_features", return_value=FEATURES):
            session.submit_event(envelope(1, self.tick(), budget_ms=100))
            self.assertTrue(provider.entered.wait(1))
            prefix = list(session.commands)
            self.assertTrue(prefix, "first prepared beat must issue before second beat generates")
            clock.advance(1)
            response = session.poll_event(eid(1), 1)[1]
            self.assertEqual(response["status"], "failed")
            self.assertEqual(response["error"], {"code": "deadline_exceeded", "retryable": False,
                                                   "partial_execution": True})
            self.assertTrue(all(session.commands[c].state == "cancelled" for c in prefix))
            self.assertEqual(session.reconcile(reconcile_payload())["commands"], [])
            provider.release.set()
            self.assertTrue(wait_for(lambda: session._active is None))
            self.assertIsNone(session.previous_response_id)
            self.assertEqual(len(session.commands), len(prefix), "late result issued more commands")

    def test_exception_cancels_own_prefix_preserving_acknowledged_execution(self):
        provider = FakeProvider()
        session = self.session(provider)
        original = session._activity_beat_commands
        prefix = []

        def fail_second(job, event):
            if event["details"]["beat"] == "round_react":
                # Simulate reconcile accepting one already-issued command while the next
                # beat is being generated. Failure must not relabel that action cancelled.
                session.reconcile(reconcile_payload(queued_command_ids=[prefix[0]]))
                raise OSError("synthetic failure")
            result = original(job, event)
            prefix.extend(c["command_id"] for c in result)
            return result

        with patch.object(session, "_activity_beat_commands", side_effect=fail_second):
            session.submit_event(envelope(1, self.tick()))
            response = finish(session, eid(1))
        self.assertEqual(response["status"], "failed")
        self.assertFalse(response["error"]["retryable"])
        self.assertTrue(response["error"]["partial_execution"])
        self.assertEqual(session.commands[prefix[0]].state, "scheduled")
        self.assertTrue(all(session.commands[c].state == "cancelled" for c in prefix[1:]))
        self.assertEqual(session.reconcile(reconcile_payload(queued_command_ids=[prefix[0]]))["commands"], [])


if __name__ == "__main__":
    unittest.main()
