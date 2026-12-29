"""Opt-in qualification with synthetic local peers and actual h11, TCP and TLS."""

import json
import logging
import os
import socket
import ssl
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from threading import Event, Thread
from traceback import format_exception

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from test_http_connector import (
    ACTION,
    APIC_LOGOUT,
    APIC_PASSWORD,
    APIC_TOKEN,
    APIC_USER,
    OPTIONS,
    apic_login,
    apic_target,
    fixed,
    target,
)
from test_http_runtime import apic_request, build_profile, compose_runtime

from nipstack_core import (
    BearerTokenAuth,
    CollectionStatus,
    ConnectionTarget,
    DiagnosticCode,
    ErrorCode,
    ErrorStage,
    HTTPEndpoint,
    NoAuth,
    SecretValue,
    UsernamePasswordAuth,
)
from nipstack_core.connectors._contracts import SessionState
from nipstack_core.connectors._failures import TransportError
from nipstack_core.connectors.http._connector import HTTPConnector
from nipstack_core.profiles.actions import HTTPRequestDefinition

pytestmark = pytest.mark.skipif(
    os.environ.get("NIPSTACK_HTTP_LOOPBACK") != "1",
    reason="Enable actual HTTP/HTTPS loopback qualification with NIPSTACK_HTTP_LOOPBACK=1",
)
_CHUNKED = (
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Type: application/json\r\n\r\n"
)
_BLOCK = 64 * 1024


@contextmanager
def peer(*handlers, tls=None, accept_abort=False):
    errors = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(4)

        def serve() -> None:
            try:
                for handle in handlers:
                    raw, _ = listener.accept()
                    with raw:
                        raw.settimeout(4)
                        try:
                            if tls is not None:
                                with tls.wrap_socket(raw, server_side=True) as stream:
                                    assert stream.selected_alpn_protocol() == "http/1.1"
                                    handle(stream)
                            else:
                                handle(raw)
                        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                            if not accept_abort:
                                raise
            except Exception as error:
                errors.append(error)

        worker = Thread(target=serve, daemon=True)
        worker.start()
        try:
            yield listener.getsockname()[1]
        finally:
            worker.join(6)
            assert not worker.is_alive(), "Synthetic peer did not finish"
            if errors:
                raise errors[0]


def read_request(stream):
    data = bytearray()
    while b"\r\n\r\n" not in data:
        block = stream.recv(4096)
        assert block, "Client closed before sending a request"
        data.extend(block)
    head, _, body = data.partition(b"\r\n\r\n")
    length = next(
        (
            int(value)
            for name, _, value in (line.partition(b":") for line in head.split(b"\r\n"))
            if name.lower() == b"content-length"
        ),
        0,
    )
    remaining = length - len(body)
    assert remaining >= 0, "Unexpected pipelined request"
    while remaining:
        block = stream.recv(min(remaining, 4096))
        assert block, "Client closed before sending the request body"
        data.extend(block)
        remaining -= len(block)
    return bytes(data)


def send(wire):
    def handle(stream):
        read_request(stream)
        stream.sendall(wire)

    return handle


def connect(port, *, endpoint=None, selector="none", credential=None, options=OPTIONS, **kwargs):
    connector = HTTPConnector(**kwargs)
    session = connector.open(
        target=target("127.0.0.1", port=port)
        if endpoint is None
        else ConnectionTarget(
            endpoint=endpoint,
            authentication=NoAuth() if credential is None else credential,
        ),
        selector=selector,
        options=options,
    )
    session.setup(())
    return session


