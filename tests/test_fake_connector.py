"""Qualify the checkout-only Fake against the 70A transport contracts."""

from collections.abc import Mapping, Sequence
from dataclasses import FrozenInstanceError, replace
from types import MappingProxyType
from typing import Literal

import pytest
from fakes.connector import ActionScript, FakeConnector, FakeSession, Fault, Scenario, Step

from nipstack_core import (
    ConnectionTarget,
    ErrorCode,
    ErrorStage,
    HTTPEndpoint,
    NipStackCoreUsageError,
    NoAuth,
    RetryHint,
    SecretValue,
    SSHEndpoint,
    UsernamePasswordAuth,
)
from nipstack_core.connectors._capabilities import (
    HTTPProvider,
    HTTPStrategy,
    SSHDriver,
    SSHProvider,
)
from nipstack_core.connectors._contracts import Connector, Session, SessionState
from nipstack_core.connectors._failures import TransportError
from nipstack_core.connectors._timeouts import ConnectorTimeoutDefaults, SessionOptions
from nipstack_core.profiles import (
    ArtifactDefinition,
    CLIActionDefinition,
    CLIContextDefinition,
    HTTPActionDefinition,
    HTTPRequestDefinition,
)

_OPTIONS = SessionOptions(
    connect_timeout=3,
    session_operation_timeout=7,
    exceptional_cleanup_timeout=2,
    max_source_bytes=12,
)
_ARTIFACT = ArtifactDefinition(kind="sample")
_CLI = CLIActionDefinition(action_id="read", command="sentinel_command", artifact=_ARTIFACT)
_HTTP = HTTPActionDefinition(
    action_id="read", request=HTTPRequestDefinition(path="/sentinel_url"), artifact=_ARTIFACT
)
_SSH_TARGET = ConnectionTarget(
    endpoint=SSHEndpoint(host="sentinel-host.invalid"),
    authentication=UsernamePasswordAuth(
        username="sentinel_user", password=SecretValue("sentinel_secret")
    ),
)
_HTTP_TARGET = ConnectionTarget(
    endpoint=HTTPEndpoint(host="sentinel-host.invalid"), authentication=NoAuth()
)
_OK = ActionScript(source="null", baseline="preserved")


def _fake(scenario: Scenario, family: Literal["ssh", "http"] = "ssh") -> FakeConnector:
    provider: SSHProvider | HTTPProvider
    if family == "ssh":
        provider = SSHProvider(
            provider_id="ssh_probe",
            drivers={
                "test": SSHDriver(
                    auth_kinds={"username_password"}, operations=set(), source_text=True
                )
            },
        )
    else:
        provider = HTTPProvider(
            provider_id="http_probe",
            strategies={
                "test": HTTPStrategy(
                    auth_kind="no_auth", request_forms={"get": set()}, source_text=True
                )
            },
        )
    return FakeConnector(
        provider=provider,
        timeouts=ConnectorTimeoutDefaults(connect_timeout=1, operation_timeout=1),
        scenario=scenario,
    )


def _open(connector: Connector, *, options: SessionOptions = _OPTIONS) -> FakeSession:
    target = _SSH_TARGET if isinstance(connector.provider, SSHProvider) else _HTTP_TARGET
    session: Session = connector.open(target=target, selector="test", options=options)
    assert isinstance(session, FakeSession) and session.state is SessionState.OPEN
    return session


def _ready(
    actions: Mapping[str, ActionScript | Sequence[ActionScript]],
    *,
    family: Literal["ssh", "http"] = "ssh",
    options: SessionOptions = _OPTIONS,
) -> FakeSession:
    connector = _fake(Scenario(actions=actions, connect=Step()), family)
    session = _open(connector, options=options)
    session.setup(())
    return session


def _effects(session: FakeSession) -> list[tuple[str, int | None, float | None]]:
    return [
        (event.operation, event.ordinal, event.budget)
        for event in session.journal
        if event.kind == "effect"
    ]


def _cli(
    *, enter: Sequence[str] = (), exit: Sequence[str] = (), action_id: str = "read"
) -> CLIActionDefinition:
    return replace(_CLI, action_id=action_id, context=CLIContextDefinition(enter=enter, exit=exit))


