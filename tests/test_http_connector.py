"""Offline qualification with real h11 events and deterministic socket operations."""

import json
import logging
import socket
from collections import deque
from dataclasses import dataclass, field, replace
from traceback import format_exception

import pytest

from nipstack_core import (
    ConnectionTarget,
    ErrorCode,
    ErrorStage,
    HTTPEndpoint,
    NoAuth,
    SecretValue,
    UsernamePasswordAuth,
)
from nipstack_core.connectors._contracts import SessionState
from nipstack_core.connectors._failures import TransportError
from nipstack_core.connectors._timeouts import (
    SessionOptions,
    TimeoutPolicyError,
    resolve_action_timeout,
    resolve_session_options,
)
from nipstack_core.connectors.http import _connector
from nipstack_core.connectors.http._auth import _STRATEGIES
from nipstack_core.connectors.http._connector import HTTP_LIMITS, HTTPConnector
from nipstack_core.profiles.actions import (
    ArtifactDefinition,
    HTTPActionDefinition,
    HTTPRequestDefinition,
)
from nipstack_core.profiles.profile import ConnectionDefinition

OPTIONS = SessionOptions(
    connect_timeout=4,
    session_operation_timeout=6,
    exceptional_cleanup_timeout=3,
    max_source_bytes=HTTP_LIMITS.max_source_bytes,
)
ACTION = HTTPActionDefinition(
    action_id="status",
    request=HTTPRequestDefinition(path="/status"),
    artifact=ArtifactDefinition(kind="api_response"),
)
APIC_USER = 'apic:example\\opérator"'
APIC_PASSWORD = ' synthetic-password:\t"é\\ '
APIC_TOKEN = "synthetic.token_+/-~=="
APIC_LOGOUT = b'{"imdata":[]}'


def fixed(body: bytes = b"{}", *, fields: bytes = b"Content-Type: application/json\r\n") -> bytes:
    return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n" % len(body) + fields + b"\r\n" + body


@dataclass
class Clock:
    now: float = 0

    def __call__(self) -> float:
        return self.now


@dataclass
class ScriptedPeer:
    blocks: deque[bytes | BaseException]
    clock: Clock
    close_fault: BaseException | None = None
    connect_fault: BaseException | None = None
    connect_cost: float = 0
    read_cost: float = 0
    close_cost: float = 0
    read_sizes: list[int] = field(default_factory=list)
    writes: list[bytes] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)
    connects: list[tuple] = field(default_factory=list)
    closes: int = 0

    def settimeout(self, seconds: float) -> None:
        assert seconds > 0
        self.timeouts.append(seconds)

    def connect(self, address: tuple) -> None:
        self.connects.append(address)
        self.clock.now += self.connect_cost
        if self.connect_fault is not None:
            raise self.connect_fault

    def do_handshake(self) -> None:
        return

    def selected_alpn_protocol(self) -> str:
        return "http/1.1"

    def sendall(self, data: bytes) -> None:
        self.writes.append(data)

    def recv(self, size: int) -> bytes:
        self.read_sizes.append(size)
        self.clock.now += self.read_cost
        if not self.blocks:
            return b""
        block = self.blocks.popleft()
        if isinstance(block, BaseException):
            raise block
        if len(block) > size:
            self.blocks.appendleft(block[size:])
        return block[:size]

    def close(self) -> None:
        self.closes += 1
        self.clock.now += self.close_cost
        if self.close_fault is not None:
            raise self.close_fault


@pytest.fixture
def scripted_tls(monkeypatch) -> None:
    class ScriptedContext:
        def wrap_socket(self, stream, *, server_hostname, do_handshake_on_connect):
            assert server_hostname and not do_handshake_on_connect
            return stream

    monkeypatch.setattr(_connector, "_tls_context", lambda _endpoint: ScriptedContext())


def apic_target(endpoint: HTTPEndpoint | None = None) -> ConnectionTarget:
    return ConnectionTarget(
        endpoint=endpoint or HTTPEndpoint(host="example.invalid"),
        authentication=UsernamePasswordAuth(
            username=APIC_USER, password=SecretValue(APIC_PASSWORD)
        ),
    )


