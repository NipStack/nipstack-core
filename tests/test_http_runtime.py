"""The real HTTP Connector, Planner, Runtime, JMESPath and Schema boundary."""

from collections import deque
from dataclasses import dataclass, field, replace

import pytest
from test_http_connector import (
    APIC_LOGOUT,
    APIC_PASSWORD,
    APIC_TOKEN,
    APIC_USER,
    Clock,
    ScriptedPeer,
    apic_login,
    apic_target,
    fixed,
    scripted,
    target,
)
from test_http_connector import scripted_tls as scripted_tls

from nipstack_core import (
    CollectionRequest,
    CollectionStatus,
    DiagnosticCode,
    ErrorCode,
    ErrorStage,
    EventKind,
    ExecutionEvent,
    FeatureSelection,
    FeatureStatus,
    HTTPEndpoint,
    NoAuth,
    RawArtifactPolicy,
    collect,
)
from nipstack_core.connectors.http._connector import HTTP_LIMITS
from nipstack_core.execution._acquisition import RuntimeLimits
from nipstack_core.execution._composition import TransportComposition
from nipstack_core.execution._runtime import Runtime
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.profiles.loader import LoadLimits, load_profile
from nipstack_core.profiles.registry import PreparedProfileSet

_PROFILE = "example.synthetic.http"
_FEATURES = ("check.synthetic.first", "check.synthetic.second")


@dataclass
class Control:
    peer: ScriptedPeer
    cancel_after: EventKind | None = None
    cancel_before_open: bool = False
    events: list[EventKind] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)

    def should_cancel(self) -> bool:
        return self.cancel_before_open or self.cancel_after in self.events

    def on_event(self, event: ExecutionEvent) -> None:
        if event.kind is EventKind.FEATURE_STARTED:
            assert self.peer.closes == 1
        if event.kind is EventKind.ACTION_STARTED:
            assert event.action_id is not None
            self.actions.append(event.action_id)
        self.events.append(event.kind)


@pytest.fixture
def profile(tmp_path):
    return build_profile(tmp_path)


def build_profile(root, *, apic=False):
    manifest = """spec_version: 1
id: example.synthetic.http
version: "1.0.0"
metadata: {name: Synthetic, vendor: example, platform_id: example, access_variant: api}
connection: {connector: http, authentication: none}
identification: {action: status, match: {include: [MATCH]}}
actions:
  status:
    type: http
    request: {path: /status}
    artifact: {kind: api_response, expose_by_default: true}
features:
  check.synthetic.first:
    inputs: [status]
    parser: {engine: jmespath, template: field.jmespath}
    schema: string.json
  check.synthetic.second:
    inputs: [status]
    parser: {engine: jmespath, template: marker.jmespath}
    schema: string.json
"""
    if apic:
        manifest = manifest.replace("authentication: none", "authentication: apic_cookie")
        manifest = manifest.replace(
            "features:\n",
            "  detail:\n    type: http\n    request: {path: /detail}\n"
            "    artifact: {kind: api_response, expose_by_default: true}\nfeatures:\n",
        ).replace(
            "inputs: [status]\n    parser: {engine: jmespath, template: marker",
            "inputs: [detail]\n    parser: {engine: jmespath, template: marker",
        )
    (root / "profile.yaml").write_text(manifest, encoding="utf-8")
    (root / "field.jmespath").write_text(
        "<template>\n{name: status.name}\n</template>\n", encoding="utf-8"
    )
    (root / "marker.jmespath").write_text(
        "<template>\n{name: detail.name}\n</template>\n"
        if apic
        else '<template>\n{name: `"marker"`}\n</template>\n',
        encoding="utf-8",
    )
    (root / "string.json").write_text(
        '{"type":"object","required":["name"],"properties":{"name":{"type":"string"}},'
        '"additionalProperties":false}',
        encoding="utf-8",
    )
    return load_profile(root)


