"""The internal synchronous HTTP Connector and its exclusive Sessions."""

from __future__ import annotations

import json
import socket
import ssl
from collections.abc import Callable, Sequence
from time import monotonic
from urllib.parse import quote, urlencode

import certifi
import h11

from nipstack_core.contracts.connection_target import ConnectionTarget, HTTPEndpoint
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage
from nipstack_core.contracts.serialization import _copy_json_value
from nipstack_core.profiles.actions import ActionDefinition, HTTPActionDefinition

from .._capabilities import HTTPProvider
from .._contracts import SessionLifecycle, SessionState
from .._failures import TransportError, raise_after_cleanup
from .._text import AcquiredText
from .._timeouts import ConnectorTimeoutDefaults, SessionOptions, TransportLimits
from ._auth import _PROVIDER, _invalid_target, authorization_for
from ._h11 import Budget, H11Connection, RejectedStatus, Resolver, SocketFactory

HTTP_LIMITS = TransportLimits(
    max_connect_timeout=30,
    max_operation_timeout=120,
    exceptional_cleanup_timeout=3,
    max_source_bytes=8 * 1024**2,
)
_DEFAULTS = ConnectorTimeoutDefaults(connect_timeout=10, operation_timeout=30)


def _tls_context(endpoint: HTTPEndpoint) -> ssl.SSLContext | None:
    if endpoint.scheme == "http":
        return None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_alpn_protocols(["http/1.1"])
    context.hostname_checks_common_name = False
    if not endpoint.verify_tls:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    try:
        context.load_verify_locations(cafile=endpoint.ca_file or certifi.where())
    except (OSError, ValueError):
        pass
    else:
        if context.cert_store_stats()["x509_ca"] > 0:
            return context
    raise _invalid_target()


def _request(
    action: HTTPActionDefinition,
    endpoint: HTTPEndpoint,
    authorization: bytes | None,
) -> tuple[h11.Request, bytes]:
    definition = action.request
    host = f"[{endpoint.host}]" if ":" in endpoint.host else endpoint.host
    if endpoint.effective_port != (443 if endpoint.scheme == "https" else 80):
        host += f":{endpoint.effective_port}"
    headers = [(b"Host", host.encode("ascii")), (b"Accept-Encoding", b"identity")]
    headers.extend(
        (key.encode("ascii"), value.strip(" \t").encode("ascii"))
        for key, value in (definition.headers or {}).items()
    )
    if authorization is not None:
        headers.append((b"Authorization", authorization))
    target = definition.path
    if definition.query:
        target += "?" + urlencode(
            definition.query, quote_via=quote, encoding="utf-8", errors="strict"
        )
    body = b""
    try:
        if definition.body is not None:
            body = json.dumps(
                _copy_json_value(definition.body),
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if not any(name.lower() == b"content-type" for name, _ in headers):
                headers.append((b"Content-Type", b"application/json"))
        if definition.method == "POST":
            headers.append((b"Content-Length", str(len(body)).encode("ascii")))
        return h11.Request(method=definition.method, target=target, headers=headers), body
    except (ValueError, h11.LocalProtocolError):
        pass
    raise TransportError(ErrorCode.API_ERROR, ErrorStage.ACTION)


class HTTPConnector:
    def __init__(
        self,
        *,
        _clock: Callable[[], float] = monotonic,
        _socket_factory: SocketFactory = socket.socket,
        _resolver: Resolver = socket.getaddrinfo,
    ) -> None:
        self._clock = _clock
        self._socket_factory = _socket_factory
        self._resolver = _resolver

    @property
    def provider(self) -> HTTPProvider:
        return _PROVIDER

    @property
    def timeouts(self) -> ConnectorTimeoutDefaults:
        return _DEFAULTS

    def open(
        self, *, target: ConnectionTarget, selector: str, options: SessionOptions
    ) -> HTTPSession:
        endpoint = target.endpoint
        if not isinstance(endpoint, HTTPEndpoint):
            raise _invalid_target()
        authorization = authorization_for(target, endpoint, selector)
        return HTTPSession(
            endpoint,
            _tls_context(endpoint),
            authorization,
            options,
            self._clock,
            H11Connection(self._socket_factory, self._resolver),
        )


class HTTPSession:
    def __init__(
        self,
        endpoint: HTTPEndpoint,
        context: ssl.SSLContext | None,
        authorization: bytes | None,
        options: SessionOptions,
        clock: Callable[[], float],
        wire: H11Connection,
    ) -> None:
        self._endpoint = endpoint
        self._context = context
        self._authorization = authorization
        self._options = options
        self._clock = clock
        self._wire = wire
        self._lifecycle = SessionLifecycle("http")

    @property
    def state(self) -> SessionState:
        return self._lifecycle.state

    def setup(self, commands: Sequence[str], /) -> None:
        def run() -> None:
            if commands:
                raise TransportError(ErrorCode.SESSION_SETUP_ERROR, ErrorStage.SESSION_SETUP)

        self._lifecycle.setup(run)

    def execute(self, action: ActionDefinition, /, *, timeout: float) -> AcquiredText:
        def run(confirm: Callable[[], None]) -> AcquiredText:
            assert isinstance(action, HTTPActionDefinition)
            try:
                budget = Budget(self._clock, self._clock() + timeout)
                request, body = _request(action, self._endpoint, self._authorization)
                if not self._wire.has_socket:
                    self._wire.open(self._endpoint, self._context, budget.connection(self._options))
                text, reusable = self._wire.exchange(
                    request,
                    body,
                    budget,
                    self._options.max_source_bytes,
                )
                acquired = AcquiredText(
                    text,
                    action_type="http",
                    max_source_bytes=self._options.max_source_bytes,
                )
                if not reusable:
                    self._close_connection()
                budget.remaining()
                return acquired
            except BaseException as caught:
                failure = caught

            isolated = isinstance(failure, TransportError) and (
                isinstance(failure, RejectedStatus)
                or failure.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED
            )
            try:
                if self._wire.has_socket:
                    raise_after_cleanup(failure, self._close_connection)
                raise failure
            except TransportError as error:
                if isolated and not error.secondary_cleanup_failed:
                    confirm()
                raise

        return self._lifecycle.execute(action, run)

    def _close_connection(self) -> None:
        self._wire.close(self._clock, self._options.exceptional_cleanup_timeout)

    def close(self) -> None:
        def run() -> None:
            self._authorization = None
            self._context = None
            self._close_connection()

        self._lifecycle.close(run)
