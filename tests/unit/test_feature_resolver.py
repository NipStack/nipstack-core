"""Strict Feature resolution over snapshots admitted by the real offline gate."""

import builtins
import io
import os
import socket
from collections.abc import Callable
from dataclasses import replace
from operator import setitem
from pathlib import Path

import pytest

from nipstack_core import (
    FeatureSelection,
    FeatureSelectionKind,
    NipStackCoreUsageError,
    SchemaIdentity,
)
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
from nipstack_core.planning._resolver import SelectionResolutionError, resolve_features
from nipstack_core.profiles import _admission, loader
from nipstack_core.profiles._admission import ProfileRegistry, ValidatedProfile
from nipstack_core.profiles.loader import LoadedProfile, LoadLimits
from nipstack_core.profiles.registry import PreparedProfileSet

_OSPF = "config.routing.ospf"
_VERSION = "check.global.version"
_BGP = "config.routing.bgp"
_STATUS = "check.routing.status"
_UPTIME = "check.global.uptime"
_DECLARED = (_OSPF, _VERSION, _BGP, _STATUS)
_LIMITS = LoadLimits()
_SCHEMA = (
    b'{"additionalProperties":false,"properties":{"version":{"type":"string"}},'
    b'"required":["version"],"type":"object"}'
)


def _load(
    root: Path,
    profile_id: str,
    features: tuple[str, ...],
    *,
    ssh: bool = False,
) -> LoadedProfile:
    if ssh:
        connector, engine, inputs = "ssh", "native", "[show_version]"
        actions = "  show_version: {type: cli, command: show version, artifact: {kind: synthetic}}"
        template = b"<template>\n@section\nSoftware\n  Version: {{ version | required }}\n@end\n</template>\n"
    else:
        connector, engine, inputs = "http", "jmespath", "[status, inventory]"
        actions = (
            "  inventory: {type: http, request: {path: /inventory}, artifact: {kind: synthetic}}\n"
            "  status: {type: http, request: {path: /status}, artifact: {kind: synthetic}}"
        )
        template = b"<template>\n{version: inventory.version}\n</template>\n"
    declarations = "\n".join(
        f"  {feature_id}:\n"
        f"    inputs: {inputs}\n"
        f"    parser: {{engine: {engine}, template: sample.template}}\n"
        "    schema: schema.json"
        for feature_id in features
    )
    (root / "profile.yaml").write_text(
        f"""spec_version: 1
id: {profile_id}
version: '1.0.0'
metadata: {{name: Synthetic, vendor: example, platform_id: example, access_variant: {connector}}}
connection: {{connector: {connector}}}
actions:
{actions}
features:
{declarations}
""",
        encoding="utf-8",
    )
    (root / "sample.template").write_bytes(template)
    (root / "schema.json").write_bytes(_SCHEMA)
    return loader.load_profile(root, limits=_LIMITS)


def _admit(*loaded: LoadedProfile) -> ProfileRegistry:
    return ProfileRegistry(
        prepared=PreparedProfileSet(candidates=loaded),
        parser_registry=ParserRegistry(
            engines={"jmespath": JMESPathParserEngine(), "native": NativeParserEngine()}
        ),
        capabilities=CapabilitySnapshot(
            http=HTTPProvider(
                provider_id="test_http",
                default_strategy="synthetic",
                strategies={
                    "synthetic": HTTPStrategy(
                        auth_kind="no_auth", request_forms={"get": set()}, source_text=True
                    )
                },
            ),
            ssh=SSHProvider(
                provider_id="test_ssh",
                default_driver="synthetic",
                drivers={
                    "synthetic": SSHDriver(
                        auth_kinds={"ssh_key"}, operations=set(), source_text=True
                    )
                },
            ),
        ),
        limits=_LIMITS,
    )


def _admitted(registry: ProfileRegistry, loaded: LoadedProfile) -> ValidatedProfile:
    lookup = registry.lookup(loaded.definition.profile_id)
    assert lookup.status == "ADMITTED"
    assert lookup.profile is not None
    assert lookup.profile.loaded is loaded
    return lookup.profile


@pytest.fixture
def nominal(tmp_path: Path) -> ValidatedProfile:
    loaded = _load(tmp_path, "example.http", _DECLARED)
    return _admitted(_admit(loaded), loaded)


