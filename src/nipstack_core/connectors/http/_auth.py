"""The authentication strategies implemented by the internal HTTP Connector."""

from base64 import b64encode
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from nipstack_core.contracts.authentication import BearerTokenAuth, NoAuth, UsernamePasswordAuth
from nipstack_core.contracts.connection_target import ConnectionTarget, HTTPEndpoint
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage

from .._capabilities import HTTPAuthKind, HTTPProvider, HTTPStrategy
from .._failures import TransportError

_Credential = UsernamePasswordAuth | BearerTokenAuth | NoAuth


@dataclass(frozen=True, slots=True)
class ApicLogin:
    credential: UsernamePasswordAuth = field(repr=False)


def _invalid_target() -> TransportError:
    return TransportError(ErrorCode.TARGET_INVALID, ErrorStage.CONNECTION)


def _none(credential: _Credential) -> bytes | None:
    if not isinstance(credential, NoAuth):
        raise _invalid_target()
    return None


def _basic(credential: _Credential) -> bytes:
    if not isinstance(credential, UsernamePasswordAuth):
        raise _invalid_target()
    username, password = credential.username, credential.password.reveal()
    if ":" in username or any(not 0x20 <= ord(char) <= 0x7E for char in username + password):
        raise _invalid_target()
    return b"Basic " + b64encode(f"{username}:{password}".encode("ascii"))


def _bearer(credential: _Credential) -> bytes:
    if not isinstance(credential, BearerTokenAuth):
        raise _invalid_target()
    return b"Bearer " + credential.token.reveal().encode("ascii")


def _apic_cookie(credential: _Credential) -> ApicLogin:
    if not isinstance(credential, UsernamePasswordAuth):
        raise _invalid_target()
    return ApicLogin(credential)


@dataclass(frozen=True, slots=True)
class _Strategy:
    kind: HTTPAuthKind
    bind: Callable[[_Credential], bytes | ApicLogin | None]


_STRATEGIES: Mapping[str, _Strategy] = MappingProxyType(
    {
        "none": _Strategy("no_auth", _none),
        "basic": _Strategy("username_password", _basic),
        "bearer": _Strategy("bearer_token", _bearer),
        "apic_cookie": _Strategy("username_password", _apic_cookie),
    }
)

_PROVIDER = HTTPProvider(
    provider_id="http",
    strategies={
        selector: HTTPStrategy(
            auth_kind=strategy.kind,
            request_forms={
                "get": frozenset({"query", "accept", "content_type"}),
                "post_without_body": frozenset({"query", "accept", "content_type"}),
                "post_with_json_body": frozenset({"query", "accept", "content_type"}),
            },
            source_text=True,
        )
        for selector, strategy in _STRATEGIES.items()
    },
)


def bind_authentication(
    target: ConnectionTarget, endpoint: HTTPEndpoint, selector: str
) -> bytes | ApicLogin | None:
    credential = target.authentication
    strategy = _STRATEGIES.get(selector)
    if (
        strategy is None
        or not isinstance(credential, (NoAuth, UsernamePasswordAuth, BearerTokenAuth))
        or (endpoint.scheme == "http" and not isinstance(credential, NoAuth))
    ):
        raise _invalid_target()
    return strategy.bind(credential)
