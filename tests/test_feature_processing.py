"""Offline 80B qualification using exact admitted components and simulated transport."""

import builtins
import io
import json
import os
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from itertools import count
from pathlib import Path
from typing import Literal, cast

import pytest
from fakes.connector import ActionScript, FakeConnector, FakeSession, Fault, Scenario, Step

from nipstack_core import (
    CollectionRequest,
    CollectionResult,
    CollectionStatus,
    ConnectionTarget,
    DiagnosticCode,
    ErrorCode,
    ErrorStage,
    ExecutionControl,
    ExecutionEvent,
    FeatureResult,
    FeatureSelection,
    FeatureStatus,
    HTTPEndpoint,
    NipStackCoreDiagnostic,
    NipStackCoreError,
    NipStackCoreUsageError,
    NoAuth,
    RawArtifact,
    RawArtifactPolicy,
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
from nipstack_core.connectors._timeouts import (
    ConnectorTimeoutDefaults,
    SessionOptions,
    TransportLimits,
)
from nipstack_core.contracts import results as result_contracts
from nipstack_core.contracts.json_data import JSONDocument, JSONValue, _freeze_json_document
from nipstack_core.execution import _acquisition, _collector, _feature_pipeline
from nipstack_core.execution._acquisition import (
    AcquisitionReport,
    CollectionClock,
    RuntimeLimits,
    acquire,
)
from nipstack_core.execution._collector import execute_collection
from nipstack_core.execution._composition import TransportComposition
from nipstack_core.execution._feature_pipeline import PreparedFeature
from nipstack_core.execution._feature_size import measure_feature_data
from nipstack_core.execution._observation import CollectionObserver
from nipstack_core.parsers._contracts import ParserError
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.jmespath import _adapter as jmespath_adapter
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.parsers.native import _adapter as native_adapter
from nipstack_core.parsers.native._adapter import NativeParserEngine
from nipstack_core.planning._planner import ExecutionPlan, build_execution_plan
from nipstack_core.profiles import loader
from nipstack_core.profiles._admission import ProfileLookup, ProfileRegistry
from nipstack_core.profiles.loader import LoadedProfile, LoadLimits, load_profile
from nipstack_core.profiles.registry import PreparedProfileSet
from nipstack_core.validation import _observation
from nipstack_core.validation._errors import ObservationSchemaError
from nipstack_core.validation._observation import PreparedObservationSchema

_Family = Literal["ssh", "http"]
_NOW = datetime(2026, 1, 2, tzinfo=UTC)
_VERSION = version("nipstack-core")
_FIRST = "check.global.zfirst"
_SECOND = "check.global.asecond"
_THIRD = "check.global.third"
_NAME = '{"type":"object","additionalProperties":false,"properties":{"name":{"type":"string"}}}'
_NUMBER = (
    '{"type":"object","required":["name"],"properties":{"name":{"type":"integer"}},'
    '"additionalProperties":false}'
)
_DETAIL = (
    '{"type":"object","required":["name","status"],'
    '"properties":{"name":{"type":"string"},"status":{"type":"null"}},'
    '"additionalProperties":false}'
)
_ARRAY = '{"type":"array","items":{"type":"integer"}}'
_NAME_DIGEST = "4e5133d6f38e1514becf27e8de409acb99b2f99d77d160ba50c66a5ef41ae546"
_DETAIL_DIGEST = "944c9096811d1a6c6c4b15e7f0d5d35ca79ff959bc8783401c97cf84a43e04c8"
_NUMBER_DIGEST = "1a4c7a982cd7bb46b068cb5ebf88d1fe21d869dcd64c201a08eba64aee7b04e4"
_NATIVE = "@section\nItem\n  Name: {{ name | required }}\n@end"
_NAME_SOURCE = '{"name":"LAB"}'
_CLI_SOURCE = "Item\n  Name: LAB\n"
_LIMITS = TransportLimits(
    max_connect_timeout=5,
    max_operation_timeout=9,
    exceptional_cleanup_timeout=1,
    max_source_bytes=100_000,
)
_DEFAULTS = ConnectorTimeoutDefaults(connect_timeout=2, operation_timeout=6)
_RUNTIME_LIMITS = RuntimeLimits()
_OK_STEP = Step()
_Feature = tuple[str, tuple[str, ...], str, str]


def _ok(source: str) -> ActionScript:
    return ActionScript(source=source, baseline="preserved")


def _api_failure(*, tainted: bool = False) -> ActionScript:
    return ActionScript(
        main=Step(failure=ErrorCode.API_ERROR), baseline="uncertain" if tainted else "preserved"
    )


class _Control:
    def __init__(self, *answers: bool | Exception) -> None:
        self.answers = iter(answers)
        self.calls = 0

    def should_cancel(self) -> bool:
        self.calls += 1
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def on_event(self, event: ExecutionEvent) -> None:
        pytest.fail("80B dispatched an event.")


@dataclass(frozen=True)
class _Lab:
    loaded: LoadedProfile
    fake: FakeConnector
    composition: TransportComposition
    request: CollectionRequest

    def run(
        self, *, limits: RuntimeLimits = _RUNTIME_LIMITS, clock: CollectionClock | None = None
    ) -> CollectionResult:
        return execute_collection(
            self.request,
            composition=self.composition,
            limits=limits,
            clock=clock or _clock(),
            collection_id="offline-80b",
            nipstack_core_version=_VERSION,
        )


def _clock() -> CollectionClock:
    utc, ticks = count(), count(step=1_000_000)
    return CollectionClock(
        utc_now=lambda: _NOW + timedelta(seconds=next(utc)), monotonic_now=lambda: next(ticks)
    )


def _compose(candidates: tuple[LoadedProfile, ...], *fakes: FakeConnector) -> TransportComposition:
    return TransportComposition(
        implementations=fakes,
        prepared=PreparedProfileSet(candidates=candidates),
        parser_registry=ParserRegistry(
            engines={"native": NativeParserEngine(), "jmespath": JMESPathParserEngine()}
        ),
        load_limits=LoadLimits(),
        transport_limits=_LIMITS,
    )


def _lab(
    root: Path,
    scripts: Mapping[str, ActionScript],
    features: tuple[_Feature, ...],
    *,
    family: _Family = "http",
    fingerprint: str | None = None,
    exposed: tuple[str, ...] = (),
    policy: RawArtifactPolicy = RawArtifactPolicy.PROFILE_DEFAULT,
    control: ExecutionControl | None = None,
    connect: Step = _OK_STEP,
    partial_connect: bool = False,
    open_cleanup: Step = _OK_STEP,
    setup: Step = _OK_STEP,
    close: Step = _OK_STEP,
    defaults: ConnectorTimeoutDefaults = _DEFAULTS,
    post: bool = False,
) -> _Lab:
    root.mkdir()
    provider: SSHProvider | HTTPProvider
    if family == "ssh":
        engine = "native"
        selector = ", driver: simulated, session_setup: [setup_sentinel]"
        provider = SSHProvider(
            provider_id="test_ssh",
            drivers={
                "simulated": SSHDriver(
                    auth_kinds={"username_password"},
                    operations={"session_setup"},
                    source_text=True,
                )
            },
        )
        target = ConnectionTarget(
            endpoint=SSHEndpoint(host="lab.invalid", known_hosts_file="/unread/trust_sentinel"),
            authentication=UsernamePasswordAuth(
                username="user_sentinel",
                password=SecretValue("secret_sentinel"),
            ),
        )
    else:
        engine = "jmespath"
        selector = ", authentication: simulated"
        provider = HTTPProvider(
            provider_id="test_http",
            strategies={
                "simulated": HTTPStrategy(
                    auth_kind="no_auth",
                    request_forms={"post_with_json_body": {"accept"}} if post else {"get": set()},
                    source_text=True,
                )
            },
        )
        target = ConnectionTarget(
            endpoint=HTTPEndpoint(host="lab.invalid", ca_file="/unread/ca_sentinel"),
            authentication=NoAuth(),
        )
    declarations = []
    for action_id in scripts:
        action = (
            "type: cli, command: command_sentinel"
            if family == "ssh"
            else (
                "type: http, request: {path: /request_sentinel, method: POST, "
                "headers: {Accept: header_sentinel}, body: {item: body_sentinel}}"
                if post
                else "type: http, request: {path: /request_sentinel}"
            )
        )
        expose = "true" if action_id in exposed else "false"
        declarations.append(
            f"  {action_id}: {{{action}, artifact: {{kind: status, expose_by_default: {expose}}}}}"
        )
    blocks = []
    for index, (feature_id, action_ids, template, schema) in enumerate(features):
        blocks.append(
            f"  {feature_id}:\n"
            f"    inputs: [{', '.join(action_ids)}]\n"
            f"    parser: {{engine: {engine}, template: {index}.template}}\n"
            f"    schema: {index}.json"
        )
        (root / f"{index}.template").write_text(
            f"<template>\n{template}\n</template>\n", encoding="utf-8"
        )
        (root / f"{index}.json").write_text(schema, encoding="utf-8")
    identify = (
        f"identification: {{action: {fingerprint}, match: {{include: [MATCH]}}}}\n"
        if fingerprint is not None
        else ""
    )
    (root / "profile.yaml").write_text(
        f"""spec_version: 1
id: example.{family}
version: '1.0.0'
metadata: {{name: Synthetic, vendor: example, platform_id: example, access_variant: {family}}}
connection: {{connector: {family}{selector}}}
{identify}actions:
{chr(10).join(declarations)}
features:
{chr(10).join(blocks)}
""",
        encoding="utf-8",
    )
    loaded = load_profile(root)
    fake = FakeConnector(
        provider=provider,
        timeouts=defaults,
        scenario=Scenario(
            actions=scripts,
            connect=connect,
            partial_connect=partial_connect,
            open_cleanup=open_cleanup,
            setup=(setup,) if family == "ssh" else (),
            close=close,
        ),
    )
    composition = _compose((loaded,), fake)
    assert not composition.profiles.issues
    return _Lab(
        loaded,
        fake,
        composition,
        CollectionRequest(
            profile_id=f"example.{family}",
            target=target,
            selection=FeatureSelection.all(),
            raw_artifact_policy=policy,
            execution_control=control,
            correlation_id="offline-correlation",
        ),
    )


@dataclass
class _Trace:
    reports: list[AcquisitionReport] = field(default_factory=list)
    plans: list[ExecutionPlan | ProfileLookup] = field(default_factory=list)
    lookups: list[str] = field(default_factory=list)
    sessions: list[FakeSession] = field(default_factory=list)
    processed: list[tuple[PreparedFeature, Mapping[str, RawArtifact]]] = field(default_factory=list)
    documents: list[JSONDocument] = field(default_factory=list)
    shared: list[tuple[TransportComposition, RuntimeLimits, CollectionClock | None]] = field(
        default_factory=list
    )


@pytest.fixture
def trace(monkeypatch: pytest.MonkeyPatch) -> _Trace:
    observed = _Trace()
    lookup = ProfileRegistry.lookup
    open_ = FakeConnector.open
    process = PreparedFeature.process
    validate = PreparedObservationSchema.validate

    def actual_acquire(
        request: CollectionRequest,
        /,
        *,
        composition: TransportComposition,
        limits: RuntimeLimits,
        clock: CollectionClock | None = None,
        observer: CollectionObserver | None = None,
    ) -> AcquisitionReport:
        observed.shared.append((composition, limits, clock))
        report = acquire(
            request, composition=composition, limits=limits, clock=clock, observer=observer
        )
        observed.reports.append(report)
        return report

    def actual_plan(
        registry: ProfileRegistry, /, *, profile_id: str, selection: FeatureSelection
    ) -> ExecutionPlan | ProfileLookup:
        result = build_execution_plan(registry, profile_id=profile_id, selection=selection)
        observed.plans.append(result)
        return result

    def actual_lookup(self: ProfileRegistry, profile_id: str) -> ProfileLookup:
        observed.lookups.append(profile_id)
        return lookup(self, profile_id)

    def actual_open(
        self: FakeConnector, *, target: ConnectionTarget, selector: str, options: SessionOptions
    ) -> FakeSession:
        session = open_(self, target=target, selector=selector, options=options)
        observed.sessions.append(session)
        return session

    def actual_process(
        self: PreparedFeature, artifacts: Mapping[str, RawArtifact], /
    ) -> JSONDocument:
        assert observed.reports
        assert observed.sessions[-1].journal[-1].kind == "effect"
        assert observed.sessions[-1].journal[-1].operation == "close"
        observed.processed.append((self, artifacts))
        return process(self, artifacts)

    def actual_validation(self: PreparedObservationSchema, document: JSONDocument, /) -> None:
        observed.documents.append(document)
        validate(self, document)

    monkeypatch.setattr(_collector, "acquire", actual_acquire)
    monkeypatch.setattr(_acquisition, "build_execution_plan", actual_plan)
    monkeypatch.setattr(ProfileRegistry, "lookup", actual_lookup)
    monkeypatch.setattr(FakeConnector, "open", actual_open)
    monkeypatch.setattr(PreparedFeature, "process", actual_process)
    monkeypatch.setattr(PreparedObservationSchema, "validate", actual_validation)
    return observed


def _assert_pipeline(lab: _Lab, result: CollectionResult, trace: _Trace) -> None:
    (report,) = trace.reports
    (plan,) = trace.plans
    assert report.plan is plan and isinstance(plan, ExecutionPlan)
    assert report.profile_identity is result.profile
    assert plan.profile is lab.composition.profiles.profiles[lab.request.profile_id]
    assert trace.lookups == [lab.request.profile_id]
    assert tuple(result.features) == tuple(plan.feature_inputs)
    assert result.error is report.stop_cause and result.diagnostics == report.diagnostics
    (session,) = trace.sessions
    calls = [
        (entry.operation, entry.action_id) for entry in session.journal if entry.kind == "call"
    ]
    assert calls == [
        ("setup", None),
        *(("execute", key) for key in report.outcomes),
        ("close", None),
    ]
    assert tuple(report.outcomes) == plan.action_ids[: len(report.outcomes)]
    assert all(
        result.features[key].schema_identity is plan.profile.features[key].schema_identity
        for key in result.features
    )
    assert tuple(result.artifacts) == tuple(
        artifact.artifact_id
        for artifact in report.outcomes.values()
        if isinstance(artifact, RawArtifact)
    )
    for key, item in result.features.items():
        assert item.source_artifact_refs == tuple(
            artifact.artifact_id
            for action_id in plan.feature_inputs[key]
            if isinstance(artifact := report.outcomes.get(action_id), RawArtifact)
        )
    assert [feature.feature_id for feature, _ in trace.processed] == [
        key for key, item in result.features.items() if item.status is not FeatureStatus.SKIPPED
    ]
    for prepared, inputs in trace.processed:
        assert prepared is plan.profile.features[prepared.feature_id]
        assert tuple(inputs) == prepared.action_ids
        assert all(
            artifact is report.outcomes[key] and isinstance(artifact.content, str)
            for key, artifact in inputs.items()
        )


# Golden wire builders contain only independently specified fixture values.
def _ts(seconds: int) -> str:
    return f"2026-01-02T00:00:{seconds:02d}.000000Z"


def _wire_error(code: str, stage: str, hint: str = "NEVER", **context: str) -> dict[str, JSONValue]:
    return {
        "code": code,
        "stage": stage,
        "retry_hint": hint,
        "context": context,
        "message": code.replace("_", " ").capitalize() + ".",
    }


def _wire_feature(
    feature_id: str,
    status: str,
    times: tuple[int, int],
    digest: str,
    refs: list[JSONValue],
    *,
    data: JSONValue = None,
    error: JSONValue = None,
) -> dict[str, JSONValue]:
    return {
        "feature_id": feature_id,
        "status": status,
        "started_at": _ts(times[0]),
        "finished_at": _ts(times[1]),
        "schema_identity": {
            "algorithm": "schema-c14n-v1",
            "digest": "sha256:" + digest,
        },
        "data": data,
        "error": error,
        "source_artifact_refs": refs,
    }


def _wire_artifact(action_id: str, stamp: int, content: str | None) -> dict[str, JSONValue]:
    return {
        "artifact_id": action_id,
        "action_id": action_id,
        "kind": "status",
        "content_type": "text/plain",
        "content": content,
        "acquired_at": _ts(stamp),
        "duration_ms": 1.0,
    }


def _wire_collection(
    family: _Family,
    status: str,
    finished: int,
    duration: float,
    features: Mapping[str, JSONValue],
    artifacts: Mapping[str, JSONValue],
    *,
    error: JSONValue = None,
) -> dict[str, JSONValue]:
    return {
        "status": status,
        "profile": {"profile_id": f"example.{family}", "version": "1.0.0"},
        "target": {
            "scheme": "ssh" if family == "ssh" else "https",
            "host": "lab.invalid",
            "port": 22 if family == "ssh" else 443,
        },
        "execution": {
            "collection_id": "offline-80b",
            "nipstack_core_version": _VERSION,
            "correlation_id": "offline-correlation",
            "started_at": _ts(0),
            "finished_at": _ts(finished),
            "duration_ms": duration,
        },
        "features": features,
        "artifacts": artifacts,
        "error": error,
        "diagnostics": [],
    }


def _json_matches(result: CollectionResult, expected: dict[str, JSONValue]) -> None:
    assert result.to_dict() == expected
    assert json.loads(json.dumps(result.to_dict(), allow_nan=False)) == expected


def _blocked(*_args: object, **_kwargs: object) -> None:
    pytest.fail("The prepared pipeline attempted prohibited I/O or preparation.")


def test_ssh_success_golden_with_one_masked_shared_artifact(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    lab = _lab(
        tmp_path / "ssh",
        {"read": _ok(_CLI_SOURCE)},
        ((_FIRST, ("read",), _NATIVE, _NAME), (_SECOND, ("read",), _NATIVE, _NAME)),
        family="ssh",
        exposed=("read",),
        policy=RawArtifactPolicy.NONE,
    )
    clock, limits = _clock(), RuntimeLimits()
    with monkeypatch.context() as block:
        for owner, name in (
            (builtins, "open"),
            (io, "open"),
            (os, "open"),
            (Path, "open"),
            (socket, "socket"),
            (socket, "getaddrinfo"),
            (socket, "create_connection"),
            (SecretValue, "reveal"),
            (time, "sleep"),
            (loader, "load_profile"),
            (PreparedProfileSet, "__init__"),
            (ProfileRegistry, "__init__"),
            (_feature_pipeline, "prepare_feature"),
            (_observation, "prepare_observation_schema"),
            (native_adapter, "compile_native"),
            (jmespath_adapter, "prepare_expression"),
        ):
            block.setattr(owner, name, _blocked)
        result = lab.run(clock=clock, limits=limits)
    _assert_pipeline(lab, result, trace)
    ((actual_composition, actual_limits, actual_clock),) = trace.shared
    assert (
        actual_composition is lab.composition and actual_limits is limits and actual_clock is clock
    )
    assert len(trace.documents) == len(trace.processed) == 2
    assert "sentinel" not in repr((result, result.features, result.artifacts)) + caplog.text
    _json_matches(
        result,
        _wire_collection(
            "ssh",
            "SUCCESS",
            6,
            3.0,
            {
                _FIRST: _wire_feature(
                    _FIRST, "SUCCESS", (2, 3), _NAME_DIGEST, ["read"], data={"name": "LAB"}
                ),
                _SECOND: _wire_feature(
                    _SECOND, "SUCCESS", (4, 5), _NAME_DIGEST, ["read"], data={"name": "LAB"}
                ),
            },
            {"read": _wire_artifact("read", 1, None)},
        ),
    )


def test_http_partial_golden_with_multi_input_and_real_schema_failure(
    tmp_path: Path, trace: _Trace
) -> None:
    lab = _lab(
        tmp_path / "http",
        {"inventory": _ok(_NAME_SOURCE), "status": _ok("null")},
        (
            (_FIRST, ("status", "inventory"), "{name: inventory.name, status: status}", _DETAIL),
            (_SECOND, ("inventory",), "inventory", _NUMBER),
        ),
        exposed=("status",),
    )
    result = lab.run()
    _assert_pipeline(lab, result, trace)
    assert len(trace.documents) == len(trace.processed) == 2
    _json_matches(
        result,
        _wire_collection(
            "http",
            "PARTIAL",
            7,
            5.0,
            {
                _FIRST: _wire_feature(
                    _FIRST,
                    "SUCCESS",
                    (3, 4),
                    _DETAIL_DIGEST,
                    ["status", "inventory"],
                    data={"name": "LAB", "status": None},
                ),
                _SECOND: _wire_feature(
                    _SECOND,
                    "FAILED",
                    (5, 6),
                    _NUMBER_DIGEST,
                    ["inventory"],
                    error=_wire_error("SCHEMA_VALIDATION_ERROR", "VALIDATION"),
                ),
            },
            {
                "inventory": _wire_artifact("inventory", 1, None),
                "status": _wire_artifact("status", 2, "null"),
            },
        ),
    )


def test_cancelled_golden_with_success_and_actual_failed_dependency(
    tmp_path: Path, trace: _Trace
) -> None:
    control = _Control(False, False, False, True)
    lab = _lab(
        tmp_path / "cancel",
        {"good": _ok(_NAME_SOURCE), "bad": _api_failure(), "later": _ok("{}")},
        (
            (_FIRST, ("good",), "good", _NAME),
            (_SECOND, ("later", "bad", "good"), "good", _NAME),
            (_THIRD, ("later",), "later", _NAME),
        ),
        control=control,
        exposed=("good",),
    )
    result = lab.run()
    _assert_pipeline(lab, result, trace)
    assert control.calls == 4 and len(trace.processed) == len(trace.documents) == 1
    cancelled = _wire_error("CANCELLED", "CANCELLATION")
    _json_matches(
        result,
        _wire_collection(
            "http",
            "CANCELLED",
            6,
            4.0,
            {
                _FIRST: _wire_feature(
                    _FIRST, "SUCCESS", (2, 3), _NAME_DIGEST, ["good"], data={"name": "LAB"}
                ),
                _SECOND: _wire_feature(
                    _SECOND,
                    "SKIPPED",
                    (4, 4),
                    _NAME_DIGEST,
                    ["good"],
                    error=_wire_error(
                        "DEPENDENCY_FAILED",
                        "ACTION",
                        "UNKNOWN",
                        cause_code="API_ERROR",
                        action_id="bad",
                    ),
                ),
                _THIRD: _wire_feature(_THIRD, "SKIPPED", (5, 5), _NAME_DIGEST, [], error=cancelled),
            },
            {"good": _wire_artifact("good", 1, _NAME_SOURCE)},
            error=cancelled,
        ),
    )


def test_fingerprint_mismatch_golden_retains_masked_descriptors_without_parsing(
    tmp_path: Path, trace: _Trace
) -> None:
    lab = _lab(
        tmp_path / "mismatch",
        {"later": _ok("{}"), "identify": _ok("fingerprint_sentinel")},
        ((_FIRST, ("identify",), "identify", _NAME), (_SECOND, ("later",), "later", _NAME)),
        fingerprint="identify",
        exposed=("identify", "later"),
    )
    result = lab.run()
    _assert_pipeline(lab, result, trace)
    assert not trace.processed and not trace.documents
    mismatch = _wire_error("FINGERPRINT_MISMATCH", "FINGERPRINT")
    _json_matches(
        result,
        _wire_collection(
            "http",
            "FAILED",
            4,
            3.0,
            {
                _FIRST: _wire_feature(
                    _FIRST, "SKIPPED", (2, 2), _NAME_DIGEST, ["identify"], error=mismatch
                ),
                _SECOND: _wire_feature(
                    _SECOND,
                    "SKIPPED",
                    (3, 3),
                    _NAME_DIGEST,
                    [],
                    error=_wire_error(
                        "DEPENDENCY_FAILED",
                        "FINGERPRINT",
                        cause_code="FINGERPRINT_MISMATCH",
                        action_id="later",
                    ),
                ),
            },
            {"identify": _wire_artifact("identify", 1, None)},
            error=mismatch,
        ),
    )


def _local_error(result: CollectionResult, key: str) -> dict[str, JSONValue]:
    error = result.features[key].error
    assert error is not None
    return _structured(error)


def _structured(error: NipStackCoreError) -> dict[str, JSONValue]:
    return {
        "code": error.code.value,
        "stage": error.stage.value,
        "retry_hint": error.retry_hint.value,
        "context": dict(error.context),
        "message": error.message,
    }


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
def test_no_plan_has_no_invented_features_artifacts_or_version(
    tmp_path: Path, trace: _Trace, problem: str, code: ErrorCode
) -> None:
    lab = _lab(
        tmp_path / "candidate",
        {"read": _ok(_NAME_SOURCE)},
        ((_FIRST, ("read",), "read", _NAME),),
    )
    if problem == "unknown":
        lab = replace(lab, request=replace(lab.request, profile_id="example.unknown"))
    elif problem == "invalid":
        loaded = replace(lab.loaded, resources={**lab.loaded.resources, "0.json": b"invalid"})
        lab = replace(lab, composition=_compose((loaded,), lab.fake))
    elif problem == "conflict":
        lab = replace(lab, composition=_compose((lab.loaded, lab.loaded), lab.fake))
    elif problem == "unavailable":
        lab = replace(lab, composition=_compose((lab.loaded,)))
    else:
        lab = replace(
            lab, request=replace(lab.request, selection=FeatureSelection.features(_SECOND))
        )
    result = lab.run()
    (report,) = trace.reports
    assert report.plan is None and result.profile is report.profile_identity
    assert result.profile.profile_id == lab.request.profile_id and result.profile.version is None
    assert not result.features and not result.artifacts
    assert not lab.fake.journal and not trace.processed
    assert result.status is CollectionStatus.FAILED and result.error is report.stop_cause
    assert result.error is not None and result.error.code is code
    assert result.error.stage.value == ("PLANNING" if problem == "selection" else "PROFILE")
    assert result.error.retry_hint.value == "NEVER"


@pytest.mark.parametrize(
    ("problem", "cause", "stage", "hint"),
    [
        ("target", "TARGET_INVALID", "CONNECTION", "NEVER"),
        ("timeout", "TARGET_INVALID", "CONNECTION", "NEVER"),
        ("open", "CONNECTION_TIMEOUT", "CONNECTION", "UNKNOWN"),
        ("setup", "SESSION_SETUP_ERROR", "SESSION_SETUP", "UNKNOWN"),
        ("fingerprint", "API_ERROR", "FINGERPRINT", "UNKNOWN"),
    ],
)
def test_preflight_and_early_stops_preserve_planned_skips(
    tmp_path: Path,
    trace: _Trace,
    problem: str,
    cause: str,
    stage: str,
    hint: str,
) -> None:
    ssh = problem == "setup"
    lab = _lab(
        tmp_path / "early",
        {
            "second": _ok("{}"),
            "first": _api_failure()
            if problem == "fingerprint"
            else _ok(_CLI_SOURCE if ssh else "{}"),
        },
        (
            (_FIRST, ("first",), _NATIVE, _NAME),
            (_SECOND, ("second",), _NATIVE, _NAME),
        )
        if ssh
        else (
            (_FIRST, ("second", "first"), "first", _NAME),
            (_SECOND, ("second",), "second", _NAME),
        ),
        family="ssh" if ssh else "http",
        fingerprint="first" if problem == "fingerprint" else None,
        connect=Step(seconds=2) if problem == "open" else Step(),
        setup=Step(failure=ErrorCode.SESSION_SETUP_ERROR) if ssh else Step(),
    )
    if problem == "target":
        target = ConnectionTarget(
            endpoint=SSHEndpoint(host="other.invalid"),
            authentication=UsernamePasswordAuth(
                username="synthetic", password=SecretValue("synthetic")
            ),
        )
        lab = replace(lab, request=replace(lab.request, target=target))
    elif problem == "timeout":
        lab = replace(
            lab, request=replace(lab.request, target=replace(lab.request.target, connect_timeout=8))
        )
    result = lab.run()
    assert result.status is CollectionStatus.FAILED and not trace.processed and not result.artifacts
    assert result.error is not None and _structured(result.error) == _wire_error(cause, stage, hint)
    assert tuple(result.features) == (_FIRST, _SECOND)
    assert {item.status for item in result.features.values()} == {FeatureStatus.SKIPPED}
    first_unavailable = "first" if problem in ("setup", "fingerprint") else "second"
    assert _local_error(result, _FIRST) == _wire_error(
        "DEPENDENCY_FAILED",
        stage,
        hint,
        cause_code=cause,
        action_id=first_unavailable,
    )
    assert _local_error(result, _SECOND) == _wire_error(
        "DEPENDENCY_FAILED",
        stage,
        hint,
        cause_code=cause,
        action_id="second",
    )
    assert all(
        item.schema_identity is not None and not item.source_artifact_refs
        for item in result.features.values()
    )
    assert bool(lab.fake.journal) is (problem not in ("target", "timeout"))


@pytest.mark.parametrize(
    "field", ("request", "composition", "limits", "clock", "identifier", "version", "default")
)
def test_misuse_and_effective_connector_default_fail_before_open(
    tmp_path: Path, trace: _Trace, field: str
) -> None:
    lab = _lab(
        tmp_path / "misuse",
        {"read": _ok("{}")},
        ((_FIRST, ("read",), "read", _NAME),),
        defaults=replace(_DEFAULTS, connect_timeout=8) if field == "default" else _DEFAULTS,
    )
    with pytest.raises(NipStackCoreUsageError) as failure:
        execute_collection(
            None if field == "request" else lab.request,  # type: ignore[arg-type]
            composition=None if field == "composition" else lab.composition,  # type: ignore[arg-type]
            limits=None if field == "limits" else _RUNTIME_LIMITS,  # type: ignore[arg-type]
            clock=None if field == "clock" else _clock(),  # type: ignore[arg-type]
            collection_id="\nprivate_sentinel" if field == "identifier" else "offline",
            nipstack_core_version="" if field == "version" else _VERSION,
        )
    assert "sentinel" not in str(failure.value)
    assert len(trace.lookups) == int(field == "default")
    assert not lab.fake.journal


def test_first_failed_input_is_selected_in_declared_not_acquisition_order(
    tmp_path: Path,
    trace: _Trace,
) -> None:
    long_id = "a" * 129
    lab = _lab(
        tmp_path / "many",
        {
            "a_first": _api_failure(),
            long_id: ActionScript(
                main=Step(failure=ErrorCode.OPERATION_TIMEOUT),
                baseline="preserved",
            ),
            "good": _ok("{}"),
        },
        ((_FIRST, (long_id, "a_first", "good"), "good", _NAME),),
    )
    result = lab.run()
    _assert_pipeline(lab, result, trace)
    assert result.status is CollectionStatus.FAILED and result.error is None
    assert not trace.processed
    assert result.features[_FIRST].source_artifact_refs == ("good",)
    assert _local_error(result, _FIRST) == _wire_error(
        "DEPENDENCY_FAILED",
        "ACTION",
        "UNKNOWN",
        cause_code="OPERATION_TIMEOUT",
    )


@pytest.mark.parametrize(
    "stop",
    ("taint", "control", "before_open", "raw", "cancel_close", "expected_close", "cancel_expected"),
)
def test_global_stops_preserve_first_cause_and_only_block_when_required(
    tmp_path: Path,
    trace: _Trace,
    stop: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    control = {
        "control": _Control(False, False, ValueError("control_sentinel")),
        "before_open": _Control(True),
        "cancel_close": _Control(False, False, False, True),
        "cancel_expected": _Control(False, False, False, True),
    }.get(stop)
    scripts = {
        "good": _ok("{}"),
        "bad": _ok('{"name":"large"}') if stop == "raw" else _api_failure(tainted=stop == "taint"),
        "later": _ok("{}"),
    }
    if stop == "expected_close":
        scripts["bad"] = _ok("{}")
    lab = _lab(
        tmp_path / "stops",
        scripts,
        (
            (_FIRST, ("good",), "good", _NAME),
            (_SECOND, ("good", "bad"), "good", _NAME),
            (_THIRD, ("later",), "later", _NAME),
        ),
        exposed=("good",),
        control=control,
        close=Step(
            failure=Fault.DEFECT
            if stop == "cancel_close"
            else ErrorCode.CLEANUP_ERROR
            if stop in ("expected_close", "cancel_expected")
            else None
        ),
    )
    limits = RuntimeLimits(max_collection_raw_bytes=2) if stop == "raw" else _RUNTIME_LIMITS
    outcome = lab.run(limits=limits)
    report = trace.reports[0]
    assert outcome.error is report.stop_cause and outcome.diagnostics == report.diagnostics
    assert len(outcome.features) == 3
    assert "sentinel" not in repr(outcome) + json.dumps(outcome.to_dict()) + caplog.text
    if stop == "expected_close":
        _assert_pipeline(lab, outcome, trace)
        assert outcome.status is CollectionStatus.SUCCESS and outcome.error is None
        assert [item.code.value for item in outcome.diagnostics] == ["CLEANUP_FAILED"]
        assert len(trace.processed) == 3
        return
    assert outcome.error is not None
    if stop in ("before_open", "cancel_close", "cancel_expected"):
        assert outcome.status is CollectionStatus.CANCELLED
        assert outcome.error.code is ErrorCode.CANCELLED
        assert _local_error(outcome, _THIRD) == _wire_error("CANCELLED", "CANCELLATION")
        if stop == "before_open":
            assert not lab.fake.journal and not outcome.artifacts and not trace.processed
        else:
            _assert_pipeline(lab, outcome, trace)
            [diagnostic] = outcome.diagnostics
            assert diagnostic.code.value == "CLEANUP_FAILED"
            assert outcome.artifacts["good"].content == "{}"
            if stop == "cancel_close":
                assert diagnostic.context == {"cause_code": "INTERNAL_ERROR"}
                assert _local_error(outcome, _FIRST) == _wire_error(
                    "INTERNAL_ERROR", "INTERNAL", "UNKNOWN"
                )
                assert not trace.processed
            else:
                assert diagnostic.context == {"cause_code": "CLEANUP_ERROR"}
                assert outcome.features[_FIRST].status is FeatureStatus.SUCCESS
                assert len(trace.processed) == 1
            assert _local_error(outcome, _SECOND) == _wire_error(
                "DEPENDENCY_FAILED",
                "ACTION",
                "UNKNOWN",
                cause_code="API_ERROR",
                action_id="bad",
            )
    else:
        _assert_pipeline(lab, outcome, trace)
        assert outcome.status is CollectionStatus.FAILED
        assert outcome.features[_FIRST].status is FeatureStatus.SUCCESS
        assert outcome.features[_SECOND].source_artifact_refs == ("good",)
        assert outcome.artifacts["good"].content == "{}"
        assert len(trace.processed) == 1
        cause = {
            "taint": ("API_ERROR", "ACTION", "UNKNOWN"),
            "control": ("EXECUTION_CONTROL_ERROR", "CANCELLATION", "NEVER"),
            "raw": ("RESOURCE_LIMIT_EXCEEDED", "ACTION", "NEVER"),
        }[stop]
        assert _structured(outcome.error) == _wire_error(*cause)
        assert _local_error(outcome, _THIRD) == _wire_error(
            "DEPENDENCY_FAILED",
            cause[1],
            cause[2],
            cause_code=cause[0],
            action_id="later",
        )
    assert [item.operation for item in lab.fake.journal].count("open") == int(stop != "before_open")
    if control is not None:
        assert (
            control.calls
            == {"control": 3, "before_open": 1, "cancel_close": 4, "cancel_expected": 4}[stop]
        )


@pytest.mark.parametrize("policy", tuple(RawArtifactPolicy))
@pytest.mark.parametrize("expose", (False, True))
@pytest.mark.parametrize("fingerprint", (False, True))
def test_raw_projection_is_double_opt_in_and_keeps_exact_text(
    tmp_path: Path,
    trace: _Trace,
    policy: RawArtifactPolicy,
    expose: bool,
    fingerprint: bool,
) -> None:
    scripts = {"empty": _ok(""), "null_value": _ok("null")}
    if fingerprint:
        scripts["identify"] = _ok('{"name":"MATCH"}')
    lab = _lab(
        tmp_path / "projection",
        scripts,
        ((_FIRST, ("empty",), "empty", _NAME), (_SECOND, ("null_value",), "`[]`", _ARRAY)),
        fingerprint="identify" if fingerprint else None,
        exposed=tuple(scripts) if expose else (),
        policy=policy,
    )
    result = lab.run()
    _assert_pipeline(lab, result, trace)
    assert result.status is CollectionStatus.PARTIAL
    assert (
        result.features[_SECOND].data == ()
        and result.features[_FIRST].status is FeatureStatus.FAILED
    )
    assert _local_error(result, _FIRST) == _wire_error("PARSE_ERROR", "PARSING")
    assert tuple(result.artifacts) == (
        ("identify", "empty", "null_value") if fingerprint else ("empty", "null_value")
    )
    assert len(trace.processed) == 2 and len(trace.documents) == 1
    for key, artifact in result.artifacts.items():
        original = trace.reports[0].outcomes[key]
        assert isinstance(original, RawArtifact) and original.content == scripts[key].source
        if expose and policy is RawArtifactPolicy.PROFILE_DEFAULT:
            assert artifact.content == original.content
        else:
            assert artifact == replace(original, content=None)


@pytest.mark.parametrize(
    ("individual", "aggregate", "expected"),
    [
        (10, 12, (True, False, True)),
        (10, 11, (True, False, False)),
        (9, 12, (False, True, True)),
        (10, 19, (True, True, True)),
    ],
)
def test_feature_retention_exact_thresholds_and_rejected_data_not_charged(
    tmp_path: Path,
    trace: _Trace,
    individual: int,
    aggregate: int,
    expected: tuple[bool, ...],
) -> None:
    lab = _lab(
        tmp_path / "retention",
        {"read": _ok('{"n":"é"}')},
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
    )
    result = lab.run(
        limits=RuntimeLimits(
            max_feature_data_bytes=individual,
            max_collection_feature_data_bytes=aggregate,
        )
    )
    _assert_pipeline(lab, result, trace)
    assert result.error is None
    assert len(trace.documents) == len(trace.processed) == 3
    for key, accepted in zip((_FIRST, _SECOND, _THIRD), expected, strict=True):
        if accepted:
            assert (
                result.features[key].status is FeatureStatus.SUCCESS
                and result.features[key].data is not None
            )
        else:
            assert result.features[key].data is None
            assert _local_error(result, key) == _wire_error("RESOURCE_LIMIT_EXCEEDED", "VALIDATION")


def test_identical_feature_outputs_are_charged_separately_and_collections_are_isolated(
    tmp_path: Path,
    trace: _Trace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = '{"name":"payload_sentinel"}'
    lab = _lab(
        tmp_path / "balance",
        {"read": _ok(source)},
        ((_FIRST, ("read",), "read", _NAME), (_SECOND, ("read",), "read", _NAME)),
        exposed=("read",),
    )
    limits = RuntimeLimits(
        max_artifact_bytes=len(source),
        max_collection_raw_bytes=len(source),
        max_feature_data_bytes=len(source),
        max_collection_feature_data_bytes=len(source) + 1,
    )
    first, second = lab.run(limits=limits), lab.run(limits=limits)
    assert first.to_dict() == second.to_dict()
    assert first.features is not second.features
    assert trace.reports[0].outcomes is not trace.reports[1].outcomes
    assert len(trace.sessions) == 2 and trace.sessions[0] is not trace.sessions[1]
    for result in (first, second):
        assert result.status is CollectionStatus.PARTIAL
        assert result.features[_FIRST].data == {"name": "payload_sentinel"}
        assert result.artifacts["read"].content == source
        assert _local_error(result, _SECOND) == _wire_error("RESOURCE_LIMIT_EXCEEDED", "VALIDATION")
        assert "sentinel" not in repr((result, result.features, result.artifacts)) + caplog.text


def test_real_parser_and_schema_limits_remain_separate_from_retention(
    tmp_path: Path,
    trace: _Trace,
) -> None:
    heavy_schema = json.dumps(
        {
            "type": "array",
            "items": {"enum": [None, [0] * 3999]},
        }
    )
    lab = _lab(
        tmp_path / "resources",
        {"many": _ok(json.dumps([None] * 1010)), "big": _ok("9" * 513)},
        (
            (_FIRST, ("many",), "many", heavy_schema),
            (_SECOND, ("big",), "`[]`", _ARRAY),
            (_THIRD, ("many",), "`{}`", _NAME),
        ),
    )
    outcome = lab.run()
    assert outcome.status is CollectionStatus.PARTIAL and outcome.error is None
    assert _local_error(outcome, _FIRST) == _wire_error("RESOURCE_LIMIT_EXCEEDED", "VALIDATION")
    assert _local_error(outcome, _SECOND) == _wire_error("RESOURCE_LIMIT_EXCEEDED", "PARSING")
    assert outcome.features[_THIRD].data == {}
    assert len(trace.documents) == 2 and len(trace.processed) == 3


def test_real_native_parse_failure_does_not_invalidate_shared_artifact(
    tmp_path: Path,
    trace: _Trace,
) -> None:
    lab = _lab(
        tmp_path / "native",
        {"read": _ok("item no_value")},
        (
            (
                _FIRST,
                ("read",),
                "@record\nitem {{ id }}\n  value {{ name | phrase | required }}\n@end",
                _ARRAY,
            ),
            (_SECOND, ("read",), "@record\nother {{ id }}\n@end", _ARRAY),
        ),
        family="ssh",
    )
    result = lab.run()
    _assert_pipeline(lab, result, trace)
    assert result.status is CollectionStatus.PARTIAL and result.error is None
    assert _local_error(result, _FIRST) == _wire_error("PARSE_ERROR", "PARSING")
    assert result.features[_SECOND].data == () and result.artifacts["read"].content is None
    assert trace.documents == [()]


@pytest.mark.parametrize(
    "fault",
    [
        ParserError("INVALID_INPUT"),
        ParserError("INVALID_TEMPLATE"),
        ParserError("ENGINE_UNAVAILABLE"),
        ObservationSchemaError("INVALID_SCHEMA"),
        NipStackCoreUsageError("internal_sentinel"),
        ValueError("parser_sentinel"),
        ("\ud800",),
        (float("nan"),),
        None,
    ],
    ids=["input", "template", "engine", "schema", "usage", "ordinary", "unicode", "nan", "none"],
)
def test_prepared_component_defects_are_isolated_not_classified_as_bad_source(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fault: Exception | JSONDocument | None,
) -> None:
    lab = _lab(
        tmp_path / "bad-component",
        {"read": _ok("{}")},
        ((_FIRST, ("read",), "read", _NAME), (_SECOND, ("read",), "read", _NAME)),
    )
    process = PreparedFeature.process

    def fail_first(self: PreparedFeature, artifacts: Mapping[str, RawArtifact], /) -> JSONDocument:
        if self.feature_id != _FIRST:
            return process(self, artifacts)
        assert tuple(artifacts) == ("read",) and artifacts["read"].content == "{}"
        if isinstance(fault, Exception):
            raise fault
        return cast(JSONDocument, fault)

    monkeypatch.setattr(PreparedFeature, "process", fail_first)
    result = lab.run()
    assert result.status is CollectionStatus.PARTIAL and result.error is None
    assert _local_error(result, _FIRST) == _wire_error("INTERNAL_ERROR", "INTERNAL", "UNKNOWN")
    assert result.features[_FIRST].data is None
    assert result.features[_FIRST].source_artifact_refs == ("read",)
    assert (
        result.features[_FIRST].schema_identity
        is lab.composition.profiles.profiles[lab.request.profile_id]
        .features[_FIRST]
        .schema_identity
    )
    assert result.features[_SECOND].data == {}
    assert (
        "sentinel"
        not in repr(result.features[_FIRST].error) + json.dumps(result.to_dict()) + caplog.text
    )
    assert [feature.feature_id for feature, _ in trace.processed] == [_SECOND]


def test_only_successfully_constructed_feature_results_consume_the_aggregate(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = _lab(
        tmp_path / "construction",
        {"read": _ok("{}")},
        (
            (_FIRST, ("read",), "read", _NAME),
            (_SECOND, ("read",), "`[]`", _ARRAY),
            (_THIRD, ("read",), "read", _NAME),
        ),
    )
    construct = FeatureResult.__post_init__
    measured_limits = []

    def reject_first(self: FeatureResult) -> None:
        if self.status is FeatureStatus.SUCCESS and self.feature_id == _FIRST:
            raise NipStackCoreUsageError("Incompatible validated data.")
        construct(self)

    def observe_size(data: JSONDocument, limit: int, /) -> int | None:
        measured_limits.append(limit)
        return measure_feature_data(data, limit)

    monkeypatch.setattr(FeatureResult, "__post_init__", reject_first)
    monkeypatch.setattr(_collector, "measure_feature_data", observe_size)
    result = lab.run(
        limits=RuntimeLimits(
            max_feature_data_bytes=4,
            max_collection_feature_data_bytes=2,
        )
    )
    _assert_pipeline(lab, result, trace)
    assert _local_error(result, _FIRST) == _wire_error("INTERNAL_ERROR", "INTERNAL", "UNKNOWN")
    assert result.features[_SECOND].data == ()
    assert _local_error(result, _THIRD) == _wire_error("RESOURCE_LIMIT_EXCEEDED", "VALIDATION")
    assert measured_limits == [4, 4, 4]


def _alter_handoff(
    monkeypatch: pytest.MonkeyPatch,
    alter: Callable[[AcquisitionReport], AcquisitionReport],
) -> None:
    original = _collector.acquire  # type: ignore[attr-defined]

    def acquire_then_alter(
        request: CollectionRequest,
        /,
        *,
        composition: TransportComposition,
        limits: RuntimeLimits,
        clock: CollectionClock,
    ) -> AcquisitionReport:
        return alter(original(request, composition=composition, limits=limits, clock=clock))

    monkeypatch.setattr(_collector, "acquire", acquire_then_alter)


def test_assembly_preserves_diagnostic_order_and_original_global_failure(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = _lab(
        tmp_path / "diagnostics",
        {"good": _ok("{}"), "bad": _api_failure(tainted=True)},
        ((_FIRST, ("good",), "good", _NAME), (_SECOND, ("bad",), "bad", _NAME)),
        close=Step(failure=ErrorCode.CLEANUP_ERROR),
    )
    earlier = NipStackCoreDiagnostic(
        code=DiagnosticCode.CLEANUP_FAILED,
        stage=ErrorStage.CLEANUP,
        context={"cause_code": "OPERATION_TIMEOUT"},
    )
    _alter_handoff(
        monkeypatch,
        lambda report: replace(
            report,
            diagnostics=(earlier, *report.diagnostics),
        ),
    )
    result = lab.run()
    assert result.status is CollectionStatus.FAILED and result.error is trace.reports[0].stop_cause
    assert result.error is not None and result.error.code is ErrorCode.API_ERROR
    assert result.features[_FIRST].data == {}
    assert result.diagnostics == (earlier, *trace.reports[0].diagnostics)
    assert result.to_dict()["diagnostics"] == [
        {
            "code": "CLEANUP_FAILED",
            "stage": "CLEANUP",
            "context": {"cause_code": code},
            "message": "Cleanup failed.",
        }
        for code in ("OPERATION_TIMEOUT", "CLEANUP_ERROR")
    ]


def test_unexplained_absence_blocks_processing_without_inventing_dependency_failure(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = _lab(
        tmp_path / "omission",
        {"good": _ok("{}"), "bad": _api_failure(), "lost": _ok("{}")},
        (
            (_FIRST, ("good",), "good", _NAME),
            (_SECOND, ("lost", "good", "bad"), "good", _NAME),
            (_THIRD, ("lost",), "lost", _NAME),
        ),
        exposed=("good", "lost"),
    )
    _alter_handoff(
        monkeypatch,
        lambda report: replace(
            report, outcomes={key: value for key, value in report.outcomes.items() if key != "lost"}
        ),
    )
    result = lab.run()
    assert result.status is CollectionStatus.FAILED and not trace.processed
    cause = _wire_error("INTERNAL_ERROR", "INTERNAL", "UNKNOWN")
    assert result.error is not None and _structured(result.error) == cause
    assert tuple(result.features) == (_FIRST, _SECOND, _THIRD)
    assert {feature.status for feature in result.features.values()} == {FeatureStatus.SKIPPED}
    assert _local_error(result, _FIRST) == _local_error(result, _THIRD) == cause
    assert _local_error(result, _SECOND) == _wire_error(
        "DEPENDENCY_FAILED",
        "ACTION",
        "UNKNOWN",
        cause_code="API_ERROR",
        action_id="bad",
    )
    assert result.features[_SECOND].source_artifact_refs == ("good",)
    assert not result.features[_THIRD].source_artifact_refs
    assert tuple(result.artifacts) == ("good",) and result.artifacts["good"].content == "{}"


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("association", "An acquired artifact has inconsistent provenance."),
        ("plan", "A planned Feature does not match its prepared inputs."),
        ("identity", "The acquisition report does not match the requested Profile."),
        ("empty", "An unplanned acquisition report requires a global cause."),
    ],
)
def test_irrecoverable_handoff_is_not_serialized_or_exposed(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
    message: str,
) -> None:
    lab = _lab(
        tmp_path / "corrupt",
        {"read": _ok('{"name":"artifact_sentinel"}')},
        ((_FIRST, ("read",), "read", _NAME),),
        exposed=("read",),
    )

    def corrupt(report: AcquisitionReport) -> AcquisitionReport:
        assert report.plan is not None
        if problem == "association":
            artifact = report.outcomes["read"]
            assert isinstance(artifact, RawArtifact)
            return replace(report, outcomes={"read": replace(artifact, artifact_id="wrong")})
        if problem == "plan":
            return replace(report, plan=replace(report.plan, feature_inputs={_FIRST: ("wrong",)}))
        if problem == "identity":
            return replace(
                report,
                profile_identity=replace(report.profile_identity, profile_id="other.profile"),
            )
        return replace(
            report,
            plan=None,
            fingerprint=None,
            outcomes={},
            profile_identity=replace(report.profile_identity, version=None),
        )

    _alter_handoff(monkeypatch, corrupt)
    with pytest.raises(RuntimeError) as failure:
        lab.run()
    assert str(failure.value) == message and not trace.processed


def test_timestamp_boundaries_exclude_each_defensive_copy_and_clamp_utc_rollback(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab = _lab(
        tmp_path / "time",
        {"read": _ok("{}"), "later": _api_failure()},
        ((_FIRST, ("read",), "read", _NAME), (_SECOND, ("later",), "later", _NAME)),
    )
    calls: list[str] = []
    utc_offsets = iter((7, 5, 6, 9, 8, 10))
    ticks = count(start=2_000_000, step=1_250_000)

    def utc_now() -> datetime:
        calls.append("utc")
        return _NOW + timedelta(seconds=next(utc_offsets))

    def monotonic_now() -> int:
        calls.append("tick")
        return next(ticks)

    process = PreparedFeature.process
    project, collect = _collector._project_artifacts, CollectionResult.__post_init__

    def observe_process(
        self: PreparedFeature, artifacts: Mapping[str, RawArtifact], /
    ) -> JSONDocument:
        calls.append("process")
        return process(self, artifacts)

    def observe_size(data: JSONDocument, limit: int, /) -> int | None:
        calls.append("measure")
        return measure_feature_data(data, limit)

    def observe_copy(data: object) -> JSONDocument:
        calls.append("copy-data")
        return _freeze_json_document(data)

    def observe_projection(
        report: AcquisitionReport, policy: RawArtifactPolicy
    ) -> dict[str, RawArtifact]:
        calls.append("project")
        return project(report, policy)

    def observe_assembly(self: CollectionResult) -> None:
        calls.append("assemble")
        collect(self)

    monkeypatch.setattr(PreparedFeature, "process", observe_process)
    monkeypatch.setattr(_collector, "measure_feature_data", observe_size)
    monkeypatch.setattr(result_contracts, "_freeze_json_document", observe_copy)
    monkeypatch.setattr(_collector, "_project_artifacts", observe_projection)
    monkeypatch.setattr(CollectionResult, "__post_init__", observe_assembly)
    result = lab.run(clock=CollectionClock(utc_now=utc_now, monotonic_now=monotonic_now))
    _assert_pipeline(lab, result, trace)
    assert calls == [
        "utc",
        "tick",
        "tick",
        "tick",
        "utc",
        "tick",
        "utc",
        "process",
        "measure",
        "utc",
        "copy-data",
        "utc",
        "project",
        "utc",
        "tick",
        "assemble",
    ]
    assert (
        result.execution.started_at
        == result.artifacts["read"].acquired_at
        == _NOW + timedelta(seconds=7)
    )
    assert result.features[_FIRST].started_at == _NOW + timedelta(seconds=7)
    assert result.features[_FIRST].finished_at == _NOW + timedelta(seconds=9)
    skipped = result.features[_SECOND]
    assert skipped.status is FeatureStatus.SKIPPED
    assert skipped.started_at == skipped.finished_at == _NOW + timedelta(seconds=9)
    assert (
        result.execution.finished_at == _NOW + timedelta(seconds=10)
        and result.execution.duration_ms == 5.0
    )


@pytest.mark.parametrize("invalid", ("naive_utc", "monotonic_rollback"))
def test_invalid_clock_cannot_return_fabricated_metadata(
    tmp_path: Path, trace: _Trace, invalid: str
) -> None:
    lab = _lab(tmp_path / "clock", {"read": _ok("{}")}, ((_FIRST, ("read",), "read", _NAME),))
    utc = iter(
        (_NOW, _NOW, _NOW, _NOW.replace(tzinfo=None) if invalid == "naive_utc" else _NOW, _NOW)
    )
    ticks = iter((0, 1, 2, 1))
    exception = NipStackCoreUsageError if invalid == "naive_utc" else RuntimeError
    with pytest.raises(exception):
        lab.run(clock=CollectionClock(utc_now=lambda: next(utc), monotonic_now=lambda: next(ticks)))
    assert len(trace.documents) == len(trace.processed) == 1
    assert trace.sessions[-1].journal[-1].operation == "close"


@pytest.mark.parametrize("kind", (KeyboardInterrupt, SystemExit, MemoryError))
def test_local_signals_and_memory_exhaustion_propagate_after_close(
    tmp_path: Path,
    trace: _Trace,
    monkeypatch: pytest.MonkeyPatch,
    kind: type[BaseException],
) -> None:
    lab = _lab(tmp_path / "signal", {"read": _ok("{}")}, ((_FIRST, ("read",), "read", _NAME),))
    signal = kind()

    def interrupt(_self: PreparedFeature, _artifacts: Mapping[str, RawArtifact], /) -> JSONDocument:
        assert trace.sessions[-1].journal[-1].operation == "close"
        raise signal

    monkeypatch.setattr(PreparedFeature, "process", interrupt)
    with pytest.raises(kind) as failure:
        lab.run()
    assert failure.value is signal
