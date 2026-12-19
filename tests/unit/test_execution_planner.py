"""Plan from real admitted snapshots without acquiring or processing anything."""

import builtins
import io
import os
import socket
from dataclasses import FrozenInstanceError, replace
from operator import setitem
from pathlib import Path
from types import MappingProxyType

import pytest

from nipstack_core import FeatureSelection, NipStackCoreUsageError, ProfileIdentity
from nipstack_core.connectors._capabilities import (
    CapabilitySnapshot,
    HTTPProvider,
    HTTPStrategy,
    SSHDriver,
    SSHProvider,
)
from nipstack_core.execution import _feature_pipeline
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.parsers.native._adapter import NativeParserEngine
from nipstack_core.planning import _planner
from nipstack_core.planning._planner import ExecutionPlan, build_execution_plan
from nipstack_core.planning._resolver import SelectionResolutionError, resolve_features
from nipstack_core.profiles import _admission, loader
from nipstack_core.profiles._admission import ProfileLookup, ProfileRegistry, ValidatedProfile
from nipstack_core.profiles.actions import CLIActionDefinition, HTTPActionDefinition
from nipstack_core.profiles.loader import LoadedProfile, LoadLimits
from nipstack_core.profiles.registry import PreparedProfileSet
from nipstack_core.validation import _observation

_STATUS = "check.interfaces.status"
_VERSION = "check.global.version"
_ETHERNET = "config.interfaces.ethernet"
_HOSTNAME = "config.system.hostname"
_INPUTS = ((_STATUS, ("a_inventory", "z_status")), (_ETHERNET, ("a_inventory", "twin_inventory")))
_LIMITS = LoadLimits()


def _load(root: Path, connector: str, declarations: str, template: bytes) -> LoadedProfile:
    root.mkdir()
    (root / "profile.yaml").write_text(
        f"""spec_version: 1
id: example.{connector}
version: '2.1.3'
metadata: {{name: Synthetic, vendor: example, platform_id: example, access_variant: {connector}}}
connection: {{connector: {connector}}}
{declarations}""",
        encoding="utf-8",
    )
    (root / "sample.template").write_bytes(template)
    (root / "schema.json").write_bytes(
        b'{"type":"object","additionalProperties":false,"properties":{"version":{"type":"string"}}}'
    )
    return loader.load_profile(root, limits=_LIMITS)


def _load_http(root: Path, fingerprint: str | None = None) -> LoadedProfile:
    identification = (
        f"identification: {{action: {fingerprint}, match: {{include: [synthetic]}}}}\n"
        if fingerprint is not None
        else ""
    )
    return _load(
        root,
        "http",
        f"""actions:
  z_status: {{type: http, request: {{path: /status}}, artifact: {{kind: synthetic}}}}
  unused: {{type: http, request: {{path: /unused}}, artifact: {{kind: synthetic}}}}
  a_inventory: {{type: http, request: {{path: /inventory}}, artifact: {{kind: synthetic}}}}
  twin_inventory: {{type: http, request: {{path: /inventory}}, artifact: {{kind: synthetic}}}}
  identify: {{type: http, request: {{path: /version}}, artifact: {{kind: synthetic}}}}
features:
  {_STATUS}:
    inputs: [a_inventory, z_status]
    parser: {{engine: jmespath, template: sample.template}}
    schema: schema.json
  {_VERSION}:
    inputs: [identify]
    parser: {{engine: jmespath, template: sample.template}}
    schema: schema.json
  {_ETHERNET}:
    inputs: [a_inventory, twin_inventory]
    parser: {{engine: jmespath, template: sample.template}}
    schema: schema.json
{identification}""",
        b"<template>\n{version: a_inventory.version || identify.version || 'synthetic'}\n</template>\n",
    )


def _load_ssh(root: Path) -> LoadedProfile:
    return _load(
        root,
        "ssh",
        f"""actions:
  z_read:
    type: cli
    command: show version
    context: {{enter: [prepare], exit: [cleanup]}}
    artifact: {{kind: synthetic}}
  unused: {{type: cli, command: show unused, artifact: {{kind: synthetic}}}}
  a_read: {{type: cli, command: show version, artifact: {{kind: synthetic}}}}
features:
  {_HOSTNAME}:
    inputs: [a_read]
    parser: {{engine: native, template: sample.template}}
    schema: schema.json
  {_VERSION}:
    inputs: [z_read]
    parser: {{engine: native, template: sample.template}}
    schema: schema.json
""",
        b"<template>\n@section\nSoftware\n  Version: {{ version | required }}\n@end\n</template>\n",
    )


