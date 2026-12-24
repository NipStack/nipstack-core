"""Pure Runtime configuration and dispatch tests, also shipped in the sdist."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError
from uuid import UUID

import pytest

import nipstack_core
from nipstack_core import (
    CollectionRequest,
    ConnectionTarget,
    DiagnosticCode,
    ErrorStage,
    EventKind,
    ExecutionEvent,
    FeatureSelection,
    HTTPEndpoint,
    NipStackCoreUsageError,
    NoAuth,
)
from nipstack_core.connectors._timeouts import TransportLimits
from nipstack_core.execution import _observation, _runtime
from nipstack_core.execution._acquisition import CollectionClock, RuntimeLimits
from nipstack_core.execution._composition import TransportComposition
from nipstack_core.execution._runtime import Runtime
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.profiles.loader import LoadLimits
from nipstack_core.profiles.registry import PreparedProfileSet

_NOW = datetime(2026, 1, 2, tzinfo=UTC)


@pytest.fixture
def composition() -> TransportComposition:
    return TransportComposition(
        implementations=(),
        prepared=PreparedProfileSet(candidates=()),
        parser_registry=ParserRegistry(engines={}),
        load_limits=LoadLimits(),
        transport_limits=TransportLimits(
            max_connect_timeout=2,
            max_operation_timeout=3,
            max_source_bytes=100,
            exceptional_cleanup_timeout=1,
        ),
    )


def _request() -> CollectionRequest:
    return CollectionRequest(
        profile_id="request.sentinel",
        selection=FeatureSelection.all(),
        target=ConnectionTarget(endpoint=HTTPEndpoint(host="lab.invalid"), authentication=NoAuth()),
        correlation_id="correlation_sentinel",
    )


def test_runtime_configuration_has_one_metadata_read_and_no_public_export(
    composition: TransportComposition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []

    def version(name: str) -> str:
        reads.append(name)
        return "2.3rc1+synthetic"

    monkeypatch.setattr(_runtime.metadata, "version", version)
    limits = RuntimeLimits()
    runtime = Runtime(composition=composition, limits=limits)
    with pytest.raises(FrozenInstanceError):
        runtime.limits = RuntimeLimits()  # type: ignore[misc]
    assert runtime.composition is composition and runtime.limits is limits
    assert runtime.composition.profiles is composition.profiles
    assert runtime.composition.connectors is composition.connectors
    first, second = runtime.collect(_request()), runtime.collect(_request())
    assert reads == ["nipstack-core"]
    assert (
        first.execution.nipstack_core_version
        == second.execution.nipstack_core_version
        == "2.3rc1+synthetic"
    )
    assert (
        UUID(first.execution.collection_id).version
        == UUID(second.execution.collection_id).version
        == 4
    )
    assert first.execution.collection_id != second.execution.collection_id
    assert not hasattr(nipstack_core, "Runtime") and not hasattr(nipstack_core, "collect")


@pytest.mark.parametrize(
    "value",
    (None, 12, "", "\nmetadata_sentinel", " \ud800", PackageNotFoundError("local_sentinel")),
)
def test_invalid_distribution_metadata_is_an_explicit_sanitized_failure(
    composition: TransportComposition,
    monkeypatch: pytest.MonkeyPatch,
    value: object,
) -> None:
    def version(name: str) -> object:
        assert name == "nipstack-core"
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(_runtime.metadata, "version", version)
    with pytest.raises(
        RuntimeError,
        match=r"^Installed NipStack Core version metadata is unavailable or invalid\.$",
    ) as failure:
        Runtime(composition=composition, limits=RuntimeLimits())
    assert failure.value.__context__ is None


def test_validation_precedes_metadata_and_per_collection_effects(
    composition: TransportComposition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*args: object) -> None:
        pytest.fail("Runtime performed an effect for an invalid argument.")

    runtime = Runtime(composition=composition, limits=RuntimeLimits())
    monkeypatch.setattr(_runtime.metadata, "version", unexpected)
    monkeypatch.setattr(_runtime, "uuid4", unexpected)
    monkeypatch.setattr(_runtime, "CollectionClock", unexpected)
    with pytest.raises(NipStackCoreUsageError):
        Runtime(composition=object(), limits=RuntimeLimits())  # type: ignore[arg-type]
    with pytest.raises(NipStackCoreUsageError):
        Runtime(composition=composition, limits=object())  # type: ignore[arg-type]
    with pytest.raises(NipStackCoreUsageError):
        runtime.collect(object())  # type: ignore[arg-type]


class _Missing:
    def should_cancel(self) -> bool:
        pytest.fail("A no-plan path polled cancellation.")


class _BadResolution(_Missing):
    @property
    def on_event(self) -> None:
        raise RuntimeError("descriptor_sentinel")


class _NotCallable(_Missing):
    on_event = 1


@pytest.mark.parametrize("control", (_Missing(), _BadResolution(), _NotCallable()))
def test_bad_callback_resolution_is_checked_at_dispatch_only(
    composition: TransportComposition,
    monkeypatch: pytest.MonkeyPatch,
    control: _Missing,
) -> None:
    built = []

    def event(**fields: object) -> ExecutionEvent:
        built.append(fields["kind"])
        return ExecutionEvent(**fields)

    monkeypatch.setattr(_observation, "ExecutionEvent", event)
    request = _request()
    request = CollectionRequest(
        profile_id=request.profile_id,
        target=request.target,
        selection=request.selection,
        execution_control=control,  # type: ignore[arg-type]
    )
    runtime = Runtime(composition=composition, limits=RuntimeLimits())
    assert built == []
    result = runtime.collect(request)
    assert built == [EventKind.COLLECTION_STARTED]
    (diagnostic,) = result.diagnostics
    assert diagnostic.code is DiagnosticCode.EVENT_CALLBACK_FAILED
    assert diagnostic.stage is ErrorStage.INTERNAL and not diagnostic.context
    assert result.error is not None and result.error.code.value == "PROFILE_NOT_FOUND"


def test_no_control_reads_only_clocks_needed_for_the_result(
    composition: TransportComposition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wall, mono = iter((_NOW, _NOW)), iter((0, 2_500_000))
    clock = CollectionClock(utc_now=wall.__next__, monotonic_now=mono.__next__)
    monkeypatch.setattr(_runtime, "CollectionClock", lambda: clock)
    monkeypatch.setattr(_observation, "ExecutionEvent", lambda **_: pytest.fail("Unexpected event"))
    result = Runtime(composition=composition, limits=RuntimeLimits()).collect(_request())
    assert result.execution.started_at == result.execution.finished_at == _NOW
    assert result.execution.duration_ms == 2.5 and not result.diagnostics
    assert next(wall, None) is next(mono, None) is None
