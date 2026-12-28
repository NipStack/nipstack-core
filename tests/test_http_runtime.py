"""The real HTTP Connector, Planner, Runtime, JMESPath and Schema boundary."""

from collections import deque
from dataclasses import dataclass, field, replace

import pytest
from test_http_connector import Clock, ScriptedPeer, fixed, scripted, target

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
    cancel_when_open: bool = False
    events: list[EventKind] = field(default_factory=list)

    def should_cancel(self) -> bool:
        return self.cancel_when_open and EventKind.SESSION_OPENED in self.events

    def on_event(self, event: ExecutionEvent) -> None:
        if event.kind is EventKind.FEATURE_STARTED:
            assert self.peer.closes == 1
        self.events.append(event.kind)


@pytest.fixture
def profile(tmp_path):
    (tmp_path / "profile.yaml").write_text(
        """spec_version: 1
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
""",
        encoding="utf-8",
    )
    (tmp_path / "field.jmespath").write_text(
        "<template>\n{name: status.name}\n</template>\n", encoding="utf-8"
    )
    (tmp_path / "marker.jmespath").write_text(
        '<template>\n{name: `"marker"`}\n</template>\n', encoding="utf-8"
    )
    (tmp_path / "string.json").write_text(
        '{"type":"object","required":["name"],"properties":{"name":{"type":"string"}},'
        '"additionalProperties":false}',
        encoding="utf-8",
    )
    return load_profile(tmp_path)


def setup_runtime(profile, wire, *, fingerprint=True, maximum=None):
    if not fingerprint:
        profile = replace(profile, definition=replace(profile.definition, fingerprint=None))
    clock = Clock()
    peer = ScriptedPeer(deque([wire]), clock)
    connector, _, _ = scripted(peer, clock=clock)
    composition = TransportComposition(
        implementations=(connector,),
        prepared=PreparedProfileSet(candidates=(profile,)),
        parser_registry=ParserRegistry(engines={"jmespath": JMESPathParserEngine()}),
        load_limits=LoadLimits(),
        transport_limits=HTTP_LIMITS
        if maximum is None
        else replace(HTTP_LIMITS, max_source_bytes=maximum),
    )
    assert not composition.profiles.issues
    return Runtime(composition=composition, limits=RuntimeLimits()), peer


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
    control = Control(peer, cancel_when_open=True)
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
