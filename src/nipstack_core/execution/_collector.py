"""Assemble one internal Collection result from acquired and locally processed data."""

from collections.abc import Mapping
from dataclasses import replace

from nipstack_core.contracts.artifacts import RawArtifact, RawArtifactPolicy
from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.events import EventKind
from nipstack_core.contracts.identities import ExecutionMetadata, _validate_text
from nipstack_core.contracts.json_data import JSONDocument
from nipstack_core.contracts.operational_errors import (
    _TECHNICAL_ID,
    ErrorCode,
    ErrorStage,
    NipStackCoreError,
    RetryHint,
)
from nipstack_core.contracts.requests import CollectionRequest
from nipstack_core.contracts.results import (
    CollectionResult,
    CollectionStatus,
    FeatureResult,
    FeatureStatus,
)
from nipstack_core.parsers._contracts import ParserError
from nipstack_core.validation._errors import ObservationSchemaError

from ._acquisition import (
    AcquisitionReport,
    CollectionClock,
    FingerprintState,
    RuntimeLimits,
    acquire,
)
from ._composition import TransportComposition
from ._feature_pipeline import PreparedFeature
from ._feature_size import measure_feature_data
from ._observation import CollectionObserver, ObservationFault


def execute_collection(
    request: CollectionRequest,
    /,
    *,
    composition: TransportComposition,
    limits: RuntimeLimits,
    clock: CollectionClock,
    collection_id: str,
    nipstack_core_version: str,
    observer: CollectionObserver | None = None,
) -> CollectionResult:
    """Acquire once, process eligible inputs after close, and return a projected result."""
    if not isinstance(request, CollectionRequest):
        raise NipStackCoreUsageError("Collection execution requires a CollectionRequest.")
    if not isinstance(composition, TransportComposition) or not isinstance(limits, RuntimeLimits):
        raise NipStackCoreUsageError(
            "Collection execution requires TransportComposition and RuntimeLimits."
        )
    if not isinstance(clock, CollectionClock):
        raise NipStackCoreUsageError("Collection execution requires a CollectionClock.")
    _validate_text(collection_id, "collection_id")
    _validate_text(nipstack_core_version, "nipstack_core_version")

    now = clock.now if observer is None else observer.now
    ticks = clock.ticks if observer is None else observer.ticks
    started = now()
    start_ns = ticks()
    if observer is None:
        report = acquire(request, composition=composition, limits=limits, clock=clock)
    else:
        try:
            observer.emit(EventKind.COLLECTION_STARTED, timestamp=started)
        except ObservationFault:
            # Acquisition preserves the failed start as a no-plan report.
            assert observer.failed
        report = acquire(
            request, composition=composition, limits=limits, clock=clock, observer=observer
        )
    handoff_defect = _check_handoff(report, request.profile_id)
    features = _process_features(report, limits, clock, blocked=handoff_defect, observer=observer)
    artifacts = _project_artifacts(report, request.raw_artifact_policy)
    target = request.target.to_descriptor()
    error = report.stop_cause
    if error is None and (handoff_defect or (observer is not None and observer.failed)):
        error = _internal_error()
    status = _collection_status(features, error)
    finished = now()
    duration = (ticks() - start_ns) / 1_000_000
    result = CollectionResult(
        status=status,
        profile=report.profile_identity,
        target=target,
        execution=ExecutionMetadata(
            collection_id=collection_id,
            nipstack_core_version=nipstack_core_version,
            started_at=started,
            finished_at=finished,
            duration_ms=duration,
            correlation_id=request.correlation_id,
        ),
        features=features,
        artifacts=artifacts,
        error=error,
        diagnostics=report.diagnostics if observer is None else observer.diagnostics,
    )
    if observer is None or not observer.active:
        return result
    try:
        observer.emit(
            EventKind.COLLECTION_FINISHED,
            timestamp=result.execution.finished_at,
            status=result.status,
            error_code=None if result.error is None else result.error.code,
            duration_ms=result.execution.duration_ms,
        )
    except ObservationFault:
        if result.error is None:
            return replace(result, status=CollectionStatus.FAILED, error=_internal_error())
    if len(result.diagnostics) != len(observer.diagnostics):
        return replace(result, diagnostics=observer.diagnostics)
    return result


