"""G2 qualification at the genuine internal Runtime boundary."""

import builtins
import io
import os
import socket
import time
from collections.abc import Callable
from dataclasses import astuple, dataclass, field, replace
from datetime import timedelta
from itertools import count
from pathlib import Path
from traceback import format_exception
from uuid import UUID

import pytest
from fakes.connector import ActionScript, FakeSession, Fault, Step
from test_feature_processing import (
    _ARRAY,
    _CLI_SOURCE,
    _DEFAULTS,
    _DETAIL,
    _DETAIL_DIGEST,
    _FIRST,
    _NAME,
    _NAME_DIGEST,
    _NAME_SOURCE,
    _NATIVE,
    _NOW,
    _NUMBER,
    _NUMBER_DIGEST,
    _SECOND,
    _THIRD,
    _api_failure,
    _assert_pipeline,
    _blocked,
    _clock,
    _compose,
    _Family,
    _json_matches,
    _Lab,
    _lab,
    _ok,
    _Trace,
    _wire_artifact,
    _wire_collection,
    _wire_error,
    _wire_feature,
)
from test_feature_processing import (
    trace as trace,
)

from nipstack_core import (
    CollectionResult,
    CollectionStatus,
    ConnectionTarget,
    DiagnosticCode,
    ErrorCode,
    ErrorStage,
    EventKind,
    ExecutionEvent,
    FeatureSelection,
    FeatureStatus,
    HTTPEndpoint,
    NipStackCoreUsageError,
    NoAuth,
    RawArtifactPolicy,
    SecretValue,
    SSHEndpoint,
    UsernamePasswordAuth,
)
from nipstack_core.contracts import results
from nipstack_core.contracts.events import ExecutionControl
from nipstack_core.execution import _feature_pipeline, _observation, _runtime
from nipstack_core.execution._acquisition import CollectionClock, FingerprintState, RuntimeLimits
from nipstack_core.execution._runtime import Runtime
from nipstack_core.parsers.jmespath import _adapter as jmespath_adapter
from nipstack_core.parsers.native import _adapter as native_adapter
from nipstack_core.profiles import loader
from nipstack_core.profiles._admission import ProfileRegistry
from nipstack_core.profiles.registry import PreparedProfileSet
from nipstack_core.validation import _observation as validation

C = EventKind.COLLECTION_STARTED
P = EventKind.PLAN_READY
OPENED = EventKind.SESSION_OPENED
AS = EventKind.ACTION_STARTED
AF = EventKind.ACTION_FINISHED
FINGERPRINT = EventKind.FINGERPRINT_FINISHED
X = EventKind.SESSION_CLOSED
FS = EventKind.FEATURE_STARTED
FF = EventKind.FEATURE_FINISHED
Z = EventKind.COLLECTION_FINISHED
_UUID = UUID("cfad5570-17e4-4967-973c-f258cffbc662")
_CORRELATION = "correlation_sentinel"
_OK_CLOSE = Step()


@dataclass
class Control:
    events: list[ExecutionEvent] = field(default_factory=list)
    notify: Callable[[ExecutionEvent], None] | None = None
    cancel_at: int = 0
    fault_at: int = 0
    polls: int = 0

    def should_cancel(self) -> bool:
        self.polls += 1
        if self.polls == self.fault_at:
            raise RuntimeError("checkpoint_sentinel")
        return self.polls == self.cancel_at

    def on_event(self, event: ExecutionEvent) -> None:
        self.events.append(event)
        if self.notify is not None:
            self.notify(event)


def _calls(trace: _Trace) -> tuple[str, ...]:
    if not trace.sessions:
        return ()
    return tuple(
        entry.action_id if entry.action_id is not None else entry.operation
        for entry in trace.sessions[-1].journal
        if entry.kind == "call"
    )


def _fingerprinted(
    root: Path, control: ExecutionControl | None, *, close: Step = _OK_CLOSE
) -> _Lab:
    return _lab(
        root,
        {"read": _ok(_CLI_SOURCE), "identify": _ok("Item\n  Name: MATCH\n"), "unused": _ok("")},
        (
            (_FIRST, ("identify",), _NATIVE, _NAME),
            (_SECOND, ("read",), _NATIVE, _NAME),
        ),
        family="ssh",
        fingerprint="identify",
        exposed=("identify",),
        control=control,
        close=close,
    )


def _http(root: Path, control: ExecutionControl | None) -> _Lab:
    return _lab(
        root,
        {"first": _ok(_NAME_SOURCE), "second": _ok(_NAME_SOURCE)},
        (
            (_FIRST, ("first",), "first", _NAME),
            (_SECOND, ("second",), "second", _NAME),
        ),
        control=control,
    )


@pytest.fixture
def fixed_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_runtime, "CollectionClock", _clock)
    monkeypatch.setattr(_runtime, "uuid4", lambda: _UUID)


@dataclass(frozen=True, kw_only=True)
class ExpectedEvent:
    kind: EventKind
    stamp: int
    transport: tuple[str, ...]
    action: str | None = None
    feature: str | None = None
    status: CollectionStatus | FeatureStatus | None = None
    code: ErrorCode | None = None
    duration: float | None = None

    def fields(self, family: _Family) -> tuple[object, ...]:
        return (
            self.kind,
            _NOW + timedelta(seconds=self.stamp),
            str(_UUID),
            None,
            None if self.kind is C else f"example.{family}",
            self.action,
            self.feature,
            self.status,
            self.code,
            self.duration,
        )


