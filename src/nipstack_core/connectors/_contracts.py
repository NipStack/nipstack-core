"""Internal synchronous Connector and Session contracts and state guards."""

from collections.abc import Callable, Sequence
from enum import Enum
from typing import Literal, Protocol

from nipstack_core.contracts.connection_target import ConnectionTarget
from nipstack_core.contracts.operational_errors import ErrorCode
from nipstack_core.profiles.actions import (
    ActionDefinition,
    CLIActionDefinition,
    HTTPActionDefinition,
)

from ._capabilities import HTTPProvider, SSHProvider
from ._failures import TransportError
from ._text import AcquiredText
from ._timeouts import ConnectorTimeoutDefaults, SessionOptions


class SessionState(Enum):
    OPEN = "OPEN"
    READY = "READY"
    TAINTED = "TAINTED"
    CLOSED = "CLOSED"


class Session(Protocol):
    """Exclusive, sequential transport state for one Collection."""

    @property
    def state(self) -> SessionState: ...

    def setup(self, commands: Sequence[str], /) -> None:
        """Establish the baseline once, including with an empty sequence."""
        ...

    def execute(self, action: ActionDefinition, /, *, timeout: float) -> AcquiredText:
        """Acquire one Action under one logical deadline, including any CLI context."""
        ...

    def close(self) -> None:
        """Release resources once and leave the Session CLOSED even on failure."""
        ...


class Connector(Protocol):
    """Reusable configuration; never owns a successful Session after return."""

    @property
    def provider(self) -> SSHProvider | HTTPProvider: ...

    @property
    def timeouts(self) -> ConnectorTimeoutDefaults: ...

    def open(self, *, target: ConnectionTarget, selector: str, options: SessionOptions) -> Session:
        """Return a fresh OPEN Session; clean up any failed partial opening."""
        ...


class SessionLifecycle:
    """Shared guard for a Session's synchronous, non-reentrant operations.

    The adapter owns the callbacks and is responsible for actual baseline,
    deadline, and cleanup evidence. This guard does not run transport itself.
    """

    __slots__ = ("_family", "_state")

    def __init__(self, family: Literal["ssh", "http"], /) -> None:
        if family not in ("ssh", "http"):
            raise RuntimeError("The Session transport family is invalid.")
        self._family = family
        self._state = SessionState.OPEN

    @property
    def state(self) -> SessionState:
        return self._state

    def setup(self, operation: Callable[[], None], /) -> None:
        if self._state is not SessionState.OPEN:
            raise RuntimeError("Session setup requires OPEN state.")
        try:
            operation()
        except BaseException:
            self._state = SessionState.TAINTED
            raise
        self._state = SessionState.READY

    def execute(
        self, action: ActionDefinition, operation: Callable[[Callable[[], None]], AcquiredText], /
    ) -> AcquiredText:
        """An adapter may confirm a usable baseline for an isolated expected failure."""
        if self._state is not SessionState.READY:
            raise RuntimeError("Session acquisition requires READY state.")
        expected = CLIActionDefinition if self._family == "ssh" else HTTPActionDefinition
        if not isinstance(action, expected):
            raise RuntimeError("The Action does not match the Session transport family.")

        baseline_confirmed = False

        def confirm_baseline() -> None:
            nonlocal baseline_confirmed
            baseline_confirmed = True

        try:
            acquired = operation(confirm_baseline)
            if not isinstance(acquired, AcquiredText):
                raise RuntimeError("Successful acquisition must return AcquiredText.")
        except BaseException as failure:
            if not (
                baseline_confirmed
                and isinstance(failure, TransportError)
                and failure.code is not ErrorCode.CLEANUP_ERROR
                and not failure.secondary_cleanup_failed
            ):
                self._state = SessionState.TAINTED
            raise
        return acquired

    def close(self, operation: Callable[[], None], /) -> None:
        if self._state is not SessionState.CLOSED:
            self._state = SessionState.CLOSED
            operation()