def apic_login(token: object = APIC_TOKEN) -> bytes:
    return json.dumps({"imdata": [{"aaaLogin": {"attributes": {"token": token}}}]}).encode()


def scripted(
    *peers: ScriptedPeer,
    clock: Clock,
) -> tuple[HTTPConnector, list[tuple[str, int]], list[ScriptedPeer]]:
    lookups = []
    opened = []
    remaining = iter(peers)

    def resolve(host: str, port: int, *_: int) -> list[tuple]:
        lookups.append((host, port))
        if ":" in host:
            return [
                (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (host, port, 0, 0))
            ]
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (host, port))]

    def allocate(*_: int) -> ScriptedPeer:
        peer = next(remaining)
        opened.append(peer)
        return peer

    return HTTPConnector(_clock=clock, _resolver=resolve, _socket_factory=allocate), lookups, opened


def target(host: str = "example.invalid", *, port: int | None = None) -> ConnectionTarget:
    return ConnectionTarget(
        endpoint=HTTPEndpoint(host=host, port=port, scheme="http"),
        authentication=NoAuth(),
    )


def ready(connector: HTTPConnector, *, options: SessionOptions = OPTIONS):
    session = connector.open(target=target(), selector="none", options=options)
    session.setup(())
    return session


def test_capabilities_and_time_resolution() -> None:
    connector = HTTPConnector()
    assert connector.provider.provider_id == "http"
    assert connector.provider.default_strategy is None
    assert {key: item.auth_kind for key, item in connector.provider.strategies.items()} == {
        "none": "no_auth",
        "basic": "username_password",
        "bearer": "bearer_token",
        "apic_cookie": "username_password",
    }
    for strategy in connector.provider.strategies.values():
        assert strategy.source_text
        assert dict(strategy.request_forms) == dict.fromkeys(
            ("get", "post_without_body", "post_with_json_body"),
            {"query", "accept", "content_type"},
        )
    with pytest.raises(TypeError):
        _STRATEGIES["other"] = _STRATEGIES["none"]
    connection = ConnectionDefinition(
        connector="http",
        authentication="none",
        connect_timeout=3,
        operation_timeout=9,
    )
    action = replace(ACTION, operation_timeout=120)
    runtime_target = replace(target(), connect_timeout=30, operation_timeout=11)
    args = dict(
        target=runtime_target,
        connection=connection,
        defaults=connector.timeouts,
        limits=HTTP_LIMITS,
    )
    options = resolve_session_options(**args)
    assert (options.connect_timeout, options.session_operation_timeout) == (30, 11)
    assert resolve_action_timeout(action, **args) == 120
    with pytest.raises(TimeoutPolicyError) as error:
        resolve_action_timeout(replace(action, operation_timeout=120.01), **args)
    assert (error.value.kind, error.value.source) == ("OPERATION", "ACTION")
    with pytest.raises(TimeoutPolicyError):
        resolve_session_options(
            **(args | {"target": replace(runtime_target, connect_timeout=30.01)})
        )
    defaults = resolve_session_options(
        **(args | {"target": target(), "connection": ConnectionDefinition(connector="http")}),
    )
    assert (defaults.connect_timeout, defaults.session_operation_timeout) == (10, 30)


