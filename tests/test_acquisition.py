"""Qualify 80A with actual admitted plans and checkout-only simulated transport."""

import builtins
import io
import os
import socket
import time
from collections.abc import Callable
from dataclasses import FrozenInstanceError, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

import pytest
from fakes.connector import ActionScript, FakeConnector, FakeSession, Fault, Scenario, Step

from nipstack_core import (
    CollectionRequest,
    ConnectionTarget,
    DiagnosticCode,
    ErrorCode,
    ErrorStage,
    ExecutionControl,
    ExecutionEvent,
    FeatureSelection,
    HTTPEndpoint,
    NipStackCoreError,
    NipStackCoreUsageError,
    NoAuth,
    RawArtifact,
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
from nipstack_core.connectors._contracts import SessionState
from nipstack_core.connectors._failures import TransportError
from nipstack_core.connectors._registry import ResolvedConnector
from nipstack_core.connectors._text import AcquiredText
from nipstack_core.connectors._timeouts import (
    ConnectorTimeoutDefaults,
    SessionOptions,
    TransportLimits,
    resolve_action_timeout,
)
from nipstack_core.execution import _acquisition as engine
from nipstack_core.execution import _feature_pipeline
from nipstack_core.execution._acquisition import (
    AcquisitionReport,
    CollectionClock,
    FingerprintState,
    RuntimeLimits,
    acquire,
)
from nipstack_core.execution._composition import TransportComposition
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.parsers.native._adapter import NativeParserEngine
from nipstack_core.planning._planner import ExecutionPlan, build_execution_plan
from nipstack_core.profiles import ActionDefinition, CLIActionDefinition, HTTPActionDefinition
from nipstack_core.profiles._admission import ProfileLookup, ProfileRegistry, ValidatedProfile
from nipstack_core.profiles.loader import LoadedProfile, LoadLimits, load_profile
from nipstack_core.profiles.profile import ConnectionDefinition
from nipstack_core.profiles.registry import PreparedProfileSet

_Family = Literal["ssh", "http"]
_IDENTIFY = "Build. ready+"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_IDS = ("identify", "z_first", "a_second")
_SELECTED = FeatureSelection.features(
    "check.global.second", "config.global.shared", "check.global.first", "check.global.shared"
)
_LIMITS = TransportLimits(
    max_connect_timeout=5,
    max_operation_timeout=9,
    exceptional_cleanup_timeout=1,
    max_source_bytes=64,
)
_DEFAULTS = ConnectorTimeoutDefaults(connect_timeout=2, operation_timeout=6)
_MATCH = FingerprintState.CONFIRMED
_UNCONFIRMED = FingerprintState.UNCONFIRMED
_INTERNAL = (ErrorCode.INTERNAL_ERROR, ErrorStage.INTERNAL, RetryHint.UNKNOWN)
_CANCELLED = (ErrorCode.CANCELLED, ErrorStage.CANCELLATION, RetryHint.NEVER)
_RETENTION = (ErrorCode.RESOURCE_LIMIT_EXCEEDED, ErrorStage.ACTION, RetryHint.NEVER)


def _load(
    root: Path,
    family: _Family = "ssh",
    *,
    fingerprint: bool = True,
    connection_timeouts: str = ", connect_timeout: 4, operation_timeout: 8",
    fingerprint_timeout: str = "",
) -> LoadedProfile:
    root.mkdir()
    if family == "ssh":
        engine_name = "native"
        selector = ", driver: simulated, session_setup: [setup_sentinel]"
        action = "type: cli, command: command_sentinel"
        context = ", context: {enter: [enter_sentinel], exit: [exit_sentinel]}"
        template = "@section\nItem\n  Name: {{ name | required }}\n@end"
    else:
        engine_name = "jmespath"
        selector = ", authentication: simulated"
        action = "type: http, request: {path: /request_sentinel}"
        context = ""
        template = "{name: identify.name || z_first.name || a_second.name}"
    declarations = "".join(
        f"""  {feature_id}:
    inputs: [{action_id}]
    parser: {{engine: {engine_name}, template: status.template}}
    schema: status.json
"""
        for feature_id, action_id in (
            ("check.global.shared", "identify"),
            ("check.global.first", "z_first"),
            ("config.global.shared", "identify"),
            ("check.global.second", "a_second"),
            ("config.global.unused", "unused"),
        )
    )
    identify = "identification: {action: identify, match: {include: ['Build.', 'ready+'],"
    identify += " exclude: [blocked]}}\n"
    (root / "profile.yaml").write_text(
        f"""spec_version: 1
id: example.{family}
version: '1.0.0'
metadata: {{name: Synthetic, vendor: example, platform_id: example, access_variant: {family}}}
connection: {{connector: {family}{selector}{connection_timeouts}}}
{identify if fingerprint else ""}actions:
  z_first: {{{action}, artifact: {{kind: status}}}}
  unused: {{{action}, artifact: {{kind: status}}, operation_timeout: 10}}
  a_second: {{{action}, artifact: {{kind: status}}, operation_timeout: 4}}
  identify: {{{action}, artifact: {{kind: status}}{context}{fingerprint_timeout}}}
features:
{declarations}""",
        encoding="utf-8",
    )
    (root / "status.template").write_text(
        f"<template>\n{template}\n</template>\n", encoding="utf-8"
    )
    (root / "status.json").write_bytes(
        b'{"type":"object","additionalProperties":false,"properties":{"name":{"type":"string"}}}'
    )
    return load_profile(root)


@pytest.fixture
def loaded(tmp_path: Path) -> LoadedProfile:
    return _load(tmp_path / "ssh")


def _target(family: _Family) -> ConnectionTarget:
    if family == "http":
        return ConnectionTarget(
            endpoint=HTTPEndpoint(host="host-sentinel.invalid", ca_file="/unread/ca-sentinel"),
            authentication=NoAuth(),
            connect_timeout=3,
            operation_timeout=7,
        )
    return ConnectionTarget(
        endpoint=SSHEndpoint(
            host="host-sentinel.invalid", known_hosts_file="/unread/trust-sentinel"
        ),
        authentication=UsernamePasswordAuth(
            username="user_sentinel", password=SecretValue("secret_sentinel")
        ),
        connect_timeout=3,
        operation_timeout=7,
    )


def _request(family: _Family = "ssh", control: object = None) -> CollectionRequest:
    return CollectionRequest(
        profile_id=f"example.{family}",
        selection=_SELECTED,
        target=_target(family),
        correlation_id="correlation_sentinel",
        execution_control=cast(ExecutionControl | None, control),
    )


def _ok(source: str) -> ActionScript:
    return ActionScript(source=source, baseline="preserved")


def _identify(source: str = _IDENTIFY) -> ActionScript:
    return ActionScript(source=source, enter=(Step(),), exit=(Step(),), baseline="restored_by_exit")


def _scenario(family: _Family = "ssh", **overrides: ActionScript) -> Scenario:
    identify = (
        _identify() if family == "ssh" else replace(_ok(_IDENTIFY), http_connect=Step(seconds=1))
    )
    return Scenario(
        # Single-entry sequences prove the per-Collection cursors are independent.
        actions={"identify": (identify,), "z_first": _ok(""), "a_second": _ok("null"), **overrides},
        connect=Step() if family == "ssh" else None,
        setup=(Step(),) if family == "ssh" else (),
    )


def _fake(
    scenario: Scenario, family: _Family = "ssh", *, defaults: ConnectorTimeoutDefaults = _DEFAULTS
) -> FakeConnector:
    provider: SSHProvider | HTTPProvider
    if family == "ssh":
        provider = SSHProvider(
            provider_id="test_ssh",
            drivers={
                "simulated": SSHDriver(
                    auth_kinds={"username_password"},
                    operations={"session_setup", "context_enter", "context_exit"},
                    source_text=True,
                ),
            },
        )
    else:
        provider = HTTPProvider(
            provider_id="test_http",
            strategies={
                "simulated": HTTPStrategy(
                    auth_kind="no_auth", request_forms={"get": set()}, source_text=True
                ),
            },
        )
    return FakeConnector(provider=provider, timeouts=defaults, scenario=scenario)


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


@dataclass
class _Trace:
    lookups: list[tuple[str, ProfileLookup]] = field(default_factory=list)
    planning_calls: int = 0
    plans: list[ExecutionPlan | ProfileLookup] = field(default_factory=list)
    sessions: list[FakeSession] = field(default_factory=list)
    resolved_actions: list[ActionDefinition] = field(default_factory=list)
    executed_actions: list[ActionDefinition] = field(default_factory=list)


@pytest.fixture
def trace(monkeypatch: pytest.MonkeyPatch) -> _Trace:
    observed = _Trace()
    lookup = ProfileRegistry.lookup
    open_ = FakeConnector.open
    execute = FakeSession.execute

    def lookup_once(self: ProfileRegistry, profile_id: str) -> ProfileLookup:
        result = lookup(self, profile_id)
        observed.lookups.append((profile_id, result))
        return result

    def plan_once(
        registry: ProfileRegistry, /, *, profile_id: str, selection: FeatureSelection
    ) -> ExecutionPlan | ProfileLookup:
        observed.planning_calls += 1
        result = build_execution_plan(registry, profile_id=profile_id, selection=selection)
        observed.plans.append(result)
        return result

    def resolve(
        action: ActionDefinition,
        /,
        *,
        target: ConnectionTarget,
        connection: ConnectionDefinition,
        defaults: ConnectorTimeoutDefaults,
        limits: TransportLimits,
    ) -> float:
        observed.resolved_actions.append(action)
        return resolve_action_timeout(
            action, target=target, connection=connection, defaults=defaults, limits=limits
        )

    def open_session(
        self: FakeConnector, *, target: ConnectionTarget, selector: str, options: SessionOptions
    ) -> FakeSession:
        result = open_(self, target=target, selector=selector, options=options)
        observed.sessions.append(result)
        return result

    def execute_exact(
        self: FakeSession, action: ActionDefinition, /, *, timeout: float
    ) -> AcquiredText:
        observed.executed_actions.append(action)
        return execute(self, action, timeout=timeout)

    monkeypatch.setattr(ProfileRegistry, "lookup", lookup_once)
    monkeypatch.setattr(engine, "build_execution_plan", plan_once)
    monkeypatch.setattr(engine, "resolve_action_timeout", resolve)
    monkeypatch.setattr(FakeConnector, "open", open_session)
    monkeypatch.setattr(FakeSession, "execute", execute_exact)
    return observed


class _Control:
    def __init__(self, *answers: object) -> None:
        self._answers = iter(answers)
        self.calls = 0
        self.events = 0

    def should_cancel(self) -> object:
        self.calls += 1
        answer = next(self._answers)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def on_event(self, event: ExecutionEvent) -> None:
        self.events += 1
        raise AssertionError("80A must not dispatch events.")


def _shape(
    error: NipStackCoreError | RawArtifact | None,
) -> tuple[ErrorCode, ErrorStage, RetryHint]:
    assert isinstance(error, NipStackCoreError)
    return error.code, error.stage, error.retry_hint


def _artifact(report: AcquisitionReport, action_id: str) -> RawArtifact:
    outcome = report.outcomes[action_id]
    assert isinstance(outcome, RawArtifact)
    return outcome


def _calls(session: FakeSession) -> list[tuple[str, str | None]]:
    return [(entry.operation, entry.action_id) for entry in session.journal if entry.kind == "call"]


def _effects(session: FakeSession) -> list[tuple[str, str | None]]:
    return [
        (entry.operation, entry.action_id) for entry in session.journal if entry.kind == "effect"
    ]


def _closed(trace: _Trace, *action_ids: str, setup: bool = True) -> FakeSession:
    (session,) = trace.sessions
    assert session.state is SessionState.CLOSED
    expected: list[tuple[str, str | None]] = [("setup", None)] if setup else []
    expected.extend(("execute", action_id) for action_id in action_ids)
    assert _calls(session) == [*expected, ("close", None)]
    assert [effect for effect in _effects(session) if effect[0] == "close"] == [("close", None)]
    return session


def _forbidden(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("Acquisition must not access I/O, secrets or local processing.")


@pytest.mark.parametrize("family", ("ssh", "http"))
def test_nominal_collections_use_only_exact_planned_work_and_close(
    tmp_path: Path, family: _Family, trace: _Trace, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = _load(
        tmp_path / family,
        family,
        connection_timeouts=", connect_timeout: 20, operation_timeout: 30",
    )
    fake = _fake(
        _scenario(family, z_first=_ok("  é😀 raw_sentinel  ")),
        family,
        defaults=ConnectorTimeoutDefaults(connect_timeout=20, operation_timeout=30),
    )
    composition = _compose((loaded,), fake)
    admitted = composition.profiles.profiles[loaded.definition.profile_id]
    control = _Control(False, False, False, False)
    request = _request(family, control)
    ticks = iter((0, 2_500_000, 4_000_000, 5_000_000, 7_000_000, 7_000_000))
    later = _NOW + timedelta(seconds=1)
    utc = iter((_NOW, _NOW - timedelta(seconds=1), later))
    clock = CollectionClock(utc_now=lambda: next(utc), monotonic_now=lambda: next(ticks))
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
            (PreparedProfileSet, "__init__"),
            (ProfileRegistry, "__init__"),
            (_feature_pipeline, "prepare_feature"),
            (_feature_pipeline.PreparedFeature, "process"),
        ):
            block.setattr(owner, name, _forbidden)
        report = acquire(
            request,
            composition=composition,
            clock=clock,
            limits=RuntimeLimits(max_feature_data_bytes=1, max_collection_feature_data_bytes=1),
        )
        second = acquire(replace(request, execution_control=None), composition=composition)

    first_plan, second_plan = trace.plans
    assert report.plan is first_plan and second.plan is second_plan
    assert first_plan is not second_plan and isinstance(first_plan, ExecutionPlan)
    assert first_plan.profile is admitted
    assert report.profile_identity == first_plan.profile_identity
    assert tuple(first_plan.profile.loaded.definition.actions) == (
        "z_first",
        "unused",
        "a_second",
        "identify",
    )
    assert first_plan.action_ids == tuple(report.outcomes) == _IDS
    assert first_plan.feature_inputs["config.global.shared"] == ("identify",)
    assert first_plan.feature_inputs["check.global.shared"] == ("identify",)
    first = loaded.definition.actions["z_first"]
    last = loaded.definition.actions["a_second"]
    if isinstance(first, CLIActionDefinition) and isinstance(last, CLIActionDefinition):
        assert first.command == last.command
    else:
        assert isinstance(first, HTTPActionDefinition) and isinstance(last, HTTPActionDefinition)
        assert first.request == last.request
    expected_actions = tuple(loaded.definition.actions[action_id] for action_id in _IDS) * 2
    for actual in (trace.resolved_actions, trace.executed_actions):
        assert all(
            seen is expected for seen, expected in zip(actual, expected_actions, strict=True)
        )
    assert [profile_id for profile_id, _ in trace.lookups] == [request.profile_id] * 2
    assert trace.planning_calls == 2
    assert report.fingerprint is second.fingerprint is _MATCH
    assert report.processing_eligible and report.stop_cause is None and not report.diagnostics
    assert control.calls == 4 and control.events == 0
    assert report.outcomes is not second.outcomes
    artifacts = tuple(_artifact(report, action_id) for action_id in _IDS)
    assert [artifact.content for artifact in artifacts] == [
        _IDENTIFY,
        "  é😀 raw_sentinel  ",
        "null",
    ]
    assert [artifact.artifact_id for artifact in artifacts] == list(_IDS)
    assert [artifact.action_id for artifact in artifacts] == list(_IDS)
    assert {(artifact.kind, artifact.content_type) for artifact in artifacts} == {
        ("status", "text/plain")
    }
    assert [artifact.acquired_at for artifact in artifacts] == [_NOW, _NOW, later]
    assert [artifact.duration_ms for artifact in artifacts] == [2.5, 1, 0]
    with pytest.raises(TypeError):
        report.outcomes["identify"] = artifacts[0]  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        report.fingerprint = None  # type: ignore[misc]
    first_session, second_session = trace.sessions
    assert first_session is not second_session
    for session in trace.sessions:
        assert session.state is SessionState.CLOSED
        assert _calls(session) == [
            ("setup", None),
            *(("execute", action_id) for action_id in _IDS),
            ("close", None),
        ]
        assert [effect for effect in _effects(session) if effect[0] == "main"] == [
            ("main", action_id) for action_id in _IDS
        ]
        assert _effects(session).count(("setup", None)) == (1 if family == "ssh" else 0)
        assert _effects(session).count(("close", None)) == 1
        assert [entry.budget for entry in session.journal if entry.operation == "execute"] == [
            7,
            7,
            4,
        ]
    opens = [entry.options for entry in fake.journal if entry.operation == "open"]
    assert len(opens) == 2
    assert all(
        options is not None
        and (options.connect_timeout, options.session_operation_timeout) == (3, 7)
        for options in opens
    )
    assert "sentinel" not in repr((report, report.outcomes, fake.journal, first_session.journal))


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("UNKNOWN", ErrorCode.PROFILE_NOT_FOUND),
        ("INVALID", ErrorCode.PROFILE_INVALID),
        ("CONFLICT", ErrorCode.PROFILE_INVALID),
        ("UNAVAILABLE", ErrorCode.PROFILE_UNAVAILABLE),
    ],
)
def test_lookup_rejections_are_distinct_and_do_not_open(
    loaded: LoadedProfile, trace: _Trace, status: str, code: ErrorCode
) -> None:
    fake = _fake(_scenario())
    candidates: tuple[LoadedProfile, ...] = (loaded,)
    if status == "INVALID":
        candidates = (replace(loaded, resources={**loaded.resources, "status.json": b"not JSON"}),)
    elif status == "CONFLICT":
        candidates = (loaded, loaded)
    composition = _compose(candidates, *((fake,) if status != "UNAVAILABLE" else ()))
    control = _Control()
    request = _request(control=control)
    if status == "UNKNOWN":
        request = replace(request, profile_id="missing")
    report = acquire(request, composition=composition)
    ((profile_id, lookup),) = trace.lookups
    assert profile_id == request.profile_id and lookup.status == status
    assert trace.planning_calls == 1 and trace.plans == [lookup]
    assert _shape(report.stop_cause) == (code, ErrorStage.PROFILE, RetryHint.NEVER)
    assert report.plan is None and report.fingerprint is None
    assert report.profile_identity.version is None
    assert report.profile_identity.profile_id == profile_id
    assert not report.outcomes and not report.processing_eligible
    assert not fake.journal and not trace.sessions and not control.calls