def setup_runtime(profile, wire, *, fingerprint=True, maximum=None):
    if not fingerprint:
        profile = replace(profile, definition=replace(profile.definition, fingerprint=None))
    clock = Clock()
    peer = ScriptedPeer(deque([wire]), clock)
    connector, _, _ = scripted(peer, clock=clock)
    runtime, composition = compose_runtime(profile, connector, maximum=maximum)
    assert not composition.profiles.issues
    return runtime, peer


def compose_runtime(profile, connector, *, maximum=None):
    composition = TransportComposition(
        implementations=(connector,),
        prepared=PreparedProfileSet(candidates=(profile,)),
        parser_registry=ParserRegistry(engines={"jmespath": JMESPathParserEngine()}),
        load_limits=LoadLimits(),
        transport_limits=HTTP_LIMITS
        if maximum is None
        else replace(HTTP_LIMITS, max_source_bytes=maximum),
    )
    return Runtime(composition=composition, limits=RuntimeLimits()), composition


@pytest.mark.parametrize("policy", (RawArtifactPolicy.NONE, RawArtifactPolicy.PROFILE_DEFAULT))
def test_runtime_fingerprint_action_shared_and_exact_provenance(profile, policy):
    body = b' {\n"name": "MATCH"\n}\n'
    runtime, peer = setup_runtime(profile, fixed(body))
    control = Control(peer)
    request = CollectionRequest(
        profile_id=_PROFILE,
        selection=FeatureSelection.features(*_FEATURES),
        target=target(),
        raw_artifact_policy=policy,
        execution_control=control,
    )
    result = runtime.collect(request)
    assert result.status is CollectionStatus.SUCCESS
    assert len(peer.writes) == peer.closes == 1
    assert b"GET /status HTTP/1.1" in peer.writes[0]
    assert control.events.count(EventKind.ACTION_STARTED) == 1
    assert control.events.count(EventKind.FINGERPRINT_FINISHED) == 1
    assert control.events.index(EventKind.SESSION_CLOSED) < control.events.index(
        EventKind.FEATURE_STARTED
    )
    assert tuple(result.features) == _FEATURES
    for feature, name in zip(result.features.values(), ("MATCH", "marker"), strict=True):
        assert feature.status is FeatureStatus.SUCCESS and feature.data == {"name": name}
        assert feature.source_artifact_refs == ("status",)
        assert feature.schema_identity is not None
    artifact = result.artifacts["status"]
    assert (artifact.artifact_id, artifact.action_id, artifact.kind, artifact.content_type) == (
        "status",
        "status",
        "api_response",
        "text/plain",
    )
    assert artifact.content == (
        body.decode() if policy is RawArtifactPolicy.PROFILE_DEFAULT else None
    )
    assert artifact.duration_ms >= 0 and result.execution.started_at <= artifact.acquired_at
    assert tuple(diagnostic.code for diagnostic in result.diagnostics) == (
        DiagnosticCode.INSECURE_TRANSPORT,
    )
    public = collect(replace(request, execution_control=None))
    assert (
        public.status is CollectionStatus.FAILED
        and public.error.code is ErrorCode.PROFILE_NOT_FOUND
    )


@pytest.mark.parametrize(
    ("wire", "maximum", "code", "stage", "other"),
    [
        (fixed(b"null"), None, ErrorCode.SCHEMA_VALIDATION_ERROR, ErrorStage.VALIDATION, True),
        (
            fixed(b'{"name":17}'),
            None,
            ErrorCode.SCHEMA_VALIDATION_ERROR,
            ErrorStage.VALIDATION,
            True,
        ),
        (fixed(b"{invalid"), None, ErrorCode.PARSE_ERROR, ErrorStage.PARSING, False),
        (fixed(b""), None, ErrorCode.PARSE_ERROR, ErrorStage.PARSING, False),
        (fixed(b"\xff"), None, ErrorCode.DEPENDENCY_FAILED, ErrorStage.ACTION, False),
        (fixed(b"{}"), 1, ErrorCode.DEPENDENCY_FAILED, ErrorStage.ACTION, False),
    ],
)
def test_runtime_distinguishes_transport_parse_schema_and_empty(
    profile, wire, maximum, code, stage, other
):
    runtime, peer = setup_runtime(profile, wire, fingerprint=False, maximum=maximum)
    result = runtime.collect(
        CollectionRequest(
            profile_id=_PROFILE,
            selection=FeatureSelection.all(),
            target=target(),
            raw_artifact_policy=RawArtifactPolicy.PROFILE_DEFAULT,
            execution_control=Control(peer),
        )
    )
    first, second = (result.features[item] for item in _FEATURES)
    assert (first.error.code, first.error.stage) == (code, stage)
    assert (second.status is FeatureStatus.SUCCESS) == other
    assert peer.closes == 1
    if code is ErrorCode.DEPENDENCY_FAILED:
        cause = ErrorCode.RESOURCE_LIMIT_EXCEEDED if maximum is not None else ErrorCode.API_ERROR
        assert first.error.context["cause_code"] == cause.value
        assert not result.artifacts
    else:
        assert "status" in result.artifacts
        if wire.endswith(b"\r\n\r\n"):
            assert result.artifacts["status"].content == ""