@pytest.mark.parametrize(
    ("wire", "expected", "state"),
    [
        (fixed(b" {\n}\n"), " {\n}\n", SessionState.READY),
        (
            fixed(b"{}", fields=b'Content-Type: Application/acme+JSON; charset="UTF-8"\r\n'),
            "{}",
            SessionState.READY,
        ),
        (
            _CHUNKED + b"1\r\n{\r\n1\r\n}\r\n0\r\nX-Synthetic: unused\r\n\r\n",
            "{}",
            SessionState.READY,
        ),
        (_CHUNKED + b"2;ignored\r\n{}\r\n0\r\n\r\n", "{}", SessionState.READY),
        (_CHUNKED + b"2;\r\n{}\r\n0\r\n\r\n", "{}", SessionState.READY),
        (_CHUNKED + b"0\r\n\r\n", "", SessionState.READY),
        (_CHUNKED + b"2\r\n{}\r\n0\r\nBadTrailer\r\n\r\n", "API_ERROR", SessionState.TAINTED),
        (
            _CHUNKED + b"2\r\n{}\r\n0\r\nX-Never-Complete: y\r\n",
            "CONNECTION_ERROR",
            SessionState.TAINTED,
        ),
        (_CHUNKED + b"2\r\n{}x\r\n0\r\n\r\n", "API_ERROR", SessionState.TAINTED),
        (
            _CHUNKED + b"2\r\n{}\r\n0\r\nContent-Length: 2\r\n\r\n",
            "API_ERROR",
            SessionState.TAINTED,
        ),
        (_CHUNKED + b"2\r\n{}\r\n0\r\nSet-Cookie: x=y\r\n\r\n", "API_ERROR", SessionState.TAINTED),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 3\r\n\r\n",
            "API_ERROR",
            SessionState.TAINTED,
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n",
            "API_ERROR",
            SessionState.TAINTED,
        ),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: unsupported\r\n\r\n",
            "API_ERROR",
            SessionState.TAINTED,
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{}",
            "API_ERROR",
            SessionState.TAINTED,
        ),
        (fixed(b"{}")[:-1], "CONNECTION_ERROR", SessionState.TAINTED),
        (fixed(b"\xff"), "API_ERROR", SessionState.TAINTED),
        (fixed(b"\xef\xbb\xbf{}"), "API_ERROR", SessionState.TAINTED),
        (fixed(b"{}", fields=b"Content-Type: text/plain\r\n"), "API_ERROR", SessionState.TAINTED),
        (
            fixed(b"{}", fields=b"Content-Type: application/json; charset=latin-1\r\n"),
            "API_ERROR",
            SessionState.TAINTED,
        ),
        (
            fixed(
                b"{}", fields=b"Content-Type: application/json; charset=utf-8; charset=utf-8\r\n"
            ),
            "API_ERROR",
            SessionState.TAINTED,
        ),
        (
            fixed(b"{}", fields=b"Content-Type: application/json\r\nContent-Encoding: gzip\r\n"),
            "API_ERROR",
            SessionState.TAINTED,
        ),
        (b"HTTP/1.1 103 Early Hints\r\n\r\n" * 8 + fixed(), "{}", SessionState.READY),
        (
            b"HTTP/1.1 103 Early Hints\r\n\r\n" * 9 + fixed(),
            "RESOURCE_LIMIT_EXCEEDED",
            SessionState.READY,
        ),
        (b"HTTP/1.1 101 Switching Protocols\r\n\r\n", "API_ERROR", SessionState.TAINTED),
        (
            b"HTTP/1.1 206 Partial Content\r\nContent-Length: 2\r\n\r\n{}",
            "API_ERROR",
            SessionState.READY,
        ),
        (b"HTTP/1.1 204 No Content\r\n\r\n", "", SessionState.READY),
        (b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n", "", SessionState.READY),
        (
            b"HTTP/1.1 204 No Content\r\nContent-Length: 1\r\n\r\n",
            "API_ERROR",
            SessionState.TAINTED,
        ),
        (b"HTTP/1.1 205 Reset Content\r\nContent-Length: 0\r\n\r\n", "", SessionState.READY),
        (b"HTTP/1.1 205 Reset Content\r\n\r\n", "API_ERROR", SessionState.TAINTED),
        (
            b"HTTP/1.1 205 Reset Content\r\nTransfer-Encoding: chunked\r\n\r\n",
            "API_ERROR",
            SessionState.TAINTED,
        ),
    ],
)
def test_actual_framing_and_text(wire, expected, state):
    with peer(send(wire)) as port:
        session = connect(port)
        if expected in ErrorCode.__members__:
            with pytest.raises(TransportError) as error:
                session.execute(ACTION, timeout=2)
            assert (error.value.code, error.value.stage) == (ErrorCode[expected], ErrorStage.ACTION)
        else:
            assert session.execute(ACTION, timeout=2).source == expected
        assert session.state is state
        session.close()


def _metadata_block(status: bytes, size: int, fields: bytes = b"") -> bytes:
    lines = status + fields + b"X-Synthetic: "
    return lines + b"x" * (size - len(lines) - 4) + b"\r\n\r\n"