@pytest.mark.parametrize(
    ("problem", "code", "stage", "resolved_ids"),
    [
        ("selection", ErrorCode.SELECTION_INVALID, ErrorStage.PLANNING, ()),
        ("target", ErrorCode.TARGET_INVALID, ErrorStage.CONNECTION, ()),
        ("target_timeout", ErrorCode.TARGET_INVALID, ErrorStage.CONNECTION, ()),
        ("profile_timeout", ErrorCode.PROFILE_INVALID, ErrorStage.PROFILE, ()),
        ("fingerprint_timeout", ErrorCode.PROFILE_INVALID, ErrorStage.PROFILE, ("identify",)),
        (
            "late_timeout",
            ErrorCode.PROFILE_INVALID,
            ErrorStage.PROFILE,
            ("identify", "z_first", "unused"),
        ),
        ("default", None, None, ()),
    ],
)
def test_preflight_finishes_before_control_or_open(
    tmp_path: Path,
    trace: _Trace,
    problem: str,
    code: ErrorCode | None,
    stage: ErrorStage | None,
    resolved_ids: tuple[str, ...],
) -> None:
    with_policy = ", connect_timeout: 10" if problem == "profile_timeout" else ""
    loaded = _load(
        tmp_path / "candidate",
        connection_timeouts=with_policy,
        fingerprint_timeout=", operation_timeout: 10" if problem == "fingerprint_timeout" else "",
    )
    defaults = replace(_DEFAULTS, operation_timeout=10) if problem == "default" else _DEFAULTS
    fake = _fake(_scenario(), defaults=defaults)
    composition = _compose((loaded,), fake)
    control = _Control()
    request = _request(control=control)
    if problem == "selection":
        request = replace(request, selection=FeatureSelection.features("check.global.missing"))
    elif problem == "target":
        request = replace(request, target=_target("http"))
    elif problem == "target_timeout":
        request = replace(request, target=replace(request.target, operation_timeout=10))
    elif problem == "profile_timeout":
        request = replace(request, target=replace(request.target, connect_timeout=None))
    elif problem == "late_timeout":
        request = replace(
            request,
            selection=FeatureSelection.features("check.global.first", "config.global.unused"),
        )
    elif problem == "default":
        request = replace(request, target=replace(request.target, operation_timeout=None))

    if problem == "default":
        with pytest.raises(
            NipStackCoreUsageError, match="^The effective Connector default timeout"
        ):
            acquire(request, composition=composition)
    else:
        report = acquire(request, composition=composition)
        assert _shape(report.stop_cause) == (code, stage, RetryHint.NEVER)
        assert not report.outcomes and not report.processing_eligible
        if problem == "selection":
            assert report.plan is None and report.fingerprint is None
            assert report.profile_identity.version is None
        else:
            (plan,) = trace.plans
            assert isinstance(plan, ExecutionPlan) and report.plan is plan
            assert plan.profile is composition.profiles.profiles[request.profile_id]
            assert (
                report.profile_identity == plan.profile_identity
                and report.fingerprint is _UNCONFIRMED
            )
    assert len(trace.lookups) == trace.planning_calls == 1
    assert tuple(action.action_id for action in trace.resolved_actions) == resolved_ids
    assert not fake.journal and not trace.sessions and not control.calls


