"""Offline admission through the real loader, preparatory set, parsers and Schemas."""

import builtins
import io
import os
import socket
from collections.abc import Mapping
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from nipstack_core import NipStackCoreUsageError, RawArtifact
from nipstack_core.connectors._capabilities import (
    CapabilitySnapshot,
    HTTPProvider,
    HTTPStrategy,
    SSHDriver,
    SSHProvider,
)
from nipstack_core.execution import _feature_pipeline
from nipstack_core.execution._feature_pipeline import FeaturePreparationError, PreparedFeature
from nipstack_core.parsers._contracts import ParserCapabilities, ParserError
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.parsers.native._adapter import NativeParserEngine
from nipstack_core.profiles import _admission
from nipstack_core.profiles._admission import AdmissionIssue, ProfileRegistry
from nipstack_core.profiles.actions import CLIActionDefinition, CLIContextDefinition
from nipstack_core.profiles.loader import LoadedProfile, LoadLimits, ProfileLoadError, load_profile
from nipstack_core.profiles.profile import FingerprintDefinition
from nipstack_core.profiles.registry import PreparedProfileSet
from nipstack_core.validation import _observation
from nipstack_core.validation._errors import ObservationSchemaError

_VERSION = "check.global.show_version"
_LATER = "check.global.z_details"
_SCHEMA = (
    b'{"additionalProperties":false,"properties":{"version":{"type":"string"}},'
    b'"required":["version"],"type":"object"}'
)
_DIGEST = "sha256:9fd4e5c53eb218ea17b297b3883c176272799e3297905709d56959a88903ac50"
_DETAILS_SCHEMA = (
    b'{"additionalProperties":false,"properties":{"device":{"type":"string"},"status":{"type":"null"}},'
    b'"required":["device","status"],"type":"object"}'
)
_NATIVE = (
    b"<template>\n@section\nSoftware\n  Version: {{ version | required }}\n@end\n</template>\n"
)
_LIMITS = LoadLimits()
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_DEFERRED = (
    "CONNECTOR_CAPABILITIES",
    "PARSER_TEMPLATE_VALIDATION",
    "PARSER_INPUT_COMPATIBILITY",
    "FINGERPRINT_SEMANTICS",
    "OBSERVATION_SCHEMA_VALIDATION",
    "SCHEMA_IDENTITY",
    "ACTIVATION_GATE",
)


@pytest.fixture
def parsers() -> ParserRegistry:
    return ParserRegistry(
        engines={"native": NativeParserEngine(), "jmespath": JMESPathParserEngine()}
    )


@pytest.fixture
def capabilities() -> CapabilitySnapshot:
    return CapabilitySnapshot(
        ssh=SSHProvider(
            provider_id="test_ssh",
            default_driver="synthetic_cli",
            drivers={
                "synthetic_cli": SSHDriver(
                    auth_kinds={"username_password", "ssh_key"},
                    operations={"session_setup", "context_enter", "context_exit"},
                    source_text=True,
                )
            },
        ),
        http=HTTPProvider(
            provider_id="test_http",
            default_strategy="synthetic_http",
            strategies={
                "synthetic_http": HTTPStrategy(
                    auth_kind="no_auth",
                    request_forms={
                        "get": {"query", "accept"},
                        "post_without_body": frozenset(),
                        "post_with_json_body": {"content_type"},
                    },
                    source_text=True,
                )
            },
        ),
    )


def _load(
    root: Path, profile_id: str, connector: str, body: str, resources: Mapping[str, bytes]
) -> LoadedProfile:
    root.mkdir()
    (root / "profile.yaml").write_text(
        f"""spec_version: 1
id: {profile_id}
version: '1.0.0'
metadata: {{name: Synthetic, vendor: example, platform_id: example, access_variant: {connector}}}
connection: {{connector: {connector}}}
{body}""",
        encoding="utf-8",
    )
    for name, resource in resources.items():
        (root / name).write_bytes(resource)
    return load_profile(root, limits=_LIMITS)


@pytest.fixture
def ssh(tmp_path: Path) -> LoadedProfile:
    return _load(
        tmp_path / "ssh",
        "example.ssh",
        "ssh",
        f"""actions:
  show_version:
    type: cli
    command: show version
    artifact: {{kind: synthetic}}
features:
  {_VERSION}:
    inputs: [show_version]
    parser: {{engine: native, template: version.template}}
    schema: version.json
identification:
  action: show_version
  match: {{include: [Software]}}
""",
        {"version.template": _NATIVE, "version.json": _SCHEMA},
    )