@pytest.mark.parametrize("extra", (0, 1))
@pytest.mark.parametrize("kind", ("fixed", "chunked", "headers", "trailers", "cumulative"))
def test_actual_resource_boundaries(kind, extra):
    empty = b"HTTP/1.1 200 OK\r\n"
    if kind in ("fixed", "chunked"):
        body = b"x" * (OPTIONS.max_source_bytes + extra)
        wire = (
            fixed(body)
            if kind == "fixed"
            else _CHUNKED + (b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n")
        )
        size = len(body)
    elif kind == "headers":
        wire = _metadata_block(empty, _BLOCK + extra, b"Content-Length: 0\r\n")
        size = 0
    elif kind == "trailers":
        wire = _CHUNKED + b"0\r\n" + _metadata_block(b"", _BLOCK + extra)
        size = 0
    else:
        info = b"HTTP/1.1 103 Early Hints\r\n"
        wire = _metadata_block(info, _BLOCK - 128) + _metadata_block(info, 128 + extra)
        wire += _metadata_block(empty, _BLOCK, b"Content-Length: 0\r\n")
        size = 0

    with peer(send(wire), accept_abort=bool(extra)) as port:
        session = connect(port)
        if extra:
            with pytest.raises(TransportError) as error:
                session.execute(ACTION, timeout=3)
            assert error.value.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED
        else:
            assert len(session.execute(ACTION, timeout=3).source) == size
        session.close()


@pytest.mark.parametrize("trailer", (False, True))
def test_actual_slow_body_or_trailer_hits_one_deadline(trailer):
    stopped = Event()

    def stall(stream):
        read_request(stream)
        stream.sendall(_CHUNKED + b"2\r\n{}\r\n0\r\nX-Partial: " if trailer else fixed(b"{}")[:-1])
        assert stopped.wait(3)

    with peer(stall) as port:
        session = connect(port)
        try:
            with pytest.raises(TransportError) as error:
                session.execute(ACTION, timeout=0.25)
            assert error.value.code is ErrorCode.OPERATION_TIMEOUT
            assert session.state is SessionState.TAINTED
        finally:
            session.close()
            stopped.set()


@pytest.mark.parametrize("phase", ("body", "trailers"))
def test_progressive_response_still_expires_at_the_action_deadline(phase: str) -> None:
    interval = 0.05
    fragments = 30
    if phase == "body":
        fragment, ending = b" ", b"}"
        tail = fragment * fragments + ending
        initial = fixed(b"{" + tail)[: -len(tail)]
    else:
        fragment, ending = b"x", b"\r\n\r\n"
        initial = _CHUNKED + b"2\r\n{}\r\n0\r\nX-Progress: "

    completed = Event()
    sockets: list[socket.socket] = []
    nonempty_reads = 0

    class ObservedSocket(socket.socket):
        def recv(self, bufsize: int, flags: int = 0, /) -> bytes:
            nonlocal nonempty_reads
            block = super().recv(bufsize, flags)
            if block:
                nonempty_reads += 1
            return block

    def allocate(family: int, kind: int, protocol: int) -> socket.socket:
        stream = ObservedSocket(family, kind, protocol)
        sockets.append(stream)
        return stream

    def drip(stream: socket.socket) -> None:
        assert read_request(stream).startswith(b"GET /status HTTP/1.1\r\n")
        stream.sendall(initial)
        stream.settimeout(interval)
        for _ in range(fragments):
            try:
                extra = stream.recv(1)
            except TimeoutError:
                stream.sendall(fragment)
            else:
                assert extra == b"", "The Action was sent again on the same socket"
                return
        stream.sendall(ending)
        completed.set()

    with peer(drip, accept_abort=True) as port:
        session = connect(port, _socket_factory=allocate)
        try:
            with pytest.raises(TransportError) as error:
                session.execute(ACTION, timeout=0.75)
            assert (error.value.code, error.value.stage) == (
                ErrorCode.OPERATION_TIMEOUT,
                ErrorStage.ACTION,
            )
            assert session.state is SessionState.TAINTED
            assert nonempty_reads >= 3
            assert len(sockets) == 1 and sockets[0].fileno() == -1
        finally:
            session.close()
        assert session.state is SessionState.CLOSED
    assert not completed.is_set()


@pytest.mark.parametrize(
    ("status", "code", "state"),
    [
        (401, ErrorCode.AUTHENTICATION_ERROR, SessionState.TAINTED),
        (403, ErrorCode.API_ERROR, SessionState.READY),
        (301, ErrorCode.API_ERROR, SessionState.READY),
        (307, ErrorCode.API_ERROR, SessionState.READY),
    ],
)
def test_actual_status_abandonment_does_not_follow_or_read_rejected_body(
    status, code, state, caplog
):
    caplog.set_level(logging.DEBUG)
    destination = b"/secret_destination" if status == 301 else b"http://127.0.0.1:1/private"

    def reject(stream):
        assert b"private_query" in read_request(stream)
        stream.sendall(
            b"HTTP/1.1 %d private_reason\r\nLocation: " % status
            + destination
            + b"\r\nSet-Cookie: private_cookie\r\nContent-Length: 400\r\n\r\nprivate_body"
        )
        assert stream.recv(1) == b""

    with peer(reject) as port:
        session = connect(port)
        action = replace(
            ACTION,
            request=HTTPRequestDefinition(
                path="/synthetic",
                query=[("field", "private_query")],
            ),
        )
        with pytest.raises(TransportError) as error:
            session.execute(action, timeout=2)
        assert error.value.code is code and session.state is state
        assert "private_" not in caplog.text + "".join(format_exception(error.value)) + repr(
            session
        )
        session.close()


@pytest.mark.parametrize(
    ("first", "rejected"),
    [
        (b"HTTP/1.1 403 Forbidden\r\n\r\n", True),
        (b"HTTP/1.1 204 No Content\r\n\r\n", False),
        (b"HTTP/1.1 205 Reset Content\r\nContent-Length: 0\r\n\r\n", False),
        (fixed(b"", fields=b"Connection: close\r\n"), False),
    ],
)
def test_actual_known_abandonment_allows_a_distinct_action(first, rejected):
    def verify_close(stream):
        send(first)(stream)
        assert stream.recv(1) == b""

    with peer(verify_close, send(fixed())) as port:
        session = connect(port)
        if rejected:
            with pytest.raises(TransportError) as error:
                session.execute(ACTION, timeout=2)
            assert error.value.code is ErrorCode.API_ERROR
        else:
            assert session.execute(ACTION, timeout=2).source == ""
        assert session.state is SessionState.READY
        assert session.execute(replace(ACTION, action_id="different"), timeout=2).source == "{}"
        session.close()


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    root = tmp_path_factory.mktemp("synthetic-http-certs")
    now = datetime.now(UTC)
    authority_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic CA")])

    def certificate(subject, key, *, expires=1):
        return (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=2))
            .not_valid_after(now + timedelta(days=expires))
        )

    authority = (
        certificate(name, authority_key)
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=0),
            critical=True,
        )
        .sign(authority_key, hashes.SHA256())
    )
    ca_file = root / "test-ca.pem"
    ca_file.write_bytes(authority.public_bytes(serialization.Encoding.PEM))

    def server(kind):
        key = ec.generate_private_key(ec.SECP256R1())
        common_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        builder = certificate(common_name, key, expires=-1 if kind == "expired" else 1)
        if kind != "cn_only":
            builder = builder.add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName("localhost"), x509.IPAddress(ip_address("127.0.0.1"))]
                ),
                critical=False,
            )
        policy = x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH])
        leaf = builder.add_extension(policy, critical=False).sign(authority_key, hashes.SHA256())
        pem = root / f"{kind}.pem"
        pem.write_bytes(
            leaf.public_bytes(serialization.Encoding.PEM)
            + key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.set_alpn_protocols(["http/1.1"])
        context.load_cert_chain(pem)
        return context

    return str(ca_file), {kind: server(kind) for kind in ("valid", "expired", "cn_only")}


def _loopback_resolver(host, port, *args):
    return socket.getaddrinfo("127.0.0.1", port, *args)


def _apic_chunked(body, *, fields=b""):
    return (
        _CHUNKED.removesuffix(b"\r\n")
        + fields
        + b"\r\n"
        + b"%x\r\n%s\r\n0\r\nX-Synthetic: complete\r\n\r\n" % (len(body), body)
    )


def _expect_apic_request(stream, line, *, token=None, login=False):
    head, _, body = read_request(stream).partition(b"\r\n\r\n")
    first, *fields = head.split(b"\r\n")
    assert first == line + b" HTTP/1.1"
    cookies = [
        field.partition(b":")[2].strip() for field in fields if field.lower().startswith(b"cookie:")
    ]
    assert cookies == ([] if token is None else [b"APIC-cookie=" + token.encode()])
    assert not any(field.lower().startswith(b"authorization:") for field in fields)
    if first.startswith(b"POST "):
        expected = {"name": APIC_USER}
        if login:
            expected["pwd"] = APIC_PASSWORD
        assert json.loads(body) == {"aaaUser": {"attributes": expected}}
        assert b"Accept: application/json" in fields and b"Content-Type: application/json" in fields
    else:
        assert not body


def _open_apic(
    port, ca_file=None, *, verify=True, host="localhost", options=OPTIONS, connector=None
):
    endpoint = HTTPEndpoint(host=host, port=port, ca_file=ca_file, verify_tls=verify)
    if connector is None:
        connector = HTTPConnector(_resolver=_loopback_resolver)
    return connector.open(target=apic_target(endpoint), selector="apic_cookie", options=options)


@pytest.mark.parametrize("verified", (True, False))
@pytest.mark.parametrize("chunked", (False, True))
def test_actual_apic_https_login_two_actions_and_logout(certificates, verified, chunked, caplog):
    caplog.set_level(logging.DEBUG)
    ca_file, contexts = certificates
    conflicting = b"Set-Cookie: APIC-cookie=ignored\r\nSet-Cookie: other=unused\r\n"
    login = _apic_chunked(apic_login(), fields=conflicting) if chunked else fixed(apic_login())
    logout = _apic_chunked(APIC_LOGOUT) if chunked else fixed(APIC_LOGOUT)

    def exchange(stream):
        _expect_apic_request(stream, b"POST /api/aaaLogin.json", login=True)
        stream.sendall(login)
        _expect_apic_request(stream, b"GET /status", token=APIC_TOKEN)
        stream.sendall(
            fixed(b'{"name":"first"}', fields=b"Content-Type: application/json\r\n" + conflicting)
        )
        _expect_apic_request(stream, b"GET /next", token=APIC_TOKEN)
        stream.sendall(fixed(b'{"name":"second"}'))
        _expect_apic_request(stream, b"POST /api/aaaLogout.json", token=APIC_TOKEN)
        stream.sendall(logout)
        assert stream.recv(1) == b""

    with peer(exchange, tls=contexts["valid"]) as port:
        session = _open_apic(
            port,
            ca_file if verified else None,
            verify=verified,
            host="localhost" if verified else "wrong.example.invalid",
        )
        assert session.state is SessionState.OPEN
        session.setup(())
        try:
            next_action = replace(
                ACTION, action_id="next", request=HTTPRequestDefinition(path="/next")
            )
            assert session.execute(ACTION, timeout=2).source == '{"name":"first"}'
            assert session.execute(next_action, timeout=2).source == '{"name":"second"}'
        finally:
            session.close()
        session.close()
        assert session.state is SessionState.CLOSED
    assert not any(marker in caplog.text for marker in (APIC_TOKEN, APIC_PASSWORD, APIC_USER))


@pytest.mark.parametrize("trust", ("unknown_ca", "wrong_name"))
def test_actual_apic_verified_tls_failure_cannot_send_credentials(certificates, trust):
    ca_file, contexts = certificates

    def unexpected(_stream):
        pytest.fail("No verified APIC handshake should complete")

    with peer(unexpected, tls=contexts["valid"], accept_abort=True) as port:
        with pytest.raises(TransportError) as error:
            _open_apic(
                port,
                ca_file if trust == "wrong_name" else None,
                host="wrong.example.invalid" if trust == "wrong_name" else "localhost",
            )
        assert (error.value.code, error.value.stage) == (
            ErrorCode.CONNECTION_ERROR,
            ErrorStage.CONNECTION,
        )
        assert error.value.__context__ is None


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (b"HTTP/1.1 401 Unauthorized\r\n\r\n", ErrorCode.AUTHENTICATION_ERROR),
        (b"HTTP/1.1 403 Forbidden\r\n\r\n", ErrorCode.API_ERROR),
        (
            fixed(b'{"imdata":[{"error":{"attributes":{"text":"synthetic-aaa-marker"}}}]}'),
            ErrorCode.API_ERROR,
        ),
        (fixed(apic_login("invalid token")), ErrorCode.API_ERROR),
        (
            fixed(
                b'{"imdata":[]}',
                fields=b"Content-Type: application/json\r\nSet-Cookie: APIC-cookie=header-only\r\n",
            ),
            ErrorCode.API_ERROR,
        ),
        (fixed(apic_login(), fields=b"Content-Type: text/plain\r\n"), ErrorCode.API_ERROR),
        (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n", ErrorCode.API_ERROR),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 262145\r\nContent-Type: application/json\r\n\r\n",
            ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        ),
    ],
)
def test_actual_apic_login_rejection_closes_socket_without_logout(
    certificates, response, code, caplog
):
    ca_file, contexts = certificates
    caplog.set_level(logging.DEBUG)

    def reject(stream):
        _expect_apic_request(stream, b"POST /api/aaaLogin.json", login=True)
        stream.sendall(response)
        assert stream.recv(1) == b""

    with peer(reject, tls=contexts["valid"]) as port:
        with pytest.raises(TransportError) as error:
            _open_apic(port, ca_file)
        assert (error.value.code, error.value.stage) == (code, ErrorStage.CONNECTION)
    surface = caplog.text + "".join(format_exception(error.value))
    assert not any(
        marker in surface
        for marker in (APIC_PASSWORD, APIC_TOKEN, "synthetic-aaa-marker", "header-only")
    )