@pytest.mark.parametrize(
    ("host", "port", "host_field"),
    [
        ("127.0.0.1", None, b"127.0.0.1"),
        ("::1", 8080, b"[::1]:8080"),
        ("API.Example.invalid.", 80, b"API.Example.invalid."),
    ],
)
@pytest.mark.parametrize(
    ("method", "body", "wire_body"),
    [
        ("GET", None, b""),
        ("POST", None, b""),
        ("POST", {}, b"{}"),
        ("POST", [], b"[]"),
        ("POST", {"nested": [{"value": "é"}]}, b'{"nested":[{"value":"\xc3\xa9"}]}'),
    ],
)
def test_request_origin_query_and_body(host, port, host_field, method, body, wire_body) -> None:
    clock = Clock()
    peer = ScriptedPeer(deque([fixed(b" {\n}\n")]), clock)
    connector, lookups, opened = scripted(peer, clock=clock)
    session = connector.open(target=target(host, port=port), selector="none", options=OPTIONS)
    assert session.state is SessionState.OPEN
    session.setup(())
    assert session.state is SessionState.READY and not lookups and not opened
    definition = HTTPRequestDefinition(
        method=method,
        path="/objects/%5btest%5D",
        query=[("field", "a +%"), ("field", ""), ("é", "/?")],
        headers={"aCcEpT": "vendor/type"},
        body=body,
    )
    assert session.execute(replace(ACTION, request=definition), timeout=6).source == " {\n}\n"
    assert lookups == [(host, port or 80)]
    assert len(opened) == 1
    head, _, content = b"".join(peer.writes).partition(b"\r\n\r\n")
    assert head.split(b"\r\n")[0] == (
        method.encode() + b" /objects/%5btest%5D?field=a%20%2B%25&field=&%C3%A9=%2F%3F HTTP/1.1"
    )
    assert b"Host: " + host_field in head
    assert b"Accept-Encoding: identity" in head and b"aCcEpT: vendor/type" in head
    assert (b"Content-Type: application/json" in head) is (body is not None)
    assert (b"Content-Length: " in head) is (method == "POST")
    assert content == wire_body
    session.close()
    session.close()
    assert peer.closes == 1 and session.state is SessionState.CLOSED


@pytest.mark.parametrize(
    ("selector", "credential"),
    [
        ("", NoAuth()),
        ("apic_cookie", NoAuth()),
        ("ndo_token", NoAuth()),
        ("basic", NoAuth()),
        ("bearer", NoAuth()),
        ("basic", UsernamePasswordAuth(username="x:y", password=SecretValue("hidden"))),
        ("basic", UsernamePasswordAuth(username="user", password=SecretValue("é"))),
        ("basic", UsernamePasswordAuth(username="user", password=SecretValue("x\ty"))),
    ],
)
def test_unsupported_or_incompatible_auth_fails_before_network(selector, credential) -> None:
    connector, lookups, opened = scripted(clock=Clock())
    with pytest.raises(TransportError) as error:
        connector.open(
            target=ConnectionTarget(
                endpoint=HTTPEndpoint(host="example.invalid"),
                authentication=credential,
            ),
            selector=selector,
            options=OPTIONS,
        )
    assert (error.value.code, error.value.stage) == (
        ErrorCode.TARGET_INVALID,
        ErrorStage.CONNECTION,
    )
    assert not lookups and not opened and "hidden" not in repr(error.value)


_scripted_apic = pytest.mark.usefixtures("scripted_tls")