@pytest.fixture
def http(tmp_path: Path) -> LoadedProfile:
    return _load(
        tmp_path / "http",
        "example.http",
        "http",
        f"""actions:
  status:
    type: http
    request: {{path: /status}}
    artifact: {{kind: synthetic}}
  inventory:
    type: http
    request: {{path: /inventory}}
    artifact: {{kind: synthetic}}
features:
  {_LATER}:
    inputs: [status, inventory]
    parser: {{engine: jmespath, template: details.template}}
    schema: details.json
  {_VERSION}:
    inputs: [inventory]
    parser: {{engine: jmespath, template: version.template}}
    schema: version.json
""",
        {
            "version.template": b"<template>\n{version: inventory.name}\n</template>\n",
            "version.json": _SCHEMA,
            "details.template": b"<template>\n{device: inventory.name, status: status}\n</template>\n",
            "details.json": _DETAILS_SCHEMA,
        },
    )


def _build(
    *candidates: LoadedProfile | ProfileLoadError,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    limits: LoadLimits = _LIMITS,
) -> ProfileRegistry:
    return ProfileRegistry(
        prepared=PreparedProfileSet(candidates=candidates),
        parser_registry=parsers,
        capabilities=capabilities,
        limits=limits,
    )


def _project(loaded: LoadedProfile, **changes: object) -> LoadedProfile:
    return replace(loaded, definition=replace(loaded.definition, **changes))


def _artifact(action_id: str, source: str, *, content_type: str = "text/plain") -> RawArtifact:
    return RawArtifact(
        artifact_id="sample-" + action_id,
        action_id=action_id,
        kind="synthetic",
        content_type=content_type,
        content=source,
        acquired_at=_NOW,
        duration_ms=0,
    )


def _blocked(*args: object, **kwargs: object) -> None:
    pytest.fail("Admission performed a forbidden operation.")


def _assert_rejection(
    registry: ProfileRegistry,
    loaded: LoadedProfile,
    code: str,
    *,
    status: str = "INVALID",
    detail: str | None = None,
    action: int | None = None,
    feature: int | None = None,
) -> AdmissionIssue:
    profile_id = loaded.definition.profile_id
    lookup = registry.lookup(profile_id)
    assert lookup.status == status
    assert lookup.profile is None
    assert profile_id not in registry.profiles
    (issue,) = lookup.issues
    assert isinstance(issue, AdmissionIssue)
    assert issue in registry.issues
    assert (issue.profile_id, issue.code, issue.detail) == (profile_id, code, detail)
    assert (issue.action_ordinal, issue.feature_ordinal) == (action, feature)
    assert issue.message and profile_id not in issue.message
    assert profile_id not in repr(issue)
    return issue


def test_real_admission_preserves_components_order_and_snapshots(
    ssh: LoadedProfile,
    http: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "http" / "version.template").unlink()
    (tmp_path / "ssh" / "version.json").write_bytes(b"not the original Schema")
    sets = PreparedProfileSet(candidates=(ssh, http))
    calls: list[tuple[LoadedProfile, str, PreparedFeature]] = []
    prepare = _admission.prepare_feature

    def observe_prepare(
        loaded: LoadedProfile,
        *,
        feature_id: str,
        parser_registry: ParserRegistry,
        max_template_resource_bytes: int,
    ) -> PreparedFeature:
        assert parser_registry is parsers
        assert max_template_resource_bytes == _LIMITS.max_resource_bytes
        feature = prepare(
            loaded,
            feature_id=feature_id,
            parser_registry=parser_registry,
            max_template_resource_bytes=max_template_resource_bytes,
        )
        calls.append((loaded, feature_id, feature))
        return feature

    with monkeypatch.context() as patch:
        patch.setattr(_admission, "prepare_feature", observe_prepare)
        patch.setattr(PreparedFeature, "process", _blocked)
        for module, attribute in (
            (builtins, "open"),
            (io, "open"),
            (os, "open"),
            (os, "stat"),
            (socket, "socket"),
            (socket, "getaddrinfo"),
        ):
            patch.setattr(module, attribute, _blocked)
        registry = ProfileRegistry(
            prepared=sets,
            parser_registry=parsers,
            capabilities=capabilities,
            limits=_LIMITS,
        )

    assert registry.issues == ()
    assert list(registry.profiles) == ["example.http", "example.ssh"]
    assert [(item.definition.profile_id, fid) for item, fid, _ in calls] == [
        ("example.http", _VERSION),
        ("example.http", _LATER),
        ("example.ssh", _VERSION),
    ]
    assert tuple(http.definition.actions) == ("status", "inventory")
    assert tuple(http.definition.features) == (_LATER, _VERSION)
    assert sets.deferred_checks == _DEFERRED
    assert sets.lookup("example.ssh").status == "PREPARED"

    for item, fid, feature in calls:
        lookup = registry.lookup(item.definition.profile_id)
        assert lookup.status == "ADMITTED" and not lookup.issues
        assert lookup.profile is not None
        assert lookup.profile.loaded is item
        assert lookup.profile.features[fid] is feature
    native = registry.profiles["example.ssh"]
    api = registry.profiles["example.http"]
    assert (native.binding.family, native.binding.provider_id, native.binding.selector) == (
        "ssh",
        "test_ssh",
        "synthetic_cli",
    )
    assert (api.binding.family, api.binding.provider_id, api.binding.selector) == (
        "http",
        "test_http",
        "synthetic_http",
    )
    assert api.features[_VERSION] is not native.features[_VERSION]
    assert api.features[_VERSION].schema_identity is not native.features[_VERSION].schema_identity
    assert api.features[_VERSION].schema_identity.digest == _DIGEST
    assert native.features[_VERSION].schema_identity.digest == _DIGEST
    assert api.features[_LATER].schema_identity.digest != _DIGEST
    assert api.features[_LATER].action_ids == ("status", "inventory")
    for mapping in (registry.profiles, api.features):
        with pytest.raises(TypeError):
            mapping["new"] = None
    with pytest.raises(FrozenInstanceError):
        registry.issues = ()
    with pytest.raises(FrozenInstanceError):
        api.binding.selector = "changed"

    rebuilt = _build(ssh, http, parsers=parsers, capabilities=capabilities)
    assert rebuilt is not registry
    assert rebuilt.profiles["example.http"].features[_VERSION] is not api.features[_VERSION]
    monkeypatch.setattr(_admission, "prepare_feature", _blocked)
    monkeypatch.setattr(_feature_pipeline, "prepare_parser", _blocked)
    monkeypatch.setattr(_feature_pipeline, "prepare_observation_schema", _blocked)
    monkeypatch.setattr(_observation.rfc8785, "dumps", _blocked)
    shared = _artifact("inventory", '{"name":"LAB"}')
    assert api.features[_VERSION].process({"inventory": shared}) == {"version": "LAB"}
    assert api.features[_LATER].process(
        {"inventory": shared, "status": _artifact("status", "null")}
    ) == {"device": "LAB", "status": None}
    assert native.features[_VERSION].process(
        {"show_version": _artifact("show_version", "Software\n  Version: CLI\n")}
    ) == {"version": "CLI"}