def test_interleaved_sessions_own_cursors_and_journal_and_do_not_deduplicate() -> None:
    first_step = ActionScript(source="one", baseline="preserved")
    outcomes = [first_step, ActionScript(source="two", baseline="preserved")]
    scripts: dict[str, ActionScript | Sequence[ActionScript]] = {"read": outcomes, "other": _OK}
    scenario = Scenario(actions=scripts, connect=Step())
    outcomes.clear()
    scripts.clear()
    connector = _fake(scenario)
    first, second = _open(connector), _open(connector)
    assert first is not second
    first.setup(())
    previous = first.journal
    assert second.journal == ()
    with pytest.raises(RuntimeError, match="requires READY"):
        second.execute(_CLI, timeout=4)
    second.setup(())

    assert first.execute(_CLI, timeout=4).source == "one"
    assert second.execute(_CLI, timeout=4).source == "one"
    for _ in range(2):
        assert first.execute(replace(_CLI, action_id="other"), timeout=4).source == "null"
    assert first.execute(_CLI, timeout=4).source == "two"
    assert previous == first.journal[:1] and previous[0].operation == "setup"
    with pytest.raises(AssertionError, match="is exhausted"):
        first.execute(_CLI, timeout=4)
    assert first.state is SessionState.TAINTED
    assert second.execute(_CLI, timeout=4).source == "two"
    assert second.state is SessionState.READY
    first.close()
    assert second.state is SessionState.READY
    second.close()
    assert [
        (event.kind, event.action_id) for event in first.journal if event.action_id is not None
    ] == [
        ("call", "read"),
        ("effect", "read"),
        ("call", "other"),
        ("effect", "other"),
        ("call", "other"),
        ("effect", "other"),
        ("call", "read"),
        ("effect", "read"),
        ("call", "read"),
    ]
    assert isinstance(scenario.actions, MappingProxyType)
    with pytest.raises(FrozenInstanceError):
        first.journal[-1].budget = 100  # type: ignore[misc]
    assert [event.operation for event in connector.journal if event.kind == "call"] == [
        "open",
        "open",
    ]


@pytest.mark.parametrize("case", ["unknown", "inconsistent", "missing_source"])
def test_unexpected_scenario_fails_without_implicit_success(case: str) -> None:
    if case == "unknown":
        scripts, expected = {}, "No outcome"
    elif case == "inconsistent":
        scripts = {
            "read": ActionScript(source="unused", exit=(Step(),), baseline="restored_by_exit")
        }
        expected = "does not match"
    else:
        scripts, expected = {"read": ActionScript(baseline="preserved")}, "requires explicit source"
    session = _ready(scripts)
    with pytest.raises(AssertionError, match=expected):
        session.execute(_CLI, timeout=4)
    assert session.state is SessionState.TAINTED
    assert [entry[0] for entry in _effects(session)] == (
        ["main"] if case == "missing_source" else []
    )


def test_invalid_cleanup_classification_cannot_be_hidden_by_an_expired_step() -> None:
    session = _ready(
        {
            "read": ActionScript(
                source="not returned",
                exit=(Step(seconds=10, failure=ErrorCode.CONNECTION_TIMEOUT),),
                baseline="restored_by_exit",
            )
        }
    )
    with pytest.raises(NipStackCoreUsageError, match="classification is invalid"):
        session.execute(_cli(exit=("exit",)), timeout=4)
    assert session.state is SessionState.TAINTED and not _effects(session)