def test_acquisition_argument_misuse_does_not_plan(trace: _Trace) -> None:
    with pytest.raises(NipStackCoreUsageError, match="requires a CollectionRequest"):
        acquire(None, composition=_compose(()))  # type: ignore[arg-type]
    assert not trace.lookups and trace.planning_calls == 0


@pytest.mark.parametrize(
    "source", ("build. ready+", "Build. ready", "Build_ ready+", "Build. ready+ blocked")
)
def test_literal_fingerprint_mismatch_stops_without_erasing_artifact(
    loaded: LoadedProfile, trace: _Trace, source: str
) -> None:
    fake = _fake(_scenario(identify=_identify(source)))
    control = _Control(False, False)
    report = acquire(_request(control=control), composition=_compose((loaded,), fake))
    assert _shape(report.stop_cause) == (
        ErrorCode.FINGERPRINT_MISMATCH,
        ErrorStage.FINGERPRINT,
        RetryHint.NEVER,
    )
    assert _artifact(report, "identify").content == source
    assert report.fingerprint is _UNCONFIRMED and not report.processing_eligible
    assert tuple(report.outcomes) == ("identify",) and control.calls == 2
    _closed(trace, "identify")


@pytest.mark.parametrize("incident", ("timeout", "decode", "exit", "individual", "aggregate"))
def test_fingerprint_keeps_true_failure_and_never_accepts_rejected_source(
    loaded: LoadedProfile, trace: _Trace, incident: str
) -> None:
    script = _identify()
    limits = RuntimeLimits()
    expected = (ErrorCode.RESOURCE_LIMIT_EXCEEDED, ErrorStage.FINGERPRINT, RetryHint.NEVER)
    if incident == "timeout":
        script = replace(script, source=None, main=Step(seconds=7), cleanup_safe=True)
        expected = (ErrorCode.OPERATION_TIMEOUT, ErrorStage.FINGERPRINT, RetryHint.UNKNOWN)
    elif incident == "decode":
        script = replace(script, source=None, main=Step(failure=Fault.DECODE), cleanup_safe=True)
        expected = (ErrorCode.COMMAND_ERROR, ErrorStage.FINGERPRINT, RetryHint.UNKNOWN)
    elif incident == "exit":
        script = replace(script, exit=(Step(failure=ErrorCode.CLEANUP_ERROR),))
        expected = (ErrorCode.CLEANUP_ERROR, ErrorStage.FINGERPRINT, RetryHint.NEVER)
    elif incident == "individual":
        limits = replace(limits, max_artifact_bytes=len(_IDENTIFY) - 1)
    else:
        limits = replace(limits, max_collection_raw_bytes=len(_IDENTIFY) - 1)
    fake = _fake(_scenario(identify=script))
    report = acquire(_request(), composition=_compose((loaded,), fake), limits=limits)
    assert _shape(report.stop_cause) == _shape(report.outcomes["identify"]) == expected
    assert tuple(report.outcomes) == ("identify",)
    assert report.fingerprint is _UNCONFIRMED and not report.processing_eligible
    _closed(trace, "identify")