@pytest.mark.parametrize("with_action", [False, True])
def test_empty_or_actions_only_is_prepared_but_not_admissible(
    ssh: LoadedProfile, parsers: ParserRegistry, with_action: bool
) -> None:
    candidate = _project(
        ssh, actions=ssh.definition.actions if with_action else {}, features={}, fingerprint=None
    )
    prepared = PreparedProfileSet(candidates=(candidate,))
    assert prepared.lookup(candidate.definition.profile_id).status == "PREPARED"
    registry = ProfileRegistry(
        prepared=prepared,
        capabilities=CapabilitySnapshot(),
        parser_registry=parsers,
        limits=_LIMITS,
    )
    _assert_rejection(registry, candidate, "NO_FEATURES")


@pytest.mark.parametrize(
    ("resource", "data", "code"),
    [
        ("details.template", b"<template>\n# synthetic-secret\n</template>", "TEMPLATE_INVALID"),
        ("details.json", b'{"type":"string","title":"synthetic-secret"}', "SCHEMA_INVALID"),
    ],
)
def test_last_feature_failure_is_atomic_and_isolated(
    ssh: LoadedProfile,
    http: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
    data: bytes,
    code: str,
) -> None:
    http = replace(http, resources={**http.resources, resource: data})
    spy = Mock(wraps=_admission.prepare_feature)
    monkeypatch.setattr(_admission, "prepare_feature", spy)
    registry = _build(ssh, http, parsers=parsers, capabilities=capabilities)
    issue = _assert_rejection(registry, http, code, feature=1)
    assert registry.issues == (issue,)
    assert "synthetic-secret" not in repr(issue) + issue.message
    assert not hasattr(issue, "__dict__")
    assert [call.kwargs["feature_id"] for call in spy.call_args_list] == [
        _VERSION,
        _LATER,
        _VERSION,
    ]
    assert list(registry.profiles) == ["example.ssh"]


@pytest.mark.parametrize("connector", ["ssh", "http"])
@pytest.mark.parametrize("scenario", ["empty", "no-variants", "no-default", "unknown", "explicit"])
def test_resolution_requires_exact_selector_or_explicit_default(
    ssh: LoadedProfile,
    http: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    connector: str,
    scenario: str,
) -> None:
    candidate = ssh if connector == "ssh" else http
    resolution_code = "DRIVER_UNAVAILABLE" if connector == "ssh" else "AUTH_STRATEGY_UNAVAILABLE"
    if scenario == "empty":
        capabilities = CapabilitySnapshot()
        resolution_code = "CONNECTOR_UNAVAILABLE"
        candidate = replace(candidate, resources={key: b"" for key in candidate.resources})
    elif connector == "ssh":
        assert capabilities.ssh is not None
        if scenario == "no-variants":
            capabilities = replace(
                capabilities, ssh=SSHProvider(provider_id="test_ssh", drivers={})
            )
        elif scenario == "no-default":
            capabilities = replace(capabilities, ssh=replace(capabilities.ssh, default_driver=None))
        else:
            selector = "synthetic_cli" if scenario == "explicit" else "no_fallback"
            candidate = _project(
                candidate, connection=replace(candidate.definition.connection, driver=selector)
            )
    else:
        assert capabilities.http is not None
        if scenario == "no-variants":
            capabilities = replace(
                capabilities, http=HTTPProvider(provider_id="test_http", strategies={})
            )
        elif scenario == "no-default":
            capabilities = replace(
                capabilities, http=replace(capabilities.http, default_strategy=None)
            )
        else:
            selector = "synthetic_http" if scenario == "explicit" else "no_fallback"
            candidate = _project(
                candidate,
                connection=replace(candidate.definition.connection, authentication=selector),
            )
    registry = _build(candidate, parsers=parsers, capabilities=capabilities)
    if scenario == "explicit":
        assert registry.lookup(candidate.definition.profile_id).status == "ADMITTED"
    else:
        issue = _assert_rejection(registry, candidate, resolution_code, status="UNAVAILABLE")
        assert "no_fallback" not in repr(issue) + issue.message