@pytest.mark.parametrize(
    ("selection", "expected"),
    [
        (FeatureSelection.all(), _DECLARED),
        (FeatureSelection.modes("check", "config"), _DECLARED),
        (FeatureSelection.modes("config", "check", "config"), _DECLARED),
        (FeatureSelection.features(*reversed(_DECLARED)), _DECLARED),
        (FeatureSelection.modes("config"), (_OSPF, _BGP)),
        (FeatureSelection.features(_BGP, _OSPF, _BGP), (_OSPF, _BGP)),
        (FeatureSelection.features(_OSPF, _BGP), (_OSPF, _BGP)),
        (FeatureSelection.features(_VERSION), (_VERSION,)),
    ],
)
def test_resolves_exact_features_in_declaration_order(
    nominal: ValidatedProfile, selection: FeatureSelection, expected: tuple[str, ...]
) -> None:
    assert tuple(nominal.loaded.definition.features) == _DECLARED
    assert tuple(nominal.features) == (_VERSION, _STATUS, _BGP, _OSPF)
    assert resolve_features(nominal, selection) == expected


def test_mode_matching_is_generic_and_only_considers_the_first_segment(tmp_path: Path) -> None:
    first = "examplemode.interfaces.z_status"
    overlapping = "examplemode_extra.interfaces.status"
    matching_group = "check.examplemode.version"
    second = "examplemode.interfaces.a_status"
    loaded = _load(tmp_path, "example.generic", (first, overlapping, matching_group, second))
    admitted = _admitted(_admit(loaded), loaded)

    assert resolve_features(admitted, FeatureSelection.modes("examplemode")) == (first, second)
    assert resolve_features(admitted, FeatureSelection.modes("examplemode_extra")) == (overlapping,)
    assert resolve_features(
        admitted, FeatureSelection.modes("examplemode_extra", "examplemode")
    ) == (
        first,
        overlapping,
        second,
    )


@pytest.mark.parametrize(
    "selection",
    [
        FeatureSelection.modes("synthetic_hidden"),
        FeatureSelection.modes("config", "synthetic_hidden"),
        FeatureSelection.features("check.global.synthetic_hidden"),
        FeatureSelection.features(_VERSION, "check.global.synthetic_hidden"),
    ],
)
def test_unknown_values_reject_the_entire_selection_without_echoing_it(
    nominal: ValidatedProfile, selection: FeatureSelection
) -> None:
    with pytest.raises(SelectionResolutionError) as caught:
        resolve_features(nominal, selection)

    assert caught.value.args == ("The selection is not available in the Profile.",)
    assert "synthetic_hidden" not in repr(caught.value)
    assert vars(caught.value) == {}
    assert resolve_features(nominal, FeatureSelection.features(_VERSION)) == (_VERSION,)


def test_profiles_sharing_feature_ids_resolve_independently(tmp_path: Path) -> None:
    http = tmp_path / "http"
    ssh = tmp_path / "ssh"
    http.mkdir()
    ssh.mkdir()
    loaded_http = _load(http, "example.http", _DECLARED)
    loaded_ssh = _load(ssh, "example.ssh", (_UPTIME, _VERSION), ssh=True)
    registry = _admit(loaded_http, loaded_ssh)
    api = _admitted(registry, loaded_http)
    cli = _admitted(registry, loaded_ssh)

    selection = FeatureSelection.modes("check")
    assert resolve_features(api, selection) == (_VERSION, _STATUS)
    assert resolve_features(cli, selection) == (_UPTIME, _VERSION)
    assert api.features[_VERSION] is not cli.features[_VERSION]
    assert api.features[_VERSION].action_ids == ("status", "inventory")
    assert cli.features[_VERSION].action_ids == ("show_version",)
    for profile in (api, cli):
        assert profile.features[_VERSION].schema_identity == SchemaIdentity(
            digest="sha256:9fd4e5c53eb218ea17b297b3883c176272799e3297905709d56959a88903ac50"
        )
    for profile, invalid in (
        (cli, FeatureSelection.modes("check", "config")),
        (cli, FeatureSelection.features(_VERSION, _OSPF)),
        (api, FeatureSelection.features(_VERSION, _UPTIME)),
    ):
        with pytest.raises(SelectionResolutionError):
            resolve_features(profile, invalid)
    assert resolve_features(api, selection) == (_VERSION, _STATUS)
    assert resolve_features(cli, selection) == (_UPTIME, _VERSION)