@pytest.fixture
def capabilities() -> CapabilitySnapshot:
    return CapabilitySnapshot(
        http=HTTPProvider(
            provider_id="test_http",
            default_strategy="test",
            strategies={
                "test": HTTPStrategy(
                    auth_kind="no_auth", request_forms={"get": set()}, source_text=True
                )
            },
        ),
        ssh=SSHProvider(
            provider_id="test_ssh",
            default_driver="test",
            drivers={
                "test": SSHDriver(
                    auth_kinds={"ssh_key"},
                    operations={"context_enter", "context_exit"},
                    source_text=True,
                )
            },
        ),
    )


@pytest.fixture
def http(tmp_path: Path) -> LoadedProfile:
    return _load_http(tmp_path / "http")


def _registry(*loaded: LoadedProfile, capabilities: CapabilitySnapshot) -> ProfileRegistry:
    return ProfileRegistry(
        prepared=PreparedProfileSet(candidates=loaded),
        parser_registry=ParserRegistry(
            engines={"jmespath": JMESPathParserEngine(), "native": NativeParserEngine()}
        ),
        capabilities=capabilities,
        limits=_LIMITS,
    )


@pytest.fixture
def registry(http: LoadedProfile, capabilities: CapabilitySnapshot) -> ProfileRegistry:
    registry = _registry(http, capabilities=capabilities)
    assert not registry.issues
    return registry


def _plan(registry: ProfileRegistry, profile_id: str, selection: FeatureSelection) -> ExecutionPlan:
    plan = build_execution_plan(registry, profile_id=profile_id, selection=selection)
    assert isinstance(plan, ExecutionPlan)
    return plan


def _structure(
    plan: ExecutionPlan,
) -> tuple[ProfileIdentity, tuple[tuple[str, tuple[str, ...]], ...], tuple[str, ...], str | None]:
    return (
        plan.profile_identity,
        tuple(plan.feature_inputs.items()),
        plan.action_ids,
        plan.fingerprint_action_id,
    )


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> list[tuple[ProfileRegistry, str, ProfileLookup]]:
    lookups: list[tuple[ProfileRegistry, str, ProfileLookup]] = []
    real_lookup = ProfileRegistry.lookup

    def observe(registry: ProfileRegistry, profile_id: str) -> ProfileLookup:
        lookup = real_lookup(registry, profile_id)
        lookups.append((registry, profile_id, lookup))
        return lookup

    monkeypatch.setattr(ProfileRegistry, "lookup", observe)
    return lookups


def _blocked(*args: object, **kwargs: object) -> None:
    pytest.fail("Planning invoked an operation that must not run.")