@pytest.mark.parametrize(
    ("setup", "enter", "exit", "ops", "rejected"),
    [
        ((), (), (), set(), None),
        (("prepare",), (), (), set(), "session_setup"),
        (("prepare",), (), (), {"session_setup"}, None),
        ((), ("prepare",), (), {"context_exit"}, "context_enter"),
        ((), (), ("cleanup",), {"context_enter"}, "context_exit"),
        ((), ("prepare",), (), {"context_enter"}, None),
        ((), (), ("cleanup",), {"context_exit"}, None),
    ],
)
def test_all_ssh_operations_include_unused_actions_in_lexical_order(
    ssh: LoadedProfile,
    parsers: ParserRegistry,
    setup: tuple[str, ...],
    enter: tuple[str, ...],
    exit: tuple[str, ...],
    ops: set[str],
    rejected: str | None,
) -> None:
    original = ssh.definition.actions["show_version"]
    assert isinstance(original, CLIActionDefinition)
    unused = replace(
        original, action_id="a_unused", context=CLIContextDefinition(enter=enter, exit=exit)
    )
    second = replace(unused, action_id="z_unused")
    candidate = _project(
        ssh,
        actions={"z_unused": second, "show_version": original, "a_unused": unused},
        connection=replace(ssh.definition.connection, session_setup=setup),
    )
    caps = CapabilitySnapshot(
        ssh=SSHProvider(
            provider_id="test_ssh",
            default_driver="driver",
            drivers={"driver": SSHDriver(auth_kinds={"ssh_key"}, operations=ops, source_text=True)},
        )
    )
    registry = _build(candidate, parsers=parsers, capabilities=caps)
    if rejected is None:
        assert registry.lookup("example.ssh").status == "ADMITTED"
    else:
        _assert_rejection(
            registry,
            candidate,
            "ACQUISITION_INCOMPATIBLE",
            detail=rejected,
            action=None if rejected == "session_setup" else 0,
        )
    assert tuple(candidate.definition.actions) == ("z_unused", "show_version", "a_unused")


@pytest.mark.parametrize(
    ("form", "changes", "rejected"),
    [
        ("GET with repeats", {"query": (("x", "first"), ("x", "second"))}, None),
        ("GET with Accept", {"headers": {"ACCEPT": ""}}, None),
        ("wrong header for GET", {"headers": {"Content-Type": ""}}, "content_type"),
        ("POST without body", {"method": "POST", "query": ()}, None),
        ("wrong query for POST", {"method": "POST", "query": (("x", ""),)}, "query"),
        ("wrong header for POST", {"method": "POST", "headers": {"aCcEpT": ""}}, "accept"),
        ("POST with empty object", {"method": "POST", "body": {}}, None),
        (
            "POST with empty array",
            {"method": "POST", "body": [], "headers": {"CONTENT-TYPE": ""}},
            None,
        ),
        ("unsupported form", {"method": "POST", "body": []}, "post_with_json_body"),
    ],
)
def test_http_forms_treat_presence_and_options_per_form(
    http: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    form: str,
    changes: dict[str, object],
    rejected: str | None,
) -> None:
    inventory = http.definition.actions["inventory"]
    candidate = _project(
        http,
        actions={
            **http.definition.actions,
            "inventory": replace(inventory, request=replace(inventory.request, **changes)),
        },
    )
    if form == "unsupported form":
        assert capabilities.http is not None
        strategy = replace(
            capabilities.http.strategies["synthetic_http"], request_forms={"get": set()}
        )
        capabilities = replace(
            capabilities, http=replace(capabilities.http, strategies={"synthetic_http": strategy})
        )
    registry = _build(candidate, parsers=parsers, capabilities=capabilities)
    if rejected:
        _assert_rejection(
            registry, candidate, "ACQUISITION_INCOMPATIBLE", detail=rejected, action=0
        )
    else:
        assert registry.lookup("example.http").status == "ADMITTED"
    if form == "GET with repeats":
        assert candidate.definition.actions["inventory"].request.query == (
            ("x", "first"),
            ("x", "second"),
        )


