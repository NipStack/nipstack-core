"""Acquire one Collection's raw inputs, returning only after applicable close."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from time import monotonic_ns
from types import MappingProxyType

from nipstack_core.connectors._contracts import Session, SessionState
from nipstack_core.connectors._failures import TransportError
from nipstack_core.connectors._registry import ResolvedConnector
from nipstack_core.connectors._text import AcquiredText
from nipstack_core.connectors._timeouts import (
    SessionOptions,
    TimeoutPolicyError,
    TimeoutSource,
    resolve_action_timeout,
    resolve_session_options,
)
from nipstack_core.contracts.artifacts import RawArtifact
from nipstack_core.contracts.authentication import NoAuth
from nipstack_core.contracts.connection_target import ConnectionTarget, SSHEndpoint
from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.events import EventKind, ExecutionControl
from nipstack_core.contracts.identities import ProfileIdentity, _validate_utc
from nipstack_core.contracts.operational_errors import (
    DiagnosticCode,
    ErrorCode,
    ErrorStage,
    NipStackCoreDiagnostic,
    NipStackCoreError,
    RetryHint,
)
from nipstack_core.contracts.requests import CollectionRequest
from nipstack_core.planning._planner import ExecutionPlan, build_execution_plan
from nipstack_core.planning._resolver import SelectionResolutionError
from nipstack_core.profiles.actions import ActionDefinition

from ._composition import TransportComposition
from ._observation import CollectionObserver, ObservationClockFault, ObservationFault

_Outcome = RawArtifact | NipStackCoreError
_LOOKUP_ERRORS = {
    "UNKNOWN": ErrorCode.PROFILE_NOT_FOUND,
    "INVALID": ErrorCode.PROFILE_INVALID,
    "CONFLICT": ErrorCode.PROFILE_INVALID,
    "UNAVAILABLE": ErrorCode.PROFILE_UNAVAILABLE,
}


@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeLimits:
    """Independent raw acquisition and structured-data retention limits."""

    max_artifact_bytes: int = 8 * 1024**2
    max_collection_raw_bytes: int = 32 * 1024**2
    max_feature_data_bytes: int = 8 * 1024**2
    max_collection_feature_data_bytes: int = 64 * 1024**2

    def __post_init__(self) -> None:
        for value in (
            self.max_artifact_bytes,
            self.max_collection_raw_bytes,
            self.max_feature_data_bytes,
            self.max_collection_feature_data_bytes,
        ):
            if type(value) is not int or value <= 0:
                raise NipStackCoreUsageError("Runtime byte limits must be positive integers.")


_DEFAULT_LIMITS = RuntimeLimits()


def _utc_now() -> datetime:
    return datetime.now(UTC)


class CollectionClock:
    """Per-Collection time sources; the caller may reuse them after acquisition."""

    __slots__ = ("_utc", "_monotonic", "_last_utc", "_last_ns")

    def __init__(
        self,
        *,
        utc_now: Callable[[], datetime] = _utc_now,
        monotonic_now: Callable[[], int] = monotonic_ns,
    ) -> None:
        self._utc = utc_now
        self._monotonic = monotonic_now
        self._last_utc: datetime | None = None
        self._last_ns: int | None = None

    def now(self) -> datetime:
        current = _validate_utc(self._utc(), "Acquisition timestamp")
        if self._last_utc is None or current > self._last_utc:
            self._last_utc = current
        return self._last_utc

    def ticks(self) -> int:
        current = self._monotonic()
        if type(current) is not int or (self._last_ns is not None and current < self._last_ns):
            raise RuntimeError("Invalid Collection monotonic time.")
        self._last_ns = current
        return current


class FingerprintState(Enum):
    NOT_REQUIRED = "NOT_REQUIRED"
    UNCONFIRMED = "UNCONFIRMED"
    CONFIRMED = "CONFIRMED"


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class AcquisitionReport:
    """An immutable handoff; a planned ID without an outcome was not attempted."""

    profile_identity: ProfileIdentity = field(repr=False)
    plan: ExecutionPlan | None = field(repr=False)
    outcomes: Mapping[str, _Outcome] = field(repr=False)
    fingerprint: FingerprintState | None
    stop_cause: NipStackCoreError | None
    diagnostics: tuple[NipStackCoreDiagnostic, ...]
    processing_blocked: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "outcomes", MappingProxyType(dict(self.outcomes)))

    @property
    def processing_eligible(self) -> bool:
        return (
            self.plan is not None
            and not self.processing_blocked
            and self.fingerprint in (FingerprintState.NOT_REQUIRED, FingerprintState.CONFIRMED)
        )


@dataclass(slots=True)
class _Progress:
    plan: ExecutionPlan | None = None
    outcomes: dict[str, _Outcome] = field(default_factory=dict)
    fingerprint: FingerprintState | None = None
    stop_cause: NipStackCoreError | None = None
    diagnostics: list[NipStackCoreDiagnostic] = field(default_factory=list)
    processing_blocked: bool = False
    observer: CollectionObserver | None = None

    def record_defect(self) -> None:
        if self.stop_cause is None:
            self.stop_cause = _internal_error()
        self.processing_blocked = True

    def emit(
        self,
        kind: EventKind,
        /,
        *,
        action_id: str | None = None,
        error_code: ErrorCode | None = None,
        duration_ms: float | None = None,
    ) -> None:
        if self.observer is not None:
            self.observer.emit(
                kind,
                action_id=action_id,
                error_code=error_code,
                duration_ms=duration_ms,
            )


def acquire(
    request: CollectionRequest,
    /,
    *,
    composition: TransportComposition,
    limits: RuntimeLimits = _DEFAULT_LIMITS,
    clock: CollectionClock | None = None,
    observer: CollectionObserver | None = None,
) -> AcquisitionReport:
    """Run the internal acquisition phase, without processing or exposing raw content."""
    if not isinstance(request, CollectionRequest):
        raise NipStackCoreUsageError("Acquisition requires a CollectionRequest.")
    if not isinstance(composition, TransportComposition) or not isinstance(limits, RuntimeLimits):
        raise NipStackCoreUsageError("Acquisition requires TransportComposition and RuntimeLimits.")
    if clock is None:
        clock = CollectionClock()
    elif not isinstance(clock, CollectionClock):
        raise NipStackCoreUsageError("Acquisition requires a CollectionClock.")

    progress = _Progress(observer=observer)
    if observer is not None:
        progress.diagnostics = observer.diagnostics
    timeout_source: TimeoutSource | None = None
    try:
        if observer is not None and observer.failed:
            raise ObservationFault("Collection observation failed before acquisition.")
        resolved = _plan_and_resolve(request, composition, progress)
        plan = progress.plan
        if resolved is not None and plan is not None:
            try:
                options, actions = _resolve_timeouts(request, composition, plan, resolved)
            except TimeoutPolicyError as failure:
                timeout_source = failure.source
            else:
                _run_session(request, resolved, options, actions, progress, limits, clock)
    except (MemoryError, ObservationClockFault):
        raise
    except Exception:
        progress.record_defect()

    if timeout_source == "CONNECTOR_DEFAULT":
        raise NipStackCoreUsageError("The effective Connector default timeout exceeds its ceiling.")
    if timeout_source == "TARGET":
        progress.stop_cause = _error(ErrorCode.TARGET_INVALID, ErrorStage.CONNECTION)
    elif timeout_source in ("PROFILE", "ACTION"):
        progress.stop_cause = _error(ErrorCode.PROFILE_INVALID, ErrorStage.PROFILE)
    elif timeout_source is not None:
        progress.record_defect()

    plan = progress.plan
    return AcquisitionReport(
        profile_identity=(
            plan.profile_identity
            if plan is not None
            else ProfileIdentity(profile_id=request.profile_id)
        ),
        plan=plan,
        outcomes=progress.outcomes,
        fingerprint=progress.fingerprint,
        stop_cause=progress.stop_cause,
        diagnostics=tuple(progress.diagnostics),
        processing_blocked=progress.processing_blocked,
    )


def _plan_and_resolve(
    request: CollectionRequest, composition: TransportComposition, progress: _Progress
) -> ResolvedConnector | None:
    try:
        planned = build_execution_plan(
            composition.profiles, profile_id=request.profile_id, selection=request.selection
        )
    except SelectionResolutionError:
        progress.stop_cause = _error(ErrorCode.SELECTION_INVALID, ErrorStage.PLANNING)
        return None
    if not isinstance(planned, ExecutionPlan):
        progress.stop_cause = _error(_LOOKUP_ERRORS[planned.status], ErrorStage.PROFILE)
        return None

    progress.plan = planned
    progress.fingerprint = (
        FingerprintState.NOT_REQUIRED
        if planned.fingerprint_action_id is None
        else FingerprintState.UNCONFIRMED
    )
    if progress.observer is not None:
        progress.observer.profile_id = planned.profile.loaded.definition.profile_id
        progress.emit(EventKind.PLAN_READY)
    try:
        return composition.resolve_transport(planned.profile, target=request.target)
    except TransportError as failure:
        if (
            failure.code is not ErrorCode.TARGET_INVALID
            or failure.stage is not ErrorStage.CONNECTION
        ):
            raise
        progress.stop_cause = _transport_error(failure)
        return None


def _resolve_timeouts(
    request: CollectionRequest,
    composition: TransportComposition,
    plan: ExecutionPlan,
    resolved: ResolvedConnector,
) -> tuple[SessionOptions, tuple[tuple[ActionDefinition, float], ...]]:
    definition = plan.profile.loaded.definition
    connection = definition.connection
    limits = composition.transport_limits
    options = resolve_session_options(
        target=request.target, connection=connection, defaults=resolved.defaults, limits=limits
    )
    actions = tuple(definition.actions[action_id] for action_id in plan.action_ids)
    return options, tuple(
        (
            action,
            resolve_action_timeout(
                action,
                target=request.target,
                connection=connection,
                defaults=resolved.defaults,
                limits=limits,
            ),
        )
        for action in actions
    )


def _run_session(
    request: CollectionRequest,
    resolved: ResolvedConnector,
    options: SessionOptions,
    actions: tuple[tuple[ActionDefinition, float], ...],
    progress: _Progress,
    limits: RuntimeLimits,
    clock: CollectionClock,
) -> None:
    plan = progress.plan
    if plan is None:
        raise RuntimeError("Acquisition requires an execution plan.")
    progress.stop_cause = _checkpoint(request.execution_control)
    if progress.stop_cause is not None:
        return
    if _insecure(request.target):
        progress.diagnostics.append(
            NipStackCoreDiagnostic(
                code=DiagnosticCode.INSECURE_TRANSPORT, stage=ErrorStage.CONNECTION
            )
        )
    try:
        session = resolved.connector.open(
            target=request.target, selector=resolved.selector, options=options
        )
    except TransportError as failure:
        if failure.stage is not ErrorStage.CONNECTION:
            raise
        progress.stop_cause = _transport_error(failure)
        if failure.secondary_cleanup_failed:
            progress.diagnostics.append(_cleanup_diagnostic(failure.code))
        return

    primary: BaseException | None = None
    try:
        _run_actions(session, request.execution_control, plan, actions, progress, limits, clock)
    except BaseException as caught:
        primary = caught
    # Defer translation until close so two unexpected failures keep their order.
    close_failure: Exception | None = None
    diagnostic = None
    try:
        diagnostic = _close(session)
    except Exception as caught:
        close_failure = caught
    if close_failure is not None:
        if primary is not None and not isinstance(primary, Exception):
            primary.add_note("Session close also failed.")
            raise primary
        if isinstance(primary, (MemoryError, ObservationClockFault)):
            raise primary
        if isinstance(close_failure, MemoryError):
            raise close_failure
        diagnostic = _cleanup_diagnostic(ErrorCode.INTERNAL_ERROR)
        progress.record_defect()
    if diagnostic is not None:
        if primary is not None and not isinstance(primary, Exception):
            primary.add_note("Session close also failed.")
        else:
            progress.diagnostics.append(diagnostic)
    can_observe_close = primary is None or (
        isinstance(primary, Exception)
        and not isinstance(primary, (MemoryError, ObservationClockFault))
    )
    if can_observe_close and progress.observer is not None and progress.observer.active:
        cause = None if diagnostic is None else ErrorCode(diagnostic.context["cause_code"])
        try:
            progress.emit(EventKind.SESSION_CLOSED, error_code=cause)
        except ObservationFault:
            progress.record_defect()
    if close_failure is not None:
        if isinstance(primary, Exception):
            raise ExceptionGroup(
                "Acquisition and Session close both failed.", [primary, close_failure]
            )
        raise close_failure
    if primary is not None:
        raise primary


def _run_actions(
    session: Session,
    control: ExecutionControl | None,
    plan: ExecutionPlan,
    actions: tuple[tuple[ActionDefinition, float], ...],
    progress: _Progress,
    limits: RuntimeLimits,
    clock: CollectionClock,
) -> None:
    _require_state(session, SessionState.OPEN)
    progress.emit(EventKind.SESSION_OPENED)
    connection = plan.profile.loaded.definition.connection
    try:
        session.setup(connection.session_setup)
    except TransportError as failure:
        if (
            failure.stage is not ErrorStage.SESSION_SETUP
            or session.state is not SessionState.TAINTED
        ):
            raise
        progress.stop_cause = _transport_error(failure)
        return
    _require_state(session, SessionState.READY)

    remaining = limits.max_collection_raw_bytes
    fingerprint = plan.profile.loaded.definition.fingerprint
    for action, timeout in actions:
        action_id = action.action_id
        if action_id in progress.outcomes:
            raise RuntimeError("A planned Action must be acquired at most once.")
        progress.stop_cause = _checkpoint(control)
        if progress.stop_cause is not None:
            return
        is_fingerprint = action_id == plan.fingerprint_action_id
        progress.emit(EventKind.ACTION_STARTED, action_id=action_id)
        outcome, size, stop, duration = _execute_action(
            session,
            action,
            timeout,
            progress,
            clock,
            limits.max_artifact_bytes,
            remaining,
            fingerprint=is_fingerprint,
        )
        progress.outcomes[action_id] = outcome
        remaining -= size
        code = None
        if isinstance(outcome, NipStackCoreError):
            code = outcome.code
            if stop or is_fingerprint:
                progress.stop_cause = outcome
        progress.emit(
            EventKind.ACTION_FINISHED, action_id=action_id, error_code=code, duration_ms=duration
        )
        if is_fingerprint:
            if isinstance(outcome, RawArtifact):
                source = outcome.content
                if fingerprint is None or not isinstance(source, str):
                    raise RuntimeError("Fingerprint acquisition must provide source text.")
                if not all(item in source for item in fingerprint.include) or any(
                    item in source for item in fingerprint.exclude
                ):
                    code = ErrorCode.FINGERPRINT_MISMATCH
                    progress.stop_cause = _error(code, ErrorStage.FINGERPRINT)
                else:
                    progress.fingerprint = FingerprintState.CONFIRMED
            progress.emit(EventKind.FINGERPRINT_FINISHED, action_id=action_id, error_code=code)
        if progress.stop_cause is not None:
            return


def _execute_action(
    session: Session,
    action: ActionDefinition,
    timeout: float,
    progress: _Progress,
    clock: CollectionClock,
    artifact_limit: int,
    remaining: int,
    *,
    fingerprint: bool,
) -> tuple[_Outcome, int, bool, float | None]:
    observer = progress.observer
    ticks = clock.ticks if observer is None else observer.ticks
    start = ticks()
    duration = None
    try:
        try:
            acquired = session.execute(action, timeout=timeout)
        except MemoryError:
            raise
        except Exception as failure:
            if observer is not None and observer.active:
                duration = (ticks() - start) / 1_000_000
            if not isinstance(failure, TransportError):
                raise
            state = session.state
            if (
                failure.stage not in (ErrorStage.ACTION, ErrorStage.CLEANUP)
                or state not in (SessionState.READY, SessionState.TAINTED)
                or (
                    (failure.stage is ErrorStage.CLEANUP or failure.secondary_cleanup_failed)
                    and state is not SessionState.TAINTED
                )
            ):
                raise
            if failure.secondary_cleanup_failed:
                progress.diagnostics.append(_cleanup_diagnostic(failure.code))
            return (
                _transport_error(failure, stage=ErrorStage.FINGERPRINT if fingerprint else None),
                0,
                state is SessionState.TAINTED,
                duration,
            )
        duration = (ticks() - start) / 1_000_000
        acquired_at = clock.now() if observer is None else observer.now()
        return _retain_action(
            session,
            action,
            acquired,
            acquired_at,
            duration,
            artifact_limit,
            remaining,
            fingerprint=fingerprint,
        )
    except (MemoryError, ObservationClockFault):
        raise
    except Exception:
        error = _internal_error()
        progress.outcomes[action.action_id] = error
        progress.record_defect()
        progress.emit(
            EventKind.ACTION_FINISHED,
            action_id=action.action_id,
            error_code=error.code,
            duration_ms=duration,
        )
        if fingerprint:
            progress.emit(
                EventKind.FINGERPRINT_FINISHED, action_id=action.action_id, error_code=error.code
            )
        raise


def _retain_action(
    session: Session,
    action: ActionDefinition,
    acquired: AcquiredText,
    acquired_at: datetime,
    duration: float,
    artifact_limit: int,
    remaining: int,
    *,
    fingerprint: bool,
) -> tuple[_Outcome, int, bool, float]:
    _require_state(session, SessionState.READY)
    if not isinstance(acquired, AcquiredText):
        raise RuntimeError("Successful acquisition must return AcquiredText.")
    # Keep the exact text without retaining any attributes on a str subclass.
    source = str.__str__(acquired.source)
    size = _utf8_size(source)
    stage = ErrorStage.FINGERPRINT if fingerprint else ErrorStage.ACTION
    if size > artifact_limit:
        return _error(ErrorCode.RESOURCE_LIMIT_EXCEEDED, stage), 0, False, duration
    if size > remaining:
        return _error(ErrorCode.RESOURCE_LIMIT_EXCEEDED, stage), 0, True, duration
    return (
        RawArtifact(
            artifact_id=action.action_id,
            action_id=action.action_id,
            kind=action.artifact.kind,
            content_type="text/plain",
            content=source,
            acquired_at=acquired_at,
            duration_ms=duration,
        ),
        size,
        False,
        duration,
    )


def _utf8_size(source: str) -> int:
    if source.isascii():
        return len(source)
    size = 0
    for character in source:
        point = ord(character)
        size += 1 + (point >= 0x80) + (point >= 0x800) + (point >= 0x10000)
    return size


def _checkpoint(control: ExecutionControl | None) -> NipStackCoreError | None:
    if control is None:
        return None
    try:
        cancelled = control.should_cancel()
    except MemoryError:
        raise
    except Exception:
        return _error(ErrorCode.EXECUTION_CONTROL_ERROR, ErrorStage.CANCELLATION)
    if cancelled is True:
        return _error(ErrorCode.CANCELLED, ErrorStage.CANCELLATION)
    if cancelled is False:
        return None
    return _error(ErrorCode.EXECUTION_CONTROL_ERROR, ErrorStage.CANCELLATION)


def _insecure(target: ConnectionTarget) -> bool:
    endpoint = target.endpoint
    if isinstance(endpoint, SSHEndpoint):
        return not endpoint.verify_host_key
    if endpoint.scheme == "https":
        return not endpoint.verify_tls
    return isinstance(target.authentication, NoAuth)


def _close(session: Session) -> NipStackCoreDiagnostic | None:
    try:
        session.close()
    except TransportError as failure:
        if failure.stage is not ErrorStage.CLEANUP or session.state is not SessionState.CLOSED:
            raise
        return _cleanup_diagnostic(failure.code)
    _require_state(session, SessionState.CLOSED)
    return None


def _require_state(session: Session, expected: SessionState) -> None:
    if session.state is not expected:
        raise RuntimeError("The Session did not enter its required state.")


def _error(code: ErrorCode, stage: ErrorStage) -> NipStackCoreError:
    return NipStackCoreError(code=code, stage=stage, retry_hint=RetryHint.NEVER)


def _internal_error() -> NipStackCoreError:
    return NipStackCoreError(code=ErrorCode.INTERNAL_ERROR, stage=ErrorStage.INTERNAL)


def _transport_error(
    failure: TransportError, *, stage: ErrorStage | None = None
) -> NipStackCoreError:
    return NipStackCoreError(
        code=failure.code, stage=stage or failure.stage, retry_hint=failure.retry_hint
    )


def _cleanup_diagnostic(cause: ErrorCode) -> NipStackCoreDiagnostic:
    return NipStackCoreDiagnostic(
        code=DiagnosticCode.CLEANUP_FAILED,
        stage=ErrorStage.CLEANUP,
        context={"cause_code": cause.value},
    )
