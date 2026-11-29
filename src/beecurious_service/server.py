from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
from queue import Empty, Full, Queue
import signal
import socket
from threading import BoundedSemaphore, Event, Thread, Timer
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from beecurious_service.agents.registry import create_agent_registry
from beecurious_service.config import Settings, load_dotenv
from beecurious_service.diagnostics import DiagnosticLog
from beecurious_service.protocol import (
    CAPABILITIES,
    PROTOCOL_VERSION,
    ProtocolError,
    is_tagged,
    parse_poll_epoch,
)
from beecurious_service.providers import create_provider
from beecurious_service.sessions import SessionCapacityError, SessionStore
from beecurious_service.telemetry import LokiNotConfiguredError, LokiTelemetry


LOG = logging.getLogger(__name__)
DEFAULT_MAX_BODY_BYTES = 1024 * 1024
DEFAULT_BODY_READ_TIMEOUT_S = 2.0
DEFAULT_MAX_HANDLERS = 16
SWEEP_INTERVAL_S = 5.0


class _HttpError(Exception):
    """A request rejected before it reaches the session layer."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


class BoundedHTTPServer(ThreadingHTTPServer):
    """Threading server with bounded handler admission and a clean-shutdown hook.

    Beyond ``max_handlers`` concurrent requests, new connections are answered immediately with
    an explicit 503 instead of piling up threads behind locks.
    """
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], *,
                 max_handlers: int = DEFAULT_MAX_HANDLERS) -> None:
        self._slots = BoundedSemaphore(max(1, max_handlers))
        self.rejected_connections = 0
        self.service_store: SessionStore | None = None
        self.diagnostics: DiagnosticLog | None = None
        self._stop_maintenance = Event()
        self._maintenance: Thread | None = None
        self._stop_rejections = Event()
        self._rejections: Queue[Any] = Queue(maxsize=max(1, max_handlers))
        super().__init__(address, handler)
        # Draining an unread request avoids Windows resetting the 503. Do this on one
        # bounded worker, never in the accept loop or on an unbounded new thread.
        self._rejection_worker = Thread(target=self._reject_loop, name="beecurious-busy", daemon=True)
        self._rejection_worker.start()

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.rejected_connections += 1
            try:
                self._rejections.put_nowait(request)
            except Full:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def _reject_busy(self, request: Any) -> None:
        body = b'{"error":{"code":"server_busy","retryable":true}}'
        head = (
            "HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nRetry-After: 1\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        try:
            request.settimeout(0.1)
            request.sendall(head + body)
            request.shutdown(socket.SHUT_WR)
            request.settimeout(0.2)
            request.recv(65536)  # drain the unread request so closing does not reset the reply
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def _reject_loop(self) -> None:
        while not self._stop_rejections.is_set():
            try:
                request = self._rejections.get(timeout=0.05)
            except Empty:
                continue
            self._reject_busy(request)

    def server_close(self) -> None:
        self._stop_rejections.set()
        while True:
            try:
                self.shutdown_request(self._rejections.get_nowait())
            except Empty:
                break
        super().server_close()
        if hasattr(self, "_rejection_worker"):
            self._rejection_worker.join(0.5)

    def start_maintenance(self) -> None:
        """Periodic idle-session sweep (idle TTL)."""
        if self._maintenance is not None or self.service_store is None:
            return

        def loop() -> None:
            while not self._stop_maintenance.wait(SWEEP_INTERVAL_S):
                try:
                    assert self.service_store is not None
                    self.service_store.sweep()
                except Exception:
                    LOG.exception("Session sweep failed")

        self._maintenance = Thread(target=loop, name="beecurious-sweep", daemon=True)
        self._maintenance.start()

    def close_service(self) -> None:
        """Clean shutdown: close every session gate, stop workers, flush diagnostics."""
        self._stop_maintenance.set()
        if self.service_store is not None:
            self.service_store.close_all()
        if self.diagnostics is not None:
            self.diagnostics.close()
        if self._maintenance is not None:
            self._maintenance.join(2)


class BeeCuriousRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for health checks and agent session requests."""
    store: SessionStore
    diagnostics: DiagnosticLog | None = None
    max_body_bytes = DEFAULT_MAX_BODY_BYTES
    body_read_timeout_s = DEFAULT_BODY_READ_TIMEOUT_S
    # Socket timeout for the request line and headers (the body has its own total deadline).
    timeout = 5.0
    header_timeout_s = 5.0

    def handle_one_request(self) -> None:
        # A socket timeout alone resets on each receive and permits endless trickling.
        # Stop the watchdog immediately after headers, before body/model processing.
        def interrupt() -> None:
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        self._header_watchdog = Timer(self.header_timeout_s, interrupt)
        self._header_watchdog.daemon = True
        self._header_watchdog.start()
        try:
            super().handle_one_request()
        except OSError:
            self.close_connection = True
        finally:
            self._header_watchdog.cancel()

    def parse_request(self) -> bool:
        try:
            return super().parse_request()
        finally:
            self._header_watchdog.cancel()

    def do_GET(self) -> None:
        self._guarded(self._handle_get)

    def do_POST(self) -> None:
        self._guarded(self._handle_post)

    def do_DELETE(self) -> None:
        started = time.monotonic()
        path_parts = urlparse(self.path).path.strip("/").split("/")
        if len(path_parts) == 3 and path_parts[:2] == ["v1", "sessions"]:
            deleted = self.store.delete(path_parts[2])
            status = HTTPStatus.NO_CONTENT if deleted else HTTPStatus.NOT_FOUND
            try:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()
            except OSError:
                self.close_connection = True  # client already gone; the delete itself happened
            self._diag_http("DELETE", int(status), started)
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def _handle_get(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        if path == "/health":
            self._write_json(HTTPStatus.OK, {
                "status": "ok",
                "protocol_version": PROTOCOL_VERSION,
                "capabilities": list(CAPABILITIES),
            })
            return
        poll = self._poll_ids(path)
        if poll:
            session = self.store.get(poll[0])
            if session is None:
                self._write_json(HTTPStatus.NOT_FOUND, {"error": "session_not_found"})
                return
            epoch = parse_poll_epoch(parse_qs(parsed_url.query))
            status, body = session.poll_event(poll[1], epoch)
            self._write_json(status, body)
            return
        session_id = self._logs_session_id(path)
        if session_id:
            session = self.store.get(session_id)
            if session is None:
                self._write_json(HTTPStatus.NOT_FOUND, {"error": "session_not_found"})
                return
            try:
                filters = self._log_filters(parse_qs(parsed_url.query))
                records = session.retrieve_logs(**filters)
                self._write_json(
                    HTTPStatus.OK,
                    {
                        "agent_session_id": session.agent_session_id,
                        "game_session_id": session.game_session_id,
                        "count": len(records),
                        "records": records,
                    },
                )
            except ValueError as exc:
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except LokiNotConfiguredError as exc:
                self._write_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": str(exc)},
                )
            except (OSError, TimeoutError) as exc:
                LOG.warning("Loki query failed for session %s: %s", session_id, exc)
                self._write_json(
                    HTTPStatus.BAD_GATEWAY,
                    {"error": "loki_query_failed"},
                )
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def _handle_post(self) -> None:
        path = urlparse(self.path).path
        payload = self._read_json()
        if path == "/v1/sessions":
            session = self.store.create(payload)
            LOG.info(
                "Created session %s with profile=%s",
                session.session_id,
                session.profile.profile_id,
            )
            self._write_json(
                HTTPStatus.CREATED,
                {
                    "agent_session_id": session.agent_session_id,
                    "agent": session.profile.agent_id,
                    "version": session.profile.version,
                    "agent_name": session.profile.display_name,
                    "protocol_version": PROTOCOL_VERSION,
                    "capabilities": list(CAPABILITIES),
                },
            )
            return

        session_id = self._execution_cancel_session_id(path)
        if session_id:
            session = self.store.get(session_id)
            if session is None:
                self._write_json(HTTPStatus.NOT_FOUND, {"error": "session_not_found"})
                return
            epoch = payload.get("execution_epoch")
            cancelled = session.cancel_execution(epoch)
            self._write_json(HTTPStatus.OK, {
                "execution_epoch": epoch, "cancelled": cancelled,
            })
            return

        session_id = self._reconcile_session_id(path)
        if session_id:
            session = self.store.get(session_id)
            if session is None:
                self._write_json(HTTPStatus.NOT_FOUND, {"error": "session_not_found"})
                return
            self._write_json(HTTPStatus.OK, session.reconcile(payload))
            return

        session_id = self._event_session_id(path)
        if session_id:
            session = self.store.get(session_id)
            if session is None:
                self._write_json(HTTPStatus.NOT_FOUND, {"error": "session_not_found"})
                return
            if is_tagged(payload):
                status, body = session.submit_event(payload)
                self._write_json(status, body)
            else:
                self._write_json(HTTPStatus.OK, session.handle_event(payload))
            return

        self._write_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def _guarded(self, handler: Callable[[], None]) -> None:
        self._started = time.monotonic()
        path = urlparse(self.path).path
        try:
            handler()
        except _HttpError as exc:
            self.close_connection = True
            self._write_json(exc.status, {"error": exc.code})
        except ProtocolError as exc:
            LOG.warning("Protocol rejection %s %s: %s", self.command, path, exc.code)
            self._write_json(exc.status, exc.body())
        except SessionCapacityError:
            self._write_json(HTTPStatus.TOO_MANY_REQUESTS, {
                "error": {"code": "session_capacity", "retryable": True}})
        except (json.JSONDecodeError, ValueError) as exc:
            LOG.warning("Rejected %s %s: %s", self.command, path, exc)
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except TimeoutError:
            LOG.warning("Generation deadline exceeded for %s", path)
            self._write_json(HTTPStatus.GATEWAY_TIMEOUT, {"error": "generation_timeout"})
        except Exception:
            LOG.exception("Request failed")
            self._write_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "agent_request_failed"},
            )

    def log_message(self, format_string: str, *args: Any) -> None:
        LOG.info("%s - %s", self.address_string(), format_string % args)

    def _read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            if self.headers.get("Transfer-Encoding"):
                raise _HttpError(HTTPStatus.LENGTH_REQUIRED, "length_required")
            return {}
        try:
            length = int(raw_length)
        except ValueError:
            raise _HttpError(HTTPStatus.BAD_REQUEST, "invalid_content_length") from None
        if length < 0:
            raise _HttpError(HTTPStatus.BAD_REQUEST, "invalid_content_length")
        if length == 0:
            return {}
        if length > self.max_body_bytes:
            # Closing a TCP socket with unread body bytes can reset it on Windows and hide
            # the 413 itself. Discard a bounded amount without parsing or retaining content.
            # Huge/slow bodies still cannot occupy a handler beyond this short drain budget.
            left = min(length, self.max_body_bytes + 65536)
            until = time.monotonic() + 0.25
            try:
                while left and time.monotonic() < until:
                    self.connection.settimeout(max(0.001, until - time.monotonic()))
                    chunk = self.rfile.read1(min(left, 65536))
                    if not chunk:
                        break
                    left -= len(chunk)
            except OSError:
                pass
            finally:
                self.connection.settimeout(self.timeout)
            raise _HttpError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body_too_large")

        deadline = time.monotonic() + self.body_read_timeout_s
        chunks: list[bytes] = []
        remaining = length
        while remaining:
            left = deadline - time.monotonic()
            if left <= 0:
                raise _HttpError(HTTPStatus.REQUEST_TIMEOUT, "body_read_timeout")
            try:
                self.connection.settimeout(left)
                chunk = self.rfile.read1(min(remaining, 65536))
            except (TimeoutError, socket.timeout):
                raise _HttpError(HTTPStatus.REQUEST_TIMEOUT, "body_read_timeout") from None
            if not chunk:
                raise _HttpError(HTTPStatus.BAD_REQUEST, "incomplete_body")
            chunks.append(chunk)
            remaining -= len(chunk)
        self.connection.settimeout(self.timeout)
        payload = json.loads(b"".join(chunks).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("request body must be an object")
        return payload

    def _write_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if int(status) in (429, 503):
                self.send_header("Retry-After", "1")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except OSError as exc:
            # Client went away / aborted (WinError 10053, broken pipe, reset, write timeout):
            # expected, not a second failure. The work is already recorded in the ledger.
            self.close_connection = True
            LOG.info("Client disconnected before the reply was written (%s %s): %s",
                     self.command, self.path.split("?")[0], type(exc).__name__)
            self._diag_http(self.command or "", 499, getattr(self, "_started", None))
            return
        self._diag_http(self.command or "", int(status), getattr(self, "_started", None))

    def _diag_http(self, method: str, status: int, started: float | None) -> None:
        if self.diagnostics is None:
            return
        duration = round((time.monotonic() - started) * 1000) if started else None
        self.diagnostics.record("http", method=method, route=self._route_label(),
                                status=status, dur_ms=duration)

    def _route_label(self) -> str:
        """Path shape with ids removed (no ids/content in the label)."""
        parts = urlparse(self.path).path.strip("/").split("/")
        if len(parts) >= 3 and parts[:2] == ["v1", "sessions"]:
            tail = parts[3:]
            if len(tail) == 2 and tail[0] == "events":
                tail = ["events", ":event"]
            return "/".join(["v1", "sessions", ":id", *tail])
        return "/".join(parts[:2])

    @staticmethod
    def _execution_cancel_session_id(path: str) -> str | None:
        parts = path.strip("/").split("/")
        if (len(parts) == 5 and parts[:2] == ["v1", "sessions"]
                and parts[3:] == ["execution", "cancel"]):
            return parts[2]
        return None

    @staticmethod
    def _reconcile_session_id(path: str) -> str | None:
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["v1", "sessions"] and parts[3] == "reconcile":
            return parts[2]
        return None

    @staticmethod
    def _poll_ids(path: str) -> tuple[str, str] | None:
        parts = path.strip("/").split("/")
        if len(parts) == 5 and parts[:2] == ["v1", "sessions"] and parts[3] == "events":
            return parts[2], parts[4]
        return None

    @staticmethod
    def _event_session_id(path: str) -> str | None:
        path_parts = path.strip("/").split("/")
        if len(path_parts) == 4 and path_parts[:2] == ["v1", "sessions"]:
            if path_parts[3] == "events":
                return path_parts[2]
        return None

    @staticmethod
    def _logs_session_id(path: str) -> str | None:
        path_parts = path.strip("/").split("/")
        if len(path_parts) == 4 and path_parts[:2] == ["v1", "sessions"]:
            if path_parts[3] == "logs":
                return path_parts[2]
        return None

    @staticmethod
    def _log_filters(query: dict[str, list[str]]) -> dict[str, Any]:
        event_type = BeeCuriousRequestHandler._optional_filter(query, "event_type")
        interaction_id = BeeCuriousRequestHandler._optional_filter(
            query,
            "interaction_id",
        )
        return {
            "event_type": event_type.lower() if event_type else None,
            "interaction_id": interaction_id,
            "hours": BeeCuriousRequestHandler._bounded_query_int(
                query,
                "hours",
                24,
                1,
                24 * 30,
            ),
            "limit": BeeCuriousRequestHandler._bounded_query_int(
                query,
                "limit",
                100,
                1,
                1000,
            ),
        }

    @staticmethod
    def _optional_filter(
        query: dict[str, list[str]],
        name: str,
    ) -> str | None:
        values = query.get(name)
        if not values:
            return None
        value = values[0].strip()
        return value or None

    @staticmethod
    def _bounded_query_int(
        query: dict[str, list[str]],
        name: str,
        default: int,
        minimum: int,
        maximum: int,
    ) -> int:
        values = query.get(name)
        if not values:
            return default
        try:
            value = int(values[0])
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer") from exc
        if value < minimum or value > maximum:
            raise ValueError(f"{name} must be between {minimum} and {maximum}")
        return value


def _diagnostics_for(settings: Settings) -> DiagnosticLog:
    choice = settings.diagnostics_path.strip()
    if choice.lower() in ("off", "false", "0", "none"):
        return DiagnosticLog(None)
    path = Path(choice) if choice else Path.cwd() / "logs" / "beecurious-diagnostics.jsonl"
    return DiagnosticLog(path)


def create_server(settings: Settings) -> BoundedHTTPServer:
    """Create a configured BeeCurious HTTP server (loopback by default)."""
    provider = create_provider(settings)
    profile_registry = create_agent_registry()
    telemetry = LokiTelemetry(
        settings.loki_url,
        settings.loki_username,
        settings.loki_password,
    )
    diagnostics = _diagnostics_for(settings)
    store = SessionStore(
        provider,
        profile_registry,
        settings.default_agent_id,
        settings.default_agent_version,
        telemetry,
        max_sessions=settings.max_sessions,
        idle_ttl_s=settings.session_idle_ttl_s,
        provider_workers=settings.provider_workers,
        provider_backlog=settings.provider_backlog,
        diagnostics=diagnostics,
    )
    handler = type("BoundBeeCuriousHandler", (BeeCuriousRequestHandler,), {
        "store": store,
        "diagnostics": diagnostics,
        "max_body_bytes": settings.max_body_bytes,
        "body_read_timeout_s": settings.body_read_timeout_s,
    })
    server = BoundedHTTPServer((settings.host, settings.port), handler,
                               max_handlers=settings.max_handlers)
    server.service_store = store
    server.diagnostics = diagnostics
    server.start_maintenance()
    return server


def main() -> None:
    """Run BeeCuriousService until interrupted."""
    dotenv_path = load_dotenv()
    log_directory = Path.cwd() / "logs"
    log_directory.mkdir(parents=True, exist_ok=True)
    log_path = log_directory / "beecurious-service.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_path, encoding="utf-8"),
        ],
    )
    settings = Settings.from_environment()
    server = create_server(settings)
    if dotenv_path:
        LOG.info("Loaded environment from %s", dotenv_path)
    else:
        LOG.info("No .env file found at %s; using process environment and defaults",
                 Path.cwd() / ".env")
    LOG.info("Service log: %s", log_path)
    LOG.info(
        "BeeCuriousService listening on http://%s:%s with provider=%s default_agent=%s@%s "
        "protocol_version=%s",
        settings.host,
        settings.port,
        settings.provider,
        settings.default_agent_id,
        settings.default_agent_version,
        PROTOCOL_VERSION,
    )
    LOG.info("External Loki logging is disabled; player study logs are recorded locally by Minecraft.")

    def request_stop(signum: int, frame: Any) -> None:
        del signum, frame
        Thread(target=server.shutdown, daemon=True).start()

    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), request_stop)
            except (ValueError, OSError):
                pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Stopping BeeCuriousService")
    finally:
        server.server_close()
        server.close_service()
