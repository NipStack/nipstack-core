"""Scripted transport test doubles; use the real 70A contracts and guards."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from sys import float_info
from types import MappingProxyType
from typing import Literal

from nipstack_core.connectors._capabilities import HTTPProvider, SSHProvider
from nipstack_core.connectors._contracts import SessionLifecycle, SessionState
from nipstack_core.connectors._failures import TransportError, raise_after_cleanup
from nipstack_core.connectors._text import AcquiredText, action_decode_error
from nipstack_core.connectors._timeouts import (
    ConnectorTimeoutDefaults,
    SessionOptions,
    _seconds,
    http_action_connect_budget,
)
from nipstack_core.contracts.connection_target import ConnectionTarget
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage
from nipstack_core.profiles.actions import ActionDefinition, CLIActionDefinition

_Family = Literal["ssh", "http"]
_Baseline = Literal["preserved", "restored_by_exit", "uncertain"]
_Operation = Literal[
    "open",
    "connect",
    "authenticate",
    "open_cleanup",
    "setup",
    "execute",
    "enter",
    "main",
    "exit",
    "exceptional_exit",
    "action_connect",
    "close",
]


class Fault(Enum):
    """Closed synthetic incidents, never live exception instances."""

    DEFECT = "defect"
    INTERRUPT = "interrupt"
    SYSTEM_EXIT = "system_exit"
    DECODE = "decode"


@dataclass(frozen=True, slots=True, kw_only=True)
class Step:
    seconds: float = 0
    failure: ErrorCode | Fault | None = None

    def __post_init__(self) -> None:
        if type(self.seconds) not in (int, float) or not 0 <= self.seconds <= float_info.max:
            raise AssertionError("A simulated duration must be nonnegative and finite.")
        if self.failure is not None and not isinstance(self.failure, (ErrorCode, Fault)):
            raise AssertionError("A simulated failure must use a supported incident value.")
        object.__setattr__(self, "seconds", float(self.seconds))


def _steps(items: Sequence[Step]) -> tuple[Step, ...]:
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise AssertionError("A scripted command sequence must contain steps.")
    result = tuple(items)
    if not all(type(item) is Step for item in result):
        raise AssertionError("A scripted command sequence must contain steps.")
    return result


@dataclass(frozen=True, slots=True, kw_only=True)
class ActionScript:
    """One Action invocation; baseline evidence describes operations that really ran."""

    source: str | None = field(default=None, repr=False)
    main: Step = Step()
    enter: Sequence[Step] = ()
    exit: Sequence[Step] = ()
    http_connect: Step | None = None
    cleanup_safe: bool = False
    baseline: _Baseline = "uncertain"

    def __post_init__(self) -> None:
        if self.source is not None and not isinstance(self.source, str):
            raise AssertionError("Scripted source must be text.")
        if type(self.main) is not Step or (
            self.http_connect is not None and type(self.http_connect) is not Step
        ):
            raise AssertionError("An Action script must use steps.")
        if self.source is not None and self.main.failure is not None:
            raise AssertionError("A failed main operation cannot supply source text.")
        if type(self.cleanup_safe) is not bool or self.baseline not in (
            "preserved",
            "restored_by_exit",
            "uncertain",
        ):
            raise AssertionError("Invalid simulated cleanup or baseline evidence.")
        object.__setattr__(self, "enter", _steps(self.enter))
        object.__setattr__(self, "exit", _steps(self.exit))
        if not self.exit and (self.cleanup_safe or self.baseline == "restored_by_exit"):
            raise AssertionError("Simulated exit evidence requires exit steps.")


@dataclass(frozen=True, slots=True, kw_only=True)
class Scenario:
    """One immutable script; tuple outcomes are finite, single outcomes repeat."""

    actions: Mapping[str, ActionScript | Sequence[ActionScript]] = field(repr=False)
    connect: Step | None = None
    authenticate: Step | None = None
    partial_connect: bool = False
    open_cleanup: Step = Step()
    setup: Sequence[Step] = ()
    close: Step = Step()

    def __post_init__(self) -> None:
        if type(self.partial_connect) is not bool or (
            self.connect is None and (self.authenticate is not None or self.partial_connect)
        ):
            raise AssertionError("Partial opening and authentication require a connection step.")
        if (
            any(
                item is not None and type(item) is not Step
                for item in (self.connect, self.authenticate)
            )
            or type(self.open_cleanup) is not Step
            or type(self.close) is not Step
        ):
            raise AssertionError("A Session scenario must use steps.")
        if not isinstance(self.actions, Mapping):
            raise AssertionError("Action scripts must be keyed by Action ID.")
        scripts: dict[str, ActionScript | tuple[ActionScript, ...]] = {}
        for action_id, script in self.actions.items():
            if type(action_id) is not str or not action_id:
                raise AssertionError("A scripted Action ID must be a nonempty string.")
            if type(script) is ActionScript:
                scripts[action_id] = script
            elif isinstance(script, Sequence) and not isinstance(script, (str, bytes)):
                outcomes = tuple(script)
                if not outcomes or not all(type(item) is ActionScript for item in outcomes):
                    raise AssertionError("A finite Action script must contain outcomes.")
                scripts[action_id] = outcomes
            else:
                raise AssertionError("A scripted Action requires an outcome or finite sequence.")
        object.__setattr__(self, "actions", MappingProxyType(scripts))
        object.__setattr__(self, "setup", _steps(self.setup))


@dataclass(frozen=True, slots=True, kw_only=True)
class JournalEntry:
    kind: Literal["call", "effect"]
    operation: _Operation
    action_id: str | None = field(default=None, repr=False)
    ordinal: int | None = None
    budget: float | None = None
    options: SessionOptions | None = None


def _validate_steps(
    steps: Sequence[Step],
    stage: ErrorStage,
    *,
    cli_command: bool = False,
    http_request: bool = False,
    response: bool = False,
) -> None:
    for step in steps:
        failure = step.failure
        if failure is Fault.DECODE and not response:
            raise AssertionError("The decoding incident requires an Action response.")
        if isinstance(failure, ErrorCode):
            if failure is ErrorCode.TARGET_INVALID:
                raise AssertionError("Target preflight cannot be scripted as a transport effect.")
            if failure is ErrorCode.API_ERROR and not http_request:
                raise AssertionError("An API error requires an HTTP request.")
            if failure is ErrorCode.COMMAND_ERROR and not cli_command:
                raise AssertionError("A command error requires a CLI operation.")
            TransportError(failure, stage)


def _effect(
    journal: list[JournalEntry],
    operation: _Operation,
    step: Step,
    budget: float,
    stage: ErrorStage,
    *,
    action_id: str | None = None,
    ordinal: int | None = None,
    timeout_code: ErrorCode = ErrorCode.OPERATION_TIMEOUT,
    action_type: Literal["cli", "http"] | None = None,
) -> float:
    if budget <= 0:
        raise TransportError(timeout_code, stage)
    journal.append(
        JournalEntry(
            kind="effect", operation=operation, action_id=action_id, ordinal=ordinal, budget=budget
        )
    )
    if step.seconds >= budget:
        raise TransportError(timeout_code, stage)
    failure = step.failure
    if failure is Fault.DEFECT:
        raise RuntimeError("Simulated transport defect.")
    if failure is Fault.INTERRUPT:
        raise KeyboardInterrupt
    if failure is Fault.SYSTEM_EXIT:
        raise SystemExit
    if failure is Fault.DECODE:
        assert action_type is not None
        raise action_decode_error(action_type)
    if isinstance(failure, ErrorCode):
        raise TransportError(failure, stage)
    return budget - step.seconds


class FakeConnector:
    """Reusable configuration, with a journal of opening attempts only."""

    def __init__(
        self,
        *,
        provider: SSHProvider | HTTPProvider,
        timeouts: ConnectorTimeoutDefaults,
        scenario: Scenario,
    ) -> None:
        self._provider = provider
        self._timeouts = timeouts
        self._scenario = scenario
        self._journal: list[JournalEntry] = []
        if isinstance(provider, SSHProvider) and scenario.connect is None:
            raise AssertionError("An SSH scenario requires an explicit connection step.")
        for step in (scenario.connect, scenario.authenticate):
            if step is not None:
                _validate_steps((step,), ErrorStage.CONNECTION)
        _validate_steps((scenario.open_cleanup, scenario.close), ErrorStage.CLEANUP)
        _validate_steps(scenario.setup, ErrorStage.SESSION_SETUP)

    @property
    def provider(self) -> SSHProvider | HTTPProvider:
        return self._provider

    @property
    def timeouts(self) -> ConnectorTimeoutDefaults:
        return self._timeouts

    @property
    def journal(self) -> tuple[JournalEntry, ...]:
        return tuple(self._journal)

    def open(
        self, *, target: ConnectionTarget, selector: str, options: SessionOptions
    ) -> "FakeSession":
        self._journal.append(JournalEntry(kind="call", operation="open", options=options))
        provider = self.provider
        family: _Family
        if isinstance(provider, SSHProvider):
            family, available = "ssh", selector in provider.drivers
        else:
            family, available = "http", selector in provider.strategies
        if not available:
            raise AssertionError("Opening requires an exact registered selector.")

        scenario = self._scenario
        owns_resources = scenario.partial_connect
        try:
            if scenario.connect is not None:
                _effect(
                    self._journal,
                    "connect",
                    scenario.connect,
                    options.connect_timeout,
                    ErrorStage.CONNECTION,
                    timeout_code=ErrorCode.CONNECTION_TIMEOUT,
                )
                owns_resources = True
            if scenario.authenticate is not None:
                _effect(
                    self._journal,
                    "authenticate",
                    scenario.authenticate,
                    options.session_operation_timeout,
                    ErrorStage.CONNECTION,
                )
        except BaseException as caught:
            primary = caught
        else:
            return FakeSession(family, options, scenario, connected=scenario.connect is not None)

        if owns_resources:

            def cleanup() -> None:
                _effect(
                    self._journal,
                    "open_cleanup",
                    scenario.open_cleanup,
                    options.exceptional_cleanup_timeout,
                    ErrorStage.CLEANUP,
                    timeout_code=ErrorCode.CLEANUP_ERROR,
                )

            raise_after_cleanup(primary, cleanup)
        raise primary


class FakeSession:
    """Per-open script cursors, logical state, and simulated operations."""

    def __init__(
        self,
        family: _Family,
        options: SessionOptions,
        scenario: Scenario,
        *,
        connected: bool,
    ) -> None:
        self._lifecycle = SessionLifecycle(family)
        self._options = options
        self._scenario = scenario
        self._connected = connected
        self._cursors: dict[str, int] = {}
        self._journal: list[JournalEntry] = []

    @property
    def state(self) -> SessionState:
        return self._lifecycle.state

    @property
    def journal(self) -> tuple[JournalEntry, ...]:
        return tuple(self._journal)

    def setup(self, commands: Sequence[str], /) -> None:
        budget = self._options.session_operation_timeout
        self._journal.append(JournalEntry(kind="call", operation="setup", budget=budget))

        def run() -> None:
            if len(commands) != len(self._scenario.setup):
                raise AssertionError("The setup script does not match declared commands.")
            remaining = budget
            for ordinal, step in enumerate(self._scenario.setup):
                remaining = _effect(
                    self._journal,
                    "setup",
                    step,
                    remaining,
                    ErrorStage.SESSION_SETUP,
                    ordinal=ordinal,
                )

        self._lifecycle.setup(run)

    def execute(self, action: ActionDefinition, /, *, timeout: float) -> AcquiredText:
        observed = (
            timeout if type(timeout) in (int, float) and 0 < timeout <= float_info.max else None
        )
        self._journal.append(
            JournalEntry(
                kind="call", operation="execute", action_id=action.action_id, budget=observed
            )
        )
        return self._lifecycle.execute(
            action, lambda confirm: self._run_action(action, _seconds(timeout), confirm)
        )

    def close(self) -> None:
        budget = self._options.session_operation_timeout
        self._journal.append(JournalEntry(kind="call", operation="close", budget=budget))

        def run() -> None:
            _effect(
                self._journal,
                "close",
                self._scenario.close,
                budget,
                ErrorStage.CLEANUP,
                timeout_code=ErrorCode.CLEANUP_ERROR,
            )

        self._lifecycle.close(run)

    def _outcome(self, action_id: str) -> ActionScript:
        script = self._scenario.actions.get(action_id)
        if script is None:
            raise AssertionError("No outcome is scripted for the Action.")
        if isinstance(script, ActionScript):
            return script
        index = self._cursors.get(action_id, 0)
        if index >= len(script):
            raise AssertionError("The finite Action script is exhausted.")
        self._cursors[action_id] = index + 1
        return script[index]

    def _run_action(
        self,
        action: ActionDefinition,
        remaining: float,
        confirm: Callable[[], None],
    ) -> AcquiredText:
        script = self._outcome(action.action_id)
        context = action.context if isinstance(action, CLIActionDefinition) else None
        if len(script.enter) != (len(context.enter) if context else 0) or len(script.exit) != (
            len(context.exit) if context else 0
        ):
            raise AssertionError("The context script does not match the declared context.")
        if script.http_connect is not None and (action.type != "http" or self._connected):
            raise AssertionError("A deferred connection requires a not-yet-connected HTTP Session.")
        if action.type == "http" and not self._connected and script.http_connect is None:
            raise AssertionError("The first HTTP Action requires an explicit connection step.")
        _validate_steps(script.enter, ErrorStage.ACTION, cli_command=True)
        _validate_steps(
            (script.main,),
            ErrorStage.ACTION,
            cli_command=action.type == "cli",
            http_request=action.type == "http",
            response=True,
        )
        _validate_steps(script.exit, ErrorStage.CLEANUP)
        if script.http_connect is not None:
            _validate_steps((script.http_connect,), ErrorStage.ACTION)

        def exit_context(operation: Literal["exit", "exceptional_exit"], budget: float) -> None:
            for ordinal, step in enumerate(script.exit):
                budget = _effect(
                    self._journal,
                    operation,
                    step,
                    budget,
                    ErrorStage.CLEANUP,
                    action_id=action.action_id,
                    ordinal=ordinal,
                    timeout_code=ErrorCode.CLEANUP_ERROR,
                )
            if script.baseline != "uncertain":
                confirm()

        try:
            if script.http_connect is not None:
                budget, timeout_code = http_action_connect_budget(
                    self._options, remaining=remaining
                )
                _effect(
                    self._journal,
                    "action_connect",
                    script.http_connect,
                    budget,
                    ErrorStage.ACTION,
                    action_id=action.action_id,
                    timeout_code=timeout_code,
                )
                remaining -= script.http_connect.seconds
                self._connected = True
            for ordinal, step in enumerate(script.enter):
                remaining = _effect(
                    self._journal,
                    "enter",
                    step,
                    remaining,
                    ErrorStage.ACTION,
                    action_id=action.action_id,
                    ordinal=ordinal,
                )
            remaining = _effect(
                self._journal,
                "main",
                script.main,
                remaining,
                ErrorStage.ACTION,
                action_id=action.action_id,
                action_type=action.type,
            )
        except BaseException as caught:
            primary = caught
        else:
            # Once normal exit starts, none of its failures can enter the exceptional exit path.
            if script.exit:
                exit_context("exit", remaining)
            elif script.baseline == "preserved":
                confirm()
            if script.baseline == "uncertain":
                raise RuntimeError("A successful simulated Action requires a confirmed baseline.")
            if script.source is None:
                raise AssertionError("A successful main operation requires explicit source text.")
            return AcquiredText(
                script.source,
                action_type=action.type,
                max_source_bytes=self._options.max_source_bytes,
            )

        if script.exit and script.cleanup_safe:
            raise_after_cleanup(
                primary,
                lambda: exit_context("exceptional_exit", self._options.exceptional_cleanup_timeout),
            )
        if script.baseline == "preserved":
            confirm()
        raise primary
