"""HTTPS server around the socket-free ``Api``: moves bytes in and out, nothing else.

Every connection is closed after its response. At most ``max_connections`` connections are served at once (the
rest are closed unanswered, without a handshake), and each connection has an absolute ``deadline_s`` covering
handshake, request, response and drain, so a client trickling bytes cannot hold a thread. ``timeout_s`` is only the
per-read timeout. A TLS handshake failure, a reset or a timeout of one client never reaches the server thread; it
is logged by exception type name only. The access log has exactly one line per request (successful GETs at
DEBUG, the rest at INFO): method, path without query, status, duration. Never headers, query or body, and never
a traceback.
"""

import json
import logging
import socket
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol
from urllib.parse import parse_qs, unquote

from pmworker.api import Request, Response
from pmworker.tls import TlsMaterial, server_context

_JSON_TYPE = "application/json; charset=utf-8"
_LOG_PATH_MAX = 200
_BODY_METHODS = ("POST", "PUT")
# Closing with unread request data makes the OS reset the connection, and the client may then lose our answer.
# So after answering we swallow what the client still sends, within these bounds.
_DRAIN_MAX = 4 * 1024 * 1024  # bytes
_DRAIN_IDLE_S = 2.0  # per read
_DRAIN_TOTAL_S = 5.0
_NO_LENGTH_STATUS = (HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED)  # RFC 9110 section 8.6
_BAD_LENGTH = "Content-Length ungültig."
_NO_BODY_STATUS = (HTTPStatus.NO_CONTENT, HTTPStatus.RESET_CONTENT, HTTPStatus.NOT_MODIFIED)


class ApiLike(Protocol):
    def handle(self, request: Request) -> Response: ...


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    log: logging.Logger
    slots: threading.BoundedSemaphore
    deadline_s: float

    def process_request(self, request, client_address) -> None:  # noqa: ANN001 - signature fixed by socketserver
        if not self.slots.acquire(blocking=False):
            # Must never raise: the caller would then run shutdown_request, which releases a slot we never took.
            # Not shutdown_request ourselves for the same reason.
            try:
                self.log.warning("Verbindungsgrenze erreicht, Verbindung abgewiesen")
            except Exception:  # noqa: BLE001
                pass
            try:
                self.close_request(request)
            except Exception:  # noqa: BLE001
                pass
            return
        super().process_request(request, client_address)

    def shutdown_request(self, request) -> None:  # noqa: ANN001
        try:
            super().shutdown_request(request)
        finally:
            self.slots.release()  # runs on every path that took a slot (normal end, handler error, thread start error)

    def finish_request(self, request, client_address) -> None:  # noqa: ANN001
        timer = threading.Timer(self.deadline_s, self._expire, (request,))
        timer.name = "pmworker-deadline"
        timer.daemon = True
        timer.start()
        try:
            super().finish_request(request, client_address)
        finally:
            timer.cancel()

    def _expire(self, request) -> None:  # noqa: ANN001
        self.log.warning("Verbindung überschritt die Frist und wurde getrennt")
        request.pmworker_expired = True  # the stdlib reads EOF as "end of headers"; _serve must not dispatch that
        try:
            # The plain socket method, not SSLSocket.shutdown: that one drops the SSL object first, and a handler
            # still in sendall would then write the rest of its response in clear text.
            socket.socket.shutdown(request, socket.SHUT_RDWR)  # unblocks the handler thread
        except OSError:
            pass  # already closed: the connection finished just now

    def handle_error(self, request, client_address) -> None:  # noqa: ANN001 - signature fixed by socketserver
        exc = sys.exception()
        self.log.debug("Verbindung abgebrochen (%s)", type(exc).__name__)


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text[:_LOG_PATH_MAX])