@pytest.mark.parametrize(
    ("connect", "authenticate", "partial", "cleanup", "code", "effects", "secondary"),
    [
        (
            Step(failure=ErrorCode.CONNECTION_ERROR),
            None,
            False,
            Step(),
            ErrorCode.CONNECTION_ERROR,
            ("connect",),
            False,
        ),
        (
            Step(seconds=4),
            None,
            True,
            Step(),
            ErrorCode.CONNECTION_TIMEOUT,
            ("connect", "open_cleanup"),
            False,
        ),
        (
            Step(),
            Step(failure=ErrorCode.AUTHENTICATION_ERROR),
            False,
            Step(),
            ErrorCode.AUTHENTICATION_ERROR,
            ("connect", "authenticate", "open_cleanup"),
            False,
        ),
        (
            Step(),
            Step(failure=ErrorCode.AUTHENTICATION_ERROR),
            False,
            Step(seconds=3),
            ErrorCode.AUTHENTICATION_ERROR,
            ("connect", "authenticate", "open_cleanup"),
            True,
        ),
    ],
)
def test_failed_open_retains_ownership_and_counts_attempts(
    connect: Step,
    authenticate: Step | None,
    partial: bool,
    cleanup: Step,
    code: ErrorCode,
    effects: tuple[str, ...],
    secondary: bool,
) -> None:
    connector = _fake(
        Scenario(
            actions={},
            connect=connect,
            authenticate=authenticate,
            partial_connect=partial,
            open_cleanup=cleanup,
        )
    )
    failures = []
    for _ in range(2):
        with pytest.raises(TransportError) as error:
            _open(connector)
        failure = error.value
        failures.append(failure)
        assert (failure.code, failure.stage, failure.secondary_cleanup_failed) == (
            code,
            ErrorStage.CONNECTION,
            secondary,
        )
        assert failure.retry_hint is (
            RetryHint.NEVER if code is ErrorCode.AUTHENTICATION_ERROR else RetryHint.UNKNOWN
        )
        assert failure.__context__ is None and failure.__cause__ is None
    assert failures[0] is not failures[1]
    assert [entry.operation for entry in connector.journal] == ["open", *effects] * 2
    assert [entry.budget for entry in connector.journal if entry.operation == "open_cleanup"] == (
        [2, 2] if "open_cleanup" in effects else []
    )


def test_setup_failure_close_failure_and_forbidden_attempts_are_distinct() -> None:
    session = _open(
        _fake(
            Scenario(
                actions={"read": _OK},
                connect=Step(),
                setup=(Step(seconds=2), Step(failure=ErrorCode.SESSION_SETUP_ERROR)),
                close=Step(failure=ErrorCode.CLEANUP_ERROR),
            )
        )
    )
    with pytest.raises(RuntimeError, match="requires READY"):
        session.execute(_CLI, timeout=4)
    with pytest.raises(TransportError) as setup:
        session.setup(("sentinel setup one", "sentinel setup two"))
    assert (setup.value.code, setup.value.stage) == (
        ErrorCode.SESSION_SETUP_ERROR,
        ErrorStage.SESSION_SETUP,
    )
    failed_state = session.state
    assert failed_state is SessionState.TAINTED
    with pytest.raises(RuntimeError, match="requires OPEN"):
        session.setup(())
    with pytest.raises(RuntimeError, match="requires READY"):
        session.execute(_CLI, timeout=4)
    with pytest.raises(TransportError) as close:
        session.close()
    assert (close.value.code, close.value.stage, close.value.retry_hint) == (
        ErrorCode.CLEANUP_ERROR,
        ErrorStage.CLEANUP,
        RetryHint.NEVER,
    )
    assert not setup.value.secondary_cleanup_failed
    session.close()
    with pytest.raises(RuntimeError, match="requires READY"):
        session.execute(_CLI, timeout=4)
    with pytest.raises(RuntimeError, match="requires OPEN"):
        session.setup(())
    assert session.state is SessionState.CLOSED
    assert _effects(session) == [("setup", 0, 7), ("setup", 1, 5), ("close", None, 7)]
    assert [entry.operation for entry in session.journal if entry.kind == "call"] == [
        "execute",
        "setup",
        "setup",
        "execute",
        "close",
        "close",
        "execute",
        "setup",
    ]
    assert "sentinel" not in repr(session.journal)


def test_wrong_family_and_repeated_setup_do_not_touch_script() -> None:
    session = _ready({"read": (_OK,)})
    with pytest.raises(RuntimeError, match="transport family"):
        session.execute(_HTTP, timeout=4)
    with pytest.raises(RuntimeError, match="requires OPEN"):
        session.setup(())
    assert session.state is SessionState.READY and not _effects(session)
    assert session.execute(_CLI, timeout=4).source == "null"


