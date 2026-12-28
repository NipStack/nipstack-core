"""Socket ownership and bounded HTTP/1.1 acquisition using public h11 events."""

from __future__ import annotations

import re
import socket
import ssl
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TypeVar

import h11

from nipstack_core.contracts.connection_target import HTTPEndpoint
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage

from .._failures import TransportError
from .._timeouts import SessionOptions, http_action_connect_budget

_RECEIVE = 16 * 1024
_BLOCK = 64 * 1024
_METADATA = 128 * 1024
_INFORMATIONAL = 8
_FORBIDDEN_TRAILERS = frozenset(
    {
        b"authentication-info",
        b"authorization",
        b"connection",
        b"content-encoding",
        b"content-length",
        b"content-range",
        b"content-type",
        b"cookie",
        b"cookie2",
        b"host",
        b"keep-alive",
        b"proxy-authenticate",
        b"proxy-authentication-info",
        b"proxy-authorization",
        b"proxy-connection",
        b"set-cookie",
        b"set-cookie2",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
        b"www-authenticate",
    }
)
_TOKEN = rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
_MEDIA_TYPE = re.compile(rb"(" + _TOKEN + rb")/(" + _TOKEN + rb")")
_PARAMETER = re.compile(
    rb"[ \t]*;[ \t]*(" + _TOKEN + rb")=(" + _TOKEN + rb'|"(?:[ \t!#-\[\]-~]|\\[ \t!-~])*")'
)
_QUOTED_PAIR = re.compile(rb"\\(.)")

SocketFactory = Callable[[int, int, int], socket.socket]
_Address = tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes]
Resolver = Callable[[str, int, int, int, int], Sequence[tuple[int, int, int, str, _Address]]]
_T = TypeVar("_T")


def _action_error(code: ErrorCode = ErrorCode.API_ERROR) -> TransportError:
    return TransportError(code, ErrorStage.ACTION)


class RejectedStatus(TransportError):
    """An isolated status rejection, as opposed to malformed response state."""

    def __init__(self) -> None:
        super().__init__(ErrorCode.API_ERROR, ErrorStage.ACTION)


@dataclass(frozen=True, slots=True)
class Budget:
    clock: Callable[[], float]
    end: float
    code: ErrorCode = ErrorCode.OPERATION_TIMEOUT

    def remaining(self) -> float:
        seconds = self.end - self.clock()
        if seconds <= 0:
            raise _action_error(self.code)
        return seconds

    def connection(self, options: SessionOptions) -> Budget:
        now = self.clock()
        duration, code = http_action_connect_budget(options, remaining=self.end - now)
        return Budget(self.clock, min(self.end, now + duration), code)

    def io(self, call: Callable[[], _T]) -> _T:
        self.remaining()
        try:
            result = call()
        except TimeoutError:
            code = self.code
        except OSError:
            code = ErrorCode.CONNECTION_ERROR
        else:
            self.remaining()
            return result
        self.remaining()
        raise _action_error(code)


def _header_bytes(headers: Iterable[tuple[bytes, bytes]]) -> int:
    return 2 + sum(len(name) + len(value) + 4 for name, value in headers)


def _valid_json_type(values: list[bytes]) -> bool:
    if len(values) != 1:
        return False
    value = values[0].strip()
    media = _MEDIA_TYPE.match(value)
    if media is None:
        return False
    major, subtype = (part.lower() for part in media.groups())
    if (
        major != b"application"
        or b"*" in subtype
        or not (subtype == b"json" or (len(subtype) > 5 and subtype.endswith(b"+json")))
    ):
        return False
    offset = media.end()
    charset = False
    while offset < len(value):
        param = _PARAMETER.match(value, offset)
        if param is None:
            return False
        offset = param.end()
        if param[1].lower() == b"charset":
            declared = param[2]
            if declared.startswith(b'"'):
                declared = _QUOTED_PAIR.sub(rb"\1", declared[1:-1])
            if charset or declared.lower() != b"utf-8":
                return False
            charset = True
    return True