def _make_handler(api: ApiLike, log: logging.Logger, max_body: int, timeout_s: float) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = timeout_s  # StreamRequestHandler.setup applies it to the socket
        protocol_version = "HTTP/1.1"
        _started = 0.0
        _to_drain = 0

        def setup(self) -> None:
            # The handshake runs here, in the handler thread, so a slow client cannot stall accept().
            self.request.settimeout(timeout_s)
            self.request.do_handshake()
            super().setup()

        def version_string(self) -> str:
            return "pmworker"

        def parse_request(self) -> bool:
            self._started = time.monotonic()
            return super().parse_request()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def log_request(self, code: object = "-", size: object = "-") -> None:
            path = (getattr(self, "path", "") or "-").partition("?")[0]
            started = self._started or time.monotonic()
            command = getattr(self, "command", None) or "-"
            # Successful GETs (PRTG polls every minute) would drown the log: DEBUG. Everything else stays INFO.
            routine = command == "GET" and isinstance(code, int) and 200 <= code < 300
            log.log(logging.DEBUG if routine else logging.INFO, "%s %s %s %d ms", command, _printable(path), code,
                    round((time.monotonic() - started) * 1000))

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            # Replaces the stdlib HTML error page, so every error body has the shape {"error": text}.
            text = "Methode nicht unterstützt." if code == HTTPStatus.NOT_IMPLEMENTED else "Ungültige Anfrage."
            self._respond(Response(code, {"error": text}), head=self.command == "HEAD")

        def do_GET(self) -> None:
            self._serve()

        do_POST = do_PUT = do_DELETE = do_GET

        def _serve(self) -> None:
            if getattr(self.request, "pmworker_expired", False):  # cut off while reading the headers
                self.close_connection = True
                return
            try:
                request = self._read_request()
                if request is not None:
                    try:
                        response = api.handle(request)
                    except Exception as exc:  # noqa: BLE001 - one request must not take the thread down
                        log.error("Unbehandelte Ausnahme im Server (%s)", type(exc).__name__)
                        response = Response(500, {"error": "Interner Fehler."})
                    self._respond(response)
                self._drain_unread()
            except OSError as exc:  # reset, broken pipe, timeout, TLS failure mid-request
                self.close_connection = True
                log.debug("Verbindung abgebrochen (%s)", type(exc).__name__)

        def handle_expect_100(self) -> bool:
            """Send 100 Continue only for a request we will accept; otherwise the error response goes out instead."""
            if self._body_length() is None:
                self._drain_unread()  # _serve never runs for a rejected request
                return False
            return super().handle_expect_100()

        def _body_length(self) -> int | None:
            """Declared body length (0 if none), or None after an error response was sent."""
            if "Transfer-Encoding" in self.headers:
                self._fail(411, "Content-Length fehlt.", _DRAIN_MAX)  # chunked: length unknown
                return None
            declared = {value.strip() for value in self.headers.get_all("Content-Length", [])}
            if not declared:
                return 0
            raw = declared.pop() if len(declared) == 1 else ""
            length = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 18 else -1
            if length < 0:  # missing digits, signs, several different values, or absurdly long
                self._fail(400, _BAD_LENGTH, min(max_body, _DRAIN_MAX))
                return None
            if length > max_body:
                self._fail(413, "Anfrage zu groß.", min(length, _DRAIN_MAX))
                return None
            return length

        def _read_request(self) -> Request | None:
            """The request, or None after an error response was already sent."""
            length = self._body_length()
            if length is None:
                return None
            body = b""
            if length and self.command in _BODY_METHODS:
                body = self.rfile.read(length)
                if len(body) < length:  # client went away mid-body
                    self.close_connection = True
                    return None
            else:
                self._to_drain = length  # GET/DELETE with a body: not ours to deliver, but to swallow
            target, _, query = self.path.partition("?")
            return Request(
                method=self.command.upper(),
                path=unquote(target),
                query={key: values[-1] for key, values in parse_qs(query, keep_blank_values=True).items()},
                headers={name.lower(): value for name, value in self.headers.items()},
                body=body,
            )

        def _fail(self, status: int, message: str, drain: int) -> None:
            """Error response; ``drain`` unread body bytes are swallowed afterwards (see ``_drain_unread``)."""
            self._to_drain = drain
            self._respond(Response(status, {"error": message}))

        def _drain_unread(self) -> None:
            remaining = self._to_drain
            deadline = time.monotonic() + _DRAIN_TOTAL_S
            try:
                while remaining > 0 and (left := deadline - time.monotonic()) > 0:
                    self.request.settimeout(min(_DRAIN_IDLE_S, left))
                    chunk = self.rfile.read1(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                pass  # quiet client or reset: the response is out, closing is all that is left

        def _respond(self, response: Response, head: bool = False) -> None:
            """Always closes the connection afterwards; builds its own headers and never touches ``response``."""
            self.close_connection = True
            payload = b""
            headers = dict(response.headers)
            headers["Cache-Control"] = "no-store"
            if response.body is not None and response.status not in _NO_BODY_STATUS:
                payload = json.dumps(response.body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = _JSON_TYPE
            if response.status not in _NO_LENGTH_STATUS:
                headers["Content-Length"] = str(len(payload))
            headers["Connection"] = "close"
            self.send_response(response.status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            if payload and not head:
                self.wfile.write(payload)

    return Handler


class ApiServer:
    def __init__(
        self,
        api: ApiLike,
        material: TlsMaterial,
        host: str,
        port: int,
        log: logging.Logger,
        max_body: int = 1_048_576,
        timeout_s: float = 30.0,
        max_connections: int = 64,
        deadline_s: float = 60.0,
    ) -> None:
        self._api = api
        self._material = material
        self._address = (host, port)
        self._log = log
        self._max_body = max_body
        self._timeout_s = timeout_s
        self._max_connections = max_connections
        self._deadline_s = deadline_s
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        """Bind, start serving in a background thread and return the bound port (``port=0`` picks a free one)."""
        if self._server is not None:
            raise RuntimeError("Server läuft bereits.")
        handler = _make_handler(self._api, self._log, self._max_body, self._timeout_s)
        server = _Server(self._address, handler)
        try:
            server.log = self._log
            server.slots = threading.BoundedSemaphore(self._max_connections)
            server.deadline_s = self._deadline_s
            server.socket = server_context(self._material).wrap_socket(
                server.socket, server_side=True, do_handshake_on_connect=False
            )
        except BaseException:
            server.server_close()
            raise
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.1}, name="pmworker-api", daemon=True
        )
        self._thread.start()
        return server.server_address[1]

    def stop(self) -> None:
        server, thread = self._server, self._thread
        self._server = self._thread = None
        if server is None or thread is None:
            return
        server.shutdown()
        server.server_close()
        thread.join()