@pytest.mark.parametrize("phase", ("login", "logout"))
def test_actual_apic_aaa_deadline_spans_incomplete_response_and_local_closure(certificates, phase):
    ca_file, contexts = certificates

    def stall(stream):
        _expect_apic_request(stream, b"POST /api/aaaLogin.json", login=True)
        if phase == "logout":
            stream.sendall(fixed(apic_login()))
            _expect_apic_request(stream, b"POST /api/aaaLogout.json", token=APIC_TOKEN)
        stream.sendall(_CHUNKED + b"1\r\n{\r\n0\r\nX-Synthetic: incomplete")
        assert stream.recv(1) == b""

    with peer(stall, tls=contexts["valid"]) as port:
        options = replace(OPTIONS, session_operation_timeout=0.6)
        if phase == "logout":
            session = _open_apic(port, ca_file, options=options)
            with pytest.raises(TransportError) as error:
                session.close()
            session.close()
            assert session.state is SessionState.CLOSED
            assert (error.value.code, error.value.stage) == (
                ErrorCode.CLEANUP_ERROR,
                ErrorStage.CLEANUP,
            )
        else:
            with pytest.raises(TransportError) as error:
                _open_apic(port, ca_file, options=options)
            assert (error.value.code, error.value.stage) == (
                ErrorCode.OPERATION_TIMEOUT,
                ErrorStage.CONNECTION,
            )


