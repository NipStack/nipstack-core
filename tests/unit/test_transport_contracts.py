"""Qualify the shared offline mechanisms, not a concrete transport."""

import traceback
from collections.abc import Callable
from dataclasses import FrozenInstanceError, replace
from itertools import product
from math import inf, nan, nextafter
from typing import NoReturn

import pytest

from nipstack_core import (
    ConnectionTarget,
    ErrorCode,
    ErrorStage,
    HTTPEndpoint,
    NipStackCoreUsageError,
    NoAuth,
    RetryHint,
)
from nipstack_core.connectors._contracts import SessionLifecycle, SessionState
from nipstack_core.connectors._failures import TransportError, raise_after_cleanup
from nipstack_core.connectors._text import AcquiredText, action_decode_error
from nipstack_core.connectors._timeouts import (
    ConnectorTimeoutDefaults,
    SessionOptions,
    TimeoutPolicyError,
    TransportLimits,
    http_action_connect_budget,
    resolve_action_timeout,
    resolve_session_options,
)
from nipstack_core.profiles import (
    ArtifactDefinition,
    CLIActionDefinition,
    ConnectionDefinition,
    HTTPActionDefinition,
    HTTPRequestDefinition,
)

_DEFAULTS = ConnectorTimeoutDefaults(connect_timeout=2.5, operation_timeout=4.5)
_LIMITS = TransportLimits(
    max_connect_timeout=5,
    max_operation_timeout=8,
    exceptional_cleanup_timeout=1,
    max_source_bytes=12,
)
_TARGET = ConnectionTarget(endpoint=HTTPEndpoint(host="test.invalid"), authentication=NoAuth())
_CONNECTION = ConnectionDefinition(connector="http")
_ARTIFACT = ArtifactDefinition(kind="sample")
_HTTP = HTTPActionDefinition(
    action_id="read", request=HTTPRequestDefinition(path="/sample"), artifact=_ARTIFACT
)
_CLI = CLIActionDefinition(action_id="read", command="sentinel command", artifact=_ARTIFACT)


def _raise(error: BaseException) -> NoReturn:
    raise error


def _noop() -> None:
    pass


def _unexpected(*args: object) -> NoReturn:
    raise AssertionError("A forbidden operation reached the probe")


def _acquired(source: str = "null") -> AcquiredText:
    return AcquiredText(source, action_type="cli", max_source_bytes=8)


@pytest.mark.parametrize("state", SessionState)
@pytest.mark.parametrize("method", ["setup", "execute", "close"])
def test_shared_lifecycle_guard_transition_table(state: SessionState, method: str) -> None:
    guard = SessionLifecycle("ssh")
    if state is SessionState.READY:
        guard.setup(_noop)
    elif state is SessionState.TAINTED:
        failed = TransportError(ErrorCode.SESSION_SETUP_ERROR, ErrorStage.SESSION_SETUP)
        with pytest.raises(TransportError) as error:
            guard.setup(lambda: _raise(failed))
        assert error.value is failed
    elif state is SessionState.CLOSED:
        guard.close(_noop)
    assert guard.state is state

    if method == "setup":
        if state is SessionState.OPEN:
            guard.setup(_noop)  # Empty setup is still explicit.
            assert guard.state is SessionState.READY
        else:
            with pytest.raises(RuntimeError, match="requires OPEN"):
                guard.setup(_unexpected)
            assert guard.state is state
    elif method == "execute":
        if state is SessionState.READY:
            source = _acquired()
            assert guard.execute(_CLI, lambda _: source) is source
        else:
            with pytest.raises(RuntimeError, match="requires READY"):
                guard.execute(_CLI, _unexpected)
        assert guard.state is state
    else:
        closed = []
        guard.close(lambda: closed.append(True))
        guard.close(_unexpected)
        assert closed == ([] if state is SessionState.CLOSED else [True])
        assert guard.state is SessionState.CLOSED