@pytest.mark.parametrize("family", ("ssh", "http"))
def test_runtime_independent_goldens_and_live_transport(
    tmp_path: Path,
    trace: _Trace,
    fixed_sources: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    family: _Family,
) -> None:
    def observe(event: ExecutionEvent) -> None:
        journal.append(_calls(trace))
        if event.kind is OPENED:
            assert trace.sessions[-1].state.name == "OPEN"
        if event.kind in (X, FS, FF, Z):
            assert trace.sessions[-1].state.name == "CLOSED"
            assert trace.sessions[-1].journal[-1].operation == "close"
        if event.kind is FS:
            assert len(trace.documents) == len([e for e in control.events if e.kind is FF])

    journal: list[tuple[str, ...]] = []
    control = Control(notify=observe)
    E = ExpectedEvent
    if family == "ssh":
        lab = _fingerprinted(tmp_path / family, control)
        setup, fp, read, closed = (
            ("setup",),
            ("setup", "identify"),
            ("setup", "identify", "read"),
            ("setup", "identify", "read", "close"),
        )
        expected_events = (
            E(kind=C, stamp=0, transport=()),
            E(kind=P, stamp=1, transport=()),
            E(kind=OPENED, stamp=2, transport=()),
            E(kind=AS, stamp=3, transport=setup, action="identify"),
            E(kind=AF, stamp=5, transport=fp, action="identify", duration=1),
            E(kind=FINGERPRINT, stamp=6, transport=fp, action="identify"),
            E(kind=AS, stamp=7, transport=fp, action="read"),
            E(kind=AF, stamp=9, transport=read, action="read", duration=1),
            E(kind=X, stamp=10, transport=closed),
            E(kind=FS, stamp=11, transport=closed, feature=_FIRST),
            E(
                kind=FF,
                stamp=13,
                transport=closed,
                feature=_FIRST,
                status=FeatureStatus.SUCCESS,
                duration=1,
            ),
            E(kind=FS, stamp=14, transport=closed, feature=_SECOND),
            E(
                kind=FF,
                stamp=16,
                transport=closed,
                feature=_SECOND,
                status=FeatureStatus.SUCCESS,
                duration=1,
            ),
            E(kind=Z, stamp=17, transport=closed, status=CollectionStatus.SUCCESS, duration=9),
        )
        wire = _wire_collection(
            "ssh",
            "SUCCESS",
            17,
            9,
            {
                _FIRST: _wire_feature(
                    _FIRST, "SUCCESS", (12, 13), _NAME_DIGEST, ["identify"], data={"name": "MATCH"}
                ),
                _SECOND: _wire_feature(
                    _SECOND, "SUCCESS", (15, 16), _NAME_DIGEST, ["read"], data={"name": "LAB"}
                ),
            },
            {
                "identify": _wire_artifact("identify", 4, "Item\n  Name: MATCH\n"),
                "read": _wire_artifact("read", 8, None),
            },
        )
    else:
        lab = _lab(
            tmp_path / family,
            {"inventory": _ok(_NAME_SOURCE), "status": _ok("null"), "duplicate": _ok(_NAME_SOURCE)},
            (
                (
                    _FIRST,
                    ("status", "inventory"),
                    "{name: inventory.name, status: status}",
                    _DETAIL,
                ),
                (_SECOND, ("duplicate", "inventory"), "duplicate", _NUMBER),
            ),
            exposed=("status",),
            control=control,
            post=True,
        )
        setup, inv, status, dup, closed = (
            ("setup",),
            ("setup", "inventory"),
            ("setup", "inventory", "status"),
            ("setup", "inventory", "status", "duplicate"),
            ("setup", "inventory", "status", "duplicate", "close"),
        )
        expected_events = (
            E(kind=C, stamp=0, transport=()),
            E(kind=P, stamp=1, transport=()),
            E(kind=OPENED, stamp=2, transport=()),
            E(kind=AS, stamp=3, transport=setup, action="inventory"),
            E(kind=AF, stamp=5, transport=inv, action="inventory", duration=1),
            E(kind=AS, stamp=6, transport=inv, action="status"),
            E(kind=AF, stamp=8, transport=status, action="status", duration=1),
            E(kind=AS, stamp=9, transport=status, action="duplicate"),
            E(kind=AF, stamp=11, transport=dup, action="duplicate", duration=1),
            E(kind=X, stamp=12, transport=closed),
            E(kind=FS, stamp=13, transport=closed, feature=_FIRST),
            E(
                kind=FF,
                stamp=15,
                transport=closed,
                feature=_FIRST,
                status=FeatureStatus.SUCCESS,
                duration=1,
            ),
            E(kind=FS, stamp=16, transport=closed, feature=_SECOND),
            E(
                kind=FF,
                stamp=18,
                transport=closed,
                feature=_SECOND,
                status=FeatureStatus.FAILED,
                code=ErrorCode.SCHEMA_VALIDATION_ERROR,
                duration=1,
            ),
            E(kind=Z, stamp=19, transport=closed, status=CollectionStatus.PARTIAL, duration=11),
        )
        wire = _wire_collection(
            "http",
            "PARTIAL",
            19,
            11,
            {
                _FIRST: _wire_feature(
                    _FIRST,
                    "SUCCESS",
                    (14, 15),
                    _DETAIL_DIGEST,
                    ["status", "inventory"],
                    data={"name": "LAB", "status": None},
                ),
                _SECOND: _wire_feature(
                    _SECOND,
                    "FAILED",
                    (17, 18),
                    _NUMBER_DIGEST,
                    ["duplicate", "inventory"],
                    error=_wire_error("SCHEMA_VALIDATION_ERROR", "VALIDATION"),
                ),
            },
            {
                "inventory": _wire_artifact("inventory", 4, None),
                "status": _wire_artifact("status", 7, "null"),
                "duplicate": _wire_artifact("duplicate", 10, None),
            },
        )
    request = replace(lab.request, correlation_id=_CORRELATION)
    limits = RuntimeLimits()
    runtime = Runtime(composition=lab.composition, limits=limits)
    with monkeypatch.context() as block:
        for owner, name in (
            (builtins, "open"),
            (io, "open"),
            (os, "open"),
            (Path, "open"),
            (socket, "socket"),
            (socket, "create_connection"),
            (socket, "getaddrinfo"),
            (SecretValue, "reveal"),
            (time, "sleep"),
            (loader, "load_profile"),
            (PreparedProfileSet, "__init__"),
            (ProfileRegistry, "__init__"),
            (_feature_pipeline, "prepare_feature"),
            (validation, "prepare_observation_schema"),
            (native_adapter, "compile_native"),
            (jmespath_adapter, "prepare_expression"),
        ):
            block.setattr(owner, name, _blocked)
        result = runtime.collect(request)
    _assert_pipeline(lab, result, trace)
    assert len(trace.documents) == len(trace.processed) == 2
    (shared,) = trace.shared
    assert shared[:2] == (lab.composition, limits) and shared[1] is limits
    assert "sentinel" not in repr([astuple(e) for e in control.events]) + caplog.text
    assert [astuple(e) for e in control.events] == [item.fields(family) for item in expected_events]
    assert journal == [item.transport for item in expected_events]
    wire["execution"] |= {"collection_id": str(_UUID), "correlation_id": _CORRELATION}
    _json_matches(result, wire)