def test_runtime_cancels_after_logical_open_before_tcp(profile):
    runtime, peer = setup_runtime(profile, fixed())
    control = Control(peer, cancel_after=EventKind.SESSION_OPENED)
    result = runtime.collect(
        CollectionRequest(
            profile_id=_PROFILE,
            selection=FeatureSelection.all(),
            target=target(),
            execution_control=control,
        )
    )
    assert result.status is CollectionStatus.CANCELLED and result.error.code is ErrorCode.CANCELLED
    assert EventKind.SESSION_OPENED in control.events and EventKind.SESSION_CLOSED in control.events
    assert not peer.connects and not peer.writes and peer.closes == 0 and not result.artifacts


@pytest.fixture
def apic_profile(tmp_path):
    return build_profile(tmp_path, apic=True)


def apic_request(runtime_target, *, control=None):
    return CollectionRequest(
        profile_id=_PROFILE,
        selection=FeatureSelection.all(),
        target=runtime_target,
        raw_artifact_policy=RawArtifactPolicy.PROFILE_DEFAULT,
        execution_control=control,
    )


def _apic_runtime(apic_profile, *responses):
    clock = Clock()
    peer = ScriptedPeer(deque(responses), clock)
    connector, _, _ = scripted(peer, clock=clock)
    runtime, composition = compose_runtime(apic_profile, connector)
    assert not composition.profiles.issues
    return runtime, peer


@pytest.mark.usefixtures("scripted_tls")
@pytest.mark.parametrize("verified", (True, False))
@pytest.mark.parametrize("logout_ok", (True, False))
def test_runtime_apic_aaa_stays_private_and_observations_survive_cleanup(
    apic_profile, verified, logout_ok, caplog
):
    runtime, peer = _apic_runtime(
        apic_profile,
        fixed(apic_login()),
        fixed(b'{"name":"MATCH"}'),
        fixed(b'{"name":"detail"}'),
        fixed(APIC_LOGOUT if logout_ok else b"{}"),
    )

    class CheckOpen(Control):
        def on_event(self, event: ExecutionEvent) -> None:
            if event.kind is EventKind.SESSION_OPENED:
                assert len(self.peer.writes) == 2 and len(self.peer.blocks) == 3
            super().on_event(event)

    control = CheckOpen(peer)
    request = apic_request(
        apic_target(HTTPEndpoint(host="example.invalid", verify_tls=verified)),
        control=control,
    )
    result = runtime.collect(request)
    assert result.status is CollectionStatus.SUCCESS
    assert len(peer.writes) == 6 and peer.closes == 1
    assert control.actions == ["status", "detail"]
    assert control.events.count(EventKind.FINGERPRINT_FINISHED) == 1
    assert control.events.index(EventKind.SESSION_CLOSED) < control.events.index(
        EventKind.FEATURE_STARTED
    )
    assert set(result.artifacts) == {"status", "detail"}
    assert result.artifacts["status"].content == '{"name":"MATCH"}'
    assert result.artifacts["detail"].content == '{"name":"detail"}'
    assert [feature.data for feature in result.features.values()] == [
        {"name": "MATCH"},
        {"name": "detail"},
    ]
    assert [feature.source_artifact_refs for feature in result.features.values()] == [
        ("status",),
        ("detail",),
    ]
    assert all(feature.schema_identity is not None for feature in result.features.values())
    expected = [] if verified else [DiagnosticCode.INSECURE_TRANSPORT]
    if not logout_ok:
        expected.append(DiagnosticCode.CLEANUP_FAILED)
    assert [diagnostic.code for diagnostic in result.diagnostics] == expected
    assert not any(
        marker in repr(result) + repr(control.events) + caplog.text
        for marker in (APIC_USER, APIC_PASSWORD, APIC_TOKEN)
    )
    public = collect(replace(request, execution_control=None))
    assert (
        public.status is CollectionStatus.FAILED
        and public.error.code is ErrorCode.PROFILE_NOT_FOUND
    )