@pytest.mark.parametrize("failure_kind", ["isolated", "uncertain", "cleanup", "secondary", "bug"])
def test_action_state_after_failure_depends_on_baseline(failure_kind: str) -> None:
    guard = SessionLifecycle("ssh")
    guard.setup(_noop)
    with pytest.raises(RuntimeError, match="transport family"):
        guard.execute(_HTTP, _unexpected)
    assert guard.state is SessionState.READY
    failure: BaseException
    if failure_kind == "cleanup":
        failure = TransportError(ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP)
    elif failure_kind == "bug":
        failure = LookupError("internal defect")
    else:
        failure = TransportError(
            ErrorCode.COMMAND_ERROR,
            ErrorStage.ACTION,
            secondary_cleanup_failed=failure_kind == "secondary",
        )

    def fail(confirm: Callable[[], None]) -> NoReturn:
        if failure_kind != "uncertain":
            confirm()
        raise failure

    with pytest.raises(type(failure)) as raised:
        guard.execute(_CLI, fail)
    assert raised.value is failure
    if failure_kind == "isolated":
        assert guard.state is SessionState.READY
        assert guard.execute(_CLI, lambda _: _acquired()).source == "null"
    else:
        assert guard.state is SessionState.TAINTED
        with pytest.raises(RuntimeError, match="requires READY"):
            guard.execute(_CLI, _unexpected)


def test_later_close_failure_is_separate_and_not_replayed() -> None:
    guard = SessionLifecycle("ssh")
    guard.setup(_noop)
    previous = guard.execute(_CLI, lambda _: _acquired("previous"))
    main = TransportError(ErrorCode.COMMAND_ERROR, ErrorStage.ACTION)
    with pytest.raises(TransportError) as acquisition:
        guard.execute(_CLI, lambda _: _raise(main))
    assert acquisition.value is main
    failed = TransportError(ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP)
    with pytest.raises(TransportError) as close:
        guard.close(lambda: _raise(failed))
    assert close.value is failed and not main.secondary_cleanup_failed
    assert guard.state is SessionState.CLOSED and previous.source == "previous"
    guard.close(_unexpected)


def test_transport_error_matrix_is_closed_and_retry_hint_is_derived() -> None:
    allowed = {
        "CONNECTION": (
            "TARGET_INVALID AUTHENTICATION_ERROR RESOURCE_LIMIT_EXCEEDED "
            "API_ERROR CONNECTION_ERROR CONNECTION_TIMEOUT OPERATION_TIMEOUT"
        ).split(),
        "SESSION_SETUP": "RESOURCE_LIMIT_EXCEEDED SESSION_SETUP_ERROR OPERATION_TIMEOUT".split(),
        "ACTION": (
            "AUTHENTICATION_ERROR RESOURCE_LIMIT_EXCEEDED COMMAND_ERROR API_ERROR "
            "OPERATION_TIMEOUT CONNECTION_ERROR CONNECTION_TIMEOUT"
        ).split(),
        "CLEANUP": ["CLEANUP_ERROR"],
    }
    never = {"TARGET_INVALID", "AUTHENTICATION_ERROR", "RESOURCE_LIMIT_EXCEEDED", "CLEANUP_ERROR"}
    for code, stage, secondary in product(ErrorCode, ErrorStage, (False, True)):
        supported = code.value in allowed.get(stage.value, ())
        if secondary:
            supported &= stage.value in ("CONNECTION", "ACTION") and code.value != "TARGET_INVALID"
        if not supported:
            with pytest.raises(NipStackCoreUsageError, match="classification"):
                TransportError(code, stage, secondary_cleanup_failed=secondary)
            continue
        failure = TransportError(code, stage, secondary_cleanup_failed=secondary)
        assert (failure.code, failure.stage, failure.secondary_cleanup_failed) == (
            code,
            stage,
            secondary,
        )
        assert failure.retry_hint is (RetryHint.NEVER if code.value in never else RetryHint.UNKNOWN)
    for args in (
        ("sentinel", ErrorStage.ACTION, False),
        (ErrorCode.COMMAND_ERROR, "sentinel", False),
        (ErrorCode.COMMAND_ERROR, ErrorStage.ACTION, 1),
    ):
        with pytest.raises(NipStackCoreUsageError, match="classification") as error:
            TransportError(args[0], args[1], secondary_cleanup_failed=args[2])
        assert "sentinel" not in str(error.value)


@pytest.mark.parametrize(
    ("code", "stage"),
    [
        (ErrorCode.AUTHENTICATION_ERROR, ErrorStage.CONNECTION),
        (ErrorCode.COMMAND_ERROR, ErrorStage.ACTION),
    ],
)
def test_expected_double_failure_keeps_primary_classification(
    code: ErrorCode, stage: ErrorStage
) -> None:
    primary = TransportError(code, stage)
    secondary = TransportError(ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP)
    with pytest.raises(TransportError) as caught:
        raise_after_cleanup(primary, lambda: _raise(secondary))
    failure = caught.value
    assert (failure.code, failure.stage, failure.retry_hint) == (code, stage, primary.retry_hint)
    assert failure.secondary_cleanup_failed and not primary.secondary_cleanup_failed
    assert failure.__context__ is None and failure.__cause__ is None


