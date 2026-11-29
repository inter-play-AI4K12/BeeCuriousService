"""Per-request urllib transport with a wall deadline and bounded DNS isolation.

No global opener or socket defaults are changed. Standard proxy, redirect and certificate
handling remains in urllib; only connection ownership and its time budget are specialised.
"""
from http import client
from queue import Empty, Queue
import socket
from threading import BoundedSemaphore, Lock, Thread, Timer
import time
from urllib import request


class BoundedResolver:
    """An OS resolver cannot be interrupted; at most two daemon calls may outlive a turn.

    Callers stop waiting at their deadline. If both OS calls are stuck, fail new lookups
    promptly instead of retaining model workers or growing an unbounded thread backlog.
    """
    def __init__(self, maximum: int = 2):
        self._slots = BoundedSemaphore(maximum)

    def resolve(self, host, port, deadline):
        if not self._slots.acquire(blocking=False):
            raise OSError("resolver capacity exhausted")
        result = Queue(maxsize=1)

        def run():
            try:
                result.put((True, socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)))
            except Exception as exc:
                result.put((False, exc))
            finally:
                self._slots.release()

        try:
            Thread(target=run, name="beecurious-dns", daemon=True).start()
        except BaseException:
            self._slots.release()
            raise
        try:
            success, value = result.get(timeout=max(0, deadline - time.monotonic()))
        except Empty:
            raise TimeoutError("name resolution exceeded request deadline") from None
        if not success:
            raise value
        return value


_RESOLVER = BoundedResolver()


class DeadlineTransport:
    def __init__(self, deadline):
        self.deadline = deadline
        self._lock = Lock()
        self._sockets = []
        self._closed = False
        self._watchdog = Timer(max(0, deadline - time.monotonic()), self._abort)
        self._watchdog.daemon = True

    def __enter__(self):
        self._watchdog.start()
        return self

    def __exit__(self, *args):
        self._watchdog.cancel()
        self._abort()

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or self._closed:
            raise TimeoutError("request deadline exceeded")
        return remaining

    @staticmethod
    def _stop(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _abort(self):
        with self._lock:
            self._closed = True
            sockets, self._sockets = self._sockets, []
        for sock in sockets:
            self._stop(sock)

    def own(self, sock):
        with self._lock:
            if not self._closed and time.monotonic() < self.deadline:
                self._sockets.append(sock)
                return sock
        self._stop(sock)
        raise TimeoutError("request deadline exceeded")

    def connect(self, address, timeout=None, source_address=None):
        self.remaining()
        host, port = address
        last_error = None
        for family, kind, protocol, _, destination in _RESOLVER.resolve(host, port, self.deadline):
            sock = socket.socket(family, kind, protocol)
            self.own(sock)  # before connect, so the watchdog owns every blocking phase
            try:
                sock.settimeout(self.remaining())
                if source_address:
                    sock.bind(source_address)
                sock.connect(destination)
                sock.settimeout(self.remaining())
                return sock
            except OSError as exc:
                sock.close()
                last_error = exc
                self.remaining()  # each resolved address shares the same deadline
        raise last_error or OSError("name resolution returned no addresses")

    def open(self, message, *, timeout, context):
        transport = self

        class HTTPConnection(client.HTTPConnection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._create_connection = transport.connect

        class HTTPSConnection(client.HTTPSConnection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._create_connection = transport.connect

            def connect(self):
                client.HTTPConnection.connect(self)
                # Own the SSL socket before the handshake, which otherwise happens inside
                # wrap_socket and can hide the live resource from a cancellation watchdog.
                self.sock = self._context.wrap_socket(self.sock,
                    server_hostname=self._tunnel_host or self.host, do_handshake_on_connect=False)
                transport.own(self.sock)
                self.sock.settimeout(transport.remaining())
                self.sock.do_handshake()

        class HTTPHandler(request.HTTPHandler):
            def http_open(self, req):
                return self.do_open(HTTPConnection, req)

        class HTTPSHandler(request.HTTPSHandler):
            def https_open(self, req):
                return self.do_open(HTTPSConnection, req, context=self._context)

        opener = request.build_opener(HTTPHandler(), HTTPSHandler(context=context))
        return opener.open(message, timeout=min(timeout, self.remaining()))