@pytest.mark.parametrize("connector", ["ssh", "http"])
def test_source_text_is_required_but_independent_of_transport_and_kind(
    ssh: LoadedProfile,
    http: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    connector: str,
) -> None:
    if connector == "ssh":
        candidate = ssh
        old = ssh.definition.features[_VERSION]
        assert capabilities.ssh is not None
        driver = replace(capabilities.ssh.drivers["synthetic_cli"], source_text=False)
        missing_text = replace(
            capabilities, ssh=replace(capabilities.ssh, drivers={"synthetic_cli": driver})
        )
        candidate = replace(
            _project(
                candidate,
                features={_VERSION: replace(old, parser=replace(old.parser, engine="jmespath"))},
            ),
            resources={
                "version.template": b"<template>\n{version: show_version.name}\n</template>\n",
                "version.json": _SCHEMA,
            },
        )
        artifact = _artifact("show_version", '{"name":"CLI-JSON"}')
        expected = {"version": "CLI-JSON"}
    else:
        old = http.definition.features[_VERSION]
        assert capabilities.http is not None
        strategy = replace(capabilities.http.strategies["synthetic_http"], source_text=False)
        missing_text = replace(
            capabilities, http=replace(capabilities.http, strategies={"synthetic_http": strategy})
        )
        candidate = replace(
            _project(
                http, features={_VERSION: replace(old, parser=replace(old.parser, engine="native"))}
            ),
            resources={"version.template": _NATIVE, "version.json": _SCHEMA},
        )
        artifact = _artifact(
            "inventory", "Software\n  Version: HTTP-TEXT\n", content_type="application/json"
        )
        expected = {"version": "HTTP-TEXT"}

    rejected = _build(candidate, parsers=parsers, capabilities=missing_text)
    _assert_rejection(rejected, candidate, "ACQUISITION_INCOMPATIBLE", detail="source_text")
    registry = _build(candidate, parsers=parsers, capabilities=capabilities)
    feature = registry.profiles[candidate.definition.profile_id].features[_VERSION]
    assert feature.process({artifact.action_id: artifact}) == expected
    if connector == "ssh":
        with pytest.raises(ParserError) as caught:
            feature.process(
                {
                    artifact.action_id: replace(
                        artifact, content="not JSON", content_type="application/json"
                    )
                }
            )
        assert caught.value.code == "PARSE_FAILED"


@pytest.mark.parametrize(
    ("include", "exclude", "valid"),
    [
        (("[", "a\u2028b", "a\u2029b", "\u00e9", "e\u0301"), (), True),
        (("ABC",), ("abc",), True),
        (("AB",), ("ABC",), True),
        (("ABC",), ("ABC",), False),
        (("ABC",), ("AB",), False),
        (("a", "a"), (), False),
        (("a",), ("b", "b"), False),
        (("marker",), tuple(f"x{i}" for i in range(31)), True),
        (("marker",), tuple(f"x{i}" for i in range(32)), False),
        (("x" * 256,), (), True),
        (("x" * 257,), (), False),
        (("\U0001f600" * 64,), (), True),
        (("\U0001f600" * 64 + "x",), (), False),
    ],
)
def test_fingerprint_static_semantics(
    ssh: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    include: tuple[str, ...],
    exclude: tuple[str, ...],
    valid: bool,
) -> None:
    fingerprint = FingerprintDefinition(action_id="show_version", include=include, exclude=exclude)
    candidate = _project(ssh, fingerprint=fingerprint)
    registry = _build(candidate, parsers=parsers, capabilities=capabilities)
    if valid:
        assert registry.lookup("example.ssh").profile.loaded.definition.fingerprint is fingerprint
    else:
        _assert_rejection(registry, candidate, "FINGERPRINT_INVALID")


@pytest.mark.parametrize("criterion", ["", " leading", "trailing ", "x\ny", "x\ud800y"])
def test_fingerprint_preserves_existing_invalid_text_contract(criterion: str) -> None:
    with pytest.raises(NipStackCoreUsageError):
        FingerprintDefinition(action_id="show_version", include=(criterion,))


@pytest.mark.parametrize(
    "field_name",
    ["max_actions", "max_features", "max_resource_files", "max_resource_bytes", "max_total_bytes"],
)
def test_admission_limits_at_exact_boundary_then_first_excess(
    http: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
) -> None:
    sizes = {
        "max_actions": len(http.definition.actions),
        "max_features": len(http.definition.features),
        "max_resource_files": len(http.resources),
        "max_resource_bytes": max(map(len, http.resources.values())),
        "max_total_bytes": sum(map(len, http.resources.values())),
    }
    limits = replace(_LIMITS, **{field_name: sizes[field_name]})
    assert (
        _build(http, parsers=parsers, capabilities=capabilities, limits=limits)
        .lookup("example.http")
        .status
        == "ADMITTED"
    )
    monkeypatch.setattr(_admission, "prepare_feature", _blocked)
    first_excess = replace(limits, **{field_name: sizes[field_name] - 1})
    rejected = _build(http, parsers=parsers, capabilities=capabilities, limits=first_excess)
    _assert_rejection(rejected, http, "STRUCTURAL_LIMIT", detail=field_name)