@pytest.mark.parametrize("first_status", (200, 401, 403))
def test_actual_apic_action_rejection_and_clean_reconnection_without_replay(
    certificates, first_status
):
    ca_file, contexts = certificates

    def first(stream):
        _expect_apic_request(stream, b"POST /api/aaaLogin.json", login=True)
        stream.sendall(fixed(apic_login()))
        _expect_apic_request(stream, b"GET /status", token=APIC_TOKEN)
        if first_status == 200:
            stream.sendall(fixed(fields=b"Content-Type: application/json\r\nConnection: close\r\n"))
        else:
            stream.sendall(b"HTTP/1.1 %d Rejected\r\nContent-Length: 0\r\n\r\n" % first_status)
        assert stream.recv(1) == b""

    def second(stream):
        _expect_apic_request(stream, b"GET /next", token=APIC_TOKEN)
        stream.sendall(fixed())
        _expect_apic_request(stream, b"POST /api/aaaLogout.json", token=APIC_TOKEN)
        stream.sendall(fixed(APIC_LOGOUT))
        assert stream.recv(1) == b""

    handlers = (first,) if first_status == 401 else (first, second)
    with peer(*handlers, tls=contexts["valid"]) as port:
        session = _open_apic(port, ca_file)
        session.setup(())
        try:
            if first_status == 200:
                assert session.execute(ACTION, timeout=2).source == "{}"
            else:
                with pytest.raises(TransportError) as error:
                    session.execute(ACTION, timeout=2)
                expected = (
                    ErrorCode.AUTHENTICATION_ERROR if first_status == 401 else ErrorCode.API_ERROR
                )
                assert (error.value.code, error.value.stage) == (expected, ErrorStage.ACTION)
            if first_status == 401:
                assert session.state is SessionState.TAINTED
            else:
                assert session.state is SessionState.READY
                next_action = replace(
                    ACTION, action_id="next", request=HTTPRequestDefinition(path="/next")
                )
                assert session.execute(next_action, timeout=2).source == "{}"
        finally:
            session.close()