def _check_handoff(report: AcquisitionReport, profile_id: str) -> bool:
    """Check shared provenance before use and report defects with a reliable handoff."""
    if report.profile_identity.profile_id != profile_id:
        raise RuntimeError("The acquisition report does not match the requested Profile.")
    plan = report.plan
    if plan is None:
        if (
            report.outcomes
            or report.fingerprint is not None
            or report.profile_identity.version is not None
        ):
            raise RuntimeError("An unplanned acquisition report cannot carry planned data.")
        if report.stop_cause is None:
            raise RuntimeError("An unplanned acquisition report requires a global cause.")
        return False

    definition = plan.profile.loaded.definition
    planned_ids = set(plan.action_ids)
    fingerprint_id = None if definition.fingerprint is None else definition.fingerprint.action_id
    if (
        report.profile_identity != plan.profile_identity
        or not plan.feature_inputs
        or len(planned_ids) != len(plan.action_ids)
        or not planned_ids.issubset(definition.actions)
        or plan.fingerprint_action_id != fingerprint_id
    ):
        raise RuntimeError("The acquisition report does not match its admitted plan.")
    if fingerprint_id is None:
        fingerprint_consistent = report.fingerprint is FingerprintState.NOT_REQUIRED
    else:
        fingerprint_consistent = fingerprint_id in planned_ids and (
            report.fingerprint is FingerprintState.UNCONFIRMED
            or (
                report.fingerprint is FingerprintState.CONFIRMED
                and isinstance(report.outcomes.get(fingerprint_id), RawArtifact)
            )
        )
    if not fingerprint_consistent:
        raise RuntimeError("The acquisition report has inconsistent fingerprint evidence.")

    for action_id, outcome in report.outcomes.items():
        if action_id not in planned_ids or not isinstance(
            outcome, (RawArtifact, NipStackCoreError)
        ):
            raise RuntimeError("An acquisition outcome does not match its plan.")
        if isinstance(outcome, RawArtifact) and (
            outcome.artifact_id != action_id
            or outcome.action_id != action_id
            or outcome.kind != definition.actions[action_id].artifact.kind
            or outcome.content_type != "text/plain"
            or not isinstance(outcome.content, str)
        ):
            raise RuntimeError("An acquired artifact has inconsistent provenance.")

    return report.stop_cause is None and (
        not planned_ids.issubset(report.outcomes)
        or report.processing_blocked
        or report.fingerprint is FingerprintState.UNCONFIRMED
    )


def _process_features(
    report: AcquisitionReport,
    limits: RuntimeLimits,
    clock: CollectionClock,
    *,
    blocked: bool,
    observer: CollectionObserver | None,
) -> dict[str, FeatureResult]:
    plan = report.plan
    results: dict[str, FeatureResult] = {}
    if plan is None:
        return results

    remaining = limits.max_collection_feature_data_bytes
    planned_ids = set(plan.action_ids)
    now = clock.now if observer is None else observer.now
    for feature_id, action_ids in plan.feature_inputs.items():
        feature = plan.profile.features.get(feature_id)
        if (
            feature is None
            or feature.feature_id != feature_id
            or not action_ids
            or action_ids != feature.action_ids
            or not planned_ids.issuperset(action_ids)
        ):
            raise RuntimeError("A planned Feature does not match its prepared inputs.")
        inputs: dict[str, RawArtifact] = {}
        failed = None
        missing = None
        for action_id in action_ids:
            outcome = report.outcomes.get(action_id)
            if isinstance(outcome, RawArtifact):
                inputs[action_id] = outcome
            elif outcome is None:
                if missing is None:
                    missing = action_id
            elif failed is None:
                failed = (action_id, outcome)

        refs = tuple(artifact.artifact_id for artifact in inputs.values())
        skip = _skip_reason(
            report, failed, missing, blocked=blocked or (observer is not None and observer.failed)
        )
        if skip is None and observer is not None:
            try:
                observer.emit(EventKind.FEATURE_STARTED, feature_id=feature_id)
            except ObservationFault:
                skip = _internal_error()
        duration = None
        if skip is not None:
            stamp = now()
            results[feature_id] = FeatureResult(
                feature_id=feature_id,
                status=FeatureStatus.SKIPPED,
                started_at=stamp,
                finished_at=stamp,
                schema_identity=feature.schema_identity,
                error=skip,
                source_artifact_refs=refs,
            )
        else:
            results[feature_id], used, duration = _process_feature(
                feature, inputs, refs, clock, limits.max_feature_data_bytes, remaining, observer
            )
            remaining -= used
        if observer is not None:
            result = results[feature_id]
            try:
                observer.emit(
                    EventKind.FEATURE_FINISHED,
                    timestamp=result.finished_at,
                    feature_id=feature_id,
                    status=result.status,
                    error_code=None if result.error is None else result.error.code,
                    duration_ms=duration,
                )
            except ObservationFault:
                # Keep this established outcome; the next iteration sees the barrier.
                assert observer.failed
    return results


def _skip_reason(
    report: AcquisitionReport,
    failed: tuple[str, NipStackCoreError] | None,
    missing: str | None,
    *,
    blocked: bool,
) -> NipStackCoreError | None:
    if failed is not None:
        return _dependency_error(*failed)
    cause = report.stop_cause
    if missing is not None:
        if cause is None:
            return _internal_error()
        if cause.code is ErrorCode.CANCELLED:
            return cause
        return _dependency_error(missing, cause)
    if report.fingerprint is FingerprintState.UNCONFIRMED:
        return cause if cause is not None else _internal_error()
    if blocked or not report.processing_eligible:
        return _internal_error()
    return None