def test_one_lookup_and_real_resolver_use_the_exact_admitted_snapshot(
    registry: ProfileRegistry,
    http: LoadedProfile,
    history: list[tuple[ProfileRegistry, str, ProfileLookup]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[ValidatedProfile, FeatureSelection]] = []
    selection = FeatureSelection.features(_ETHERNET, _STATUS)

    def observe(profile: ValidatedProfile, selection: FeatureSelection) -> tuple[str, ...]:
        calls.append((profile, selection))
        return resolve_features(profile, selection)

    monkeypatch.setattr(_planner, "resolve_features", observe)
    plan = _plan(registry, "example.http", selection)
    ((looked_up_registry, profile_id, lookup),) = history
    ((resolved_profile, resolved_selection),) = calls
    assert looked_up_registry is registry and profile_id == "example.http"
    assert lookup.status == "ADMITTED"
    assert plan.profile is lookup.profile is resolved_profile is registry.profiles[profile_id]
    assert resolved_selection is selection
    assert plan.profile.loaded is http
    assert plan.profile.binding is resolved_profile.binding
    assert plan.profile_identity == ProfileIdentity(profile_id="example.http", version="2.1.3")
    assert tuple(plan.feature_inputs.items()) == _INPUTS
    assert plan.action_ids == ("z_status", "a_inventory", "twin_inventory")
    inventory = http.definition.actions["a_inventory"]
    twin = http.definition.actions["twin_inventory"]
    assert isinstance(inventory, HTTPActionDefinition) and isinstance(twin, HTTPActionDefinition)
    assert inventory.request == twin.request
    for feature_id, inputs in plan.feature_inputs.items():
        assert plan.profile.features[feature_id] is resolved_profile.features[feature_id]
        assert inputs is plan.profile.features[feature_id].action_ids


def test_all_non_admission_statuses_return_the_original_lookup_without_planning(
    http: LoadedProfile,
    capabilities: CapabilitySnapshot,
    history: list[tuple[ProfileRegistry, str, ProfileLookup]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invalid = replace(
        http, definition=replace(http.definition, profile_id="example.invalid"), resources={}
    )
    conflict = replace(http, definition=replace(http.definition, profile_id="example.conflict"))
    other_version = replace(conflict, definition=replace(conflict.definition, version="3.0.0"))
    registry = _registry(http, invalid, conflict, other_version, capabilities=capabilities)
    unavailable = _registry(http, capabilities=CapabilitySnapshot())
    monkeypatch.setattr(_planner, "resolve_features", _blocked)
    monkeypatch.setattr(_planner, "ExecutionPlan", _blocked)
    for source, profile_id, status, code in (
        (registry, "EXAMPLE.HTTP", "UNKNOWN", None),
        (registry, "example.invalid", "INVALID", "RESOURCE_MISSING"),
        (registry, "example.conflict", "CONFLICT", "DUPLICATE_PROFILE_ID"),
        (unavailable, "example.http", "UNAVAILABLE", "CONNECTOR_UNAVAILABLE"),
    ):
        history.clear()
        lookup = build_execution_plan(
            source, profile_id=profile_id, selection=FeatureSelection.all()
        )
        ((actual_registry, actual_id, original),) = history
        assert actual_registry is source and actual_id == profile_id
        assert lookup is original and original.status == status and original.profile is None
        assert tuple(issue.code for issue in original.issues) == (() if code is None else (code,))


@pytest.mark.parametrize(
    "selection",
    [
        FeatureSelection.modes("check", "private_marker"),
        FeatureSelection.features(_VERSION, "check.global.private_marker"),
    ],
)
def test_propagates_the_exact_selection_error(
    registry: ProfileRegistry, selection: FeatureSelection, monkeypatch: pytest.MonkeyPatch
) -> None:
    errors: list[SelectionResolutionError] = []

    def observe(profile: ValidatedProfile, selection: FeatureSelection) -> tuple[str, ...]:
        try:
            return resolve_features(profile, selection)
        except SelectionResolutionError as error:
            errors.append(error)
            raise

    monkeypatch.setattr(_planner, "resolve_features", observe)
    monkeypatch.setattr(_planner, "ExecutionPlan", _blocked)
    with pytest.raises(SelectionResolutionError) as caught:
        build_execution_plan(registry, profile_id="example.http", selection=selection)
    assert len(errors) == 1 and caught.value is errors[0]
    assert str(caught.value) == "The selection is not available in the Profile."


def test_invalid_builder_call_is_distinct_from_non_admission(registry: ProfileRegistry) -> None:
    selection = FeatureSelection.all()
    with pytest.raises(
        NipStackCoreUsageError, match=r"^Execution planning requires a ProfileRegistry\.$"
    ):
        build_execution_plan(
            registry.profiles["example.http"], profile_id="example.http", selection=selection
        )
    with pytest.raises(
        NipStackCoreUsageError, match=r"^Execution planning requires a FeatureSelection\.$"
    ):
        build_execution_plan(registry, profile_id="example.absent", selection="private_marker")
    with pytest.raises(NipStackCoreUsageError, match=r"^profile_id must be a nonempty string"):
        build_execution_plan(registry, profile_id=" example.http", selection=selection)
    with pytest.raises(TypeError):
        build_execution_plan(registry, profile_id="example.http")


def test_equivalent_selections_have_the_same_ordered_structure(registry: ProfileRegistry) -> None:
    all_features = _plan(registry, "example.http", FeatureSelection.all())
    assert tuple(all_features.profile.features) == (_VERSION, _STATUS, _ETHERNET)
    assert tuple(all_features.feature_inputs) == (_STATUS, _VERSION, _ETHERNET)
    assert all_features.action_ids == ("z_status", "a_inventory", "twin_inventory", "identify")
    for selection in (
        FeatureSelection.modes("config", "check"),
        FeatureSelection.modes("check", "config"),
        FeatureSelection.features(_ETHERNET, _STATUS, _VERSION),
        FeatureSelection.features(_VERSION, _ETHERNET, _STATUS),
    ):
        plan = _plan(registry, "example.http", selection)
        assert plan is not all_features
        assert _structure(plan) == _structure(all_features)
        assert plan.profile is all_features.profile


@pytest.mark.parametrize(
    ("fingerprint", "selection", "expected_inputs", "expected_actions"),
    [
        (
            None,
            FeatureSelection.features(_ETHERNET, _STATUS),
            _INPUTS,
            ("z_status", "a_inventory", "twin_inventory"),
        ),
        (
            "identify",
            FeatureSelection.features(_STATUS, _ETHERNET),
            _INPUTS,
            ("identify", "z_status", "a_inventory", "twin_inventory"),
        ),
        (
            "a_inventory",
            FeatureSelection.features(_ETHERNET, _STATUS),
            _INPUTS,
            ("a_inventory", "z_status", "twin_inventory"),
        ),
        (
            "identify",
            FeatureSelection.features(_VERSION),
            ((_VERSION, ("identify",)),),
            ("identify",),
        ),
    ],
)
def test_fingerprint_is_a_role_in_the_single_unique_sequence(
    tmp_path: Path,
    capabilities: CapabilitySnapshot,
    fingerprint: str | None,
    selection: FeatureSelection,
    expected_inputs: tuple[tuple[str, tuple[str, ...]], ...],
    expected_actions: tuple[str, ...],
) -> None:
    loaded = _load_http(tmp_path / "http", fingerprint)
    plan = _plan(_registry(loaded, capabilities=capabilities), "example.http", selection)
    assert tuple(plan.feature_inputs.items()) == expected_inputs
    assert plan.action_ids == expected_actions
    assert plan.fingerprint_action_id == fingerprint
    if fingerprint is not None:
        assert next(iter(loaded.definition.actions)) != fingerprint
        assert plan.action_ids[0] == fingerprint


def test_distinct_cli_ids_and_shared_feature_ids_remain_local_to_each_profile(
    http: LoadedProfile, tmp_path: Path, capabilities: CapabilitySnapshot
) -> None:
    ssh = _load_ssh(tmp_path / "ssh")
    registry = _registry(http, ssh, capabilities=capabilities)
    cli_plan = _plan(registry, "example.ssh", FeatureSelection.all())
    api_plan = _plan(registry, "example.http", FeatureSelection.features(_VERSION))
    assert tuple(cli_plan.feature_inputs.items()) == (
        (_HOSTNAME, ("a_read",)),
        (_VERSION, ("z_read",)),
    )
    assert cli_plan.action_ids == ("z_read", "a_read")
    first = ssh.definition.actions["z_read"]
    second = ssh.definition.actions["a_read"]
    assert isinstance(first, CLIActionDefinition) and isinstance(second, CLIActionDefinition)
    assert first.command == second.command
    assert api_plan.action_ids == ("identify",) and api_plan.fingerprint_action_id is None
    assert cli_plan.fingerprint_action_id is None
    assert cli_plan.profile is registry.profiles["example.ssh"]
    assert api_plan.profile is registry.profiles["example.http"]
    assert cli_plan.profile.features[_VERSION] is not api_plan.profile.features[_VERSION]
    for profile_id, foreign_feature in (("example.ssh", _STATUS), ("example.http", _HOSTNAME)):
        with pytest.raises(SelectionResolutionError):
            _plan(registry, profile_id, FeatureSelection.features(_VERSION, foreign_feature))


def test_plan_owns_immutable_storage_and_rebuilds_do_not_reattach_snapshots(
    registry: ProfileRegistry, http: LoadedProfile, capabilities: CapabilitySnapshot
) -> None:
    selection = FeatureSelection.all()
    plan = _plan(registry, "example.http", selection)
    snapshot = _structure(plan)
    subset = _plan(registry, "example.http", FeatureSelection.features(_VERSION))
    assert _structure(plan) == snapshot
    assert tuple(subset.feature_inputs) == (_VERSION,)
    assert subset.profile is plan.profile
    with pytest.raises(FrozenInstanceError):
        plan.action_ids = ()
    with pytest.raises(TypeError):
        setitem(plan.action_ids, 0, "other")
    with pytest.raises(TypeError):
        setitem(plan.feature_inputs, _VERSION, ())
    with pytest.raises(TypeError):
        setitem(plan.feature_inputs[_VERSION], 0, "other")
    source = dict(plan.feature_inputs)
    copied = replace(plan, feature_inputs=source)
    source.clear()
    assert _structure(copied) == snapshot
    rebuilt = _plan(_registry(http, capabilities=capabilities), "example.http", selection)
    assert _structure(rebuilt) == snapshot
    assert rebuilt.profile is not plan.profile
    assert rebuilt.profile.features[_VERSION] is not plan.profile.features[_VERSION]


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("no-profile", "Profile lookup did not provide an admitted Profile."),
        ("wrong-profile-id", "The admitted Profile lookup is inconsistent."),
        ("missing-prepared", "A resolved Feature has no prepared component."),
        ("prepared-id", "A selected Feature does not match its declaration."),
        ("declared-id", "A selected Feature does not match its declaration."),
        ("input-order", "A selected Feature's prepared inputs do not match its declaration."),
        ("missing-action", "A required Feature input Action is not declared."),
        ("missing-fingerprint", "The fingerprint Action is not declared."),
    ],
)
def test_broken_invariants_fail_explicitly_without_a_plan(
    tmp_path: Path,
    capabilities: CapabilitySnapshot,
    fault: str,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = _load_http(tmp_path / "http", "identify")
    registry = _registry(loaded, capabilities=capabilities)
    profile = registry.profiles["example.http"]
    definition = loaded.definition
    prepared = dict(profile.features)
    if fault == "wrong-profile-id":
        definition = replace(definition, profile_id="example.inconsistent")
    elif fault == "missing-prepared":
        del prepared[_STATUS]
    elif fault == "prepared-id":
        prepared[_STATUS] = replace(prepared[_STATUS], feature_id=_VERSION)
    elif fault == "input-order":
        prepared[_STATUS] = replace(prepared[_STATUS], action_ids=("z_status", "a_inventory"))
    elif fault == "declared-id":
        definition = replace(definition)
        declaration = replace(definition.features[_STATUS], feature_id=_VERSION)
        object.__setattr__(
            definition, "features", MappingProxyType({**definition.features, _STATUS: declaration})
        )
    elif fault in ("missing-action", "missing-fingerprint"):
        actions = dict(definition.actions)
        del actions["z_status" if fault == "missing-action" else "identify"]
        definition = replace(definition, actions=actions)

    broken = replace(profile, features=prepared, loaded=replace(loaded, definition=definition))
    lookup = ProfileLookup(status="ADMITTED", profile=None if fault == "no-profile" else broken)
    monkeypatch.setattr(ProfileRegistry, "lookup", lambda self, profile_id: lookup)
    monkeypatch.setattr(_planner, "ExecutionPlan", _blocked)
    monkeypatch.setattr(_admission, "prepare_feature", _blocked)
    with pytest.raises(RuntimeError) as caught:
        build_execution_plan(
            registry, profile_id="example.http", selection=FeatureSelection.features(_STATUS)
        )
    assert str(caught.value) == message


def test_unexpected_fault_is_not_relabelled(
    registry: ProfileRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    fault = RuntimeError("synthetic implementation fault")

    def fail(*args: object, **kwargs: object) -> None:
        raise fault

    monkeypatch.setattr(_planner, "resolve_features", fail)
    with pytest.raises(RuntimeError) as caught:
        build_execution_plan(registry, profile_id="example.http", selection=FeatureSelection.all())
    assert caught.value is fault


def test_planning_does_not_touch_io_or_execution_and_keeps_repr_sanitized(
    tmp_path: Path, registry: ProfileRegistry, http: LoadedProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "http" / "profile.yaml").unlink()
    (tmp_path / "http" / "sample.template").unlink()
    profile = registry.profiles["example.http"]
    actions, features = http.definition.actions, http.definition.features
    prepared, resources = profile.features, http.resources
    with monkeypatch.context() as patch:
        for module, name in (
            (builtins, "open"),
            (io, "open"),
            (os, "open"),
            (os, "stat"),
            (socket, "socket"),
            (socket, "getaddrinfo"),
            (loader, "load_profile"),
            (_admission, "prepare_feature"),
            (_feature_pipeline, "prepare_parser"),
            (_feature_pipeline, "prepare_observation_schema"),
            (NativeParserEngine, "prepare"),
            (JMESPathParserEngine, "prepare"),
            (_observation.rfc8785, "dumps"),
            (_observation.PreparedObservationSchema, "validate"),
            (_feature_pipeline.PreparedFeature, "process"),
        ):
            patch.setattr(module, name, _blocked)
        plan = _plan(registry, "example.http", FeatureSelection.features(_STATUS))

    assert str(plan) == repr(plan) == "ExecutionPlan()"
    assert plan.profile is profile and profile.loaded is http
    assert http.definition.actions is actions and http.definition.features is features
    assert profile.features is prepared and http.resources is resources
    assert tuple(actions) == ("z_status", "unused", "a_inventory", "twin_inventory", "identify")
    assert tuple(features) == (_STATUS, _VERSION, _ETHERNET)
    assert features[_STATUS].inputs == prepared[_STATUS].action_ids == ("a_inventory", "z_status")
    assert plan.action_ids == ("z_status", "a_inventory")