@_scripted_apic
@pytest.mark.parametrize("token", ("a", APIC_TOKEN, "a" * 4096))
def test_apic_login_binds_exact_cookie_and_logout_clears_session(token, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    clock = Clock()
    peer = ScriptedPeer(deque([fixed(apic_login(token)), fixed(), fixed(APIC_LOGOUT)]), clock)
    connector, lookups, opened = scripted(peer, clock=clock)
    session = connector.open(target=apic_target(), selector="apic_cookie", options=OPTIONS)
    assert session.state is SessionState.OPEN
    assert len(opened) == 1 and lookups == [("example.invalid", 443)]
    assert len(peer.writes) == 2
    assert APIC_TOKEN not in repr(session._auth) and APIC_USER not in repr(session._auth)
    assert not hasattr(session._auth, "password")
    session.setup(())
    assert len(peer.writes) == 2
    assert session.execute(ACTION, timeout=2).source == "{}"
    session.close()
    session.close()
    login, login_body, action, logout, logout_body = peer.writes
    assert login.startswith(b"POST /api/aaaLogin.json HTTP/1.1\r\n")
    assert b"Cookie:" not in login and b"Authorization:" not in b"".join(peer.writes)
    assert (
        b"Accept: application/json\r\n" in login and b"Content-Type: application/json\r\n" in login
    )
    assert json.loads(login_body) == {
        "aaaUser": {"attributes": {"name": APIC_USER, "pwd": APIC_PASSWORD}}
    }
    assert "é".encode() in login_body and b"\\u00e9" not in login_body
    assert logout.startswith(b"POST /api/aaaLogout.json HTTP/1.1\r\n")
    assert json.loads(logout_body) == {"aaaUser": {"attributes": {"name": APIC_USER}}}
    assert all(
        request.split(b"\r\n").count(b"Cookie: APIC-cookie=" + token.encode()) == 1
        for request in (action, logout)
    )
    assert session.state is SessionState.CLOSED and peer.closes == 1
    assert session._auth is None and session._context is None
    assert not any(marker in caplog.text for marker in (APIC_PASSWORD, APIC_TOKEN, APIC_USER))


def test_apic_rejects_unencodable_credentials_and_plaintext_before_io() -> None:
    connector, lookups, opened = scripted(clock=Clock())
    for runtime_target in (
        target(),
        replace(
            apic_target(),
            authentication=UsernamePasswordAuth(
                username="synthetic", password=SecretValue("\ud800")
            ),
        ),
    ):
        with pytest.raises(TransportError) as error:
            connector.open(target=runtime_target, selector="apic_cookie", options=OPTIONS)
        assert (error.value.code, error.value.stage) == (
            ErrorCode.TARGET_INVALID,
            ErrorStage.CONNECTION,
        )
        assert error.value.__context__ is None
    assert not lookups and not opened


def _nested(levels: int) -> bytes:
    return (
        apic_login()[:-1]
        + b',"metadata":'
        + b"[" * (levels - 1)
        + b"0"
        + b"]" * (levels - 1)
        + b"}"
    )


@_scripted_apic
@pytest.mark.parametrize(
    "body",
    [
        *(
            apic_login(token)
            for token in (
                "",
                "a" * 4097,
                None,
                1,
                "x===",
                "x=y",
                "x;y",
                "x,y",
                'x"y',
                "x y",
                " x",
                "x\n",
                "x\x00",
                "x\\y",
                "é",
            )
        ),
        b'{"imdata":[{"aaaLogin":{"attributes":{}}}]}',
        b'{"imdata":[{"aaaLogin":{"attributes":{"token":"a","token":"b"}}}]}',
        b'{"imdata":[],"imdata":[{"aaaLogin":{"attributes":{"token":"a"}}}]}',
        b'{"imdata":[{"aaaLogin":{"attributes":{"token":"a"}},"other":{}}]}',
        b'{"imdata":[{"aaaLogin":{"attributes":{"token":"a"},"children":[{"error":{}}]}}]}',
        b'{"imdata":[{"error":{"attributes":{"text":"synthetic-body-marker"}}}]}',
        b'{"imdata":[{"aaaLogin":{"attributes":{"token":"a"}}},{}]}',
        b'{"imdata":{"aaaLogin":{"attributes":{"token":"a"}}}}',
        b'{"imdata":[{"aaaLogin":{"attributes":[]}}]}',
        b'{"imdata":[{"aaaLogin":null}]}',
        b"[]",
        b"",
        b"{",
        b"\xff",
        *(
            apic_login()[:-1] + b',"unused":' + value + b"}"
            for value in (
                b"NaN",
                b"Infinity",
                b"-Infinity",
                b"1e10000",
                b'{"x":1,"x":2}',
            )
        ),
        _nested(49),
        _nested(3000),
    ],
)
def test_apic_rejects_invalid_aaa_without_cookie_fallback(body, caplog) -> None:
    clock = Clock()
    fields = b"Content-Type: application/json\r\nSet-Cookie: APIC-cookie=fallback\r\n"
    peer = ScriptedPeer(deque([fixed(body, fields=fields)]), clock)
    connector, _, opened = scripted(peer, clock=clock)
    with pytest.raises(TransportError) as error:
        connector.open(target=apic_target(), selector="apic_cookie", options=OPTIONS)
    failure = error.value
    assert (failure.code, failure.stage) == (ErrorCode.API_ERROR, ErrorStage.CONNECTION)
    assert failure.__context__ is None and failure.__cause__ is None
    assert "synthetic-body-marker" not in "".join(format_exception(failure))
    assert not caplog.text
    assert len(opened) == peer.closes == 1 and len(peer.writes) == 2


@_scripted_apic
@pytest.mark.parametrize("limit", (192, 256 * 1024, 270 * 1024))
@pytest.mark.parametrize("extra", (0, 1))
def test_apic_aaa_byte_and_depth_boundaries(limit, extra) -> None:
    clock = Clock()
    source = _nested(48)
    body = source.ljust(min(limit, 256 * 1024) + extra)
    peer = ScriptedPeer(deque([fixed(body), fixed(APIC_LOGOUT)]), clock)
    connector, _, _ = scripted(peer, clock=clock)
    options = replace(OPTIONS, max_source_bytes=limit)
    if extra:
        with pytest.raises(TransportError) as error:
            connector.open(target=apic_target(), selector="apic_cookie", options=options)
        assert (error.value.code, error.value.stage) == (
            ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            ErrorStage.CONNECTION,
        )
        assert len(peer.writes) == 2
    else:
        session = connector.open(target=apic_target(), selector="apic_cookie", options=options)
        session.close()
        assert len(peer.writes) == 4
    assert peer.closes == 1


@_scripted_apic
@pytest.mark.parametrize(
    ("response", "code"),
    [
        (b"HTTP/1.1 401 Unauthorized\r\n\r\n", ErrorCode.AUTHENTICATION_ERROR),
        (b"HTTP/1.1 403 Forbidden\r\n\r\n", ErrorCode.API_ERROR),
        (b"HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\n\r\n", ErrorCode.API_ERROR),
        (b"HTTP/1.1 200 OK\r\n\r\n", ErrorCode.API_ERROR),
        (fixed(apic_login(), fields=b"Content-Type: text/plain\r\n"), ErrorCode.API_ERROR),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 999\r\nContent-Type: application/json\r\n\r\n{",
            ErrorCode.CONNECTION_ERROR,
        ),
        (ConnectionResetError("synthetic-native-marker"), ErrorCode.CONNECTION_ERROR),
        (TimeoutError("synthetic-native-marker"), ErrorCode.OPERATION_TIMEOUT),
        (
            fixed(fields=b"X-Test: " + b"x" * (64 * 1024) + b"\r\n"),
            ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        ),
    ],
)
def test_apic_login_mappings_preserve_primary_on_socket_cleanup_failure(response, code) -> None:
    clock = Clock()
    peer = ScriptedPeer(deque([response]), clock, close_fault=OSError("synthetic-native-marker"))
    connector, _, _ = scripted(peer, clock=clock)
    with pytest.raises(TransportError) as error:
        connector.open(target=apic_target(), selector="apic_cookie", options=OPTIONS)
    assert (error.value.code, error.value.stage) == (code, ErrorStage.CONNECTION)
    assert error.value.secondary_cleanup_failed
    assert error.value.__context__ is None and error.value.__cause__ is None
    assert "synthetic-native-marker" not in "".join(format_exception(error.value))
    assert peer.closes == 1 and len(peer.writes) == 2


@_scripted_apic
@pytest.mark.parametrize(
    ("duration", "code"),
    [
        (3, ErrorCode.OPERATION_TIMEOUT),
        (4, ErrorCode.OPERATION_TIMEOUT),
        (5, ErrorCode.CONNECTION_TIMEOUT),
    ],
)
def test_apic_login_connection_subbudget(duration, code) -> None:
    clock = Clock()
    peer = ScriptedPeer(deque(), clock, connect_cost=min(duration, OPTIONS.connect_timeout))
    connector, _, _ = scripted(peer, clock=clock)
    with pytest.raises(TransportError) as error:
        connector.open(
            target=apic_target(),
            selector="apic_cookie",
            options=replace(OPTIONS, session_operation_timeout=duration),
        )
    assert (error.value.code, error.value.stage) == (code, ErrorStage.CONNECTION)
    assert peer.closes == 1 and not peer.writes


@_scripted_apic
@pytest.mark.parametrize("phase", ("serialize", "read", "validate"))
def test_apic_never_publishes_late_login(phase, monkeypatch) -> None:
    clock = Clock()
    peer = ScriptedPeer(deque([fixed(apic_login())]), clock)
    connector, lookups, _ = scripted(peer, clock=clock)
    if phase != "read":
        name = "_request" if phase == "serialize" else "accept_login"
        original = getattr(_connector, name)

        def late(*args):
            result = original(*args)
            clock.now += OPTIONS.session_operation_timeout
            return result

        monkeypatch.setattr(_connector, name, late)
    else:
        peer.read_cost = OPTIONS.session_operation_timeout
    with pytest.raises(TransportError) as error:
        connector.open(target=apic_target(), selector="apic_cookie", options=OPTIONS)
    assert (error.value.code, error.value.stage) == (
        ErrorCode.OPERATION_TIMEOUT,
        ErrorStage.CONNECTION,
    )
    assert len(lookups) == peer.closes == (0 if phase == "serialize" else 1)


@_scripted_apic
@pytest.mark.parametrize("fail_close", (False, True))
def test_apic_open_nonreusable_login_consumes_connection_before_publication(fail_close) -> None:
    clock = Clock()
    peer = ScriptedPeer(
        deque(
            [fixed(apic_login(), fields=b"Content-Type: application/json\r\nConnection: close\r\n")]
        ),
        clock,
        close_fault=OSError("synthetic failure") if fail_close else None,
    )
    connector, _, _ = scripted(peer, clock=clock)
    if fail_close:
        with pytest.raises(TransportError) as error:
            connector.open(target=apic_target(), selector="apic_cookie", options=OPTIONS)
        assert (error.value.code, error.value.stage) == (
            ErrorCode.CONNECTION_ERROR,
            ErrorStage.CONNECTION,
        )
        assert not error.value.secondary_cleanup_failed
    else:
        session = connector.open(target=apic_target(), selector="apic_cookie", options=OPTIONS)
        session.close()
        assert session.state is SessionState.CLOSED
    assert peer.closes == 1 and len(peer.writes) == 2


@_scripted_apic
@pytest.mark.parametrize(
    ("response", "read_cost", "close_cost"),
    [
        (fixed(b""), 0, 0),
        (fixed(b'{"imdata":[{"error":{}}]}'), 0, 0),
        (fixed(b'{"imdata":[],"more":{"dup":1,"dup":2}}'), 0, 0),
        (fixed(APIC_LOGOUT.ljust(256 * 1024 + 1)), 0, 0),
        (fixed(APIC_LOGOUT), 2, 0),
        (fixed(APIC_LOGOUT), 1.5, 0.5),
    ],
)
def test_apic_logout_from_open_uses_one_budget_and_always_closes(response, read_cost, close_cost):
    clock = Clock()
    options = replace(OPTIONS, session_operation_timeout=2)
    peer = ScriptedPeer(deque([fixed(apic_login()), response]), clock, close_cost=close_cost)
    connector, _, _ = scripted(peer, clock=clock)
    session = connector.open(target=apic_target(), selector="apic_cookie", options=options)
    peer.read_cost = read_cost
    with pytest.raises(TransportError) as error:
        session.close()
    session.close()
    assert (error.value.code, error.value.stage) == (ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP)
    assert error.value.__context__ is None and not error.value.secondary_cleanup_failed
    assert session.state is SessionState.CLOSED and peer.closes == 1 and len(peer.writes) == 4
    assert session._auth is None and session._context is None


@_scripted_apic
@pytest.mark.parametrize(
    ("failure", "close_failure", "winner"),
    [
        (KeyboardInterrupt(), OSError(), KeyboardInterrupt),
        (MemoryError(), OSError(), MemoryError),
        (RuntimeError("unexpected"), MemoryError(), MemoryError),
        (RuntimeError("unexpected"), OSError(), ExceptionGroup),
        (KeyboardInterrupt(), SystemExit(), SystemExit),
    ],
)
def test_apic_logout_cleanup_keeps_unexpected_failure_precedence(failure, close_failure, winner):
    clock = Clock()
    peer = ScriptedPeer(deque([fixed(apic_login()), failure]), clock, close_fault=close_failure)
    connector, _, _ = scripted(peer, clock=clock)
    session = connector.open(target=apic_target(), selector="apic_cookie", options=OPTIONS)
    with pytest.raises(winner):
        session.close()
    session.close()
    assert session.state is SessionState.CLOSED and peer.closes == 1


@_scripted_apic
def test_apic_tainted_session_closes_reusable_socket_without_logout():
    clock = Clock()
    peer = ScriptedPeer(deque([fixed(apic_login())]), clock)
    connector, _, _ = scripted(peer, clock=clock)
    session = connector.open(target=apic_target(), selector="apic_cookie", options=OPTIONS)
    with pytest.raises(TransportError) as error:
        session.setup(("not applicable to HTTP",))
    assert (
        error.value.code is ErrorCode.SESSION_SETUP_ERROR and session.state is SessionState.TAINTED
    )
    session.close()
    assert session.state is SessionState.CLOSED and peer.closes == 1 and len(peer.writes) == 2


@pytest.mark.parametrize(
    ("operation", "expected"),
    [(3, "OPERATION_TIMEOUT"), (4, "OPERATION_TIMEOUT"), (5, "CONNECTION_TIMEOUT")],
)
def test_partial_tcp_open_cleanup_and_equal_timeout(operation, expected) -> None:
    clock = Clock()
    peer = ScriptedPeer(deque(), clock, connect_cost=min(4, operation))
    connector, lookups, opened = scripted(peer, clock=clock)
    session = ready(connector)
    with pytest.raises(TransportError) as error:
        session.execute(ACTION, timeout=operation)
    assert (error.value.code, error.value.stage) == (ErrorCode(expected), ErrorStage.ACTION)
    assert session.state is SessionState.TAINTED and len(lookups) == len(opened) == peer.closes == 1
    assert peer.timeouts == [min(4, operation)] and not peer.writes and not peer.read_sizes
    session.close()
    assert peer.closes == 1


def test_adaptive_receive_deadline_cannot_accept_late_body_or_replay() -> None:
    clock = Clock()
    peer = ScriptedPeer(deque([fixed(b"")[0:-2], b"\r\n"]), clock, read_cost=1.25)
    connector, _, opened = scripted(peer, clock=clock)
    session = ready(connector)
    with pytest.raises(TransportError) as error:
        session.execute(ACTION, timeout=2.5)
    assert error.value.code is ErrorCode.OPERATION_TIMEOUT
    assert peer.timeouts[-2:] == [2.5, 1.25]
    assert session.state is SessionState.TAINTED
    with pytest.raises(RuntimeError, match="requires READY"):
        session.execute(ACTION, timeout=2.5)
    assert len(opened) == peer.closes == len(peer.writes) == 1


def test_dns_time_is_charged_before_allocating_a_socket() -> None:
    clock = Clock()

    def resolve(*_):
        clock.now += OPTIONS.connect_timeout
        return []

    connector = HTTPConnector(
        _clock=clock,
        _resolver=resolve,
        _socket_factory=lambda *_: pytest.fail("No late TCP"),
    )
    session = ready(connector)
    with pytest.raises(TransportError) as error:
        session.execute(ACTION, timeout=6)
    assert error.value.code is ErrorCode.CONNECTION_TIMEOUT
    assert session.state is SessionState.TAINTED
    session.close()


def test_incomplete_metadata_limit_does_not_require_a_complete_event() -> None:
    clock = Clock()
    prefix = b"HTTP/1.1 200 OK\r\nX-Synthetic: "
    peer = ScriptedPeer(deque([prefix + b"x" * (64 * 1024 + 1 - len(prefix)), b"\r\n\r\n"]), clock)
    connector, _, _ = scripted(peer, clock=clock)
    session = ready(connector)
    with pytest.raises(TransportError) as error:
        session.execute(ACTION, timeout=4)
    assert error.value.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED
    assert len(peer.read_sizes) == 5 and max(peer.read_sizes) == 16 * 1024
    assert list(peer.blocks) == [b"\r\n\r\n"] and peer.closes == 1
    session.close()


@pytest.mark.parametrize("fault", [MemoryError("synthetic"), KeyboardInterrupt(), SystemExit(7)])
def test_control_or_fatal_failures_cleanup_owned_socket_and_propagate(fault) -> None:
    clock = Clock()
    peer = ScriptedPeer(deque(), clock, connect_fault=fault)
    connector, _, _ = scripted(peer, clock=clock)
    session = ready(connector)
    with pytest.raises(type(fault)) as error:
        session.execute(ACTION, timeout=4)
    assert error.value is fault and peer.closes == 1
    assert session.state is SessionState.TAINTED
    session.close()
    assert session.state is SessionState.CLOSED and peer.closes == 1


@pytest.mark.parametrize(
    ("blocks", "code"),
    [
        ([OSError("private_backend_sentinel")], ErrorCode.CONNECTION_ERROR),
        (
            [b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 123\r\n\r\n"],
            ErrorCode.AUTHENTICATION_ERROR,
        ),
        ([b"HTTP/1.1 403 Forbidden\r\n\r\n"], ErrorCode.API_ERROR),
        ([fixed(b"\xff")], ErrorCode.API_ERROR),
        ([b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n"], ErrorCode.RESOURCE_LIMIT_EXCEEDED),
    ],
)
def test_cleanup_preserves_primary_and_never_leaks_native_context(blocks, code, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    clock = Clock()
    peer = ScriptedPeer(deque(blocks), clock, close_fault=OSError("private_cleanup_sentinel"))
    connector, _, _ = scripted(peer, clock=clock)
    session = ready(connector, options=replace(OPTIONS, max_source_bytes=32))
    with pytest.raises(TransportError) as error:
        session.execute(ACTION, timeout=4)
    assert (error.value.code, error.value.stage) == (code, ErrorStage.ACTION)
    assert error.value.secondary_cleanup_failed
    assert error.value.__context__ is None and error.value.__cause__ is None
    assert "sentinel" not in caplog.text + "".join(format_exception(error.value)) + repr(session)
    assert session.state is SessionState.TAINTED and peer.closes == 1
    session.close()
    assert peer.closes == 1


def test_standalone_cleanup_overrun_consumes_session() -> None:
    clock = Clock()
    peer = ScriptedPeer(deque([fixed()]), clock, close_cost=3)
    connector, _, _ = scripted(peer, clock=clock)
    session = ready(connector)
    session.execute(ACTION, timeout=6)
    with pytest.raises(TransportError) as error:
        session.close()
    assert (error.value.code, error.value.stage) == (ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP)
    session.close()
    assert session.state is SessionState.CLOSED and peer.closes == 1


def test_preread_residual_disables_reuse_without_retrying_completed_action() -> None:
    clock = Clock()
    first = ScriptedPeer(deque([fixed() + b"residual"]), clock)
    second = ScriptedPeer(deque([fixed(b"[]")]), clock)
    connector, lookups, opened = scripted(first, second, clock=clock)
    session = ready(connector)
    assert session.execute(ACTION, timeout=4).source == "{}"
    assert len(opened) == first.closes == 1
    assert session.execute(replace(ACTION, action_id="other"), timeout=4).source == "[]"
    assert len(lookups) == len(opened) == 2
    session.close()
    assert second.closes == 1