def _process_feature(
    feature: PreparedFeature,
    inputs: Mapping[str, RawArtifact],
    refs: tuple[str, ...],
    clock: CollectionClock,
    individual_limit: int,
    remaining: int,
    observer: CollectionObserver | None,
) -> tuple[FeatureResult, int, float | None]:
    identity = feature.schema_identity
    now = clock.now if observer is None else observer.now
    started = now()
    start_ns = observer.ticks() if observer is not None and observer.active else None
    data, error = _validated_data(feature, inputs)
    size = 0
    if error is None and data is None:
        error = _internal_error()
    elif data is not None:
        try:
            measured = measure_feature_data(data, individual_limit)
        except MemoryError:
            raise
        except Exception:
            error = _internal_error()
        else:
            if measured is None or measured > remaining:
                error = _error(ErrorCode.RESOURCE_LIMIT_EXCEEDED, ErrorStage.VALIDATION)
            else:
                size = measured
    finished = now()
    duration = (
        (observer.ticks() - start_ns) / 1_000_000
        if start_ns is not None and observer is not None
        else None
    )
    if error is None:
        try:
            return (
                FeatureResult(
                    feature_id=feature.feature_id,
                    status=FeatureStatus.SUCCESS,
                    started_at=started,
                    finished_at=finished,
                    schema_identity=identity,
                    data=data,
                    source_artifact_refs=refs,
                ),
                size,
                duration,
            )
        except MemoryError:
            raise
        except Exception:
            # The same metadata must still satisfy the failed-result constructor below.
            error = _internal_error()
    return (
        FeatureResult(
            feature_id=feature.feature_id,
            status=FeatureStatus.FAILED,
            started_at=started,
            finished_at=finished,
            schema_identity=identity,
            error=error,
            source_artifact_refs=refs,
        ),
        0,
        duration,
    )


def _validated_data(
    feature: PreparedFeature, inputs: Mapping[str, RawArtifact]
) -> tuple[JSONDocument | None, NipStackCoreError | None]:
    try:
        return feature.process(inputs), None
    except ParserError as failure:
        if failure.code == "PARSE_FAILED":
            return None, _error(ErrorCode.PARSE_ERROR, ErrorStage.PARSING)
        if failure.code == "RESOURCE_LIMIT":
            return None, _error(ErrorCode.RESOURCE_LIMIT_EXCEEDED, ErrorStage.PARSING)
    except ObservationSchemaError as failure:
        if failure.code == "OBSERVATION_INVALID":
            return None, _error(ErrorCode.SCHEMA_VALIDATION_ERROR, ErrorStage.VALIDATION)
        if failure.code == "RESOURCE_LIMIT":
            return None, _error(ErrorCode.RESOURCE_LIMIT_EXCEEDED, ErrorStage.VALIDATION)
    except MemoryError:
        raise
    except Exception:
        return None, _internal_error()
    return None, _internal_error()


def _project_artifacts(
    report: AcquisitionReport, policy: RawArtifactPolicy
) -> dict[str, RawArtifact]:
    plan = report.plan
    if plan is None:
        return {}
    allow_raw = policy is RawArtifactPolicy.PROFILE_DEFAULT and report.fingerprint in (
        FingerprintState.NOT_REQUIRED,
        FingerprintState.CONFIRMED,
    )
    declarations = plan.profile.loaded.definition.actions
    return {
        outcome.artifact_id: (
            outcome
            if allow_raw and declarations[action_id].artifact.expose_by_default is True
            else replace(outcome, content=None)
        )
        for action_id, outcome in report.outcomes.items()
        if isinstance(outcome, RawArtifact)
    }


def _collection_status(
    features: Mapping[str, FeatureResult], error: NipStackCoreError | None
) -> CollectionStatus:
    if error is not None:
        return (
            CollectionStatus.CANCELLED
            if error.code is ErrorCode.CANCELLED
            else CollectionStatus.FAILED
        )
    if not features:
        raise RuntimeError("A Collection without Feature results requires a global cause.")
    successes = sum(result.status is FeatureStatus.SUCCESS for result in features.values())
    if successes == len(features):
        return CollectionStatus.SUCCESS
    return CollectionStatus.PARTIAL if successes else CollectionStatus.FAILED


def _dependency_error(action_id: str, cause: NipStackCoreError) -> NipStackCoreError:
    context = {"cause_code": cause.code.value}
    if len(action_id) <= 128 and _TECHNICAL_ID.fullmatch(action_id) is not None:
        context["action_id"] = action_id
    return NipStackCoreError(
        code=ErrorCode.DEPENDENCY_FAILED,
        stage=cause.stage,
        retry_hint=cause.retry_hint,
        context=context,
    )


def _error(code: ErrorCode, stage: ErrorStage) -> NipStackCoreError:
    return NipStackCoreError(code=code, stage=stage, retry_hint=RetryHint.NEVER)


def _internal_error() -> NipStackCoreError:
    return NipStackCoreError(code=ErrorCode.INTERNAL_ERROR, stage=ErrorStage.INTERNAL)