def test_action_expiration_stays_a_failure_after_one_successful_cleanup() -> None:
    primary = TransportError(ErrorCode.OPERATION_TIMEOUT, ErrorStage.ACTION)
    guard = SessionLifecycle("ssh")
    guard.setup(_noop)
    calls = []

    def run(confirm: Callable[[], None]) -> NoReturn:
        def clean() -> None:
            calls.append("exit")
            confirm()

        raise_after_cleanup(primary, clean)

    with pytest.raises(TransportError) as caught:
        guard.execute(_CLI, run)
    assert caught.value is primary and calls == ["exit"]
    assert guard.state is SessionState.READY


@pytest.mark.parametrize(
    "primary",
    [
        TransportError(ErrorCode.TARGET_INVALID, ErrorStage.CONNECTION),
        TransportError(ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP),
        TransportError(ErrorCode.COMMAND_ERROR, ErrorStage.ACTION, secondary_cleanup_failed=True),
    ],
)
def test_inapplicable_secondary_cleanup_fails_before_operation(primary: TransportError) -> None:
    with pytest.raises(RuntimeError, match="cannot have a secondary cleanup") as invalid:
        raise_after_cleanup(primary, _unexpected)
    assert invalid.value.__cause__ is primary


def test_wrong_cleanup_classification_is_an_invariant_not_an_expected_pair() -> None:
    primary = TransportError(ErrorCode.COMMAND_ERROR, ErrorStage.ACTION)
    incorrectly_classified = TransportError(ErrorCode.OPERATION_TIMEOUT, ErrorStage.ACTION)
    with pytest.raises(ExceptionGroup) as error:
        raise_after_cleanup(primary, lambda: _raise(incorrectly_classified))
    first, second = error.value.exceptions
    assert first is primary and isinstance(second, RuntimeError)
    assert second.__cause__ is incorrectly_classified


@pytest.mark.parametrize(
    "primary_expected,secondary_expected", [(False, False), (True, False), (False, True)]
)
def test_unexpected_failures_propagate_or_group_in_original_order(
    primary_expected: bool, secondary_expected: bool
) -> None:
    primary = (
        TransportError(ErrorCode.COMMAND_ERROR, ErrorStage.ACTION)
        if primary_expected
        else LookupError("private primary")
    )
    secondary = (
        TransportError(ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP)
        if secondary_expected
        else ValueError("private cleanup")
    )
    with pytest.raises(type(primary)) as single:
        raise_after_cleanup(primary, _noop)
    assert single.value is primary
    with pytest.raises(ExceptionGroup) as grouped:
        raise_after_cleanup(primary, lambda: _raise(secondary))
    assert grouped.value.exceptions == (primary, secondary)
    assert "private" not in str(grouped.value)


@pytest.mark.parametrize("signal_type", [KeyboardInterrupt, SystemExit])
def test_process_control_signals_are_not_relabelled_or_grouped(
    signal_type: type[KeyboardInterrupt] | type[SystemExit],
) -> None:
    first = signal_type()
    with pytest.raises(signal_type) as primary:
        raise_after_cleanup(first, lambda: _raise(ValueError("sentinel")))
    assert primary.value is first
    assert primary.value.__notes__ == ["Transport cleanup also failed."]
    assert primary.value.__context__ is None

    during_cleanup = signal_type()
    with pytest.raises(signal_type) as cleanup:
        raise_after_cleanup(RuntimeError("original"), lambda: _raise(during_cleanup))
    assert cleanup.value is during_cleanup

    guard = SessionLifecycle("http")
    guard.setup(_noop)
    with pytest.raises(signal_type):
        guard.execute(_HTTP, lambda _: _raise(first))
    assert guard.state is SessionState.TAINTED


@pytest.mark.parametrize(
    ("primary", "secondary", "winner"),
    [
        (MemoryError, ValueError, MemoryError),
        (ValueError, MemoryError, MemoryError),
        (MemoryError, MemoryError, MemoryError),
        (KeyboardInterrupt, MemoryError, KeyboardInterrupt),
        (MemoryError, SystemExit, SystemExit),
    ],
)
def test_memory_error_cleanup_precedence(primary, secondary, winner) -> None:
    first, second = primary(), secondary()
    calls = []

    def close() -> None:
        calls.append("close")
        raise second

    with pytest.raises(winner) as caught:
        raise_after_cleanup(first, close)
    assert caught.value is (first if primary is winner else second)
    assert calls == ["close"]


