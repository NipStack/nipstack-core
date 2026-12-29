"""Minimal installed-package smoke; functional validation belongs to unit tests."""

import argparse
import json
import sys
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from importlib import import_module, resources
from importlib.metadata import requires, version
from pathlib import Path
from pkgutil import walk_packages
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch
from uuid import UUID


def assert_installed_location(module: ModuleType, environment: Path) -> None:
    assert module.__file__ is not None, f"Module has no installed file: {module.__name__}"
    location = Path(module.__file__).resolve()
    assert location.is_relative_to(environment.resolve()), (
        f"{module.__name__} imported from outside the isolated environment: {location}"
    )


def smoke_installed(expected_version: str) -> None:
    assert sys.flags.isolated, "Run the installed-package smoke with python -I"

    def prohibit_network(event: str, args: tuple[object, ...]) -> None:
        if event in {"socket.connect", "socket.getaddrinfo"}:
            raise AssertionError("Installed smoke must not resolve or contact a network target.")

    sys.addaudithook(prohibit_network)
    import nipstack_core
    from nipstack_core import (
        CollectionRequest,
        CollectionResult,
        CollectionStatus,
        ConnectionTarget,
        ErrorCode,
        ErrorStage,
        EventKind,
        ExecutionEvent,
        ExecutionMetadata,
        FeatureResult,
        FeatureSelection,
        FeatureStatus,
        HTTPEndpoint,
        NoAuth,
        ProfileIdentity,
        RawArtifact,
        RetryHint,
        SchemaIdentity,
        SecretValue,
        SSHEndpoint,
        TargetDescriptor,
        UsernamePasswordAuth,
        collect,
        contracts,
    )
    from nipstack_core.connectors._timeouts import ConnectorTimeoutDefaults, TransportLimits
    from nipstack_core.connectors.ssh._connector import SSHConnector
    from nipstack_core.execution._acquisition import CollectionClock, RuntimeLimits, acquire
    from nipstack_core.execution._collector import execute_collection
    from nipstack_core.execution._composition import TransportComposition
    from nipstack_core.execution._feature_pipeline import prepare_feature
    from nipstack_core.execution._runtime import Runtime
    from nipstack_core.parsers._registry import ParserRegistry
    from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
    from nipstack_core.parsers.native._adapter import NativeParserEngine
    from nipstack_core.parsers.native.compiler import compile_native
    from nipstack_core.parsers.native.runtime import parse_native
    from nipstack_core.planning import _planner, _resolver
    from nipstack_core.profiles import (
        ArtifactDefinition,
        CLIActionDefinition,
        HTTPRequestDefinition,
    )
    from nipstack_core.profiles._admission import AdmissionIssue
    from nipstack_core.profiles.loader import LoadLimits, load_profile
    from nipstack_core.profiles.registry import PreparedProfileSet

    environment = Path(sys.prefix)
    assert_installed_location(nipstack_core, environment)
    assert_installed_location(_planner, environment)
    assert_installed_location(_resolver, environment)
    assert callable(_resolver.resolve_features)
    runtime_requirements = requires("nipstack-core") or []
    for dependency, pin in {
        "certifi": "2026.11.20",
        "h11": "0.16.0",
        "jmespath": "1.1.0",
        "jsonschema": "4.26.0",
        "netmiko": "4.8.0",
        "paramiko": "5.1.0",
        "referencing": "0.37.0",
        "rfc8785": "0.1.4",
    }.items():
        assert_installed_location(import_module(dependency), environment)
        assert version(dependency) == pin
        assert f"{dependency}=={pin}" in runtime_requirements
    assert_installed_location(import_module("rpds"), environment)
    assert not any(
        requirement.startswith(("types-jmespath", "types-jsonschema", "types-paramiko"))
        for requirement in runtime_requirements
    )
    for info in walk_packages(nipstack_core.__path__, "nipstack_core."):
        module = import_module(info.name)
        assert_installed_location(module, environment)
        for name in getattr(module, "__all__", ()):
            getattr(module, name)
    assert resources.files(nipstack_core).joinpath("py.typed").is_file()
    installed_version = version("nipstack-core")
    assert installed_version == expected_version
    assert set(nipstack_core.__all__) == {*contracts.__all__, "collect"}
    assert not hasattr(nipstack_core, "acquire")
    assert not hasattr(nipstack_core, "execute_collection")
    assert not hasattr(nipstack_core, "Runtime")
    assert not hasattr(nipstack_core, "FakeConnector")
    assert not hasattr(nipstack_core, "SSHConnector")
    assert not hasattr(nipstack_core, "HTTPConnector")
    ssh = SSHConnector(timeouts=ConnectorTimeoutDefaults(connect_timeout=10, operation_timeout=30))
    assert tuple(ssh.provider.drivers) == ("cisco_nxos",) and ssh.provider.default_driver is None
    for name in contracts.__all__:
        assert getattr(nipstack_core, name) is getattr(contracts, name)

    now = datetime(2026, 1, 1, tzinfo=UTC)
    artifact = RawArtifact(
        artifact_id="raw-version",
        action_id="show_version",
        kind="command_output",
        content_type="text/plain",
        content=None,
        acquired_at=now,
        duration_ms=0,
    )
    feature = FeatureResult(
        feature_id="check.global.show_version",
        status=FeatureStatus.SUCCESS,
        started_at=now,
        finished_at=now,
        schema_identity=SchemaIdentity(digest="sha256:" + "a" * 64),
        data={"version": "synthetic"},
        source_artifact_refs=[artifact.artifact_id],
    )
    result = CollectionResult(
        status=CollectionStatus.SUCCESS,
        profile=ProfileIdentity(profile_id="example.switch.cli", version="1.0.0"),
        target=TargetDescriptor(scheme="ssh", host="switch.example.invalid", port=22),
        execution=ExecutionMetadata(
            collection_id="installed-smoke",
            nipstack_core_version=expected_version,
            started_at=now,
            finished_at=now,
            duration_ms=0,
        ),
        features={feature.feature_id: feature},
        artifacts={artifact.artifact_id: artifact},
    )
    assert FeatureSelection.features(feature.feature_id).values == (feature.feature_id,)
    assert json.loads(json.dumps(result.to_dict(), allow_nan=False))["status"] == "SUCCESS"
    CLIActionDefinition(
        action_id="show_version",
        command="show version",
        artifact=ArtifactDefinition(kind="command_output"),
    )
    HTTPRequestDefinition(path="/api/status", query=[("item", "first"), ("item", "second")])
    native_template = (
        b'<template>\n@record\nitem {{ id | regex="[A-Z]+" }}\n'
        b"  value {{ value | phrase }}\n@end\n</template>\n"
    )
    native_schema = (
        b'{"type":"array","items":{"type":"object","additionalProperties":false,'
        b'"required":["id","value"],"properties":{"id":{"type":"string"},'
        b'"value":{"type":"string"}}}}'
    )
    json_template = b"<template>\n{device: inventory.name, status: status}\n</template>\n"
    json_schema = (
        b'{"type":"object","required":["device","status"],'
        b'"properties":{"status":{"type":"null"},"device":{"type":"string"}},'
        b'"additionalProperties":false}'
    )
    with TemporaryDirectory(prefix="nipstack-installed-profile-") as directory:
        root = Path(directory).resolve() / "cli"
        root.mkdir()
        (root / "parser.data").write_bytes(native_template)
        (root / "schema.data").write_bytes(native_schema)
        (root / "profile.yaml").write_text(
            """spec_version: 1
id: example.installed
version: "1.0.0"
metadata: {name: Installed smoke, vendor: example, platform_id: example, access_variant: cli}
connection: {connector: ssh}
actions:
  show_version:
    type: cli
    command: show version
    artifact: {kind: command_output}
features:
  check.global.show_version:
    inputs: [show_version]
    parser: {engine: native, template: parser.data}
    schema: schema.data
""",
            encoding="utf-8",
        )
        loaded = load_profile(root)
        assert loaded.resources == {"parser.data": native_template, "schema.data": native_schema}

        root = root.parent / "api"
        root.mkdir()
        (root / "parser.data").write_bytes(json_template)
        (root / "schema.data").write_bytes(json_schema)
        (root / "profile.yaml").write_text(
            """spec_version: 1
id: example.installed.api
version: "1.0.0"
metadata: {name: Installed API smoke, vendor: example, platform_id: example, access_variant: api}
connection: {connector: http, authentication: none}
actions:
  inventory:
    type: http
    request: {path: /inventory}
    artifact: {kind: api_response}
  status:
    type: http
    request: {path: /status}
    artifact: {kind: api_response}
features:
  check.global.status:
    inputs: [inventory, status]
    parser: {engine: jmespath, template: parser.data}
    schema: schema.data
""",
            encoding="utf-8",
        )
        loaded_api = load_profile(root)
    prepared = PreparedProfileSet(candidates=[loaded])
    assert prepared.issues == ()
    assert prepared.lookup("example.installed").profile is loaded
    assert prepared.lookup("example.installed").status == "PREPARED"
    assert prepared.lookup("example.unknown").status == "UNKNOWN"
    assert "ACTIVATION_GATE" in prepared.deferred_checks
    parser_registry = ParserRegistry(
        engines={"native": NativeParserEngine(), "jmespath": JMESPathParserEngine()}
    )
    nxos_root = resources.files("nipstack_core.resources.profiles").joinpath("cisco", "nxos", "cli")
    assert isinstance(nxos_root, Path) and nxos_root.is_absolute()
    assert nxos_root.is_relative_to(environment), "Bundled Profile must come from the installation"
    nxos = load_profile(nxos_root)
    assert (nxos.definition.profile_id, nxos.definition.version) == ("cisco.nxos.cli", "1.0.0")
    assert set(nxos.resources) == {
        "features/check/platform/system/template.native",
        "features/check/platform/system/schema.json",
    }
    candidates = PreparedProfileSet(candidates=(loaded, loaded_api, nxos))
    assert len(candidates.profiles) == 3 and not candidates.issues
    composition = TransportComposition(
        implementations=(),
        prepared=candidates,
        parser_registry=parser_registry,
        load_limits=LoadLimits(),
        transport_limits=TransportLimits(
            max_connect_timeout=2,
            max_operation_timeout=3,
            exceptional_cleanup_timeout=1,
            max_source_bytes=1024,
        ),
    )
    assert composition.connectors.capabilities.ssh is None
    assert composition.connectors.capabilities.http is None
    registry = composition.profiles
    assert not registry.profiles
    targets = (
        ConnectionTarget(
            endpoint=SSHEndpoint(host="switch.example.invalid"),
            authentication=UsernamePasswordAuth(username="synthetic", password=SecretValue("test")),
        ),
        ConnectionTarget(
            endpoint=HTTPEndpoint(host="api.example.invalid"), authentication=NoAuth()
        ),
    )
    runtime = Runtime(composition=composition, limits=RuntimeLimits())
    collection_ids = set()
    for candidate, target in zip((loaded, loaded_api, nxos), (*targets, targets[0]), strict=True):
        profile_id = candidate.definition.profile_id
        unavailable = registry.lookup(profile_id)
        assert unavailable.status == "UNAVAILABLE" and unavailable.profile is None
        (issue,) = unavailable.issues
        assert isinstance(issue, AdmissionIssue) and issue.code == "CONNECTOR_UNAVAILABLE"
        assert (
            _planner.build_execution_plan(
                registry, profile_id=profile_id, selection=FeatureSelection.all()
            )
            is unavailable
        )
        request = CollectionRequest(
            profile_id=profile_id,
            selection=FeatureSelection.all(),
            target=target,
            correlation_id="offline-smoke",
        )
        report = acquire(request, composition=composition)
        assert report.plan is None and report.profile_identity.version is None
        assert report.stop_cause is not None
        assert report.stop_cause.code is ErrorCode("PROFILE_UNAVAILABLE")
        assert report.stop_cause.stage is ErrorStage.PROFILE
        assert report.stop_cause.retry_hint is RetryHint.NEVER
        assert not report.outcomes and not report.processing_eligible

        ticks = iter((0, 1_500_000))
        collected = execute_collection(
            request,
            composition=composition,
            limits=RuntimeLimits(),
            clock=CollectionClock(utc_now=lambda: now, monotonic_now=ticks.__next__),
            collection_id="installed-collector",
            nipstack_core_version=installed_version,
        )
        assert collected.status is CollectionStatus.FAILED
        assert collected.error == report.stop_cause
        assert collected.profile == ProfileIdentity(profile_id=profile_id, version=None)
        assert collected.target == target.to_descriptor()
        assert not collected.features and not collected.artifacts and not collected.diagnostics
        assert collected.execution == ExecutionMetadata(
            collection_id="installed-collector",
            nipstack_core_version=installed_version,
            started_at=now,
            finished_at=now,
            duration_ms=1.5,
            correlation_id="offline-smoke",
        )
        actual = runtime.collect(request)
        assert actual.status is CollectionStatus.FAILED and actual.error == report.stop_cause
        assert actual.profile == collected.profile and actual.target == target.to_descriptor()
        assert not actual.features and not actual.artifacts and not actual.diagnostics
        assert actual.execution.nipstack_core_version == installed_version
        assert actual.execution.correlation_id == request.correlation_id
        assert actual.execution.started_at <= actual.execution.finished_at
        assert actual.execution.duration_ms >= 0
        identity = UUID(actual.execution.collection_id)
        assert identity.version == 4 and str(identity) == actual.execution.collection_id
        collection_ids.add(identity)
        assert set(actual.to_dict()["target"]) == {"scheme", "host", "port"}
    assert len(collection_ids) == 3

    class CancelBeforeOpening:
        def __init__(self) -> None:
            self.events: list[ExecutionEvent] = []

        def should_cancel(self) -> bool:
            return True

        def on_event(self, event: ExecutionEvent) -> None:
            self.events.append(event)

    cancel = CancelBeforeOpening()
    request = CollectionRequest(
        profile_id="cisco.nxos.cli",
        target=targets[0],
        selection=FeatureSelection.features("check.platform.system"),
        execution_control=cancel,
    )
    cancelled = collect(request=request)
    assert cancelled.status is CollectionStatus.CANCELLED and cancelled.error is not None
    assert (cancelled.error.code, cancelled.error.stage) == (
        ErrorCode.CANCELLED,
        ErrorStage.CANCELLATION,
    )
    assert cancelled.execution.nipstack_core_version == installed_version
    assert tuple(cancelled.features) == ("check.platform.system",)
    assert not cancelled.artifacts and not cancelled.diagnostics
    assert [event.kind for event in cancel.events] == [
        EventKind.COLLECTION_STARTED,
        EventKind.PLAN_READY,
        EventKind.FEATURE_FINISHED,
        EventKind.COLLECTION_FINISHED,
    ]
    unknown = collect(replace(request, profile_id="example.nxos.cli", execution_control=None))
    assert unknown.status is CollectionStatus.FAILED and unknown.error is not None
    assert (unknown.error.code, unknown.error.stage) == (
        ErrorCode.PROFILE_NOT_FOUND,
        ErrorStage.PROFILE,
    )
    assert not unknown.features and not unknown.artifacts and not unknown.diagnostics

    nxos_composition = TransportComposition(
        implementations=(ssh,),
        prepared=PreparedProfileSet(candidates=(nxos,)),
        parser_registry=parser_registry,
        load_limits=LoadLimits(),
        transport_limits=composition.transport_limits,
    )
    assert not nxos_composition.profiles.issues
    admitted = nxos_composition.profiles.profiles["cisco.nxos.cli"]
    assert admitted.binding.selector == "cisco_nxos" and cancelled.profile.version == "1.0.0"
    (nxos_system,) = admitted.features.values()
    assert nxos_system.feature_id == "check.platform.system"
    assert nxos_system.action_ids == ("show_version",)
    assert nxos_system.schema_identity == SchemaIdentity(
        digest="sha256:149e656799d46e53af0530440c0d64b3a4cdae37c13eb132e18e45c0cf3c051b"
    )
    assert cancelled.features[nxos_system.feature_id].schema_identity == nxos_system.schema_identity
    nxos_artifact = replace(
        artifact,
        artifact_id="show_version",
        content="Software\n  NXOS: version 10.4(2b) [Synthetic Maintenance Release]\n",
    )
    assert nxos_system.process({"show_version": nxos_artifact}) == {"version": "10.4(2b)"}
    prepared_native = prepare_feature(
        loaded,
        feature_id=feature.feature_id,
        parser_registry=parser_registry,
        max_template_resource_bytes=1024,
    )
    source = replace(artifact, content="item LAB\n  value synthetic\nitem 42\n")
    native_document = prepared_native.process({source.action_id: source})
    assert native_document == ({"id": "LAB", "value": "synthetic"},)
    assert prepared_native.schema_identity == SchemaIdentity(
        digest="sha256:c5444444e6d0b532d2479bd5696ec22d62e3ef8206523c3a9faca572cecc3db6"
    )
    prepared_json = prepare_feature(
        loaded_api,
        feature_id="check.global.status",
        parser_registry=parser_registry,
        max_template_resource_bytes=1024,
    )
    inventory = replace(
        artifact,
        artifact_id="raw-inventory",
        action_id="inventory",
        kind="api_response",
        content_type="application/json",
        content='{"name":"LAB"}',
    )
    status = replace(inventory, artifact_id="raw-status", action_id="status", content="null")
    json_document = prepared_json.process({"status": status, "inventory": inventory})
    assert json_document == {"device": "LAB", "status": None}
    assert prepared_json.schema_identity == SchemaIdentity(
        digest="sha256:401def2e6efe883df774dad572861ce56355147d0ef033816c2ed99e73cf11d2"
    )
    smoke_http(loaded_api, parser_registry, targets[1])
    smoke_http(loaded_api, parser_registry, targets[1], apic=True)
    extended = compile_native(
        b"@record\nparent {{ id }}\n  @record items\n"
        b'  item {{ values | split(",") | expand_ranges("-") | map_int }}\n'
        b"  address {{ address | PREFIXV4 }}\n  @end\n@end\n"
    )
    assert parse_native(extended, "parent LAB\n  item 1,3-4\n  address 192.0.2.1/31") == (
        {"id": "LAB", "items": ({"values": (1, 3, 4)}, {"address": "192.0.2.1/31"})},
    )
    print(f"Installed nipstack-core {expected_version} smoke passed")