def test_unreferenced_entries_count_and_individual_excess_precedes_total(
    ssh: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = b"x" * 256
    candidate = replace(ssh, resources={**ssh.resources, "extra.one": shared, "extra.two": shared})
    total = sum(map(len, candidate.resources.values()))
    limits = replace(_LIMITS, max_resource_bytes=256, max_total_bytes=total)
    assert (
        _build(candidate, parsers=parsers, capabilities=capabilities, limits=limits)
        .lookup("example.ssh")
        .status
        == "ADMITTED"
    )
    monkeypatch.setattr(_admission, "prepare_feature", _blocked)
    total_short = replace(limits, max_total_bytes=total - 1)
    _assert_rejection(
        _build(candidate, parsers=parsers, capabilities=capabilities, limits=total_short),
        candidate,
        "STRUCTURAL_LIMIT",
        detail="max_total_bytes",
    )
    oversized_last = replace(
        candidate, resources={**candidate.resources, "extra.last": shared + b"x"}
    )
    _assert_rejection(
        _build(oversized_last, parsers=parsers, capabilities=capabilities, limits=total_short),
        oversized_last,
        "STRUCTURAL_LIMIT",
        detail="max_resource_bytes",
    )


def test_admission_fail_fast_order(http: LoadedProfile, parsers: ParserRegistry) -> None:
    candidate = _project(
        http, fingerprint=FingerprintDefinition(action_id="inventory", include=("a", "a"))
    )
    limits = LoadLimits(
        max_actions=1,
        max_features=1,
        max_resource_files=1,
        max_resource_bytes=1,
        max_total_bytes=1,
    )
    for field_name in (
        "max_actions",
        "max_features",
        "max_resource_files",
        "max_resource_bytes",
        "max_total_bytes",
    ):
        rejected = _build(
            candidate, parsers=parsers, capabilities=CapabilitySnapshot(), limits=limits
        )
        _assert_rejection(rejected, candidate, "STRUCTURAL_LIMIT", detail=field_name)
        limits = replace(limits, **{field_name: getattr(_LIMITS, field_name)})
    rejected = _build(candidate, parsers=parsers, capabilities=CapabilitySnapshot(), limits=limits)
    _assert_rejection(rejected, candidate, "FINGERPRINT_INVALID")


@pytest.mark.parametrize(
    ("case", "code", "status"),
    [
        ("missing-engine", "PARSER_UNAVAILABLE", "UNAVAILABLE"),
        ("native-2", "PARSER_DECLARATION_INVALID", "INVALID"),
        ("jmespath-9", "PARSER_RESOURCE_LIMIT", "INVALID"),
        ("expression-size", "PARSER_RESOURCE_LIMIT", "INVALID"),
        ("schema-size", "SCHEMA_RESOURCE_LIMIT", "INVALID"),
        ("nonnative-feature-id", "PARSER_DECLARATION_INVALID", "INVALID"),
    ],
)
def test_real_parser_boundary_and_component_budgets(
    ssh: LoadedProfile,
    http: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    case: str,
    code: str,
    status: str,
) -> None:
    candidate = ssh if case in ("native-2", "nonnative-feature-id") else http
    feature = candidate.definition.features[_VERSION]
    if case == "missing-engine":
        parsers = ParserRegistry(engines={"native": NativeParserEngine()})
    elif case in ("native-2", "jmespath-9"):
        action = next(iter(candidate.definition.actions.values()))
        count = 2 if case == "native-2" else 9
        actions = {f"input{i}": replace(action, action_id=f"input{i}") for i in range(count)}
        candidate = _project(
            candidate,
            actions=actions,
            fingerprint=None,
            features={_VERSION: replace(feature, inputs=tuple(actions))},
        )
    elif case == "expression-size":
        candidate = replace(
            candidate,
            resources={
                **candidate.resources,
                "version.template": b"<template>\n" + b" " * 4096 + b"{}\n</template>\n",
            },
        )
    elif case == "schema-size":
        candidate = replace(
            candidate, resources={**candidate.resources, "version.json": b" " * 65_536 + _SCHEMA}
        )
    else:

        class FeatureId(str):
            pass

        key = FeatureId(_VERSION)
        candidate = _project(candidate, features={key: replace(feature, feature_id=key)})

    assert (
        PreparedProfileSet(candidates=(candidate,)).lookup(candidate.definition.profile_id).status
        == "PREPARED"
    )
    registry = _build(candidate, parsers=parsers, capabilities=capabilities)
    _assert_rejection(registry, candidate, code, status=status, feature=0)


@pytest.mark.parametrize("duplicate", ["same", "version", "invalid"])
def test_conflicts_and_anonymous_failures_are_30c_decisions(
    ssh: LoadedProfile,
    http: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    duplicate: str,
) -> None:
    other = ssh if duplicate == "same" else _project(ssh, version="2.0.0")
    if duplicate == "invalid":
        other = replace(other, resources={})
    extra = replace(ssh, resources={})
    extra = _project(extra, profile_id="example.invalid")
    for candidates in ((ssh, http, other, extra), (other, extra, http, ssh)):
        prepared = PreparedProfileSet(candidates=(*candidates, ProfileLoadError("IO_ERROR")))
        registry = ProfileRegistry(
            prepared=prepared,
            parser_registry=parsers,
            capabilities=capabilities,
            limits=_LIMITS,
        )
        assert registry.issues == prepared.issues
        assert registry.lookup("example.ssh").status == "CONFLICT"
        assert registry.lookup("example.ssh").issues == prepared.lookup("example.ssh").issues
        assert registry.lookup("example.invalid").status == "INVALID"
        assert registry.lookup("example.invalid").profile is None
        assert list(registry.profiles) == ["example.http"]
        for unknown in ("EXAMPLE.HTTP", "example.missing", "IO_ERROR"):
            lookup = registry.lookup(unknown)
            assert lookup.status == "UNKNOWN" and lookup.issues == () and lookup.profile is None
        assert prepared.deferred_checks == _DEFERRED
        with pytest.raises(NipStackCoreUsageError):
            registry.lookup(" example.http")


def _configuration(parsers: ParserRegistry) -> dict[str, object]:
    return {
        "prepared": PreparedProfileSet(candidates=()),
        "parser_registry": parsers,
        "capabilities": CapabilitySnapshot(),
        "limits": _LIMITS,
    }


@pytest.mark.parametrize("argument", ["prepared", "parser_registry", "capabilities", "limits"])
def test_bad_builder_arguments_fail_globally(parsers: ParserRegistry, argument: str) -> None:
    with pytest.raises(NipStackCoreUsageError):
        ProfileRegistry(**(_configuration(parsers) | {argument: "synthetic-secret"}))


@pytest.mark.parametrize(
    ("field_name", "value"),
    [("max_resource_bytes", 0), ("max_yaml_nodes", True), ("max_actions", 1.5)],
)
def test_bad_limit_config_even_with_empty_set(
    parsers: ParserRegistry, field_name: str, value: object
) -> None:
    limits = replace(_LIMITS)
    object.__setattr__(limits, field_name, value)
    with pytest.raises(NipStackCoreUsageError, match="positive integers"):
        ProfileRegistry(**(_configuration(parsers) | {"limits": limits}))


def test_parser_registration_is_rechecked_before_candidates() -> None:
    class ChangingParser(NativeParserEngine):
        changed = False

        @property
        def capabilities(self) -> ParserCapabilities:
            if self.changed:
                return ParserCapabilities(input_format="json", accepts_multiple_inputs=True)
            return super().capabilities

    engine = ChangingParser()
    parsers = ParserRegistry(engines={"native": engine})
    assert not ProfileRegistry(**_configuration(parsers)).profiles
    engine.changed = True
    with pytest.raises(
        NipStackCoreUsageError, match="Parser registry configuration is invalid"
    ) as caught:
        ProfileRegistry(**_configuration(parsers))
    assert caught.value.__context__ is caught.value.__cause__ is None
    engine.changed = False
    engine.prepare = None
    with pytest.raises(NipStackCoreUsageError, match="Parser registry configuration is invalid"):
        ProfileRegistry(**_configuration(parsers))
    with pytest.raises(TypeError):
        ProfileRegistry()


def test_malformed_capability_snapshot_is_rechecked_before_candidates(
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
) -> None:
    assert capabilities.http is not None
    strategy = capabilities.http.strategies["synthetic_http"]
    object.__setattr__(strategy, "auth_kind", "synthetic-secret")
    with pytest.raises(
        NipStackCoreUsageError, match="Acquisition capability configuration is invalid"
    ) as caught:
        ProfileRegistry(**(_configuration(parsers) | {"capabilities": capabilities}))
    assert "synthetic-secret" not in str(caught.value)


@pytest.mark.parametrize(
    "fault",
    [
        FeaturePreparationError("TEMPLATE_NOT_FOUND"),
        ParserError("INVALID_INPUT"),
        ParserError("PARSE_FAILED"),
        ObservationSchemaError("OBSERVATION_INVALID"),
        NipStackCoreUsageError("unexpected invariant"),
        RuntimeError("unexpected fault"),
    ],
)
def test_unexpected_fault_aborts_the_whole_build(
    ssh: LoadedProfile,
    http: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    monkeypatch: pytest.MonkeyPatch,
    fault: Exception,
) -> None:
    prepare = _admission.prepare_feature

    def fail_after_admitting_http(loaded: LoadedProfile, **kwargs: object) -> PreparedFeature:
        if loaded is ssh:
            raise fault
        return prepare(loaded, **kwargs)

    monkeypatch.setattr(_admission, "prepare_feature", fail_after_admitting_http)
    with pytest.raises(type(fault)) as caught:
        _build(http, ssh, parsers=parsers, capabilities=capabilities)
    assert caught.value is fault


@pytest.mark.parametrize(
    ("constructor", "valid", "malformed"),
    [
        (
            SSHDriver,
            {"auth_kinds": {"ssh_key"}, "operations": set(), "source_text": True},
            {"auth_kinds": set()},
        ),
        (
            SSHDriver,
            {"auth_kinds": {"ssh_key"}, "operations": set(), "source_text": True},
            {"auth_kinds": ["ssh_key"]},
        ),
        (
            SSHDriver,
            {"auth_kinds": {"ssh_key"}, "operations": set(), "source_text": True},
            {"operations": {"synthetic-secret"}},
        ),
        (
            SSHDriver,
            {"auth_kinds": {"ssh_key"}, "operations": set(), "source_text": True},
            {"source_text": 1},
        ),
        (
            HTTPStrategy,
            {"auth_kind": "bearer_token", "request_forms": {"get": set()}, "source_text": True},
            {"auth_kind": "synthetic-secret"},
        ),
        (
            HTTPStrategy,
            {"auth_kind": "bearer_token", "request_forms": {"get": set()}, "source_text": True},
            {"request_forms": []},
        ),
        (
            HTTPStrategy,
            {"auth_kind": "bearer_token", "request_forms": {"get": set()}, "source_text": True},
            {"request_forms": {}},
        ),
        (
            HTTPStrategy,
            {"auth_kind": "bearer_token", "request_forms": {"get": set()}, "source_text": True},
            {"request_forms": {"synthetic-secret": set()}},
        ),
        (
            HTTPStrategy,
            {"auth_kind": "bearer_token", "request_forms": {"get": set()}, "source_text": True},
            {"request_forms": {"get": {"synthetic-secret"}}},
        ),
        (SSHProvider, {"provider_id": "provider", "drivers": {}}, {"provider_id": "invalid token"}),
        (
            SSHProvider,
            {"provider_id": "provider", "drivers": {}},
            {"drivers": {"driver": object()}},
        ),
        (
            SSHProvider,
            {"provider_id": "provider", "drivers": {}},
            {"default_driver": "synthetic-secret"},
        ),
        (
            HTTPProvider,
            {"provider_id": "provider", "strategies": {}},
            {"default_strategy": "synthetic-secret"},
        ),
        (CapabilitySnapshot, {}, {"http": "synthetic-secret"}),
    ],
)
def test_malformed_descriptors_fail_without_exposing_values(
    constructor: type,
    valid: dict[str, object],
    malformed: dict[str, object],
) -> None:
    constructor(**valid)
    with pytest.raises(
        NipStackCoreUsageError, match="^Acquisition capability configuration is invalid\\.$"
    ):
        constructor(**(valid | malformed))


def test_descriptors_defensively_own_nested_sets_and_selectors(
    ssh: LoadedProfile,
    http: LoadedProfile,
    parsers: ParserRegistry,
) -> None:
    kinds = {"ssh_key"}
    operations = {"session_setup"}
    driver = SSHDriver(auth_kinds=kinds, operations=operations, source_text=True)
    drivers = {"driver": driver}
    ssh_provider = SSHProvider(provider_id="test_ssh", drivers=drivers, default_driver="driver")
    options = {"query"}
    forms = {"get": options}
    strategy = HTTPStrategy(auth_kind="username_password", request_forms=forms, source_text=True)
    strategies = {"strategy": strategy}
    http_provider = HTTPProvider(
        provider_id="test_http", strategies=strategies, default_strategy="strategy"
    )
    caps = CapabilitySnapshot(ssh=ssh_provider, http=http_provider)
    for container in (kinds, operations, drivers, options, forms, strategies):
        container.clear()
    assert driver.auth_kinds == frozenset({"ssh_key"})
    assert driver.operations == frozenset({"session_setup"})
    assert strategy.request_forms == {"get": frozenset({"query"})}
    for mapping in (caps.ssh.drivers, caps.http.strategies, strategy.request_forms):
        with pytest.raises(TypeError):
            mapping["new"] = None
    with pytest.raises(FrozenInstanceError):
        driver.source_text = False
    with pytest.raises(FrozenInstanceError):
        caps.ssh = None
    registry = _build(ssh, http, parsers=parsers, capabilities=caps)
    assert [profile.binding.selector for profile in registry.profiles.values()] == [
        "strategy",
        "driver",
    ]


def test_real_missing_reference_after_30c_is_not_a_semantic_rejection(
    ssh: LoadedProfile, parsers: ParserRegistry, capabilities: CapabilitySnapshot
) -> None:
    prepared = PreparedProfileSet(candidates=(ssh,))
    object.__setattr__(ssh, "resources", {"version.json": _SCHEMA})
    with pytest.raises(FeaturePreparationError) as caught:
        ProfileRegistry(
            prepared=prepared, parser_registry=parsers, capabilities=capabilities, limits=_LIMITS
        )
    assert caught.value.code == "TEMPLATE_NOT_FOUND"