class H11Connection:
    def __init__(self, socket_factory: SocketFactory, resolver: Resolver) -> None:
        self._socket_factory = socket_factory
        self._resolver = resolver
        self._socket: socket.socket | None = None
        self._protocol: h11.Connection | None = None

    @property
    def has_socket(self) -> bool:
        return self._socket is not None

    def open(self, endpoint: HTTPEndpoint, context: ssl.SSLContext | None, budget: Budget) -> None:
        addresses = budget.io(
            lambda: self._resolver(
                endpoint.host,
                endpoint.effective_port,
                socket.AF_UNSPEC,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
            )
        )
        if not addresses:
            raise _action_error(ErrorCode.CONNECTION_ERROR)
        family, kind, protocol, _, address = addresses[0]

        def allocate() -> socket.socket:
            raw = self._socket_factory(family, kind, protocol)
            self._socket = raw
            return raw

        raw = budget.io(allocate)
        budget.io(lambda: raw.settimeout(budget.remaining()))
        budget.io(lambda: raw.connect(address))
        if context is not None:

            def wrap() -> ssl.SSLSocket:
                secured = context.wrap_socket(
                    raw,
                    server_hostname=endpoint.host,
                    do_handshake_on_connect=False,
                )
                self._socket = secured
                return secured

            secured = budget.io(wrap)
            budget.io(lambda: secured.settimeout(budget.remaining()))
            budget.io(secured.do_handshake)
            if secured.selected_alpn_protocol() not in (None, "http/1.1"):
                raise _action_error(ErrorCode.CONNECTION_ERROR)
        budget.remaining()
        self._protocol = h11.Connection(h11.CLIENT, max_incomplete_event_size=_BLOCK)

    def exchange(
        self, request: h11.Request, body: bytes, budget: Budget, source_limit: int
    ) -> tuple[str, bool]:
        stream, protocol = self._socket, self._protocol
        assert stream is not None and protocol is not None
        self._send(stream, protocol, request, budget)
        if body:
            self._send(stream, protocol, h11.Data(data=body), budget)
        self._send(stream, protocol, h11.EndOfMessage(), budget)

        metadata = 0
        count = 0
        while True:
            response = self._receive(stream, protocol, budget)
            if not isinstance(response, (h11.Response, h11.InformationalResponse)):
                raise _action_error()
            size = (
                12
                + len(response.http_version)
                + len(response.reason)
                + _header_bytes(response.headers)
            )
            metadata += size
            if size > _BLOCK or metadata > _METADATA:
                raise _action_error(ErrorCode.RESOURCE_LIMIT_EXCEEDED)
            if response.http_version != b"1.1":
                raise _action_error()
            if isinstance(response, h11.Response):
                break
            if response.status_code == 101 or any(
                name in (b"content-length", b"transfer-encoding") for name, _ in response.headers
            ):
                raise _action_error()
            count += 1
            if count > _INFORMATIONAL:
                raise _action_error(ErrorCode.RESOURCE_LIMIT_EXCEEDED)

        fields: dict[bytes, list[bytes]] = {}
        for name, value in response.headers:
            fields.setdefault(name, []).append(value)
        length_field = fields.get(b"content-length")
        transfer = fields.get(b"transfer-encoding")
        if transfer is not None and (transfer != [b"chunked"] or length_field is not None):
            raise _action_error()

        status = response.status_code
        if status == 401:
            raise _action_error(ErrorCode.AUTHENTICATION_ERROR)
        if status < 200 or status >= 300 or status == 206:
            raise RejectedStatus()
        coding = [value.lower() for value in fields.get(b"content-encoding", ())]
        if coding not in ([], [b"identity"]):
            raise _action_error()
        length = int(length_field[0]) if length_field is not None else None
        no_body = status in (204, 205)
        if no_body:
            if (
                transfer is not None
                or length not in (None, 0)
                or (status == 205 and length is None)
            ):
                raise _action_error()
        elif transfer is None and length is None:
            raise _action_error()
        if length is not None and length > source_limit:
            raise _action_error(ErrorCode.RESOURCE_LIMIT_EXCEEDED)
        if length and not _valid_json_type(fields.get(b"content-type", [])):
            raise _action_error()

        forbidden = _FORBIDDEN_TRAILERS | {
            part.strip().lower()
            for value in fields.get(b"connection", ())
            for part in value.split(b",")
        }
        content = bytearray()
        while True:
            event = self._receive(stream, protocol, budget)
            if isinstance(event, h11.EndOfMessage):
                trailer_size = _header_bytes(event.headers) if transfer is not None else 0
                if trailer_size > _BLOCK or metadata + trailer_size > _METADATA:
                    raise _action_error(ErrorCode.RESOURCE_LIMIT_EXCEEDED)
                if any(name in forbidden for name, _ in event.headers):
                    raise _action_error()
                break
            if not isinstance(event, h11.Data) or no_body:
                raise _action_error()
            if len(event.data) > source_limit - len(content):
                raise _action_error(ErrorCode.RESOURCE_LIMIT_EXCEEDED)
            if (
                event.data
                and not content
                and length is None
                and not _valid_json_type(fields.get(b"content-type", []))
            ):
                raise _action_error()
            content.extend(event.data)

        if content.startswith(b"\xef\xbb\xbf"):
            raise _action_error()
        try:
            text = content.decode("utf-8", errors="strict")
        except UnicodeError:
            pass
        else:
            budget.remaining()
            return text, not no_body and self._recycle(protocol)
        raise _action_error()

    @staticmethod
    def _send(
        stream: socket.socket,
        protocol: h11.Connection,
        event: h11.Request | h11.Data | h11.EndOfMessage,
        budget: Budget,
    ) -> None:
        try:
            wire = protocol.send(event)
        except h11.LocalProtocolError:
            pass
        else:
            if wire:
                budget.io(lambda: stream.settimeout(budget.remaining()))
                budget.io(lambda: stream.sendall(wire))
            return
        raise _action_error()

    @staticmethod
    def _receive(stream: socket.socket, protocol: h11.Connection, budget: Budget) -> h11.Event:
        while True:
            budget.remaining()
            try:
                event = protocol.next_event()
            except h11.RemoteProtocolError as error:
                code = (
                    ErrorCode.RESOURCE_LIMIT_EXCEEDED
                    if error.error_status_hint == 431
                    else (ErrorCode.API_ERROR)
                )
            else:
                if isinstance(event, h11.Event):
                    return event
                if event is h11.NEED_DATA:
                    budget.io(lambda: stream.settimeout(budget.remaining()))
                    block = budget.io(lambda: stream.recv(_RECEIVE))
                    if not block:
                        # None of the supported response framings completes at EOF.
                        raise _action_error(ErrorCode.CONNECTION_ERROR)
                    protocol.receive_data(block)
                    continue
                code = ErrorCode.API_ERROR
            raise _action_error(code)

    @staticmethod
    def _recycle(protocol: h11.Connection) -> bool:
        if (
            protocol.our_state is h11.DONE
            and protocol.their_state is h11.DONE
            and protocol.trailing_data == (b"", False)
        ):
            protocol.start_next_cycle()
            return True
        return False

    def close(self, clock: Callable[[], float], timeout: float) -> None:
        stream, self._socket = self._socket, None
        self._protocol = None
        if stream is None:
            return
        deadline = clock() + timeout
        try:
            stream.close()
        except OSError:
            pass
        else:
            if clock() < deadline:
                return
        raise TransportError(ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP)