@pytest.mark.parametrize(
    ("individual", "total", "expected", "fatal"),
    [
        (9, 13, ("é€😀", "null"), False),
        (8, 13, (None, "null"), False),
        (9, 12, ("é€😀", None), True),
    ],
)
def test_raw_utf8_thresholds_are_inclusive_and_charge_only_accepted_text(
    tmp_path: Path,
    trace: _Trace,
    individual: int,
    total: int,
    expected: tuple[str | None, str | None],
    fatal: bool,
) -> None:
    loaded = _load(tmp_path / "ssh", fingerprint=False)
    fake = _fake(_scenario(z_first=_ok("é€😀")))
    request = replace(
        _request(), selection=FeatureSelection.features("check.global.first", "check.global.second")
    )
    report = acquire(
        request,
        composition=_compose((loaded,), fake),
        limits=RuntimeLimits(max_artifact_bytes=individual, max_collection_raw_bytes=total),
    )
    assert report.fingerprint is FingerprintState.NOT_REQUIRED and report.processing_eligible
    for action_id, text in zip(("z_first", "a_second"), expected, strict=True):
        if text is None:
            assert _shape(report.outcomes[action_id]) == _RETENTION
        else:
            assert _artifact(report, action_id).content == text
    if fatal:
        assert report.stop_cause is report.outcomes["a_second"]
    else:
        assert report.stop_cause is None
    _closed(trace, "z_first", "a_second")