@pytest.mark.parametrize("safe", [True, False])
def test_partial_enter_never_runs_main_and_only_safe_exit_restores_baseline(safe: bool) -> None:
    script = ActionScript(
        source="not returned",
        enter=(Step(), Step(failure=ErrorCode.COMMAND_ERROR)),
        exit=(Step(),),
        cleanup_safe=safe,
        baseline="restored_by_exit",
    )
    session = _ready({"read": script, "other": _OK})
    action = _cli(enter=("first", "second"), exit=("undo",))
    with pytest.raises(TransportError) as entered:
        session.execute(action, timeout=4)
    assert (entered.value.code, entered.value.stage, entered.value.secondary_cleanup_failed) == (
        ErrorCode.COMMAND_ERROR,
        ErrorStage.ACTION,
        False,
    )
    assert _effects(session) == [("enter", 0, 4), ("enter", 1, 4)] + (
        [("exceptional_exit", 0, 2)] if safe else []
    )
    if safe:
        assert session.state is SessionState.READY
        assert session.execute(replace(_CLI, action_id="other"), timeout=4).source == "null"
    else:
        assert session.state is SessionState.TAINTED
        with pytest.raises(RuntimeError, match="requires READY"):
            session.execute(replace(_CLI, action_id="other"), timeout=4)


@pytest.mark.parametrize("where", ["enter_only", "exit_only", "both", "uncertain"])
def test_context_steps_follow_the_declared_operations_and_one_deadline(where: str) -> None:
    enter = ("first", "second") if where in ("enter_only", "both", "uncertain") else ()
    exit_commands = ("finish",) if where in ("exit_only", "both") else ()
    script = ActionScript(
        source="result",
        enter=tuple(Step(seconds=1) for _ in enter),
        main=Step(seconds=1),
        exit=tuple(Step(seconds=1) for _ in exit_commands),
        baseline="uncertain"
        if where == "uncertain"
        else ("restored_by_exit" if exit_commands else "preserved"),
    )
    session = _ready({"read": script})
    action = _cli(enter=enter, exit=exit_commands)
    if where == "uncertain":
        with pytest.raises(RuntimeError, match="confirmed baseline"):
            session.execute(action, timeout=6)
        assert session.state is SessionState.TAINTED
    else:
        assert session.execute(action, timeout=6).source == "result"
        assert session.state is SessionState.READY
    expected: list[tuple[str, int | None, float]] = [
        ("enter", index, 6 - index) for index in range(len(enter))
    ]
    expected.append(("main", None, 6 - len(enter)))
    if exit_commands:
        expected.append(("exit", 0, 5 - len(enter)))
    assert _effects(session) == expected


def test_uncertain_baseline_without_cleanup_preserves_the_expected_primary() -> None:
    session = _ready({"read": ActionScript(main=Step(failure=ErrorCode.COMMAND_ERROR))})
    with pytest.raises(TransportError) as caught:
        session.execute(_CLI, timeout=4)
    failure = caught.value
    assert (failure.code, failure.stage, failure.secondary_cleanup_failed) == (
        ErrorCode.COMMAND_ERROR,
        ErrorStage.ACTION,
        False,
    )
    assert session.state is SessionState.TAINTED
    assert _effects(session) == [("main", None, 4)]


@pytest.mark.parametrize("primary_fails", [True, False])
def test_failed_exit_invalidates_acquisition_and_is_never_repeated(primary_fails: bool) -> None:
    script = ActionScript(
        source=None if primary_fails else "never returned",
        main=Step(failure=ErrorCode.COMMAND_ERROR if primary_fails else None),
        exit=(Step(), Step(failure=ErrorCode.CLEANUP_ERROR), Step()),
        cleanup_safe=True,
        baseline="restored_by_exit",
    )
    connector = _fake(
        Scenario(
            actions={"other": _OK, "read": script},
            connect=Step(),
            close=Step(failure=ErrorCode.CLEANUP_ERROR),
        )
    )
    session = _open(connector)
    session.setup(())
    prior = session.execute(replace(_CLI, action_id="other"), timeout=4)
    with pytest.raises(TransportError) as action:
        session.execute(_cli(exit=("first", "fails", "unused")), timeout=4)
    failure = action.value
    assert (failure.code, failure.stage, failure.retry_hint, failure.secondary_cleanup_failed) == (
        (ErrorCode.COMMAND_ERROR, ErrorStage.ACTION, RetryHint.UNKNOWN, True)
        if primary_fails
        else (ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP, RetryHint.NEVER, False)
    )
    assert failure.__context__ is None and session.state is SessionState.TAINTED
    with pytest.raises(TransportError) as close:
        session.close()
    assert close.value is not failure and not close.value.secondary_cleanup_failed
    session.close()
    phase, budget = ("exceptional_exit", 2) if primary_fails else ("exit", 4)
    assert _effects(session) == [
        ("main", None, 4),
        ("main", None, 4),
        (phase, 0, budget),
        (phase, 1, budget),
        ("close", None, 7),
    ]
    assert prior.source == "null"