@pytest.mark.parametrize("kind", tuple(EventKind))
def test_every_ordinary_callback_fault_is_contained_and_reuse_is_fresh(
    tmp_path: Path,
    trace: _Trace,
    kind: EventKind,
) -> None:
    def fail(event: ExecutionEvent) -> None:
        if event.kind is kind:
            raise RuntimeError("callback_sentinel")

    control = Control(notify=fail)
    lab = _fingerprinted(tmp_path / "ssh", control)
    runtime = Runtime(
        composition=lab.composition,
        limits=RuntimeLimits(max_collection_raw_bytes=36, max_collection_feature_data_bytes=30),
    )
    first = runtime.collect(lab.request)
    expected = (C, P, OPENED, AS, AF, FINGERPRINT, AS, AF, X, FS, FF, FS, FF, Z)
    assert tuple(e.kind for e in control.events) == expected[: expected.index(kind) + 1]
    assert first.status is CollectionStatus.SUCCESS and first.error is None
    (diagnostic,) = first.diagnostics
    assert diagnostic.code is DiagnosticCode.EVENT_CALLBACK_FAILED and not diagnostic.context
    assert control.polls == 3
    control.events.clear()
    control.notify = None
    second = runtime.collect(lab.request)
    assert tuple(e.kind for e in control.events) == expected and control.polls == 6
    assert second.status is first.status and not second.diagnostics
    assert (
        UUID(first.execution.collection_id).version
        == UUID(second.execution.collection_id).version
        == 4
    )
    assert first.execution.collection_id != second.execution.collection_id
    assert trace.sessions[0] is not trace.sessions[1]
    assert trace.shared[0][2] is not trace.shared[1][2]
    assert all(r.plan is not None for r in trace.reports)
    assert trace.processed[0][0] is trace.processed[2][0]
    assert [entry.operation for entry in trace.sessions[0].journal].count("close") == 2


@pytest.mark.parametrize(
    ("kind", "effects", "features", "raw"),
    [
        (C, (), (), ()),
        (P, (), ("SKIPPED", "SKIPPED"), ()),
        (OPENED, ("close",), ("SKIPPED", "SKIPPED"), ()),
        (AS, ("setup", "close"), ("SKIPPED", "SKIPPED"), ()),
        (AF, ("setup", "identify", "close"), ("SKIPPED", "SKIPPED"), ("identify",)),
        (FINGERPRINT, ("setup", "identify", "close"), ("SKIPPED", "SKIPPED"), ("identify",)),
        (X, ("setup", "identify", "read", "close"), ("SKIPPED", "SKIPPED"), ("identify", "read")),
        (FS, ("setup", "identify", "read", "close"), ("SKIPPED", "SKIPPED"), ("identify", "read")),
        (FF, ("setup", "identify", "read", "close"), ("SUCCESS", "SKIPPED"), ("identify", "read")),
        (Z, ("setup", "identify", "read", "close"), ("SUCCESS", "SUCCESS"), ("identify", "read")),
    ],
)
def test_internal_event_failure_is_not_a_callback_or_phantom_outcome(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
    kind: EventKind,
    effects: tuple[str, ...],
    features: tuple[str, ...],
    raw: tuple[str, ...],
) -> None:
    def construct(**fields: object) -> ExecutionEvent:
        if fields["kind"] is kind:
            raise ValueError("internal_sentinel")
        return ExecutionEvent(**fields)

    control = Control()
    lab = _fingerprinted(tmp_path / "ssh", control)
    monkeypatch.setattr(_observation, "ExecutionEvent", construct)
    result = Runtime(composition=lab.composition, limits=RuntimeLimits()).collect(lab.request)
    assert result.status is CollectionStatus.FAILED
    assert result.error is not None and result.error.code is ErrorCode.INTERNAL_ERROR
    assert result.error.retry_hint.value == "UNKNOWN" and result.error.stage.value == "INTERNAL"
    expected = (C, P, OPENED, AS, AF, FINGERPRINT, AS, AF, X, FS, FF, FS, FF, Z)
    assert tuple(e.kind for e in control.events) == expected[: expected.index(kind)]
    assert not result.diagnostics and _calls(trace) == effects
    assert tuple(item.status.value for item in result.features.values()) == features
    assert tuple(result.artifacts) == tuple(trace.reports[0].outcomes) == raw
    assert len(trace.processed) == features.count("SUCCESS")
    if kind is AF:
        assert trace.reports[0].fingerprint is FingerprintState.UNCONFIRMED
        assert result.artifacts["identify"].content is None
    if kind is FINGERPRINT:
        assert trace.reports[0].fingerprint is FingerprintState.CONFIRMED
        assert result.artifacts["identify"].content is not None