def test_fingerprint_shared_once_empty_text_and_individual_rejection_precede_aggregate(
    loaded: LoadedProfile, trace: _Trace
) -> None:
    fake = _fake(_scenario(z_first=_ok("x" * (len(_IDENTIFY) + 1)), a_second=_ok("")))
    report = acquire(
        _request(),
        composition=_compose((loaded,), fake),
        limits=RuntimeLimits(
            max_artifact_bytes=len(_IDENTIFY), max_collection_raw_bytes=len(_IDENTIFY)
        ),
    )
    assert report.stop_cause is None and report.processing_eligible
    assert _artifact(report, "identify").content == _IDENTIFY
    assert _shape(report.outcomes["z_first"]) == _RETENTION
    assert _artifact(report, "a_second").content == ""
    _closed(trace, *_IDS)


@pytest.mark.parametrize(
    ("name", "default"),
    [
        ("max_artifact_bytes", 8_388_608),
        ("max_collection_raw_bytes", 33_554_432),
        ("max_feature_data_bytes", 8_388_608),
        ("max_collection_feature_data_bytes", 67_108_864),
    ],
)
def test_runtime_policy_requires_positive_exact_integers(name: str, default: int) -> None:
    policy = RuntimeLimits()
    assert getattr(policy, name) == default
    with pytest.raises(FrozenInstanceError):
        setattr(policy, name, 1)
    for invalid in (True, 0, -1, 1.0):
        with pytest.raises(NipStackCoreUsageError, match="positive integers"):
            replace(policy, **{name: invalid})  # type: ignore[arg-type]