@pytest.mark.parametrize(
    ("timeout", "main_failure", "expected_code"),
    [(4, None, ErrorCode.OPERATION_TIMEOUT), (5, ErrorCode.COMMAND_ERROR, ErrorCode.COMMAND_ERROR)],
)
def test_main_failure_before_exit_can_restore_ready_but_cannot_return_text(
    timeout: float, main_failure: ErrorCode | None, expected_code: ErrorCode
) -> None:
    scenario = ActionScript(
        source="never returned" if main_failure is None else None,
        enter=(Step(seconds=2),),
        main=Step(seconds=2, failure=main_failure),
        exit=(Step(seconds=1),),
        cleanup_safe=True,
        baseline="restored_by_exit",
    )
    session = _ready({"read": scenario})
    with pytest.raises(TransportError) as action:
        session.execute(_cli(enter=("enter",), exit=("exit",)), timeout=timeout)
    assert (action.value.code, action.value.stage, action.value.secondary_cleanup_failed) == (
        expected_code,
        ErrorStage.ACTION,
        False,
    )
    assert session.state is SessionState.READY
    session.close()
    assert _effects(session) == [
        ("enter", 0, timeout),
        ("main", None, timeout - 2),
        ("exceptional_exit", 0, 2),
        ("close", None, 7),
    ]


def test_expiry_during_normal_exit_never_gets_a_second_cleanup_window() -> None:
    session = _ready(
        {
            "read": ActionScript(
                source="not returned",
                main=Step(seconds=2),
                exit=(Step(seconds=1), Step(seconds=1), Step()),
                cleanup_safe=True,
                baseline="restored_by_exit",
            )
        }
    )
    with pytest.raises(TransportError) as failure:
        session.execute(_cli(exit=("first", "expires", "unused")), timeout=4)
    assert (failure.value.code, failure.value.stage, failure.value.secondary_cleanup_failed) == (
        ErrorCode.CLEANUP_ERROR,
        ErrorStage.CLEANUP,
        False,
    )
    assert session.state is SessionState.TAINTED
    session.close()
    assert _effects(session) == [
        ("main", None, 4),
        ("exit", 0, 2),
        ("exit", 1, 1),
        ("close", None, 7),
    ]


@pytest.mark.parametrize(
    ("main", "cleanup", "expected"),
    [
        (ErrorCode.COMMAND_ERROR, Fault.DEFECT, (TransportError, RuntimeError)),
        (Fault.DEFECT, ErrorCode.CLEANUP_ERROR, (RuntimeError, TransportError)),
        (Fault.DEFECT, Fault.DEFECT, (RuntimeError, RuntimeError)),
        (Fault.INTERRUPT, ErrorCode.CLEANUP_ERROR, KeyboardInterrupt),
        (Fault.SYSTEM_EXIT, ErrorCode.CLEANUP_ERROR, SystemExit),
        (ErrorCode.COMMAND_ERROR, Fault.INTERRUPT, KeyboardInterrupt),
        (ErrorCode.COMMAND_ERROR, Fault.SYSTEM_EXIT, SystemExit),
    ],
)
def test_context_cleanup_does_not_relabel_defects_or_signals(
    main: ErrorCode | Fault,
    cleanup: ErrorCode | Fault,
    expected: tuple[type[Exception], type[Exception]] | type[BaseException],
) -> None:
    script = ActionScript(
        main=Step(failure=main),
        exit=(Step(failure=cleanup),),
        cleanup_safe=True,
        baseline="restored_by_exit",
    )
    session = _ready({"read": script})
    with pytest.raises(ExceptionGroup if isinstance(expected, tuple) else expected) as raised:
        session.execute(_cli(exit=("cleanup",)), timeout=4)
    if isinstance(expected, tuple):
        assert isinstance(raised.value, ExceptionGroup)
        assert tuple(type(error) for error in raised.value.exceptions) == expected
    elif main in (Fault.INTERRUPT, Fault.SYSTEM_EXIT):
        assert raised.value.__notes__ == ["Transport cleanup also failed."]
    assert session.state is SessionState.TAINTED
    assert [entry[0] for entry in _effects(session)] == ["main", "exceptional_exit"]