@pytest.mark.parametrize(
    ("problem", "code"),
    [
        ("unknown", ErrorCode.PROFILE_NOT_FOUND),
        ("invalid", ErrorCode.PROFILE_INVALID),
        ("conflict", ErrorCode.PROFILE_INVALID),
        ("unavailable", ErrorCode.PROFILE_UNAVAILABLE),
        ("selection", ErrorCode.SELECTION_INVALID),
    ],
)
def test_no_plan_exposes_no_request_ids_in_events(
    tmp_path: Path, trace: _Trace, problem: str, code: ErrorCode
) -> None:
    control = Control()
    lab = _http(tmp_path / "candidate", control)
    request = replace(
        lab.request,
        target=replace(
            lab.request.target, endpoint=HTTPEndpoint(host="lab.invalid", scheme="http")
        ),
    )
    composition = lab.composition
    if problem == "unknown":
        request = replace(request, profile_id="request.sentinel", correlation_id=_CORRELATION)
    elif problem == "invalid":
        invalid = replace(lab.loaded, resources={**lab.loaded.resources, "0.json": b"invalid"})
        composition = _compose((invalid,), lab.fake)
    elif problem == "conflict":
        composition = _compose((lab.loaded, lab.loaded), lab.fake)
    elif problem == "unavailable":
        composition = _compose((lab.loaded,))
    else:
        request = replace(request, selection=FeatureSelection.features("check.global.unknown"))
    result = Runtime(composition=composition, limits=RuntimeLimits()).collect(request)
    assert result.error is not None and result.error.code is code
    assert result.profile.profile_id == request.profile_id and result.profile.version is None
    assert result.execution.correlation_id == request.correlation_id
    assert not result.features and not result.artifacts and not result.diagnostics
    assert not lab.fake.journal and not trace.processed and control.polls == 0
    assert tuple(e.kind for e in control.events) == (C, Z)
    assert control.events[-1].status is CollectionStatus.FAILED
    assert control.events[-1].error_code is code
    assert all(
        e.profile_id is e.correlation_id is e.action_id is e.feature_id is None
        for e in control.events
    )


@pytest.mark.parametrize(
    ("problem", "code", "prefix", "polls"),
    [
        ("target", "TARGET_INVALID", (C, P), 0),
        ("timeout", "TARGET_INVALID", (C, P), 0),
        ("profile_timeout", "PROFILE_INVALID", (C, P), 0),
        ("default", None, (C, P), 0),
        ("cancel", "CANCELLED", (C, P), 1),
        ("control", "EXECUTION_CONTROL_ERROR", (C, P), 1),
        ("open", "CONNECTION_ERROR", (C, P), 1),
        ("setup", "SESSION_SETUP_ERROR", (C, P, OPENED, X), 1),
        ("mismatch", "FINGERPRINT_MISMATCH", (C, P, OPENED, AS, AF, FINGERPRINT, X), 2),
        ("fingerprint", "COMMAND_ERROR", (C, P, OPENED, AS, AF, FINGERPRINT, X), 2),
    ],
)
def test_g2_preflight_and_fingerprint_stops(
    tmp_path: Path,
    trace: _Trace,
    fixed_sources: None,
    problem: str,
    code: str | None,
    prefix: tuple[EventKind, ...],
    polls: int,
) -> None:
    control = Control(
        cancel_at=1 if problem == "cancel" else 0, fault_at=1 if problem == "control" else 0
    )
    fingerprint = _ok("not confirmed")
    if problem == "fingerprint":
        fingerprint = ActionScript(main=Step(failure=ErrorCode.COMMAND_ERROR), baseline="preserved")
    lab = _lab(
        tmp_path / "ssh",
        {"read": _ok(_CLI_SOURCE), "identify": fingerprint},
        ((_FIRST, ("identify",), _NATIVE, _NAME), (_SECOND, ("read",), _NATIVE, _NAME)),
        family="ssh",
        fingerprint="identify",
        exposed=("read", "identify"),
        control=control,
        connect=Step(failure=ErrorCode.CONNECTION_ERROR) if problem == "open" else Step(),
        partial_connect=problem == "open",
        open_cleanup=Step(failure=ErrorCode.CLEANUP_ERROR) if problem == "open" else Step(),
        setup=Step(failure=ErrorCode.SESSION_SETUP_ERROR) if problem == "setup" else Step(),
        defaults=replace(_DEFAULTS, connect_timeout=8) if problem == "default" else _DEFAULTS,
    )
    target = replace(
        lab.request.target, endpoint=SSHEndpoint(host="lab.invalid", verify_host_key=False)
    )
    if problem == "target":
        target = ConnectionTarget(
            endpoint=HTTPEndpoint(host="other.invalid", scheme="http"), authentication=NoAuth()
        )
    if problem == "timeout":
        target = replace(target, operation_timeout=15)
    request = replace(lab.request, target=target)
    composition = lab.composition
    if problem == "profile_timeout":
        definition = lab.loaded.definition
        invalid_timeout = replace(
            definition, connection=replace(definition.connection, operation_timeout=15)
        )
        composition = _compose((replace(lab.loaded, definition=invalid_timeout),), lab.fake)
    runtime = Runtime(composition=composition, limits=RuntimeLimits())
    if problem == "default":
        with pytest.raises(NipStackCoreUsageError, match="default timeout"):
            runtime.collect(request)
        assert tuple(e.kind for e in control.events) == prefix
        assert not lab.fake.journal and control.polls == 0
        return
    result = runtime.collect(request)
    assert result.error is not None and result.error.code.value == code
    assert result.status is (
        CollectionStatus.CANCELLED if problem == "cancel" else CollectionStatus.FAILED
    )
    assert tuple(e.kind for e in control.events) == (*prefix, FF, FF, Z)
    assert control.polls == polls and not trace.processed
    assert any(item.code is DiagnosticCode.INSECURE_TRANSPORT for item in result.diagnostics) is (
        problem in {"open", "setup", "mismatch", "fingerprint"}
    )
    assert (
        control.events[-1].status is result.status
        and control.events[-1].error_code is result.error.code
    )
    for event, key in zip(control.events[-3:-1], (_FIRST, _SECOND), strict=True):
        feature = result.features[key]
        assert event.status is feature.status is FeatureStatus.SKIPPED
        assert event.timestamp == feature.started_at == feature.finished_at
        assert event.duration_ms is None and event.feature_id == key
        assert feature.error is not None and event.error_code is feature.error.code
    if problem in ("mismatch", "fingerprint"):
        finish, decision = [e for e in control.events if e.kind in (AF, FINGERPRINT)]
        assert decision.error_code is result.error.code and decision.duration_ms is None
        assert finish.error_code is (result.error.code if problem == "fingerprint" else None)
        assert finish.duration_ms == 1.0
    if problem == "mismatch":
        assert result.artifacts["identify"].content is None
        assert result.features[_FIRST].source_artifact_refs == ("identify",)
    else:
        assert not result.artifacts
    if problem == "open":
        assert not trace.sessions
        assert tuple(e.operation for e in lab.fake.journal) == ("open", "connect", "open_cleanup")
        assert [item.code for item in result.diagnostics] == [
            DiagnosticCode.INSECURE_TRANSPORT,
            DiagnosticCode.CLEANUP_FAILED,
        ]