@pytest.mark.parametrize("incident", ("open", "auth", "setup", "deferred_http"))
def test_transport_failure_is_classified_at_the_actual_operation(
    tmp_path: Path, trace: _Trace, incident: str
) -> None:
    family: _Family = "http" if incident == "deferred_http" else "ssh"
    loaded = _load(tmp_path / family, family)
    scenario = _scenario(family)
    code, stage, hint = ErrorCode.CONNECTION_TIMEOUT, ErrorStage.CONNECTION, RetryHint.UNKNOWN
    if incident == "open":
        scenario = replace(scenario, connect=Step(seconds=3), partial_connect=True)
    elif incident == "auth":
        scenario = replace(
            scenario,
            authenticate=Step(failure=ErrorCode.AUTHENTICATION_ERROR),
            open_cleanup=Step(failure=ErrorCode.CLEANUP_ERROR),
        )
        code, hint = ErrorCode.AUTHENTICATION_ERROR, RetryHint.NEVER
    elif incident == "setup":
        scenario = replace(scenario, setup=(Step(failure=ErrorCode.SESSION_SETUP_ERROR),))
        code, stage = ErrorCode.SESSION_SETUP_ERROR, ErrorStage.SESSION_SETUP
    else:
        scenario = _scenario("http", identify=replace(_ok(_IDENTIFY), http_connect=Step(seconds=3)))
        stage = ErrorStage.FINGERPRINT
    fake = _fake(scenario, family)
    request = _request(family)
    report = acquire(request, composition=_compose((loaded,), fake))
    assert _shape(report.stop_cause) == (code, stage, hint)
    assert report.fingerprint is _UNCONFIRMED and not report.processing_eligible
    operations = [entry.operation for entry in fake.journal]
    assert operations.count("open") == 1
    if incident in ("open", "auth"):
        assert not trace.sessions and not report.outcomes
        assert operations == (
            ["open", "connect", "authenticate", "open_cleanup"]
            if incident == "auth"
            else ["open", "connect", "open_cleanup"]
        )
        assert [diagnostic.context["cause_code"] for diagnostic in report.diagnostics] == (
            ["AUTHENTICATION_ERROR"] if incident == "auth" else []
        )
    elif incident == "setup":
        assert not report.outcomes
        _closed(trace)
    else:
        assert _shape(report.outcomes["identify"]) == (code, stage, hint)
        session = _closed(trace, "identify")
        assert _effects(session) == [("action_connect", "identify"), ("close", None)]


def test_http_deferred_connection_failure_outside_fingerprint_is_an_action_failure(
    tmp_path: Path, trace: _Trace
) -> None:
    loaded = _load(tmp_path / "http", "http", fingerprint=False)
    fake = _fake(_scenario("http", z_first=ActionScript(http_connect=Step(seconds=3))), "http")
    report = acquire(_request("http"), composition=_compose((loaded,), fake))
    assert (
        _shape(report.outcomes["z_first"])
        == _shape(report.stop_cause)
        == (ErrorCode.CONNECTION_TIMEOUT, ErrorStage.ACTION, RetryHint.UNKNOWN)
    )
    assert report.processing_eligible
    assert _effects(_closed(trace, "z_first")) == [("action_connect", "z_first"), ("close", None)]


@pytest.mark.parametrize("baseline", ("preserved", "uncertain"))
def test_ready_failure_continues_but_tainted_failure_stops_with_primary(
    loaded: LoadedProfile, trace: _Trace, baseline: Literal["preserved", "uncertain"]
) -> None:
    script = ActionScript(main=Step(failure=ErrorCode.COMMAND_ERROR), baseline=baseline)
    fake = _fake(_scenario(z_first=script))
    report = acquire(_request(), composition=_compose((loaded,), fake))
    failure = report.outcomes["z_first"]
    assert _shape(failure) == (ErrorCode.COMMAND_ERROR, ErrorStage.ACTION, RetryHint.UNKNOWN)
    assert report.processing_eligible and report.fingerprint is _MATCH
    assert _artifact(report, "identify").content == _IDENTIFY
    if baseline == "preserved":
        assert report.stop_cause is None and _artifact(report, "a_second").content == "null"
        _closed(trace, *_IDS)
    else:
        assert report.stop_cause is failure and "a_second" not in report.outcomes
        session = _closed(trace, "identify", "z_first")
        assert [effect for effect in _effects(session) if effect[1] == "z_first"] == [
            ("main", "z_first")
        ]
    assert not report.diagnostics


@pytest.mark.parametrize("main_failure", (False, True))
def test_context_and_final_close_failures_are_never_replayed_or_merged(
    tmp_path: Path, trace: _Trace, main_failure: bool
) -> None:
    loaded = _load(tmp_path / "ssh", fingerprint=False)
    identify = ActionScript(
        source=None if main_failure else "not retained",
        main=Step(failure=ErrorCode.COMMAND_ERROR if main_failure else None),
        enter=(Step(),),
        exit=(Step(failure=ErrorCode.CLEANUP_ERROR),),
        baseline="restored_by_exit",
        cleanup_safe=True,
    )
    fake = _fake(replace(_scenario(identify=identify), close=Step(failure=ErrorCode.CLEANUP_ERROR)))
    report = acquire(_request(), composition=_compose((loaded,), fake))
    expected = (
        (ErrorCode.COMMAND_ERROR, ErrorStage.ACTION, RetryHint.UNKNOWN)
        if main_failure
        else (ErrorCode.CLEANUP_ERROR, ErrorStage.CLEANUP, RetryHint.NEVER)
    )
    assert _shape(report.stop_cause) == _shape(report.outcomes["identify"]) == expected
    assert report.processing_eligible and _artifact(report, "a_second").content == "null"
    assert [(item.code, item.stage, dict(item.context)) for item in report.diagnostics] == [
        *(
            ([(DiagnosticCode.CLEANUP_FAILED, ErrorStage.CLEANUP, {"cause_code": "COMMAND_ERROR"})])
            if main_failure
            else []
        ),
        (DiagnosticCode.CLEANUP_FAILED, ErrorStage.CLEANUP, {"cause_code": "CLEANUP_ERROR"}),
    ]
    session = _closed(trace, "z_first", "a_second", "identify")
    assert [effect for effect in _effects(session) if "exit" in effect[0]] == [
        ("exceptional_exit" if main_failure else "exit", "identify")
    ]