@pytest.mark.parametrize(
    ("timeout", "expected", "budget"),
    [
        (2, ErrorCode.OPERATION_TIMEOUT, 2),
        (3, ErrorCode.OPERATION_TIMEOUT, 3),
        (4, ErrorCode.CONNECTION_TIMEOUT, 3),
    ],
)
def test_http_deferred_connection_uses_real_tiebreak(
    timeout: float,
    expected: ErrorCode,
    budget: float,
) -> None:
    connector = _fake(
        Scenario(
            actions={
                "read": ActionScript(source="never returned", http_connect=Step(seconds=4)),
            }
        ),
        "http",
    )
    session = _open(connector)
    assert [event.operation for event in connector.journal] == ["open"]
    session.setup(())
    with pytest.raises(TransportError) as action:
        session.execute(_HTTP, timeout=timeout)
    assert (action.value.code, action.value.stage) == (expected, ErrorStage.ACTION)
    assert _effects(session) == [("action_connect", None, budget)]


def test_http_connect_spends_the_action_budget_without_reset_or_reconnect() -> None:
    connector = _fake(
        Scenario(
            actions={
                "read": ActionScript(
                    source="plain",
                    http_connect=Step(seconds=2),
                    main=Step(seconds=1),
                    baseline="preserved",
                )
            }
        ),
        "http",
    )
    session = _open(connector)
    session.setup(())
    assert session.execute(_HTTP, timeout=4).source == "plain"
    assert _effects(session) == [("action_connect", None, 3), ("main", None, 2)]
    with pytest.raises(AssertionError, match="not-yet-connected"):
        session.execute(_HTTP, timeout=4)
    assert _effects(session) == [("action_connect", None, 3), ("main", None, 2)]


@pytest.mark.parametrize("code", [ErrorCode.API_ERROR, ErrorCode.AUTHENTICATION_ERROR])
def test_http_api_and_established_auth_failure_are_distinct_and_fresh(code: ErrorCode) -> None:
    session = _ready(
        {"read": ActionScript(main=Step(failure=code), baseline="preserved")}, family="http"
    )
    errors = []
    for _ in range(2):
        with pytest.raises(TransportError) as error:
            session.execute(_HTTP, timeout=4)
        assert (error.value.code, error.value.stage, error.value.retry_hint) == (
            code,
            ErrorStage.ACTION,
            RetryHint.NEVER if code is ErrorCode.AUTHENTICATION_ERROR else RetryHint.UNKNOWN,
        )
        errors.append(error.value)
        assert session.state is SessionState.READY
    assert errors[0] is not errors[1]
    assert _effects(session) == [("main", None, 4)] * 2


@pytest.mark.parametrize("family", ["ssh", "http"])
def test_complete_unicode_text_and_normalized_failures_are_not_in_journals(
    family: Literal["ssh", "http"],
) -> None:
    action = _CLI if family == "ssh" else _HTTP
    decode_code = ErrorCode.COMMAND_ERROR if family == "ssh" else ErrorCode.API_ERROR
    sources = (
        "",
        "null",
        '{"x": 1}' if family == "ssh" else "plain text",
        " \n\u00e9\u20ac\U0001f642 ",
    )
    scripts = tuple(ActionScript(source=source, baseline="preserved") for source in sources) + (
        ActionScript(source="x" * 8 + "\U0001f642!", baseline="preserved"),
        ActionScript(source="sentinel oversized\ud800", baseline="preserved"),
        ActionScript(main=Step(failure=Fault.DECODE), baseline="preserved"),
    )
    session = _ready({"read": scripts}, family=family)
    for source in sources:
        acquired = session.execute(action, timeout=4)
        assert acquired.source is source and repr(acquired) == "AcquiredText()"
    for code in (ErrorCode.RESOURCE_LIMIT_EXCEEDED, decode_code, decode_code):
        with pytest.raises(TransportError) as action_error:
            session.execute(action, timeout=4)
        assert (action_error.value.code, action_error.value.stage) == (code, ErrorStage.ACTION)
        assert action_error.value.__context__ is None and action_error.value.__cause__ is None
        assert "sentinel" not in repr(action_error.value.args)
        assert session.state is SessionState.READY
    assert len(_effects(session)) == len(scripts)
    assert "sentinel" not in repr((session, session.journal, scripts))