@pytest.mark.parametrize("operation", ("action", "logout"))
def test_actual_apic_stale_connection_is_not_replayed_and_logout_does_not_reconnect(
    certificates, operation
):
    ca_file, contexts = certificates

    def close_unannounced(stream):
        _expect_apic_request(stream, b"POST /api/aaaLogin.json", login=True)
        stream.sendall(fixed(apic_login()))

    with peer(close_unannounced, tls=contexts["valid"]) as port:
        session = _open_apic(port, ca_file)
    session.setup(())
    if operation == "logout":
        with pytest.raises(TransportError) as error:
            session.close()
        assert error.value.code is ErrorCode.CLEANUP_ERROR
        session.close()
        assert session.state is SessionState.CLOSED
        return
    try:
        with pytest.raises(TransportError) as error:
            session.execute(ACTION, timeout=2)
        assert error.value.code is ErrorCode.CONNECTION_ERROR
        assert session.state is SessionState.TAINTED
    finally:
        session.close()


@pytest.mark.parametrize("failed_logout", (b'{"imdata":[{"error":{}}]}', b""))
def test_actual_apic_sessions_use_independent_tokens_even_when_logout_is_rejected(
    certificates, failed_logout
):
    ca_file, contexts = certificates

    def handler(token, response):
        def exchange(stream):
            _expect_apic_request(stream, b"POST /api/aaaLogin.json", login=True)
            stream.sendall(fixed(apic_login(token)))
            _expect_apic_request(stream, b"POST /api/aaaLogout.json", token=token)
            stream.sendall(fixed(response))
            assert stream.recv(1) == b""

        return exchange

    with peer(
        handler("first", failed_logout), handler("second", APIC_LOGOUT), tls=contexts["valid"]
    ) as port:
        connector = HTTPConnector(_resolver=_loopback_resolver)
        first = _open_apic(port, ca_file, connector=connector)
        with pytest.raises(TransportError) as error:
            first.close()
        assert error.value.code is ErrorCode.CLEANUP_ERROR and first.state is SessionState.CLOSED
        second = _open_apic(port, ca_file, connector=connector)
        second.close()
        assert second.state is SessionState.CLOSED