def smoke_http(profile, parsers, target, *, apic: bool = False) -> None:
    from socket import AF_INET, IPPROTO_TCP, SOCK_STREAM

    from nipstack_core import (
        CollectionRequest,
        CollectionStatus,
        FeatureSelection,
        HTTPEndpoint,
        SecretValue,
        UsernamePasswordAuth,
    )
    from nipstack_core.connectors.http import _connector
    from nipstack_core.execution._acquisition import RuntimeLimits
    from nipstack_core.execution._composition import TransportComposition
    from nipstack_core.execution._runtime import Runtime
    from nipstack_core.profiles.loader import LoadLimits
    from nipstack_core.profiles.registry import PreparedProfileSet

    class MemoryPeer:
        def __init__(self) -> None:
            responses = [b'{"name":"LAB"}', b"null"]
            if apic:
                responses.insert(
                    0, b'{"imdata":[{"aaaLogin":{"attributes":{"token":"smoke-cookie"}}}]}'
                )
                responses.append(b'{"imdata":[]}')
            self.responses = iter(responses)
            self.requests: list[bytes] = []
            self.closes = 0

        def connect(self, address: tuple[str, int]) -> None:
            assert address == (target.endpoint.host, target.endpoint.effective_port)

        def do_handshake(self) -> None:
            return

        def selected_alpn_protocol(self) -> str:
            return "http/1.1"

        def settimeout(self, seconds: float) -> None:
            assert seconds > 0

        def sendall(self, request: bytes) -> None:
            self.requests.append(request)

        def recv(self, size: int) -> bytes:
            body = next(self.responses)
            response = (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n"
                % len(body)
                + body
            )
            assert len(response) <= size
            return response

        def close(self) -> None:
            self.closes += 1

    class MemoryTLS:
        def wrap_socket(self, stream, *, server_hostname, do_handshake_on_connect):
            assert server_hostname == target.endpoint.host and not do_handshake_on_connect
            return stream

    if apic:
        target = replace(
            target,
            authentication=UsernamePasswordAuth(
                username="smoke", password=SecretValue("synthetic")
            ),
        )
        definition = profile.definition
        profile = replace(
            profile,
            definition=replace(
                definition,
                connection=replace(definition.connection, authentication="apic_cookie"),
            ),
        )
    else:
        target = replace(target, endpoint=HTTPEndpoint(host=target.endpoint.host, scheme="http"))
    peer = MemoryPeer()
    connector = _connector.HTTPConnector(
        _socket_factory=lambda *_: peer,
        _resolver=lambda host, port, *_: [(AF_INET, SOCK_STREAM, IPPROTO_TCP, "", (host, port))],
    )
    composition = TransportComposition(
        implementations=(connector,),
        prepared=PreparedProfileSet(candidates=(profile,)),
        parser_registry=parsers,
        load_limits=LoadLimits(),
        transport_limits=_connector.HTTP_LIMITS,
    )
    assert not composition.profiles.issues
    feature_id = "check.global.status"
    request = CollectionRequest(
        profile_id=profile.definition.profile_id,
        target=target,
        selection=FeatureSelection.features(feature_id),
    )
    # The standalone distribution gate is offline; opt-in loopback tests qualify TLS.
    with (
        patch.object(_connector, "_tls_context", return_value=MemoryTLS())
        if apic
        else nullcontext()
    ):
        result = Runtime(composition=composition, limits=RuntimeLimits()).collect(request)
    assert result.status is CollectionStatus.SUCCESS
    expected = [b"GET /inventory HTTP/1.1", b"GET /status HTTP/1.1"]
    if apic:
        expected.insert(0, b"POST /api/aaaLogin.json HTTP/1.1")
        expected.append(b"POST /api/aaaLogout.json HTTP/1.1")
        assert all(
            b"Cookie: APIC-cookie=smoke-cookie\r\n" in entry
            for entry in (peer.requests[2], peer.requests[3], peer.requests[4])
        )
        assert b"Cookie:" not in peer.requests[0]
        assert json.loads(peer.requests[5]) == {"aaaUser": {"attributes": {"name": "smoke"}}}
    assert [
        entry.split(b"\r\n", 1)[0] for entry in peer.requests if not entry.startswith(b"{")
    ] == expected
    assert peer.closes == 1
    assert result.features[feature_id].data == {"device": "LAB", "status": None}
    assert result.features[feature_id].source_artifact_refs == ("inventory", "status")
    assert set(result.artifacts) == {"inventory", "status"}
    assert all(artifact.content is None for artifact in result.artifacts.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("expected_version")
    smoke_installed(parser.parse_args().expected_version)
