import hashlib
import http.client
import json
import logging
import socket
import ssl
import threading
import time

import pytest

from pmworker.api import Request, Response
from pmworker.server import ApiServer
from pmworker.tls import ensure_tls

LOG_NAME = "pmworker.test.server"
SHARED_401 = Response(401, {"error": "Nicht angemeldet."}, {"WWW-Authenticate": "Bearer"})


class StubApi:
    """Anything with ``handle(Request) -> Response``; records what the server built."""

    def __init__(self):
        self.requests: list[Request] = []

    def handle(self, request: Request) -> Response:
        self.requests.append(request)
        path = request.path
        if path == "/v1/info":
            return Response(200, {"version": 1, "name": "Wörker"})
        if path == "/empty":
            return Response(204, None)
        if path.startswith("/status/"):
            return Response(int(path.removeprefix("/status/")), None)
        if path == "/shared":
            return SHARED_401
        if path == "/boom":
            raise RuntimeError("kaputt S3cr3t")
        return Response(200, {"echo": request.body.decode("utf-8", "replace")})


@pytest.fixture(scope="module")
def material(tmp_path_factory):
    return ensure_tls(tmp_path_factory.mktemp("tls"))


@pytest.fixture
def start(material):
    started: list[ApiServer] = []

    def _start(api=None, **kwargs):
        api = api or StubApi()
        server = ApiServer(api, material, "127.0.0.1", 0, logging.getLogger(LOG_NAME), **kwargs)
        port = server.start()
        started.append(server)
        return api, port

    yield _start
    for server in started:
        server.stop()


@pytest.fixture
def client_context(material):
    ctx = ssl.create_default_context(cafile=str(material.cert_path))
    ctx.check_hostname = False  # verification stays on via cafile; the app pins the fingerprint
    return ctx


def connect(port, ctx):
    return http.client.HTTPSConnection("127.0.0.1", port, context=ctx, timeout=5)


def _complete(data: bytes) -> bool:
    head, sep, body = data.partition(b"\r\n\r\n")
    if not sep:
        return False
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.lower() == b"content-length":
            return len(body) >= int(value)
    return True


def raw_exchange(port, ctx, chunks, timeout=5):
    """TLS connection that sends each of ``chunks`` after the previous reply part arrived; returns the full reply.

    Stops at Content-Length, not at EOF: the server may keep draining a little before it closes.
    """
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as tcp:
        with ctx.wrap_socket(tcp, server_hostname="pmworker") as tls:
            received = b""
            for chunk in chunks:
                tls.sendall(chunk)
                received += tls.recv(65536)
            while not _complete(received.removeprefix(b"HTTP/1.1 100 Continue\r\n\r\n")):
                part = tls.recv(65536)
                if not part:
                    break
                received += part
            return received


def get(port, ctx, path, method="GET", body=None, headers=None):
    conn = connect(port, ctx)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_info_over_tls_and_peer_fingerprint_matches(start, client_context, material):
    api, port = start()
    conn = connect(port, client_context)
    try:
        conn.connect()
        der = conn.sock.getpeercert(binary_form=True)  # getresponse() drops conn.sock on Connection: close
        conn.request("GET", "/v1/info")
        resp = conn.getresponse()
        body = resp.read()
    finally:
        conn.close()
    raw = hashlib.sha256(der).hexdigest().upper()
    assert ":".join(raw[i:i + 2] for i in range(0, len(raw), 2)) == material.fingerprint
    assert resp.status == 200
    assert resp.getheader("Content-Type") == "application/json; charset=utf-8"
    assert resp.getheader("Cache-Control") == "no-store"
    assert resp.getheader("Content-Length") == str(len(body))
    assert json.loads(body.decode("utf-8")) == {"version": 1, "name": "Wörker"}
    assert "Wörker" in body.decode("utf-8")  # ensure_ascii=False


def test_server_header_hides_python_version(start, client_context):
    _, port = start()
    status, headers, _ = get(port, client_context, "/v1/info")
    assert status == 200
    assert headers["Server"] == "pmworker"
    assert "Python" not in " ".join(f"{k}: {v}" for k, v in headers.items())


