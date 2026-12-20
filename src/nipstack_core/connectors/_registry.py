"""Immutable registration of exact Connectors, capabilities and defaults."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from nipstack_core.contracts.authentication import (
    BearerTokenAuth,
    NoAuth,
    SSHKeyAuth,
    UsernamePasswordAuth,
)
from nipstack_core.contracts.connection_target import ConnectionTarget, HTTPEndpoint, SSHEndpoint
from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage

from ._capabilities import CapabilitySnapshot, HTTPProvider, HTTPStrategy, SSHDriver, SSHProvider
from ._contracts import Connector
from ._failures import TransportError
from ._timeouts import ConnectorTimeoutDefaults

_Family = Literal["ssh", "http"]


@dataclass(frozen=True, slots=True, eq=False)
class _Registration:
    connector: Connector = field(repr=False)
    provider: SSHProvider | HTTPProvider = field(repr=False)
    defaults: ConnectorTimeoutDefaults = field(repr=False)


@dataclass(frozen=True, slots=True, eq=False)
class ResolvedConnector:
    connector: Connector = field(repr=False)
    selector: str = field(repr=False)
    defaults: ConnectorTimeoutDefaults = field(repr=False)
    _variant: SSHDriver | HTTPStrategy = field(repr=False)

    def require_target(self, target: ConnectionTarget, /) -> None:
        """Match a valid Target against the exact admitted variant, without I/O."""
        if not isinstance(target, ConnectionTarget):
            raise NipStackCoreUsageError("Transport preflight requires a ConnectionTarget.")
        endpoint, auth = target.endpoint, target.authentication
        variant = self._variant
        if isinstance(variant, SSHDriver):
            if isinstance(endpoint, SSHEndpoint) and (
                (
                    isinstance(auth, UsernamePasswordAuth)
                    and "username_password" in variant.auth_kinds
                )
                or (isinstance(auth, SSHKeyAuth) and "ssh_key" in variant.auth_kinds)
            ):
                return
        elif isinstance(endpoint, HTTPEndpoint):
            if isinstance(auth, NoAuth) and variant.auth_kind == "no_auth":
                return
            if endpoint.scheme == "https" and (
                (
                    isinstance(auth, UsernamePasswordAuth)
                    and variant.auth_kind == "username_password"
                )
                or (isinstance(auth, BearerTokenAuth) and variant.auth_kind == "bearer_token")
            ):
                return
        raise TransportError(ErrorCode.TARGET_INVALID, ErrorStage.CONNECTION)


@dataclass(frozen=True, slots=True, init=False, eq=False)
class ConnectorRegistry:
    capabilities: CapabilitySnapshot = field(repr=False)
    _registrations: Mapping[_Family, _Registration] = field(repr=False)

    def __init__(self, implementations: Sequence[Connector], /) -> None:
        if not isinstance(implementations, Sequence) or isinstance(implementations, (str, bytes)):
            raise NipStackCoreUsageError("Connector registrations must be a sequence.")
        registrations: dict[_Family, _Registration] = {}
        ssh = None
        http = None
        for connector in implementations:
            if not callable(getattr(connector, "open", None)):
                raise NipStackCoreUsageError("A Connector registration requires an open operation.")
            provider: SSHProvider | HTTPProvider | None = getattr(connector, "provider", None)
            family: _Family
            if type(provider) is SSHProvider:
                family = "ssh"
                ssh = provider
            elif type(provider) is HTTPProvider:
                family = "http"
                http = provider
            else:
                raise NipStackCoreUsageError("A Connector registration requires a provider.")
            if family in registrations:
                raise NipStackCoreUsageError("Only one Connector per transport family is allowed.")
            defaults: ConnectorTimeoutDefaults | None = getattr(connector, "timeouts", None)
            if type(defaults) is not ConnectorTimeoutDefaults:
                raise NipStackCoreUsageError("A Connector registration requires timeout defaults.")
            defaults._validated()
            registrations[family] = _Registration(connector, provider, defaults)
        object.__setattr__(self, "capabilities", CapabilitySnapshot(ssh=ssh, http=http))
        object.__setattr__(self, "_registrations", MappingProxyType(registrations))

    def resolve(self, *, family: _Family, provider_id: str, selector: str) -> ResolvedConnector:
        """Resolve a binding already established by admission, without defaults."""
        registration = self._registrations.get(family)
        if registration is None or registration.provider.provider_id != provider_id:
            raise RuntimeError("The admitted Connector provider is missing or inconsistent.")
        provider = registration.provider
        variant = (
            provider.drivers.get(selector)
            if isinstance(provider, SSHProvider)
            else provider.strategies.get(selector)
        )
        if variant is None:
            raise RuntimeError("The admitted Connector selector is missing.")
        return ResolvedConnector(registration.connector, selector, registration.defaults, variant)