@pytest.mark.parametrize(
    ("mode", "global_code", "status", "polls", "calls", "local", "close_code"),
    [
        (
            "ready",
            None,
            "PARTIAL",
            4,
            ("first", "bad", "later"),
            ("SUCCESS", "SKIPPED", "SUCCESS"),
            None,
        ),
        (
            "tainted",
            "API_ERROR",
            "FAILED",
            3,
            ("first", "bad"),
            ("SUCCESS", "SKIPPED", "SKIPPED"),
            None,
        ),
        (
            "cancel",
            "CANCELLED",
            "CANCELLED",
            4,
            ("first", "bad"),
            ("SUCCESS", "SKIPPED", "SKIPPED"),
            None,
        ),
        (
            "control",
            "EXECUTION_CONTROL_ERROR",
            "FAILED",
            4,
            ("first", "bad"),
            ("SUCCESS", "SKIPPED", "SKIPPED"),
            None,
        ),
        (
            "cleanup",
            None,
            "PARTIAL",
            4,
            ("first", "bad", "later"),
            ("SUCCESS", "SKIPPED", "SUCCESS"),
            "CLEANUP_ERROR",
        ),
        (
            "defect",
            "INTERNAL_ERROR",
            "FAILED",
            4,
            ("first", "bad", "later"),
            ("SKIPPED", "SKIPPED", "SKIPPED"),
            "INTERNAL_ERROR",
        ),
        (
            "cancel_close",
            "CANCELLED",
            "CANCELLED",
            4,
            ("first", "bad"),
            ("SKIPPED", "SKIPPED", "SKIPPED"),
            "INTERNAL_ERROR",
        ),
    ],
)
def test_stops_keep_established_causes_and_b1_dependency_order(
    tmp_path: Path,
    trace: _Trace,
    mode: str,
    global_code: str | None,
    status: str,
    polls: int,
    calls: tuple[str, ...],
    local: tuple[str, ...],
    close_code: str | None,
) -> None:
    control = Control(
        cancel_at=4 if mode in ("cancel", "cancel_close") else 0,
        fault_at=4 if mode == "control" else 0,
    )
    lab = _lab(
        tmp_path / "http",
        {"first": _ok("{}"), "bad": _api_failure(tainted=mode == "tainted"), "later": _ok("{}")},
        (
            (_FIRST, ("first",), "first", _NAME),
            (_SECOND, ("later", "bad", "first"), "first", _NAME),
            (_THIRD, ("later",), "later", _NAME),
        ),
        close=Step(
            failure=ErrorCode.CLEANUP_ERROR
            if mode == "cleanup"
            else Fault.DEFECT
            if close_code == "INTERNAL_ERROR"
            else None
        ),
        control=control,
    )
    result = Runtime(composition=lab.composition, limits=RuntimeLimits()).collect(lab.request)
    _assert_pipeline(lab, result, trace)
    expected = (
        C,
        P,
        OPENED,
        *((AS, AF) * len(calls)),
        X,
        *(kind for state in local for kind in ((FS, FF) if state == "SUCCESS" else (FF,))),
        Z,
    )
    assert tuple(e.kind for e in control.events) == expected
    assert _calls(trace) == ("setup", *calls, "close") and control.polls == polls
    assert result.status.value == status
    assert (result.error.code.value if result.error else None) == global_code
    assert control.events[-1].status is result.status
    assert control.events[-1].error_code is (None if result.error is None else result.error.code)
    assert tuple(feature.status.value for feature in result.features.values()) == local
    assert result.features[_SECOND].error is not None
    assert result.features[_SECOND].error.context == {"cause_code": "API_ERROR", "action_id": "bad"}
    assert result.features[_SECOND].source_artifact_refs == (
        ("later", "first") if "later" in calls else ("first",)
    )
    if result.features[_FIRST].status is FeatureStatus.SUCCESS:
        assert result.features[_FIRST].data == {}
    close_event = next(e for e in control.events if e.kind is X)
    assert close_event.error_code is (None if close_code is None else ErrorCode(close_code))
    bad_event = next(e for e in control.events if e.kind is AF and e.action_id == "bad")
    assert bad_event.error_code is ErrorCode.API_ERROR and bad_event.duration_ms is not None


@pytest.mark.parametrize("fault_kind", (C, X, Z))
def test_diagnostics_follow_actual_production_and_callback_failure_keeps_cancellation(
    tmp_path: Path, trace: _Trace, fault_kind: EventKind
) -> None:
    def fail(event: ExecutionEvent) -> None:
        if event.kind is fault_kind:
            raise RuntimeError("consumer_sentinel")

    control = Control(notify=fail, cancel_at=3)
    lab = _fingerprinted(tmp_path / "ssh", control, close=Step(failure=ErrorCode.CLEANUP_ERROR))
    target = replace(
        lab.request.target, endpoint=SSHEndpoint(host="lab.invalid", verify_host_key=False)
    )
    result = Runtime(composition=lab.composition, limits=RuntimeLimits()).collect(
        replace(lab.request, target=target)
    )
    assert result.status is CollectionStatus.CANCELLED and control.polls == 3
    assert result.features[_FIRST].status is FeatureStatus.SUCCESS
    assert result.features[_SECOND].error is result.error
    assert _calls(trace) == ("setup", "identify", "close")
    callbacks = DiagnosticCode.EVENT_CALLBACK_FAILED
    transport = DiagnosticCode.INSECURE_TRANSPORT
    cleanup = DiagnosticCode.CLEANUP_FAILED
    assert [item.code for item in result.diagnostics] == (
        [callbacks, transport, cleanup] if fault_kind is C else [transport, cleanup, callbacks]
    )


