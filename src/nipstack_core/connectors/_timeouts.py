"""Resolve finite transport budgets without opening a Session."""

from dataclasses import dataclass
from math import isfinite
from typing import Literal

from nipstack_core.contracts.connection_target import ConnectionTarget, _validate_timeout
from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage
from nipstack_core.profiles.actions import ActionDefinition
from nipstack_core.profiles.profile import ConnectionDefinition

from ._failures import TransportError

TimeoutSource = Literal["TARGET", "PROFILE", "ACTION", "CONNECTOR_DEFAULT"]
TimeoutKind = Literal["CONNECTION", "OPERATION"]


def _seconds(value: float | None) -> float:
    seconds = _validate_timeout(value, "Transport timeout")
    if seconds is None:
        raise NipStackCoreUsageError("A finite positive transport timeout is required.")
    return seconds


def _validate_source_limit(value: int) -> None:
    if type(value) is not int or value <= 0:
        raise NipStackCoreUsageError("The source byte limit must be a positive integer.")


@dataclass(frozen=True, slots=True, kw_only=True)
class ConnectorTimeoutDefaults:
    connect_timeout: float
    operation_timeout: float

    def __post_init__(self) -> None:
        connect, operation = self._validated()
        object.__setattr__(self, "connect_timeout", connect)
        object.__setattr__(self, "operation_timeout", operation)

    def _validated(self) -> tuple[float, float]:
        return (
            _seconds(getattr(self, "connect_timeout", None)),
            _seconds(getattr(self, "operation_timeout", None)),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class TransportLimits:
    max_connect_timeout: float
    max_operation_timeout: float
    exceptional_cleanup_timeout: float
    max_source_bytes: int

    def __post_init__(self) -> None:
        connect, operation, cleanup = self._validated()
        object.__setattr__(self, "max_connect_timeout", connect)
        object.__setattr__(self, "max_operation_timeout", operation)
        object.__setattr__(self, "exceptional_cleanup_timeout", cleanup)

    def _validated(self) -> tuple[float, float, float]:
        connect = _seconds(getattr(self, "max_connect_timeout", None))
        operation = _seconds(getattr(self, "max_operation_timeout", None))
        cleanup = _seconds(getattr(self, "exceptional_cleanup_timeout", None))
        _validate_source_limit(getattr(self, "max_source_bytes", 0))
        if cleanup > operation:
            raise NipStackCoreUsageError("Exceptional cleanup exceeds the operation ceiling.")
        return connect, operation, cleanup


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionOptions:
    connect_timeout: float
    session_operation_timeout: float
    exceptional_cleanup_timeout: float
    max_source_bytes: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "connect_timeout", _seconds(self.connect_timeout))
        object.__setattr__(
            self, "session_operation_timeout", _seconds(self.session_operation_timeout)
        )
        object.__setattr__(
            self, "exceptional_cleanup_timeout", _seconds(self.exceptional_cleanup_timeout)
        )
        _validate_source_limit(self.max_source_bytes)


class TimeoutPolicyError(Exception):
    """The effective value violates policy before any timeout has occurred."""

    def __init__(self, source: TimeoutSource, kind: TimeoutKind) -> None:
        super().__init__("The effective transport timeout exceeds its ceiling.")
        self.source = source
        self.kind = kind


def _resolve(
    kind: TimeoutKind,
    ceiling: float,
    default: float,
    *overrides: tuple[TimeoutSource, float | None],
) -> float:
    source, value = next(
        ((source, value) for source, value in overrides if value is not None),
        ("CONNECTOR_DEFAULT", default),
    )
    if value > ceiling:
        raise TimeoutPolicyError(source, kind)
    return value


def resolve_session_options(
    *,
    target: ConnectionTarget,
    connection: ConnectionDefinition,
    defaults: ConnectorTimeoutDefaults,
    limits: TransportLimits,
) -> SessionOptions:
    return SessionOptions(
        connect_timeout=_resolve(
            "CONNECTION",
            limits.max_connect_timeout,
            defaults.connect_timeout,
            ("TARGET", target.connect_timeout),
            ("PROFILE", connection.connect_timeout),
        ),
        session_operation_timeout=_resolve(
            "OPERATION",
            limits.max_operation_timeout,
            defaults.operation_timeout,
            ("TARGET", target.operation_timeout),
            ("PROFILE", connection.operation_timeout),
        ),
        exceptional_cleanup_timeout=limits.exceptional_cleanup_timeout,
        max_source_bytes=limits.max_source_bytes,
    )


def resolve_action_timeout(
    action: ActionDefinition,
    /,
    *,
    target: ConnectionTarget,
    connection: ConnectionDefinition,
    defaults: ConnectorTimeoutDefaults,
    limits: TransportLimits,
) -> float:
    return _resolve(
        "OPERATION",
        limits.max_operation_timeout,
        defaults.operation_timeout,
        ("ACTION", action.operation_timeout),
        ("TARGET", target.operation_timeout),
        ("PROFILE", connection.operation_timeout),
    )


def http_action_connect_budget(
    options: SessionOptions, /, *, remaining: float
) -> tuple[float, ErrorCode]:
    """Return the available connect duration and the cause if that bound expires."""
    if not isfinite(remaining):
        raise RuntimeError("The remaining Action time must be finite.")
    if remaining <= 0:
        raise TransportError(ErrorCode.OPERATION_TIMEOUT, ErrorStage.ACTION)
    if remaining <= options.connect_timeout:
        return remaining, ErrorCode.OPERATION_TIMEOUT
    return options.connect_timeout, ErrorCode.CONNECTION_TIMEOUT
