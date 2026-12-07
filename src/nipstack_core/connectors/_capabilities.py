"""Data supplied to offline admission, not transport implementations."""

from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.feature_selection import _matches_identifier

SSHAuthKind = Literal["username_password", "ssh_key"]
SSHOperation = Literal["session_setup", "context_enter", "context_exit"]
HTTPAuthKind = Literal["username_password", "bearer_token", "no_auth"]
HTTPForm = Literal["get", "post_without_body", "post_with_json_body"]
HTTPOption = Literal["query", "accept", "content_type"]

_SSH_AUTH_KINDS = frozenset({"username_password", "ssh_key"})
_SSH_OPERATIONS = frozenset({"session_setup", "context_enter", "context_exit"})
_HTTP_AUTH_KINDS = frozenset({"username_password", "bearer_token", "no_auth"})
_HTTP_FORMS = frozenset({"get", "post_without_body", "post_with_json_body"})
_HTTP_OPTIONS = frozenset({"query", "accept", "content_type"})


def _invalid_capabilities() -> NipStackCoreUsageError:
    return NipStackCoreUsageError("Acquisition capability configuration is invalid.")


def _is_token(value: object) -> bool:
    return type(value) is str and _matches_identifier(value, 1)


def _is_member(value: object, allowed: AbstractSet[str]) -> bool:
    return type(value) is str and value in allowed


def _is_option_set(value: object, allowed: AbstractSet[str]) -> bool:
    return isinstance(value, AbstractSet) and all(_is_member(item, allowed) for item in value)


@dataclass(frozen=True, slots=True, kw_only=True)
class SSHDriver:
    """Ordinary CLI acquisition and explicitly supported additional operations."""

    auth_kinds: AbstractSet[SSHAuthKind]
    operations: AbstractSet[SSHOperation]
    source_text: bool

    def __post_init__(self) -> None:
        self._validate()
        object.__setattr__(self, "auth_kinds", frozenset(self.auth_kinds))
        object.__setattr__(self, "operations", frozenset(self.operations))

    def _validate(self) -> None:
        if (
            type(getattr(self, "source_text", None)) is not bool
            or not _is_option_set(getattr(self, "auth_kinds", None), _SSH_AUTH_KINDS)
            or not self.auth_kinds
            or not _is_option_set(getattr(self, "operations", None), _SSH_OPERATIONS)
        ):
            raise _invalid_capabilities()


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class HTTPStrategy:
    """One credential form with an explicit option set for each supported request form."""

    auth_kind: HTTPAuthKind
    request_forms: Mapping[HTTPForm, AbstractSet[HTTPOption]]
    source_text: bool

    def __post_init__(self) -> None:
        self._validate()
        object.__setattr__(
            self,
            "request_forms",
            MappingProxyType(
                {key: frozenset(options) for key, options in self.request_forms.items()}
            ),
        )

    def _validate(self) -> None:
        if (
            type(getattr(self, "source_text", None)) is not bool
            or not _is_member(getattr(self, "auth_kind", None), _HTTP_AUTH_KINDS)
            or not isinstance(getattr(self, "request_forms", None), Mapping)
            or not self.request_forms
            or any(
                not _is_member(key, _HTTP_FORMS) or not _is_option_set(options, _HTTP_OPTIONS)
                for key, options in self.request_forms.items()
            )
        ):
            raise _invalid_capabilities()


def _validate_provider(
    provider_id: object, variants: object, default: object, variant_type: type
) -> None:
    if (
        not _is_token(provider_id)
        or not isinstance(variants, Mapping)
        or any(
            not _is_token(key) or type(value) is not variant_type for key, value in variants.items()
        )
        or (default is not None and (not _is_token(default) or default not in variants))
    ):
        raise _invalid_capabilities()


_MISSING = object()


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class SSHProvider:
    provider_id: str = field(repr=False)
    drivers: Mapping[str, SSHDriver] = field(repr=False)
    default_driver: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._validate()
        object.__setattr__(self, "drivers", MappingProxyType(dict(self.drivers)))

    def _validate(self) -> None:
        _validate_provider(
            getattr(self, "provider_id", None),
            getattr(self, "drivers", None),
            getattr(self, "default_driver", _MISSING),
            SSHDriver,
        )
        for driver in self.drivers.values():
            driver._validate()


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class HTTPProvider:
    provider_id: str = field(repr=False)
    strategies: Mapping[str, HTTPStrategy] = field(repr=False)
    default_strategy: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._validate()
        object.__setattr__(self, "strategies", MappingProxyType(dict(self.strategies)))

    def _validate(self) -> None:
        _validate_provider(
            getattr(self, "provider_id", None),
            getattr(self, "strategies", None),
            getattr(self, "default_strategy", _MISSING),
            HTTPStrategy,
        )
        for strategy in self.strategies.values():
            strategy._validate()


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class CapabilitySnapshot:
    """Explicitly supplied acquisition capabilities; no registration or defaults."""

    ssh: SSHProvider | None = field(default=None, repr=False)
    http: HTTPProvider | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._validate()

    def _validate(self) -> None:
        ssh = getattr(self, "ssh", _MISSING)
        http = getattr(self, "http", _MISSING)
        if ssh is not None:
            if type(ssh) is not SSHProvider:
                raise _invalid_capabilities()
            ssh._validate()
        if http is not None:
            if type(http) is not HTTPProvider:
                raise _invalid_capabilities()
            http._validate()