@pytest.mark.parametrize("kind", (FF, Z))
def test_internal_event_failure_does_not_replace_established_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: EventKind
) -> None:
    def construct(**fields: object) -> ExecutionEvent:
        if fields["kind"] is kind:
            raise RuntimeError("dispatch_sentinel")
        return ExecutionEvent(**fields)

    control = Control(cancel_at=3)
    lab = _http(tmp_path / "ssh", control)
    monkeypatch.setattr(_observation, "ExecutionEvent", construct)
    result = Runtime(composition=lab.composition, limits=RuntimeLimits()).collect(lab.request)
    assert result.status is CollectionStatus.CANCELLED
    assert result.error is not None and result.error.code is ErrorCode.CANCELLED
    assert result.features[_FIRST].status is FeatureStatus.SUCCESS
    assert result.features[_SECOND].error is result.error
    assert not result.diagnostics and Z not in [event.kind for event in control.events]


@pytest.mark.parametrize(
    ("point", "signal", "closed", "executed"),
    [
        (OPENED, KeyboardInterrupt, True, ()),
        (AS, SystemExit, True, ()),
        (AS, MemoryError, True, ()),
        (FS, KeyboardInterrupt, True, ("first", "second")),
        (Z, SystemExit, True, ("first", "second")),
        ("execute", KeyboardInterrupt, True, ("first",)),
        ("execute", MemoryError, True, ("first",)),
        ("close", SystemExit, True, ("first", "second")),
    ],
)
def test_signals_never_cause_new_callbacks_during_unwinding(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
    point: EventKind | str,
    signal: type[BaseException],
    closed: bool,
    executed: tuple[str, ...],
) -> None:
    def notify(event: ExecutionEvent) -> None:
        if event.kind is point:
            raise signal()

    control = Control(notify=notify)
    lab = _http(tmp_path / "http", control)
    if isinstance(point, str):
        operation = getattr(FakeSession, point)

        def fail(self: FakeSession, *args: object, **kwargs: object) -> None:
            operation(self, *args, **kwargs)
            raise signal()

        monkeypatch.setattr(FakeSession, point, fail)
    with pytest.raises(signal):
        Runtime(composition=lab.composition, limits=RuntimeLimits()).collect(lab.request)
    assert _calls(trace) == (
        *(("setup",) if point is not OPENED else ()),
        *executed,
        *(("close",) if closed else ()),
    )
    full = (C, P, OPENED, AS, AF, AS, AF, X, FS, FF, FS, FF, Z)
    assert tuple(e.kind for e in control.events) == (
        full[: full.index(point) + 1]
        if isinstance(point, EventKind)
        else (C, P, OPENED, AS)
        if point == "execute"
        else (C, P, OPENED, AS, AF, AS, AF)
    )


@pytest.mark.parametrize(
    ("close", "signal", "notes"),
    [
        (Fault.DEFECT, KeyboardInterrupt, ["Session close also failed."]),
        (ErrorCode.CLEANUP_ERROR, KeyboardInterrupt, ["Session close also failed."]),
        (Fault.SYSTEM_EXIT, SystemExit, []),
    ],
)
def test_signals_preserve_owned_cleanup_precedence(
    tmp_path: Path,
    trace: _Trace,
    close: ErrorCode | Fault,
    signal: type[BaseException],
    notes: list[str],
) -> None:
    def interrupt(event: ExecutionEvent) -> None:
        if event.kind is AS:
            raise KeyboardInterrupt()

    lab = _fingerprinted(tmp_path / "ssh", Control(notify=interrupt), close=Step(failure=close))
    with pytest.raises(signal) as raised:
        Runtime(composition=lab.composition, limits=RuntimeLimits()).collect(lab.request)
    assert getattr(raised.value, "__notes__", []) == notes
    assert _calls(trace) == ("setup", "close")


def test_clock_boundaries_include_only_the_intended_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ms = 0
    utc = count()
    made: list[CollectionResult] = []

    def advance(ms: int) -> None:
        nonlocal now_ms
        now_ms += ms

    def notify(event: ExecutionEvent) -> None:
        if event.kind is Z:
            (assembled,) = made
            assert event.status is assembled.status
            assert event.timestamp == assembled.execution.finished_at
            assert event.duration_ms == assembled.execution.duration_ms
            advance(1000)
            raise RuntimeError("terminal_sentinel")
        advance(11)

    control = Control(notify=notify)
    lab = _http(tmp_path / "clock", control)
    clock = CollectionClock(
        utc_now=lambda: _NOW - timedelta(seconds=next(utc)),
        monotonic_now=lambda: now_ms * 1_000_000,
    )
    monkeypatch.setattr(_runtime, "CollectionClock", lambda: clock)
    execute = FakeSession.execute
    process = _feature_pipeline.PreparedFeature.process
    feature_init = results.FeatureResult.__post_init__
    collection_init = results.CollectionResult.__post_init__

    def execute_timed(self: FakeSession, *args: object, **kwargs: object):
        obtained = execute(self, *args, **kwargs)
        advance(7)
        return obtained

    def process_timed(self: _feature_pipeline.PreparedFeature, *args: object):
        document = process(self, *args)
        advance(5)
        return document

    def feature_copy(self: results.FeatureResult) -> None:
        feature_init(self)
        advance(3)

    def collection_copy(self: CollectionResult) -> None:
        collection_init(self)
        made.append(self)
        advance(101)

    monkeypatch.setattr(FakeSession, "execute", execute_timed)
    monkeypatch.setattr(_feature_pipeline.PreparedFeature, "process", process_timed)
    monkeypatch.setattr(results.FeatureResult, "__post_init__", feature_copy)
    monkeypatch.setattr(results.CollectionResult, "__post_init__", collection_copy)
    result = Runtime(composition=lab.composition, limits=RuntimeLimits()).collect(lab.request)
    before_event, final = made
    assert final is result and before_event is not final
    assert final.execution is before_event.execution
    assert all(item is before_event.features[key] for key, item in final.features.items())
    assert final.status is before_event.status is CollectionStatus.SUCCESS
    assert final.execution.duration_ms == 162 == 12 * 11 + 2 * (7 + 5 + 3)
    assert final.execution.started_at == final.execution.finished_at == _NOW
    assert all(event.timestamp == _NOW for event in control.events)
    assert all(item.duration_ms == 7 for item in final.artifacts.values())
    assert [e.duration_ms for e in control.events if e.kind is AF] == [7, 7]
    assert [e.duration_ms for e in control.events if e.kind is FF] == [5, 5]
    assert len([e for e in control.events if e.kind is Z]) == 1
    assert [d.code for d in result.diagnostics] == [DiagnosticCode.EVENT_CALLBACK_FAILED]
    assert now_ms == 162 + 202 + 1000


