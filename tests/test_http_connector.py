"""Offline qualification with real h11 events and deterministic socket operations."""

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
