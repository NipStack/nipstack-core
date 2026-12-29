"""The internal synchronous HTTP Connector and its exclusive Sessions."""

from __future__ import annotations

import json
import socket
import ssl
from collections.abc import Callable, Sequence
from time import monotonic
from typing import Literal, TypeAlias
from urllib.parse import quote, urlencode

import certifi
import h11

from nipstack_core.contracts.connection_target import ConnectionTarget, HTTPEndpoint
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage
from nipstack_core.contracts.serialization import _copy_json_value
from nipstack_core.profiles.actions import (
    ActionDefinition,
    HTTPActionDefinition,
    HTTPRequestDefinition,
)

from .._capabilities import HTTPProvider
from .._contracts import SessionLifecycle, SessionState
from .._failures import TransportError, raise_after_cleanup
from .._text import AcquiredText
from .._timeouts import ConnectorTimeoutDefaults, SessionOptions, TransportLimits
from ._apic import (
    AAA_MAX_BYTES,
    ApicAuth,
    accept_login,
    accept_logout,
    login_request,
    logout_request,
)
from ._auth import _PROVIDER, ApicLogin, _invalid_target, bind_authentication
from ._h11 import Budget, H11Connection, RejectedStatus, Resolver, SocketFactory

HTTP_LIMITS = TransportLimits(
    max_connect_timeout=30,
    max_operation_timeout=120,
    exceptional_cleanup_timeout=3,
    max_source_bytes=8 * 1024**2,
)
_DEFAULTS = ConnectorTimeoutDefaults(connect_timeout=10, operation_timeout=30)
_AuthHeader: TypeAlias = tuple[Literal[b"Authorization", b"Cookie"], bytes]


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
    definition: HTTPRequestDefinition,
    endpoint: HTTPEndpoint,
    auth_header: _AuthHeader | None,
) -> tuple[h11.Request, bytes]:
    host = f"[{endpoint.host}]" if ":" in endpoint.host else endpoint.host
    if endpoint.effective_port != (443 if endpoint.scheme == "https" else 80):
        host += f":{endpoint.effective_port}"
    headers = [(b"Host", host.encode("ascii")), (b"Accept-Encoding", b"identity")]
    headers.extend(
        (key.encode("ascii"), value.strip(" \t").encode("ascii"))
        for key, value in (definition.headers or {}).items()
    )
    if auth_header is not None:
        headers.append(auth_header)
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
        binding = bind_authentication(target, endpoint, selector)
        session = HTTPSession(
            endpoint,
            _tls_context(endpoint),
            None if isinstance(binding, ApicLogin) else binding,
            options,
            self._clock,
            H11Connection(self._socket_factory, self._resolver),
        )
        if isinstance(binding, ApicLogin):
            session._authenticate(binding)
        return session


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
        self._auth: bytes | ApicAuth | None = authorization
        self._options = options
        self._clock = clock
        self._wire = wire
        self._lifecycle = SessionLifecycle("http")

    def _authenticate(self, login: ApicLogin) -> None:
        try:
            self._auth = self._login(login)
        except TransportError as error:
            if error.stage is ErrorStage.CONNECTION:
                raise
            code = ErrorCode.CONNECTION_ERROR if error.stage is ErrorStage.CLEANUP else error.code
            secondary = error.secondary_cleanup_failed
        else:
            return
        raise TransportError(code, ErrorStage.CONNECTION, secondary_cleanup_failed=secondary)

    def _login(self, login: ApicLogin) -> ApicAuth:
        budget = Budget(self._clock, self._clock() + self._options.session_operation_timeout)
        try:
            request, body = _request(login_request(login.credential), self._endpoint, None)
            self._wire.open(self._endpoint, self._context, budget.connection(self._options))
            text, reusable = self._wire.exchange(request, body, budget, self._aaa_limit())
            auth = accept_login(text, login.credential.username)
            budget.remaining()
            if not reusable:
                self._close_connection()
                budget.remaining()
        except BaseException as caught:
            failure = caught
        else:
            return auth
        if self._wire.has_socket:
            raise_after_cleanup(failure, self._close_connection)
        raise failure

    def _aaa_limit(self) -> int:
        return min(self._options.max_source_bytes, AAA_MAX_BYTES)

    def _auth_header(self) -> _AuthHeader | None:
        if isinstance(self._auth, ApicAuth):
            return b"Cookie", self._auth.cookie()
        if self._auth is not None:
            return b"Authorization", self._auth
        return None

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
                request, body = _request(action.request, self._endpoint, self._auth_header())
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
        if self._wire.has_socket:
            self._wire.close(self._clock, self._clock() + self._options.exceptional_cleanup_timeout)

    def _close_apic(self, auth: ApicAuth, *, logout: bool) -> None:
        if not self._wire.has_socket:
            return
        budget = Budget(
            self._clock,
            self._clock()
            + min(
                self._options.session_operation_timeout, self._options.exceptional_cleanup_timeout
            ),
        )

        def close_socket() -> None:
            self._wire.close(budget.clock, budget.end)

        if logout:
            try:
                budget.remaining()
                request, body = _request(
                    logout_request(auth), self._endpoint, (b"Cookie", auth.cookie())
                )
                text, _ = self._wire.exchange(request, body, budget, self._aaa_limit())
                accept_logout(text)
                budget.remaining()
            except BaseException as caught:
                failure = caught
            else:
                close_socket()
                return
            raise_after_cleanup(failure, close_socket)
        close_socket()

    def close(self) -> None:
        auth = self._auth
        logout = self.state in (SessionState.OPEN, SessionState.READY)

        def run() -> None:
            self._auth = None
            self._context = None
            if not isinstance(auth, ApicAuth):
                self._close_connection()
                return
            try:
                self._close_apic(auth, logout=logout)
            except TransportError:
                pass
            else:
                return
            raise TransportError(ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP)

        self._lifecycle.close(run)