def test_request_is_built_per_ruling_r13(start, client_context):
    api, port = start()
    get(port, client_context, "/v1/plans/a%20b/%C3%A4?after=1&x=&x=last&flag&y=%C3%BC",
        method="POST", body=b"{}", headers={"Authorization": "Bearer t", "X-Custom-Header": "v"})
    (req,) = api.requests
    assert req.method == "POST"
    assert req.path == "/v1/plans/a b/ä"
    assert req.query == {"after": "1", "x": "last", "flag": "", "y": "ü"}
    assert req.headers["authorization"] == "Bearer t"
    assert req.headers["x-custom-header"] == "v"
    assert all(name == name.lower() for name in req.headers)
    assert req.body == b"{}"


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_get_and_delete_pass_empty_body(start, client_context, method):
    api, port = start()
    get(port, client_context, "/v1/info", method=method)
    assert api.requests[0].method == method
    assert api.requests[0].body == b""


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_post_and_put_deliver_body(start, client_context, method):
    api, port = start()
    status, _, body = get(port, client_context, "/echo", method=method, body="häl".encode("utf-8"))
    assert status == 200
    assert api.requests[0].method == method
    assert api.requests[0].body == "häl".encode("utf-8")
    assert json.loads(body)["echo"] == "häl"


def test_post_without_content_length_gets_empty_body(start, client_context):
    api, port = start()
    status, _, _ = get(port, client_context, "/echo", method="POST")
    assert status == 200
    assert api.requests[0].body == b""


def test_status_204_has_no_body(start, client_context):
    _, port = start()
    status, headers, body = get(port, client_context, "/empty", method="DELETE")
    assert status == 204
    assert body == b""
    assert "Content-Type" not in headers
    assert "Content-Length" not in headers  # RFC 9110 section 8.6
    assert headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(("status", "has_length"), [(204, False), (304, False), (205, True), (200, True)])
def test_content_length_only_where_the_rfc_allows_it(start, client_context, status, has_length):
    _, port = start()
    got, headers, body = get(port, client_context, f"/status/{status}")
    assert got == status
    assert body == b""
    assert ("Content-Length" in headers) is has_length
    if has_length:
        assert headers["Content-Length"] == "0"


def test_response_headers_are_added_without_mutating_the_shared_response(start, client_context):
    _, port = start()
    status, headers, _ = get(port, client_context, "/shared")
    assert status == 401
    assert headers["WWW-Authenticate"] == "Bearer"
    assert headers["Cache-Control"] == "no-store"
    assert SHARED_401.headers == {"WWW-Authenticate": "Bearer"}


def test_body_over_limit_is_413(start, client_context):
    api, port = start(max_body=16)
    status, headers, body = get(port, client_context, "/echo", method="POST", body=b"x" * 100)
    assert status == 413
    assert json.loads(body) == {"error": "Anfrage zu groß."}
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert api.requests == []


def test_413_reaches_a_client_that_is_still_sending(start, client_context):
    _, port = start(max_body=1024)
    status, _, body = get(port, client_context, "/echo", method="POST", body=b"x" * 2_000_000)
    assert status == 413
    assert json.loads(body) == {"error": "Anfrage zu groß."}


def test_body_at_limit_is_accepted(start, client_context):
    api, port = start(max_body=16)
    status, _, _ = get(port, client_context, "/echo", method="POST", body=b"x" * 16)
    assert status == 200
    assert api.requests[0].body == b"x" * 16


def test_chunked_body_is_411(start, client_context):
    api, port = start()
    conn = connect(port, client_context)
    try:
        conn.request("POST", "/echo", body=[b"abc", b"def"], headers={"Transfer-Encoding": "chunked"},
                     encode_chunked=True)
        resp = conn.getresponse()
        body = resp.read()
    finally:
        conn.close()
    assert resp.status == 411
    assert json.loads(body) == {"error": "Content-Length fehlt."}
    assert api.requests == []


@pytest.mark.parametrize("value", ["abc", "-5", "1.5", "", "+5"])
def test_invalid_content_length_is_400(start, client_context, value):
    api, port = start()
    status, _, body = get(port, client_context, "/echo", method="POST", body=b"abc",
                          headers={"Content-Length": value})
    assert status == 400
    assert json.loads(body) == {"error": "Content-Length ungültig."}
    assert api.requests == []


def test_overlong_content_length_is_400(start, client_context):
    api, port = start()
    status, _, body = get(port, client_context, "/echo", method="POST", body=b"abc",
                          headers={"Content-Length": "9" * 5000})
    assert status == 400
    assert json.loads(body) == {"error": "Content-Length ungültig."}
    assert api.requests == []