@pytest.mark.parametrize("poll", (0, 1, 2, 3, 4))
def test_cancellation_only_at_exact_boundaries(
    loaded: LoadedProfile, trace: _Trace, poll: int
) -> None:
    control = _Control(*((False,) * poll), True)
    fake = _fake(_scenario())
    report = acquire(_request(control=control), composition=_compose((loaded,), fake))
    if poll < 4:
        assert _shape(report.stop_cause) == _CANCELLED
        assert control.calls == poll + 1
    else:
        assert report.stop_cause is None and control.calls == 4
    if poll:
        _closed(trace, *_IDS[: poll - 1])
    else:
        assert not fake.journal and not trace.sessions
    assert tuple(report.outcomes) == _IDS[: max(0, poll - 1)]
    assert report.processing_eligible is (poll >= 2)
    assert report.fingerprint is (_MATCH if poll >= 2 else _UNCONFIRMED)
    assert not control.events


@pytest.mark.parametrize("incident", ("missing", "not_callable", "integer", "error"))
def test_execution_control_failure_isolated_from_acquisition(
    loaded: LoadedProfile, trace: _Trace, incident: str, caplog: pytest.LogCaptureFixture
) -> None:
    control: object
    if incident == "missing":
        control = object()
    elif incident == "not_callable":
        control = type("NonCallable", (), {"should_cancel": False})()
    else:
        control = _Control(
            False, False, False, 1 if incident == "integer" else ValueError("control_sentinel")
        )
    fake = _fake(
        _scenario(
            z_first=ActionScript(main=Step(failure=ErrorCode.COMMAND_ERROR), baseline="preserved")
        )
    )
    report = acquire(_request(control=control), composition=_compose((loaded,), fake))
    assert _shape(report.stop_cause) == (
        ErrorCode.EXECUTION_CONTROL_ERROR,
        ErrorStage.CANCELLATION,
        RetryHint.NEVER,
    )
    if isinstance(control, _Control):
        assert control.calls == 4 and not control.events
        _closed(trace, "identify", "z_first")
        assert report.processing_eligible
        assert _artifact(report, "identify").content == _IDENTIFY
        assert _shape(report.outcomes["z_first"]) == (
            ErrorCode.COMMAND_ERROR,
            ErrorStage.ACTION,
            RetryHint.UNKNOWN,
        )
        assert "a_second" not in report.outcomes
    else:
        assert not fake.journal and not report.outcomes and not report.processing_eligible
    assert "sentinel" not in repr(report) + caplog.text