@pytest.mark.parametrize("verified", (True, False))
def test_actual_apic_https_runtime_and_insecure_diagnostic(certificates, tmp_path, verified):
    ca_file, contexts = certificates
    profile = build_profile(tmp_path, apic=True)

    def exchange(stream):
        _expect_apic_request(stream, b"POST /api/aaaLogin.json", login=True)
        stream.sendall(fixed(apic_login()))
        _expect_apic_request(stream, b"GET /status", token=APIC_TOKEN)
        stream.sendall(fixed(b'{"name":"MATCH"}'))
        _expect_apic_request(stream, b"GET /detail", token=APIC_TOKEN)
        stream.sendall(fixed(b'{"name":"detail"}'))
        _expect_apic_request(stream, b"POST /api/aaaLogout.json", token=APIC_TOKEN)
        stream.sendall(fixed(APIC_LOGOUT))
        assert stream.recv(1) == b""

    with peer(exchange, tls=contexts["valid"]) as port:
        endpoint = HTTPEndpoint(
            host="localhost" if verified else "wrong.example.invalid",
            port=port,
            ca_file=ca_file if verified else None,
            verify_tls=verified,
        )
        runtime, composition = compose_runtime(profile, HTTPConnector(_resolver=_loopback_resolver))
        assert not composition.profiles.issues
        result = runtime.collect(apic_request(apic_target(endpoint)))
        assert result.status is CollectionStatus.SUCCESS
        assert set(result.artifacts) == {"status", "detail"}
        assert [feature.data for feature in result.features.values()] == [
            {"name": "MATCH"},
            {"name": "detail"},
        ]
        assert [diagnostic.code for diagnostic in result.diagnostics] == (
            [] if verified else [DiagnosticCode.INSECURE_TRANSPORT]
        )


def test_verified_https_chunked_trailers_allow_the_next_action_on_the_same_socket(
    certificates,
) -> None:
    ca_file, contexts = certificates
    requests: list[bytes] = []
    chunks = (b'{"name":', b'"chunked"}')
    chunked_response = (
        _CHUNKED.removesuffix(b"\r\n")
        + b"Set-Cookie: synthetic=unused; Path=/\r\n\r\n"
        + b"".join(b"%x\r\n%s\r\n" % (len(chunk), chunk) for chunk in chunks)
        + b"0\r\nX-Synthetic: complete\r\n\r\n"
    )

    def exchange(stream: ssl.SSLSocket) -> None:
        requests.append(read_request(stream))
        stream.sendall(chunked_response)
        requests.append(read_request(stream))
        stream.sendall(fixed(b'{"name":"next"}'))
        assert stream.recv(1) == b""

    with peer(exchange, tls=contexts["valid"]) as port:
        endpoint = HTTPEndpoint(host="localhost", port=port, ca_file=ca_file, verify_tls=True)
        session = connect(port, endpoint=endpoint, _resolver=_loopback_resolver)
        next_action = replace(ACTION, action_id="next", request=HTTPRequestDefinition(path="/next"))
        try:
            first = session.execute(ACTION, timeout=2)
            second = session.execute(next_action, timeout=2)
            assert first.source == '{"name":"chunked"}'
            assert second.source == '{"name":"next"}'
            assert session.state is SessionState.READY
        finally:
            session.close()
        assert session.state is SessionState.CLOSED

    expected = (b"GET /status HTTP/1.1", b"GET /next HTTP/1.1")
    for request, request_line in zip(requests, expected, strict=True):
        first_line, *fields = request.split(b"\r\n")
        assert first_line == request_line
        names = {field.partition(b":")[0].lower() for field in fields}
        assert names.isdisjoint({b"authorization", b"cookie"})