def test_conflicting_content_lengths_are_400(start, client_context):
    api, port = start()
    reply = raw_exchange(port, client_context, [
        b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 3\r\nContent-Length: 4\r\n\r\nabc"])
    assert reply.startswith(b"HTTP/1.1 400 ")
    assert json.loads(reply.split(b"\r\n\r\n", 1)[1]) == {"error": "Content-Length ungültig."}
    assert api.requests == []


def test_identical_repeated_content_lengths_are_accepted(start, client_context):
    api, port = start()
    reply = raw_exchange(port, client_context, [
        b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 3\r\nContent-Length: 3\r\n\r\nabc"])
    assert reply.startswith(b"HTTP/1.1 200 ")
    assert api.requests[0].body == b"abc"


def test_expect_100_over_limit_gets_413_and_no_100(start, client_context):
    api, port = start(max_body=16)
    reply = raw_exchange(port, client_context, [
        b"POST /echo HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\nContent-Length: 5000\r\n\r\n"])
    assert reply.startswith(b"HTTP/1.1 413 ")
    assert b"100 Continue" not in reply
    assert json.loads(reply.split(b"\r\n\r\n", 1)[1]) == {"error": "Anfrage zu groß."}
    assert api.requests == []


def test_expect_100_chunked_gets_411_and_no_100(start, client_context):
    _, port = start()
    reply = raw_exchange(port, client_context, [
        b"POST /echo HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\nTransfer-Encoding: chunked\r\n\r\n"])
    assert reply.startswith(b"HTTP/1.1 411 ")
    assert b"100 Continue" not in reply


def test_expect_100_within_limit_gets_100_then_the_answer(start, client_context):
    api, port = start()
    reply = raw_exchange(port, client_context, [
        b"POST /echo HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\nContent-Length: 3\r\n\r\n",
        b"abc"])
    assert reply.startswith(b"HTTP/1.1 100 Continue\r\n")
    assert b"HTTP/1.1 200 " in reply
    assert api.requests[0].body == b"abc"


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_get_and_delete_with_unread_body_still_get_their_answer(start, client_context, method):
    api, port = start()
    status, _, _ = get(port, client_context, "/v1/info", method=method, body=b"x" * 500_000)
    assert status == 200
    assert api.requests[0].body == b""


def test_bad_content_length_with_a_sizeable_body_still_gets_400(start, client_context):
    _, port = start()
    status, _, body = get(port, client_context, "/echo", method="POST", body=b"x" * 200_000,
                          headers={"Content-Length": "abc"})
    assert status == 400


def test_api_exception_becomes_500_without_leaking(start, client_context, caplog):
    caplog.set_level(logging.DEBUG, logger=LOG_NAME)
    _, port = start()
    status, _, body = get(port, client_context, "/boom")
    assert status == 500
    assert json.loads(body) == {"error": "Interner Fehler."}
    assert "S3cr3t" not in caplog.text and "kaputt" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


def test_unsupported_method_gets_json_error(start, client_context):
    api, port = start()
    status, headers, body = get(port, client_context, "/v1/info", method="PATCH")
    assert status == 501
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert "error" in json.loads(body)
    assert api.requests == []


def test_plain_http_gets_no_http_response(start):
    _, port = start()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        raw.sendall(b"GET /v1/info HTTP/1.1\r\nHost: x\r\n\r\n")
        try:
            reply = raw.recv(4096)
        except (ConnectionResetError, ConnectionAbortedError):
            reply = b""
    assert b"HTTP/1." not in reply


def test_access_log_has_no_token_query_or_body(start, client_context, caplog):
    caplog.set_level(logging.DEBUG, logger=LOG_NAME)
    _, port = start()
    get(port, client_context, "/v1/plans?after=1&secret=Q", method="POST",
        body=b'{"password": "S3cr3t"}', headers={"Authorization": "Bearer S3cr3tToken"})
    lines = [r.getMessage() for r in caplog.records if r.name == LOG_NAME]
    assert len(lines) == 1
    line = lines[0]
    assert "POST" in line and "/v1/plans" in line and "200" in line and "ms" in line
    for forbidden in ("S3cr3t", "Bearer", "after", "secret", "?", "password", "Authorization"):
        assert forbidden not in line
    assert all(r.exc_info is None for r in caplog.records)


def _access_records(caplog):
    return [r for r in caplog.records if r.name == LOG_NAME and r.msg.endswith(" ms")]


def test_successful_get_is_logged_at_debug_everything_else_at_info(start, client_context, caplog):
    caplog.set_level(logging.DEBUG, logger=LOG_NAME)
    _, port = start()
    get(port, client_context, "/v1/info")  # 200 GET (PRTG polls like this every minute)
    get(port, client_context, "/v1/info", method="POST", body=b"{}")  # 200 POST
    get(port, client_context, "/shared")  # 401 GET
    get(port, client_context, "/status/404")  # 404 GET
    get(port, client_context, "/boom")  # 500 GET
    levels = [(r.getMessage().split()[0], r.getMessage().split()[2], r.levelno) for r in _access_records(caplog)]
    assert levels == [
        ("GET", "200", logging.DEBUG),
        ("POST", "200", logging.INFO),
        ("GET", "401", logging.INFO),
        ("GET", "404", logging.INFO),
        ("GET", "500", logging.INFO),
    ]


def test_successful_get_is_silent_at_info_level(start, client_context, caplog):
    caplog.set_level(logging.INFO, logger=LOG_NAME)
    _, port = start()
    get(port, client_context, "/v1/info")
    assert _access_records(caplog) == []


def test_slow_client_does_not_block_others(start, client_context):
    _, port = start()
    idle = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        began = time.monotonic()
        status, _, _ = get(port, client_context, "/v1/info")
        assert status == 200
        assert time.monotonic() - began < 2
    finally:
        idle.close()


def test_idle_connection_is_dropped_after_timeout(start, caplog):
    caplog.set_level(logging.DEBUG, logger=LOG_NAME)
    _, port = start(timeout_s=0.3)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as idle:
        began = time.monotonic()
        try:
            data = idle.recv(10)
        except (ConnectionResetError, ConnectionAbortedError):
            data = b""
        assert data == b""
        assert time.monotonic() - began < 3
    assert all(r.exc_info is None for r in caplog.records)


def test_server_survives_failed_handshakes(start, client_context):
    _, port = start()
    for payload in (b"\x16\x03\x01garbage-not-a-tls-hello" * 4, b""):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            if payload:
                raw.sendall(payload)
    status, _, _ = get(port, client_context, "/v1/info")
    assert status == 200


def test_start_returns_bound_port_and_stop_closes_it(material):
    server = ApiServer(StubApi(), material, "127.0.0.1", 0, logging.getLogger(LOG_NAME))
    port = server.start()
    assert port > 0
    server.stop()
    server.stop()  # idempotent
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()


def _wait_closed_by_server(sock, limit_s):
    """Seconds until the server closed ``sock``, or None if still open after ``limit_s``."""
    began = time.monotonic()
    sock.settimeout(0.1)
    while time.monotonic() - began < limit_s:
        try:
            if sock.recv(1) == b"":
                return time.monotonic() - began
        except TimeoutError:
            continue
        except (ConnectionResetError, ConnectionAbortedError, ssl.SSLError):
            return time.monotonic() - began
    return None


def test_connection_limit_rejects_without_handshake_and_recovers(start, client_context, caplog):
    caplog.set_level(logging.DEBUG, logger=LOG_NAME)
    _, port = start(max_connections=2)
    held = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(2)]
    try:
        third = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            closed_after = _wait_closed_by_server(third, 1.5)
        finally:
            third.close()
        assert closed_after is not None and closed_after < 1.0
    finally:
        for sock in held:
            sock.close()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings and all(r.exc_info is None for r in warnings)
    deadline = time.monotonic() + 3
    while True:  # the slots come back once the server noticed the closed connections
        try:
            status, _, _ = get(port, client_context, "/v1/info")
            break
        except (OSError, http.client.HTTPException):
            assert time.monotonic() < deadline, "slots were never released"
            time.sleep(0.05)
    assert status == 200


def test_deadline_cuts_off_a_client_that_never_finishes_the_handshake(start):
    _, port = start(timeout_s=5.0, deadline_s=0.5)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as idle:
        closed_after = _wait_closed_by_server(idle, 6)
    assert closed_after is not None and 0.3 < closed_after < 4  # upper bounds doubled for a loaded CI; 0.3 stays


def test_deadline_cuts_off_a_client_trickling_header_bytes(start, client_context, caplog):
    caplog.set_level(logging.DEBUG, logger=LOG_NAME)
    api, port = start(timeout_s=5.0, deadline_s=1.0)  # server clock starts at accept, ours after the handshake
    with socket.create_connection(("127.0.0.1", port), timeout=5) as tcp:
        with client_context.wrap_socket(tcp, server_hostname="pmworker") as tls:
            began = time.monotonic()
            tls.sendall(b"GET /v1/info HTTP/1.1\r\nHost: x\r\n")
            closed_after = None
            while time.monotonic() - began < 6:  # a byte every ~0.1 s: far below timeout_s
                try:
                    tls.sendall(b"X")
                except OSError:
                    closed_after = time.monotonic() - began
                    break
                tls.settimeout(0.1)
                try:
                    if tls.recv(1) == b"":
                        closed_after = time.monotonic() - began
                        break
                except TimeoutError:
                    pass
                except OSError:
                    closed_after = time.monotonic() - began
                    break
    assert closed_after is not None and 0.3 < closed_after < 5
    assert api.requests == []
    assert all(r.exc_info is None for r in caplog.records)


def test_no_threads_are_left_behind(material, client_context):
    before = set(threading.enumerate())
    server = ApiServer(StubApi(), material, "127.0.0.1", 0, logging.getLogger(LOG_NAME), deadline_s=30)
    port = server.start()
    get(port, client_context, "/v1/info")
    socket.create_connection(("127.0.0.1", port), timeout=5).close()
    server.stop()
    deadline = time.monotonic() + 3
    while set(threading.enumerate()) - before and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [t.name for t in set(threading.enumerate()) - before] == []


def test_deadline_shutdown_bypasses_the_ssl_layer(start, client_context, monkeypatch):
    # SSLSocket.shutdown drops the SSL object first, so a handler still writing would continue in clear text.
    ssl_shutdowns = []
    original = ssl.SSLSocket.shutdown

    def spy(self, how):
        ssl_shutdowns.append(how)
        return original(self, how)

    monkeypatch.setattr(ssl.SSLSocket, "shutdown", spy)
    _, port = start(timeout_s=5.0, deadline_s=0.5)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as tcp:
        with client_context.wrap_socket(tcp, server_hostname="pmworker") as tls:
            tls.sendall(b"GET /v1/info HTTP/1.1\r\n")  # unfinished request: the handler waits for more
            closed_after = _wait_closed_by_server(tls, 6)
    assert closed_after is not None and closed_after < 4
    assert socket.SHUT_RDWR not in ssl_shutdowns


def test_expect_rejection_still_drains_what_the_client_sends_anyway(start, client_context):
    _, port = start(max_body=1024)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as tcp:
        with client_context.wrap_socket(tcp, server_hostname="pmworker") as tls:
            tls.sendall(b"POST /echo HTTP/1.1\r\nHost: x\r\nExpect: 100-continue\r\n"
                        b"Content-Length: 2000000\r\n\r\n")
            reply = tls.recv(65536)
            assert reply.startswith(b"HTTP/1.1 413 ")
            tls.sendall(b"x" * 2_000_000)  # a client that ignores the verdict must not hit a reset


def test_failing_rejection_path_does_not_kill_the_server(start, client_context, monkeypatch):
    log = logging.getLogger(LOG_NAME)

    def boom(*args, **kwargs):
        raise RuntimeError("log failed")

    monkeypatch.setattr(log, "warning", boom)
    thread_errors = []
    monkeypatch.setattr(threading, "excepthook", lambda args: thread_errors.append(args.exc_type.__name__))
    _, port = start(max_connections=1)
    held = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        rejected = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            assert _wait_closed_by_server(rejected, 1.5) is not None
        finally:
            rejected.close()
    finally:
        held.close()
    deadline = time.monotonic() + 3
    while True:
        try:
            status, _, _ = get(port, client_context, "/v1/info")
            break
        except (OSError, http.client.HTTPException):
            assert time.monotonic() < deadline, "server never recovered"
            time.sleep(0.05)
    assert status == 200
    time.sleep(0.2)  # let the handler threads of the closed connections finish
    assert thread_errors == []  # e.g. "Semaphore released too many times"
