"""Exclusive NX-OS CLI acquisition backed by the native Netmiko driver."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from time import monotonic
from typing import Protocol

from netmiko.exceptions import (
    ConnectionException,
    NetmikoAuthenticationException,
    NetmikoTimeoutException,
    ReadException,
    ReadTimeout,
    WriteException,
)
from paramiko import AuthenticationException, SSHException

from nipstack_core.contracts.authentication import SSHKeyAuth, UsernamePasswordAuth
from nipstack_core.contracts.connection_target import ConnectionTarget, SSHEndpoint
from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.identities import _validate_text
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage
from nipstack_core.profiles.actions import ActionDefinition, CLIActionDefinition

from .._capabilities import SSHDriver, SSHProvider
from .._contracts import SessionLifecycle, SessionState
from .._failures import TransportError, raise_after_cleanup
from .._text import AcquiredText
from .._timeouts import ConnectorTimeoutDefaults, SessionOptions, _seconds
from ._netmiko import NetmikoNXOS, SSHAuthentication

_DRIVERS = {"cisco_nxos": "cisco_nxos"}
_PROVIDER = SSHProvider(
    provider_id="ssh",
    drivers={
        "cisco_nxos": SSHDriver(
            auth_kinds={"username_password", "ssh_key"},
            operations={"session_setup", "context_enter", "context_exit"},
            source_text=True,
        )
    },
)

_PROMPT = r"(?:^|\n)[A-Za-z0-9_.-]+[>#][ \t]*\Z"
_DIAGNOSTIC = re.compile(
    r"\n*(?:[ \t]*\^[ \t]*\n)?"
    r"(?:% Incomplete command|% Invalid input detected at '\^' marker\.)[ \t]*\n*"
)
_LINK_ERRORS = (OSError, EOFError, SSHException, ConnectionException, ReadException, WriteException)


class _Backend(Protocol):
    def connect(self, timeout: float) -> None: ...
    def prepare(self) -> None: ...
    def find_prompt(self, *, pattern: str) -> str: ...
    def send_command(
        self,
        command_string: str,
        *,
        expect_string: str,
        read_timeout: float,
        use_textfsm: bool,
        use_ttp: bool,
        use_genie: bool,
    ) -> object: ...
    def finish(self, *, synchronized: bool) -> None: ...


def _new_backend(
    *,
    device_type: str,
    endpoint: SSHEndpoint,
    authentication: SSHAuthentication,
    remaining: Callable[[], float],
    blocking_timeout: float,
) -> _Backend:
    return NetmikoNXOS(
        device_type=device_type,
        endpoint=endpoint,
        authentication=authentication,
        remaining=remaining,
        blocking_timeout=blocking_timeout,
    )


class _Budget:
    def __init__(self, clock: Callable[[], float], timeout: float) -> None:
        self._clock = clock
        self._end = clock() + timeout

    def remaining(self, stage: ErrorStage) -> float:
        remaining = self._end - self._clock()
        if remaining <= 0:
            code = {
                ErrorStage.CONNECTION: ErrorCode.CONNECTION_TIMEOUT,
                ErrorStage.CLEANUP: ErrorCode.CLEANUP_ERROR,
            }.get(stage, ErrorCode.OPERATION_TIMEOUT)
            raise TransportError(code, stage)
        return remaining


def _finish(
    backend: _Backend, *, synchronized: bool, timeout: float, clock: Callable[[], float]
) -> None:
    budget = _Budget(clock, timeout)
    try:
        backend.finish(synchronized=synchronized)
    except _LINK_ERRORS:
        pass
    else:
        budget.remaining(ErrorStage.CLEANUP)
        return
    raise TransportError(ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP)


def _open_cli(backend: _Backend, remaining: Callable[[], float]) -> str:
    try:
        backend.connect(remaining())
        remaining()
        backend.prepare()
        remaining()
        prompt = _find_prompt(backend, _PROMPT)
        remaining()
    except (NetmikoAuthenticationException, AuthenticationException):
        code = ErrorCode.AUTHENTICATION_ERROR
    except (ReadTimeout, TimeoutError):
        code = ErrorCode.CONNECTION_TIMEOUT
    except NetmikoTimeoutException as failure:
        code = (
            ErrorCode.CONNECTION_TIMEOUT
            if isinstance(failure.__context__, TimeoutError)
            else ErrorCode.CONNECTION_ERROR
        )
    except _LINK_ERRORS:
        code = ErrorCode.CONNECTION_ERROR
    else:
        if prompt is not None:
            return prompt
        code = ErrorCode.CONNECTION_ERROR
    raise TransportError(code, ErrorStage.CONNECTION)


def _find_prompt(backend: _Backend, pattern: str) -> str | None:
    try:
        prompt = backend.find_prompt(pattern=pattern)
    except ValueError:
        # Native find_prompt may fail to find any nonempty prompt.
        return None
    return prompt if re.fullmatch(pattern, prompt) else None


class SSHConnector:
    def __init__(
        self, *, timeouts: ConnectorTimeoutDefaults, _clock: Callable[[], float] = monotonic
    ) -> None:
        if not isinstance(timeouts, ConnectorTimeoutDefaults):
            raise NipStackCoreUsageError("SSH requires explicit connector timeout defaults.")
        self._timeouts = timeouts
        self._clock = _clock

    @property
    def provider(self) -> SSHProvider:
        return _PROVIDER

    @property
    def timeouts(self) -> ConnectorTimeoutDefaults:
        return self._timeouts

    def open(
        self, *, target: ConnectionTarget, selector: str, options: SessionOptions
    ) -> SSHSession:
        if (
            not isinstance(selector, str)
            or selector not in _DRIVERS
            or not isinstance(options, SessionOptions)
        ):
            raise NipStackCoreUsageError("The SSH driver or session options are not supported.")
        if not isinstance(target, ConnectionTarget):
            raise NipStackCoreUsageError("SSH requires a ConnectionTarget.")
        endpoint, auth = target.endpoint, target.authentication
        if not isinstance(endpoint, SSHEndpoint) or not isinstance(
            auth, (UsernamePasswordAuth, SSHKeyAuth)
        ):
            raise TransportError(ErrorCode.TARGET_INVALID, ErrorStage.CONNECTION)
        budget = _Budget(self._clock, options.connect_timeout)

        def remaining() -> float:
            return budget.remaining(ErrorStage.CONNECTION)

        backend = _new_backend(
            device_type=_DRIVERS[selector],
            endpoint=endpoint,
            authentication=auth,
            remaining=remaining,
            blocking_timeout=min(options.connect_timeout, options.session_operation_timeout),
        )
        try:
            baseline = _open_cli(backend, remaining)
            return SSHSession(backend, baseline, options, self._clock)
        except BaseException as caught:
            failure = caught
        raise_after_cleanup(
            failure,
            lambda: _finish(
                backend,
                synchronized=False,
                timeout=options.exceptional_cleanup_timeout,
                clock=self._clock,
            ),
        )


class SSHSession:
    def __init__(
        self,
        backend: _Backend,
        baseline: str,
        options: SessionOptions,
        clock: Callable[[], float],
        /,
    ) -> None:
        self._backend = backend
        self._baseline = baseline
        self._options = options
        self._clock = clock
        self._lifecycle = SessionLifecycle("ssh")
        self._normal_prompt = rf"{re.escape(baseline)}[ \t]*\Z"
        host, terminator = baseline[:-1], baseline[-1]
        self._context_prompt = (
            rf"{re.escape(host)}(?:\([A-Za-z0-9_.-]+\))?{re.escape(terminator)}[ \t]*\Z"
        )

    @property
    def state(self) -> SessionState:
        return self._lifecycle.state

    def setup(self, commands: Sequence[str], /) -> None:
        def run() -> None:
            if not isinstance(commands, Sequence) or isinstance(commands, (str, bytes)):
                raise NipStackCoreUsageError("SSH setup requires a sequence of complete commands.")
            for command in commands:
                _validate_text(command, "command")
            if not commands:
                return
            stage = ErrorStage.SESSION_SETUP
            budget = _Budget(self._clock, self._options.session_operation_timeout)
            for command in commands:
                source = self._command(command, self._context_prompt, budget, stage)
                if _DIAGNOSTIC.fullmatch(source):
                    raise TransportError(ErrorCode.SESSION_SETUP_ERROR, stage)
            if not self._at_baseline(budget, stage):
                raise TransportError(ErrorCode.SESSION_SETUP_ERROR, stage)

        self._lifecycle.setup(run)

    def execute(self, action: ActionDefinition, /, *, timeout: float) -> AcquiredText:
        def run(confirm: Callable[[], None]) -> AcquiredText:
            if not isinstance(action, CLIActionDefinition):
                raise RuntimeError("SSH requires a CLI Action.")
            budget = _Budget(self._clock, _seconds(timeout))
            return self._execute(action, budget, confirm)

        return self._lifecycle.execute(action, run)

    def _execute(
        self, action: CLIActionDefinition, budget: _Budget, confirm: Callable[[], None]
    ) -> AcquiredText:
        stage = ErrorStage.ACTION
        context = action.context
        exit_commands = () if context is None else context.exit
        prompt = self._normal_prompt if context is None else self._context_prompt
        if context is not None:
            for command in context.enter:
                result = self._command(command, prompt, budget, stage)
                if _DIAGNOSTIC.fullmatch(result):
                    self._reject_command(exit_commands, budget, confirm)
        source = self._command(action.command, prompt, budget, stage)
        if _DIAGNOSTIC.fullmatch(source):
            if context is not None:
                self._reject_command(exit_commands, budget, confirm)
            confirm()  # Native send_command matched the exact baseline.
            raise TransportError(ErrorCode.COMMAND_ERROR, stage)
        if exit_commands:
            self._exit(exit_commands, budget)
        if context is not None and not self._at_baseline(budget, stage):
            raise TransportError(ErrorCode.COMMAND_ERROR, stage)
        try:
            acquired = AcquiredText(
                source, action_type="cli", max_source_bytes=self._options.max_source_bytes
            )
        except TransportError:
            confirm()
            raise
        budget.remaining(stage)
        return acquired

    def _reject_command(
        self,
        exit_commands: Sequence[str],
        budget: _Budget,
        confirm: Callable[[], None],
    ) -> None:
        stage = ErrorStage.ACTION
        primary = TransportError(ErrorCode.COMMAND_ERROR, stage)

        def observe(window: _Budget) -> str | None:
            try:
                return self._read_prompt(window, stage)
            except TransportError:
                # A failed verification is not a failed declared exit.
                return None

        def restore() -> None:
            window = (
                _Budget(self._clock, self._options.exceptional_cleanup_timeout)
                if exit_commands
                else budget
            )
            prompt = observe(window)
            if prompt is not None and prompt != self._baseline and exit_commands:
                try:
                    first_timeout = window.remaining(stage)
                except TransportError:
                    return  # Expiry before the first exit is not failed cleanup.
                self._exit(exit_commands, window, first_timeout=first_timeout)
                prompt = observe(window)
            if prompt == self._baseline:
                confirm()

        raise_after_cleanup(primary, restore)

    def _exit(
        self, commands: Sequence[str], budget: _Budget, *, first_timeout: float | None = None
    ) -> None:
        stage = ErrorStage.CLEANUP
        remaining = (
            first_timeout if first_timeout is not None else budget.remaining(ErrorStage.ACTION)
        )
        for index, command in enumerate(commands):
            if index:
                remaining = budget.remaining(stage)
            result = self._command(
                command, self._context_prompt, budget, stage, remaining=remaining
            )
            if _DIAGNOSTIC.fullmatch(result):
                raise TransportError(ErrorCode.CLEANUP_ERROR, stage)

    def _at_baseline(self, budget: _Budget, stage: ErrorStage) -> bool:
        return self._read_prompt(budget, stage) == self._baseline

    def _read_prompt(self, budget: _Budget, stage: ErrorStage) -> str | None:
        budget.remaining(stage)
        try:
            prompt = _find_prompt(self._backend, rf"(?:^|\n){self._context_prompt}")
        except (ReadTimeout, TimeoutError):
            code = ErrorCode.OPERATION_TIMEOUT
        except _LINK_ERRORS:
            code = ErrorCode.CONNECTION_ERROR
        else:
            budget.remaining(stage)
            return prompt
        raise _phase_error(code, stage)

    def _command(
        self,
        command: str,
        prompt: str,
        budget: _Budget,
        stage: ErrorStage,
        *,
        remaining: float | None = None,
    ) -> str:
        if remaining is None:
            remaining = budget.remaining(stage)
        try:
            result = self._backend.send_command(
                command,
                # Netmiko first reads the echo alone; it must not match as a prompt.
                expect_string=rf"\n{prompt}",
                read_timeout=remaining,
                use_textfsm=False,
                use_ttp=False,
                use_genie=False,
            )
        except (ReadTimeout, TimeoutError):
            code = ErrorCode.OPERATION_TIMEOUT
        except UnicodeError:
            code = ErrorCode.COMMAND_ERROR
        except _LINK_ERRORS:
            code = ErrorCode.CONNECTION_ERROR
        else:
            budget.remaining(stage)
            if not isinstance(result, str):
                raise RuntimeError("Netmiko CLI must return text.")
            return result
        raise _phase_error(code, stage)

    def close(self) -> None:
        synchronized = self.state in (SessionState.OPEN, SessionState.READY)
        self._lifecycle.close(
            lambda: _finish(
                self._backend,
                synchronized=synchronized,
                timeout=self._options.session_operation_timeout,
                clock=self._clock,
            )
        )


def _phase_error(code: ErrorCode, stage: ErrorStage) -> TransportError:
    if stage is ErrorStage.CLEANUP:
        code = ErrorCode.CLEANUP_ERROR
    elif stage is ErrorStage.SESSION_SETUP and code is not ErrorCode.OPERATION_TIMEOUT:
        code = ErrorCode.SESSION_SETUP_ERROR
    return TransportError(code, stage)