@pytest.mark.usefixtures("scripted_tls")
@pytest.mark.parametrize(
    ("mode", "expected_status", "code", "stage", "requests", "cleanup"),
    [
        ("before", CollectionStatus.CANCELLED, ErrorCode.CANCELLED, None, (), False),
        ("open", CollectionStatus.CANCELLED, ErrorCode.CANCELLED, None, (b"POST", b"POST"), False),
        (
            "after_action",
            CollectionStatus.CANCELLED,
            ErrorCode.CANCELLED,
            None,
            (b"POST", b"GET", b"POST"),
            False,
        ),
        (
            "fingerprint",
            CollectionStatus.FAILED,
            ErrorCode.FINGERPRINT_MISMATCH,
            ErrorStage.FINGERPRINT,
            (b"POST", b"GET", b"POST"),
            True,
        ),
        (
            "login",
            CollectionStatus.FAILED,
            ErrorCode.API_ERROR,
            ErrorStage.CONNECTION,
            (b"POST",),
            False,
        ),
    ],
)
def test_runtime_apic_connection_failure_cancellation_and_fingerprint_are_preserved(
    apic_profile,
    mode,
    expected_status,
    code,
    stage,
    requests,
    cleanup,
):
    responses = [fixed(apic_login())]
    if mode == "login":
        responses = [fixed(b'{"imdata":[{"error":{}}]}')]
    elif mode == "after_action":
        responses.append(fixed(b'{"name":"MATCH"}'))
    elif mode == "fingerprint":
        responses.append(fixed(b'{"name":"other"}'))
    responses.append(fixed(b"{}" if cleanup else APIC_LOGOUT))
    runtime, peer = _apic_runtime(apic_profile, *responses)
    control = Control(
        peer,
        cancel_before_open=mode == "before",
        cancel_after={
            "open": EventKind.SESSION_OPENED,
            "after_action": EventKind.ACTION_FINISHED,
        }.get(mode),
    )
    result = runtime.collect(apic_request(apic_target(), control=control))
    assert result.status is expected_status and result.error.code is code
    if stage is not None:
        assert result.error.stage is stage
    assert (EventKind.SESSION_OPENED in control.events) is (mode not in ("login", "before"))
    assert (EventKind.SESSION_CLOSED in control.events) is (mode not in ("login", "before"))
    assert (
        tuple(write.partition(b" ")[0] for write in peer.writes if not write.startswith(b"{"))
        == requests
    )
    assert peer.closes == (0 if mode == "before" else 1)
    assert [diagnostic.code for diagnostic in result.diagnostics] == (
        [DiagnosticCode.CLEANUP_FAILED] if cleanup else []
    )
    assert "detail" not in result.artifacts


def test_runtime_apic_profile_rejects_incompatible_credentials_before_open(apic_profile):
    runtime, peer = _apic_runtime(apic_profile)
    request = apic_request(replace(apic_target(), authentication=NoAuth()), control=Control(peer))
    result = runtime.collect(request)
    assert result.status is CollectionStatus.FAILED and not peer.connects and not peer.writes
    assert (result.error.code, result.error.stage) == (
        ErrorCode.TARGET_INVALID,
        ErrorStage.CONNECTION,
    )