def test_normalized_decoding_error_does_not_retain_caught_exception() -> None:
    def adapter_probe() -> None:
        try:
            b"sentinel-sensitive-response\xff".decode("utf-8")
        except UnicodeDecodeError:
            failure = action_decode_error("http")
        else:
            raise AssertionError("Expected decoding failure")
        raise failure

    with pytest.raises(TransportError) as error:
        adapter_probe()
    failure = error.value
    assert failure.code is ErrorCode.API_ERROR and failure.stage is ErrorStage.ACTION
    assert failure.__cause__ is failure.__context__ is None
    assert getattr(failure, "__notes__", ()) == ()
    for display in (
        str(failure),
        repr(failure),
        repr(failure.args),
        "".join(traceback.format_exception_only(failure)),
    ):
        assert "sentinel" not in display


@pytest.mark.parametrize("bad", [True, None, 0, -1, nan, inf, 10**400, "sentinel"])
def test_required_durations_reject_invalid_numeric_values(bad: object) -> None:
    with pytest.raises(NipStackCoreUsageError, match="timeout") as error:
        replace(_DEFAULTS, connect_timeout=bad)
    assert "sentinel" not in str(error.value)
    with pytest.raises(NipStackCoreUsageError, match="timeout"):
        replace(_LIMITS, max_operation_timeout=bad)
    with pytest.raises(NipStackCoreUsageError, match="timeout"):
        SessionOptions(
            connect_timeout=1,
            session_operation_timeout=1,
            exceptional_cleanup_timeout=bad,
            max_source_bytes=8,
        )


@pytest.mark.parametrize("bad", [False, 0, -1, 8.0, None])
def test_invalid_size_limit_is_not_inferred_or_coerced(bad: object) -> None:
    with pytest.raises(NipStackCoreUsageError, match="positive integer"):
        replace(_LIMITS, max_source_bytes=bad)


def test_configuration_is_immutable_and_exceptional_budget_must_fit() -> None:
    with pytest.raises(NipStackCoreUsageError, match="operation ceiling"):
        replace(_LIMITS, exceptional_cleanup_timeout=nextafter(8.0, inf))
    limits = replace(_LIMITS, exceptional_cleanup_timeout=8)
    defaults = replace(_DEFAULTS, connect_timeout=2)
    options = resolve_session_options(
        target=_TARGET, connection=_CONNECTION, defaults=defaults, limits=limits
    )
    assert type(options.connect_timeout) is type(options.exceptional_cleanup_timeout) is float
    for obj, name in (
        (defaults, "connect_timeout"),
        (limits, "max_source_bytes"),
        (options, "connect_timeout"),
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(obj, name, 1)


@pytest.mark.parametrize(
    ("target", "profile", "action", "expected"),
    [
        ((None, None), (None, None), None, (2.5, 4.5, 4.5)),
        ((None, None), (2, 3), None, (2, 3, 3)),
        ((1.5, 2.5), (2, 3), None, (1.5, 2.5, 2.5)),
        ((5, 8), (6, 9), 7, (5, 8, 7)),
        ((None, None), (5, 8), 8, (5, 8, 8)),
    ],
)
def test_first_defined_timeouts_and_exact_option_transmission(
    target: tuple[float | None, float | None],
    profile: tuple[float | None, float | None],
    action: float | None,
    expected: tuple[float, float, float],
) -> None:
    kwargs = {
        "target": replace(_TARGET, connect_timeout=target[0], operation_timeout=target[1]),
        "connection": replace(
            _CONNECTION, connect_timeout=profile[0], operation_timeout=profile[1]
        ),
        "defaults": _DEFAULTS,
        "limits": _LIMITS,
    }
    call = []

    def open_probe(*, options: SessionOptions) -> None:
        call.append(options)

    def execute_probe(*, timeout: float) -> None:
        call.append(timeout)

    options = resolve_session_options(**kwargs)
    normal = resolve_action_timeout(replace(_HTTP, operation_timeout=action), **kwargs)
    open_probe(options=options)
    execute_probe(timeout=normal)
    assert call == [options, normal]
    assert (options.connect_timeout, options.session_operation_timeout, normal) == expected
    assert (options.exceptional_cleanup_timeout, options.max_source_bytes) == (1, 12)


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("TARGET", "CONNECTION"),
        ("TARGET", "OPERATION"),
        ("PROFILE", "CONNECTION"),
        ("PROFILE", "OPERATION"),
        ("CONNECTOR_DEFAULT", "CONNECTION"),
        ("CONNECTOR_DEFAULT", "OPERATION"),
        ("ACTION", "OPERATION"),
    ],
)
def test_effective_override_rejected_at_first_excess_before_open(source: str, kind: str) -> None:
    field = "connect_timeout" if kind == "CONNECTION" else "operation_timeout"
    over = nextafter(
        _LIMITS.max_connect_timeout if kind == "CONNECTION" else _LIMITS.max_operation_timeout, inf
    )
    target = replace(_TARGET, **{field: over}) if source == "TARGET" else _TARGET
    definition = replace(_CONNECTION, **{field: over}) if source == "PROFILE" else _CONNECTION
    defaults = replace(_DEFAULTS, **{field: over}) if source == "CONNECTOR_DEFAULT" else _DEFAULTS
    with pytest.raises(TimeoutPolicyError) as failure:
        options = resolve_session_options(
            target=target, connection=definition, defaults=defaults, limits=_LIMITS
        )
        action = replace(_HTTP, operation_timeout=over)
        timeout = resolve_action_timeout(
            action, target=target, connection=definition, defaults=defaults, limits=_LIMITS
        )
        _unexpected(options, timeout)
    assert (failure.value.source, failure.value.kind) == (source, kind)
    assert str(over) not in str(failure.value)