@pytest.mark.parametrize("selection", [None, "all", ["check"], FeatureSelectionKind.ALL])
def test_invalid_selection_shapes_are_usage_errors(
    nominal: ValidatedProfile, selection: object
) -> None:
    with pytest.raises(
        NipStackCoreUsageError, match=r"^Feature resolution requires a FeatureSelection\.$"
    ):
        resolve_features(nominal, selection)


def test_unadmitted_profile_is_rejected_and_selection_is_required(
    nominal: ValidatedProfile,
) -> None:
    for profile in (nominal.loaded, nominal.loaded.definition, "example.http"):
        with pytest.raises(
            NipStackCoreUsageError, match=r"^Feature resolution requires a ValidatedProfile\.$"
        ):
            resolve_features(profile, FeatureSelection.all())
    with pytest.raises(TypeError):
        resolve_features(nominal)


@pytest.mark.parametrize(
    ("factory", "wildcard"),
    [(FeatureSelection.modes, "*"), (FeatureSelection.features, "check.global.*")],
)
def test_filtered_selections_do_not_accept_implicit_all(
    factory: Callable[..., FeatureSelection], wildcard: str
) -> None:
    with pytest.raises(NipStackCoreUsageError):
        factory()
    with pytest.raises(NipStackCoreUsageError):
        factory(wildcard)


def test_empty_declaration_is_an_invariant_failure(nominal: ValidatedProfile) -> None:
    loaded = replace(nominal.loaded, definition=replace(nominal.loaded.definition, features={}))
    broken = replace(nominal, loaded=loaded)
    with pytest.raises(RuntimeError, match=r"^An admitted Profile has no declared Features\.$"):
        resolve_features(broken, FeatureSelection.all())


def test_missing_selected_component_is_an_invariant_failure(nominal: ValidatedProfile) -> None:
    broken = replace(
        nominal, features={key: item for key, item in nominal.features.items() if key != _VERSION}
    )
    with pytest.raises(RuntimeError, match=r"^A resolved Feature has no prepared component\.$"):
        resolve_features(broken, FeatureSelection.features(_VERSION))


def test_offline_resolution_preserves_snapshot_and_selection(
    nominal: ValidatedProfile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "profile.yaml").unlink()
    (tmp_path / "sample.template").unlink()
    selection = FeatureSelection.features(_BGP, _OSPF, _BGP)
    declared = nominal.loaded.definition.features
    prepared = nominal.features
    resources = nominal.loaded.resources

    def blocked(*args: object, **kwargs: object) -> None:
        pytest.fail("Feature resolution performed I/O, preparation or processing.")

    with monkeypatch.context() as patch:
        for component, name in (
            (builtins, "open"),
            (io, "open"),
            (os, "open"),
            (os, "stat"),
            (socket, "socket"),
            (socket, "getaddrinfo"),
            (loader, "load_profile"),
            (_admission, "prepare_feature"),
            (_feature_pipeline, "prepare_feature"),
            (_feature_pipeline, "prepare_parser"),
            (_feature_pipeline, "prepare_observation_schema"),
            (_feature_pipeline.PreparedFeature, "process"),
        ):
            patch.setattr(component, name, blocked)
        first = resolve_features(nominal, selection)
        second = resolve_features(nominal, FeatureSelection.all())
        repeated = resolve_features(nominal, selection)

    assert isinstance(first, tuple)
    with pytest.raises(TypeError):
        setitem(first, 0, "other")
    assert first == repeated == (_OSPF, _BGP)
    assert second == _DECLARED
    assert selection.values == (_BGP, _OSPF)
    assert nominal.loaded.definition.features is declared
    assert nominal.features is prepared
    assert nominal.loaded.resources is resources
    assert tuple(declared) == _DECLARED
    assert tuple(prepared) == (_VERSION, _STATUS, _BGP, _OSPF)
    for feature_id, feature in declared.items():
        assert feature.inputs == prepared[feature_id].action_ids == ("status", "inventory")