@pytest.mark.parametrize(
    ("kind", "host", "trust", "works"),
    [
        ("valid", "localhost", "custom", True),
        ("valid", "127.0.0.1", "custom", True),
        ("valid", "wrong.example.invalid", "custom", False),
        ("valid", "localhost", "default", False),
        ("expired", "localhost", "custom", False),
        ("cn_only", "localhost", "custom", False),
        ("expired", "wrong.example.invalid", "off", True),
    ],
)
def test_actual_tls_trust_and_environment(
    kind, host, trust, works, certificates, tmp_path, monkeypatch
):
    ca_file, contexts = certificates
    keylog = tmp_path / "implicit-keylog.txt"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog))
    monkeypatch.setenv("SSL_CERT_FILE", ca_file)
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    with peer(send(fixed()), tls=contexts[kind], accept_abort=not works) as port:
        session = connect(
            port,
            endpoint=HTTPEndpoint(
                host=host,
                port=port,
                ca_file=ca_file if trust == "custom" else None,
                verify_tls=trust != "off",
            ),
            _resolver=_loopback_resolver,
        )
        if works:
            assert session.execute(ACTION, timeout=2).source == "{}"
        else:
            with pytest.raises(TransportError) as error:
                session.execute(ACTION, timeout=2)
            assert (error.value.code, error.value.stage) == (
                ErrorCode.CONNECTION_ERROR,
                ErrorStage.ACTION,
            )
            assert session.state is SessionState.TAINTED
        session.close()
    assert not keylog.exists()


@pytest.mark.parametrize("content", (b"", b"not a certificate", None))
def test_invalid_custom_ca_is_rejected_at_logical_open(tmp_path, content):
    path = tmp_path / "synthetic-ca.pem"
    if content is not None:
        path.write_bytes(content)
    connector = HTTPConnector(_resolver=lambda *_: pytest.fail("No network on open"))
    with pytest.raises(TransportError) as error:
        connector.open(
            target=ConnectionTarget(
                endpoint=HTTPEndpoint(host="localhost", ca_file=str(path)), authentication=NoAuth()
            ),
            selector="none",
            options=OPTIONS,
        )
    assert (error.value.code, error.value.stage) == (
        ErrorCode.TARGET_INVALID,
        ErrorStage.CONNECTION,
    )
    assert error.value.__context__ is None


def test_actual_tls_handshake_uses_remaining_connection_budget():
    stopped = Event()

    def stall(stream):
        assert stream.recv(1024)
        assert stopped.wait(3)

    with peer(stall) as port:
        session = connect(
            port,
            endpoint=HTTPEndpoint(
                host="127.0.0.1",
                port=port,
                verify_tls=False,
            ),
            options=replace(OPTIONS, connect_timeout=0.25),
        )
        try:
            with pytest.raises(TransportError) as error:
                session.execute(ACTION, timeout=2)
            assert error.value.code is ErrorCode.CONNECTION_TIMEOUT
            assert session.state is SessionState.TAINTED
        finally:
            session.close()
            stopped.set()


def test_actual_tls_authentication_isolation_reuse_and_stale_connection(certificates, caplog):
    caplog.set_level(logging.DEBUG)
    ca_file, contexts = certificates
    requests = []

    def first_connection(stream):
        for _ in range(2):
            requests.append(read_request(stream))
            stream.sendall(
                fixed(fields=b"Content-Type: application/json\r\nSet-Cookie: cookie_sentinel\r\n")
            )
        # Deliberate clean TCP closure without an announced HTTP Connection: close.

    def second_connection(stream):
        requests.append(read_request(stream))
        stream.sendall(fixed())
        assert stream.recv(1) == b""

    with peer(first_connection, second_connection, tls=contexts["valid"]) as port:
        connector = HTTPConnector(_resolver=_loopback_resolver)
        endpoint = HTTPEndpoint(host="localhost", port=port, ca_file=ca_file)
        basic = connector.open(
            target=ConnectionTarget(
                endpoint=endpoint,
                authentication=UsernamePasswordAuth(
                    username="user",
                    password=SecretValue("pass:word"),
                ),
            ),
            selector="basic",
            options=OPTIONS,
        )
        bearer = connector.open(
            target=ConnectionTarget(
                endpoint=endpoint,
                authentication=BearerTokenAuth(token=SecretValue("token_sentinel")),
            ),
            selector="bearer",
            options=OPTIONS,
        )
        basic.setup(())
        bearer.setup(())
        for index in range(2):
            assert (
                basic.execute(replace(ACTION, action_id=f"read_{index}"), timeout=2).source == "{}"
            )
        with pytest.raises(TransportError) as error:
            basic.execute(ACTION, timeout=2)
        assert (
            error.value.code is ErrorCode.CONNECTION_ERROR and basic.state is SessionState.TAINTED
        )
        assert bearer.execute(ACTION, timeout=2).source == "{}"
        basic.close()
        bearer.close()
    assert len(requests) == 3
    assert all(b"Authorization: Basic dXNlcjpwYXNzOndvcmQ=\r\n" in item for item in requests[:2])
    assert b"Authorization: Bearer token_sentinel\r\n" in requests[2]
    assert all(b"Cookie:" not in item for item in requests)
    display = caplog.text + repr(basic) + repr(bearer) + "".join(format_exception(error.value))
    assert all(
        secret not in display for secret in ("cookie_sentinel", "token_sentinel", "pass:word")
    )