def test_masked_connector_default_and_target_override_are_only_rejected_if_selected() -> None:
    kwargs = {
        "target": replace(_TARGET, operation_timeout=9),
        "connection": _CONNECTION,
        "defaults": replace(_DEFAULTS, operation_timeout=10),
        "limits": _LIMITS,
    }
    assert resolve_action_timeout(replace(_HTTP, operation_timeout=8), **kwargs) == 8
    with pytest.raises(TimeoutPolicyError) as failure:
        resolve_session_options(**kwargs)
    assert failure.value.source == "TARGET"


@pytest.mark.parametrize(
    "remaining,expected",
    [
        (1.25, ErrorCode.OPERATION_TIMEOUT),
        (2.5, ErrorCode.OPERATION_TIMEOUT),
        (3, ErrorCode.CONNECTION_TIMEOUT),
    ],
)
def test_http_action_connect_budget_respects_remaining_deadline(
    remaining: float, expected: ErrorCode
) -> None:
    options = resolve_session_options(
        target=_TARGET, connection=_CONNECTION, defaults=_DEFAULTS, limits=_LIMITS
    )
    assert http_action_connect_budget(options, remaining=remaining) == (
        min(2.5, remaining),
        expected,
    )
    with pytest.raises(TransportError) as expired:
        http_action_connect_budget(options, remaining=0)
    assert (expired.value.code, expired.value.stage) == (
        ErrorCode.OPERATION_TIMEOUT,
        ErrorStage.ACTION,
    )


@pytest.mark.parametrize(
    "source,action_type",
    [
        ("", "cli"),
        ("null", "http"),
        (' \n{"sample":"value"}\n ', "cli"),
        ("plain\r\ntext", "http"),
        ("A\u00e9\u20ac\U0001f642", "http"),
    ],
)
def test_acquired_text_preserves_exact_string_at_inclusive_utf8_boundary(
    source: str, action_type: str
) -> None:
    size = len(source.encode("utf-8"))
    acquired = AcquiredText(source, action_type=action_type, max_source_bytes=max(1, size))
    assert acquired.source is source and repr(acquired) == "AcquiredText()"
    with pytest.raises(FrozenInstanceError):
        acquired.source = "different"
    if size > 1:
        with pytest.raises(TransportError) as limited:
            AcquiredText(source, action_type=action_type, max_source_bytes=size - 1)
        assert (limited.value.code, limited.value.stage) == (
            ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            ErrorStage.ACTION,
        )


@pytest.mark.parametrize(
    "action_type,code", [("cli", ErrorCode.COMMAND_ERROR), ("http", ErrorCode.API_ERROR)]
)
def test_unicode_error_precedes_size_and_wrong_type_is_an_invariant(
    action_type: str, code: ErrorCode
) -> None:
    for invalid in ("\ud800", "oversized sentinel \U0001f642\udfff"):
        with pytest.raises(TransportError) as failure:
            AcquiredText(invalid, action_type=action_type, max_source_bytes=1)
        assert (failure.value.code, failure.value.stage) == (code, ErrorStage.ACTION)
        assert "sentinel" not in str(failure.value)
    with pytest.raises(RuntimeError, match="must be text"):
        AcquiredText(b"sentinel", action_type=action_type, max_source_bytes=8)