@pytest.mark.parametrize(
    "where",
    (
        "planning",
        "resolution",
        "open",
        "setup",
        "action",
        "state",
        "wrong_stage",
        "wrong_result",
        "clock",
    ),
)
def test_unexpected_acquisition_defects_are_not_consumer_or_transport_failures(
    loaded: LoadedProfile,
    trace: _Trace,
    where: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    scenario = _scenario()
    clock = None
    if where == "planning":

        def fail_planning(
            registry: ProfileRegistry, /, *, profile_id: str, selection: FeatureSelection
        ) -> ExecutionPlan:
            build_execution_plan(registry, profile_id=profile_id, selection=selection)
            raise NipStackCoreUsageError("internal_sentinel")

        monkeypatch.setattr(engine, "build_execution_plan", fail_planning)
    elif where == "resolution":
        resolve_transport = TransportComposition.resolve_transport

        def fail_resolution(
            self: TransportComposition, profile: ValidatedProfile, /, *, target: ConnectionTarget
        ) -> ResolvedConnector:
            resolve_transport(self, profile, target=target)
            raise NipStackCoreUsageError("internal_sentinel")

        monkeypatch.setattr(TransportComposition, "resolve_transport", fail_resolution)
    elif where == "open":
        scenario = replace(scenario, connect=Step(failure=Fault.DEFECT), partial_connect=True)
    elif where == "setup":
        scenario = replace(scenario, setup=(Step(failure=Fault.DEFECT),))
    elif where == "action":
        scenario = _scenario(z_first=ActionScript(source="raw_sentinel", baseline="uncertain"))
    elif where == "state":
        state = vars(FakeSession)["state"]
        assert isinstance(state, property) and state.fget is not None
        getter = state.fget

        def incorrectly_ready(self: FakeSession) -> SessionState:
            actual = getter(self)
            assert isinstance(actual, SessionState)
            return SessionState.READY if actual is SessionState.OPEN else actual

        monkeypatch.setattr(FakeSession, "state", property(incorrectly_ready))
    elif where in ("wrong_stage", "wrong_result"):
        execute = FakeSession.execute

        def invalid_execute(
            self: FakeSession, action: ActionDefinition, /, *, timeout: float
        ) -> AcquiredText:
            execute(self, action, timeout=timeout)
            if where == "wrong_stage":
                raise TransportError(ErrorCode.CONNECTION_ERROR, ErrorStage.CONNECTION)
            return cast(AcquiredText, object())

        monkeypatch.setattr(FakeSession, "execute", invalid_execute)
    else:
        ticks = iter((0, 2, 3, 1))
        clock = CollectionClock(utc_now=lambda: _NOW, monotonic_now=lambda: next(ticks))
    fake = _fake(scenario)
    report = acquire(_request(), composition=_compose((loaded,), fake), clock=clock)
    assert _shape(report.stop_cause) == _INTERNAL
    assert report.processing_blocked and not report.processing_eligible
    assert not report.diagnostics and "sentinel" not in repr(report) + caplog.text
    if where in ("planning", "resolution", "open"):
        assert not trace.sessions and not report.outcomes
        assert [item.operation for item in fake.journal] == (
            ["open", "connect", "open_cleanup"] if where == "open" else []
        )
    elif where == "state":
        assert not report.outcomes
        _closed(trace, setup=False)
    elif where == "setup":
        assert not report.outcomes
        _closed(trace)
    elif where in ("wrong_stage", "wrong_result"):
        _closed(trace, "identify")
        assert _shape(report.outcomes["identify"]) == _INTERNAL
    else:
        _closed(trace, "identify", "z_first")
        assert _artifact(report, "identify").content == _IDENTIFY
        assert _shape(report.outcomes["z_first"]) == _INTERNAL


@pytest.mark.parametrize("stop", ("none", "cancelled", "mismatch"))
@pytest.mark.parametrize("expected", (True, False))
def test_final_close_precedence(
    loaded: LoadedProfile, trace: _Trace, stop: str, expected: bool
) -> None:
    scenario = _scenario()
    control = None
    shape = None
    if stop == "cancelled":
        control = _Control(False, False, True)
        shape = _CANCELLED
    elif stop == "mismatch":
        scenario = _scenario(identify=_identify("mismatch"))
        shape = (ErrorCode.FINGERPRINT_MISMATCH, ErrorStage.FINGERPRINT, RetryHint.NEVER)
    failure = ErrorCode.CLEANUP_ERROR if expected else Fault.DEFECT
    fake = _fake(replace(scenario, close=Step(failure=failure)))
    report = acquire(_request(control=control), composition=_compose((loaded,), fake))
    if shape is None and expected:
        assert report.stop_cause is None
    else:
        assert _shape(report.stop_cause) == (shape or _INTERNAL)
    (diagnostic,) = report.diagnostics
    assert (
        diagnostic.code is DiagnosticCode.CLEANUP_FAILED and diagnostic.stage is ErrorStage.CLEANUP
    )
    assert diagnostic.context == {"cause_code": "CLEANUP_ERROR" if expected else "INTERNAL_ERROR"}
    assert report.processing_eligible is (expected and stop != "mismatch")
    assert report.processing_blocked is not expected
    assert _artifact(report, "identify").content == (
        "mismatch" if stop == "mismatch" else _IDENTIFY
    )
    _closed(trace, *(_IDS if stop == "none" else ("identify",)))


def test_mixed_transport_group_is_not_flattened_during_unexpected_close(
    loaded: LoadedProfile, trace: _Trace, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = _scenario(
        identify=ActionScript(
            main=Step(failure=ErrorCode.COMMAND_ERROR),
            enter=(Step(),),
            exit=(Step(failure=Fault.DEFECT),),
            cleanup_safe=True,
            baseline="restored_by_exit",
        )
    )
    fake = _fake(replace(scenario, close=Step(failure=Fault.DEFECT)))
    run_session = engine._run_session
    observed: list[tuple[type[BaseException], ...]] = []

    def observe(run: Callable[[], None]) -> None:
        try:
            run()
        except ExceptionGroup as caught:
            primary, close = caught.exceptions
            assert isinstance(primary, ExceptionGroup) and isinstance(close, RuntimeError)
            original, cleanup = primary.exceptions
            assert isinstance(original, TransportError) and original.code is ErrorCode.COMMAND_ERROR
            observed.append((type(original), type(cleanup), type(close)))
            raise

    def capture(
        request: CollectionRequest,
        resolved: ResolvedConnector,
        options: SessionOptions,
        actions: tuple[tuple[ActionDefinition, float], ...],
        progress: engine._Progress,
        limits: RuntimeLimits,
        clock: CollectionClock,
    ) -> None:
        observe(lambda: run_session(request, resolved, options, actions, progress, limits, clock))

    monkeypatch.setattr(engine, "_run_session", capture)
    report = acquire(_request(), composition=_compose((loaded,), fake))
    assert observed == [(TransportError, RuntimeError, RuntimeError)]
    assert _shape(report.stop_cause) == _shape(report.outcomes["identify"]) == _INTERNAL
    assert report.processing_blocked
    assert [item.context["cause_code"] for item in report.diagnostics] == ["INTERNAL_ERROR"]
    session = _closed(trace, "identify")
    assert [item for item in _effects(session) if "exit" in item[0]] == [
        ("exceptional_exit", "identify")
    ]


@pytest.mark.parametrize(
    ("where", "primary", "close", "signal"),
    [
        ("control", Fault.INTERRUPT, None, KeyboardInterrupt),
        ("before_open", Fault.SYSTEM_EXIT, None, SystemExit),
        ("setup", Fault.SYSTEM_EXIT, Fault.DEFECT, SystemExit),
        ("action", Fault.INTERRUPT, ErrorCode.CLEANUP_ERROR, KeyboardInterrupt),
        ("action", Fault.INTERRUPT, Fault.SYSTEM_EXIT, SystemExit),
        ("close", None, Fault.INTERRUPT, KeyboardInterrupt),
    ],
)
def test_signals_propagate_with_one_applicable_close(
    loaded: LoadedProfile,
    trace: _Trace,
    where: str,
    primary: Fault | None,
    close: ErrorCode | Fault | None,
    signal: type[BaseException],
) -> None:
    control = None
    scenario = _scenario()
    if where == "before_open":
        control = _Control(SystemExit())
    elif where == "control":
        control = _Control(False, KeyboardInterrupt())
    elif where == "setup":
        scenario = replace(scenario, setup=(Step(failure=primary),))
    elif where == "action":
        scenario = _scenario(z_first=ActionScript(main=Step(failure=primary), baseline="preserved"))
    fake = _fake(replace(scenario, close=Step(failure=close)))
    with pytest.raises(signal) as raised:
        acquire(_request(control=control), composition=_compose((loaded,), fake))
    if where == "before_open":
        assert not trace.sessions and not fake.journal
    else:
        ids = {"action": ("identify", "z_first"), "close": _IDS}.get(where, ())
        _closed(trace, *ids)
    if (where, close) in (("setup", Fault.DEFECT), ("action", ErrorCode.CLEANUP_ERROR)):
        assert raised.value.__notes__ == ["Session close also failed."]