@pytest.mark.parametrize("fault", ("utc", "monotonic"))
def test_invalid_observation_clock_never_fabricates_an_outcome(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    utc, mono = count(), count()

    def now():
        i = next(utc)
        if fault == "utc" and i == 5:
            raise ValueError("sample_sentinel")
        return _NOW + timedelta(seconds=i)

    def ticks() -> int:
        i = next(mono)
        return -1 if fault == "monotonic" and i == 2 else i

    control = Control()
    lab = _http(tmp_path / "http", control)
    monkeypatch.setattr(
        _runtime, "CollectionClock", lambda: CollectionClock(utc_now=now, monotonic_now=ticks)
    )
    with pytest.raises(_observation.ObservationClockFault, match="Invalid Collection") as raised:
        Runtime(composition=lab.composition, limits=RuntimeLimits()).collect(lab.request)
    assert "sample_sentinel" not in "".join(format_exception(raised.value))
    assert _calls(trace) == ("setup", "first", "close")
    assert tuple(e.kind for e in control.events) == (C, P, OPENED, AS)
    assert not trace.processed and not trace.reports


def test_callback_disable_retains_exact_no_observer_read_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(event: ExecutionEvent) -> None:
        raise RuntimeError("callback_sentinel")

    control = Control(notify=fail)
    lab = _lab(
        tmp_path / "reads",
        {"first": _api_failure(), "second": _ok("{}")},
        ((_FIRST, ("first",), "first", _NAME), (_SECOND, ("second",), "second", _NAME)),
        control=control,
    )
    utc, ticks = iter([_NOW] * 6), iter(range(5))
    monkeypatch.setattr(
        _runtime,
        "CollectionClock",
        lambda: CollectionClock(utc_now=utc.__next__, monotonic_now=ticks.__next__),
    )
    result = Runtime(composition=lab.composition, limits=RuntimeLimits()).collect(lab.request)
    assert result.status is CollectionStatus.PARTIAL and [e.kind for e in control.events] == [C]
    assert next(utc, None) is next(ticks, None) is None


@pytest.mark.parametrize(
    ("mode", "actions", "failed", "global_failure", "retained"),
    [
        ("inclusive", ("first", "second", "later"), (), False, ("first", "second", "later")),
        ("individual", ("first", "second", "later"), ("first", "second"), False, ("later",)),
        ("cumulative", ("first", "second"), ("second",), True, ("first",)),
    ],
)
def test_raw_budgets_use_utf8_and_unique_action_ids(
    tmp_path: Path,
    trace: _Trace,
    fixed_sources: None,
    mode: str,
    actions: tuple[str, ...],
    failed: tuple[str, ...],
    global_failure: bool,
    retained: tuple[str, ...],
) -> None:
    text = '{"name":"\u00e9"}'
    assert len(text.encode("utf-8")) == 13
    control = Control()
    lab = _lab(
        tmp_path / "raw",
        {"first": _ok(text), "second": _ok(text), "later": _ok("{}")},
        (
            (_FIRST, ("first",), "first", _NAME),
            (_SECOND, ("first", "second"), "second", _NAME),
            (_THIRD, ("later",), "later", _NAME),
        ),
        control=control,
    )
    limits = RuntimeLimits(
        max_artifact_bytes=12 if mode == "individual" else 13,
        max_collection_raw_bytes=25 if mode == "cumulative" else 28,
    )
    result = Runtime(composition=lab.composition, limits=limits).collect(lab.request)
    _assert_pipeline(lab, result, trace)
    assert tuple(result.artifacts) == retained and _calls(trace) == ("setup", *actions, "close")
    assert (result.error is not None) is global_failure
    assert control.events[-1].error_code is (
        ErrorCode.RESOURCE_LIMIT_EXCEEDED if global_failure else None
    )
    assert [(e.action_id, e.error_code, e.duration_ms) for e in control.events if e.kind is AF] == [
        (key, ErrorCode.RESOURCE_LIMIT_EXCEEDED if key in failed else None, 1.0) for key in actions
    ]
    if mode == "inclusive":
        assert result.features[_SECOND].source_artifact_refs == ("first", "second")
        assert result.features[_FIRST].data == result.features[_SECOND].data == {"name": "\u00e9"}


@pytest.mark.parametrize(
    ("individual", "aggregate", "accepted"),
    [
        (10, 19, (True, True, True)),
        (10, 18, (True, True, False)),
        (9, 12, (False, True, True)),
        (10, 12, (True, False, True)),
    ],
)
def test_feature_budgets_charge_exact_compact_utf8_only_on_retention(
    tmp_path: Path,
    trace: _Trace,
    individual: int,
    aggregate: int,
    accepted: tuple[bool, ...],
) -> None:
    control = Control()
    lab = _lab(
        tmp_path / "structured",
        {"read": _ok('{"n":"\u00e9"}')},
        (
            (
                _FIRST,
                ("read",),
                "read",
                '{"type":"object","properties":{"n":{"type":"string"}},"additionalProperties":false}',
            ),
            (_SECOND, ("read",), "`[0,1,2]`", _ARRAY),
            (_THIRD, ("read",), "`[]`", _ARRAY),
        ),
        control=control,
    )
    limits = RuntimeLimits(
        max_feature_data_bytes=individual, max_collection_feature_data_bytes=aggregate
    )
    result = Runtime(composition=lab.composition, limits=limits).collect(lab.request)
    assert _calls(trace) == ("setup", "read", "close") and len(trace.documents) == 3
    assert result.error is None and control.events[-1].error_code is None
    finishes = [e for e in control.events if e.kind is FF]
    for key, ok, event in zip((_FIRST, _SECOND, _THIRD), accepted, finishes, strict=True):
        feature = result.features[key]
        assert feature.source_artifact_refs == ("read",)
        assert (
            event.status
            is feature.status
            is (FeatureStatus.SUCCESS if ok else FeatureStatus.FAILED)
        )
        assert event.error_code is (None if ok else ErrorCode.RESOURCE_LIMIT_EXCEEDED)
        if not ok:
            assert feature.data is None and feature.error is not None
            assert feature.error.stage is ErrorStage.VALIDATION


@pytest.mark.parametrize("family", ("ssh", "https", "http"))
@pytest.mark.parametrize("with_control", (False, True))
def test_insecure_warning_is_independent_of_dispatch(
    tmp_path: Path,
    family: str,
    with_control: bool,
) -> None:
    control = Control() if with_control else None
    lab = (
        _fingerprinted(tmp_path / "ssh", control)
        if family == "ssh"
        else _http(tmp_path / "api", control)
    )
    if family == "ssh":
        endpoint = SSHEndpoint(host="lab.invalid", verify_host_key=False)
    elif family == "https":
        endpoint = HTTPEndpoint(host="lab.invalid", verify_tls=False)
    else:
        endpoint = HTTPEndpoint(host="lab.invalid", scheme="http")
        with pytest.raises(NipStackCoreUsageError, match="only NoAuth"):
            ConnectionTarget(
                endpoint=endpoint,
                authentication=UsernamePasswordAuth(
                    username="synthetic", password=SecretValue("synthetic")
                ),
            )
    runtime = Runtime(composition=lab.composition, limits=RuntimeLimits())
    assert not runtime.collect(lab.request).diagnostics
    insecure = replace(lab.request, target=replace(lab.request.target, endpoint=endpoint))
    observed = runtime.collect(insecure)
    (diagnostic,) = observed.diagnostics
    assert observed.status is CollectionStatus.SUCCESS and observed.error is None
    assert diagnostic.code is DiagnosticCode.INSECURE_TRANSPORT
    assert diagnostic.stage is ErrorStage.CONNECTION and not diagnostic.context


@pytest.mark.parametrize("policy", tuple(RawArtifactPolicy))
@pytest.mark.parametrize("expose", (False, True))
@pytest.mark.parametrize("fingerprint", (None, "identify"))
def test_runtime_double_opt_in_and_literal_raw_values(
    tmp_path: Path,
    trace: _Trace,
    policy: RawArtifactPolicy,
    expose: bool,
    fingerprint: str | None,
) -> None:
    scripts = {"empty": _ok(""), "null_value": _ok("null")}
    if fingerprint is not None:
        scripts[fingerprint] = _ok('{"name":"MATCH"}')
    control = Control()
    lab = _lab(
        tmp_path / "projection",
        scripts,
        ((_FIRST, ("empty",), "empty", _NAME), (_SECOND, ("null_value",), "`[]`", _ARRAY)),
        fingerprint=fingerprint,
        exposed=tuple(scripts) if expose else (),
        policy=policy,
        control=control,
    )
    runtime = Runtime(composition=lab.composition, limits=RuntimeLimits())
    result = runtime.collect(lab.request)
    _assert_pipeline(lab, result, trace)
    assert result.status is CollectionStatus.PARTIAL
    assert result.features[_SECOND].data == ()
    assert (
        result.features[_FIRST].error is not None
        and result.features[_FIRST].error.code is ErrorCode.PARSE_ERROR
    )
    assert control.events[-1].error_code is None
    assert (FINGERPRINT in [e.kind for e in control.events]) is (fingerprint is not None)
    for key, artifact in result.artifacts.items():
        assert artifact.content == (
            scripts[key].source if expose and policy is RawArtifactPolicy.PROFILE_DEFAULT else None
        )
    control.events.clear()
    rejected = runtime.collect(replace(lab.request, selection=FeatureSelection.features(_FIRST)))
    assert rejected.status is CollectionStatus.FAILED and rejected.error is None
    assert control.events[-1].status is CollectionStatus.FAILED
    assert control.events[-1].error_code is None


def test_payloads_remain_only_in_authorized_result_fields(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = '{"name":"payload_sentinel"}'
    control = Control()
    lab = _lab(
        tmp_path / "private",
        {"read": _ok(source)},
        ((_FIRST, ("read",), "read", _NAME),),
        exposed=("read",),
        control=control,
        post=True,
    )
    result = Runtime(composition=lab.composition, limits=RuntimeLimits()).collect(
        replace(lab.request, correlation_id=_CORRELATION)
    )
    assert result.artifacts["read"].content == source
    assert result.features[_FIRST].data == {"name": "payload_sentinel"}
    assert result.execution.correlation_id == _CORRELATION
    prohibited = repr((result, result.features, result.artifacts, lab.fake.journal))
    prohibited += repr([astuple(e) for e in control.events]) + caplog.text
    assert "sentinel" not in prohibited
