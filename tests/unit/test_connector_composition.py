"""Qualify exact registration, admission and Target preflight without transport."""

import socket
from collections.abc import Sequence
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import Literal

import pytest

from nipstack_core import (
    BearerTokenAuth,
    ConnectionTarget,
    ErrorCode,
    ErrorStage,
    FeatureSelection,
    HTTPEndpoint,
    NipStackCoreUsageError,
    NoAuth,
    SecretValue,
    SSHEndpoint,
    SSHKeyAuth,
    UsernamePasswordAuth,
)
from nipstack_core.connectors._capabilities import (
    HTTPProvider,
    HTTPStrategy,
    SSHDriver,
    SSHProvider,
)
from nipstack_core.connectors._contracts import Connector, Session
from nipstack_core.connectors._failures import TransportError
from nipstack_core.connectors._registry import ConnectorRegistry
from nipstack_core.connectors._timeouts import (
    ConnectorTimeoutDefaults,
    SessionOptions,
    TransportLimits,
)
from nipstack_core.execution import _feature_pipeline
from nipstack_core.execution._composition import TransportComposition
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.parsers.native._adapter import NativeParserEngine
from nipstack_core.planning._planner import ExecutionPlan, build_execution_plan
from nipstack_core.profiles import _admission
from nipstack_core.profiles._admission import AdmissionIssue, ProfileRegistry
from nipstack_core.profiles.loader import LoadedProfile, LoadLimits, load_profile
from nipstack_core.profiles.registry import PreparedProfileSet

_DEFAULTS = ConnectorTimeoutDefaults(connect_timeout=2, operation_timeout=4)
_LIMITS = TransportLimits(
    max_connect_timeout=5,
    max_operation_timeout=8,
    exceptional_cleanup_timeout=1,
    max_source_bytes=32,
)


def _forbidden(*args: object, **kwargs: object) -> None:
    raise AssertionError("Unexpected side effect")


class _RegistrationProbe:
    def __init__(self, provider: SSHProvider | HTTPProvider) -> None:
        self.descriptor = provider
        self.defaults = _DEFAULTS
        self.provider_reads = 0
        self.default_reads = 0

    @property
    def provider(self) -> SSHProvider | HTTPProvider:
        self.provider_reads += 1
        return self.descriptor

    @property
    def timeouts(self) -> ConnectorTimeoutDefaults:
        self.default_reads += 1
        return self.defaults

    def open(self, *, target: ConnectionTarget, selector: str, options: SessionOptions) -> Session:
        raise AssertionError("Offline preflight must not open a Session")

    def __repr__(self) -> str:
        return "sentinel_private_registration"


@pytest.fixture
def ssh() -> _RegistrationProbe:
    return _RegistrationProbe(
        SSHProvider(
            provider_id="sentinel_ssh",
            default_driver="password",
            drivers={
                "key": SSHDriver(auth_kinds={"ssh_key"}, operations=set(), source_text=True),
                "password": SSHDriver(
                    auth_kinds={"username_password"}, operations=set(), source_text=True
                ),
            },
        )
    )


@pytest.fixture
def http() -> _RegistrationProbe:
    return _RegistrationProbe(
        HTTPProvider(
            provider_id="sentinel_http",
            default_strategy="anonymous",
            strategies={
                "bearer": HTTPStrategy(
                    auth_kind="bearer_token", request_forms={"get": set()}, source_text=True
                ),
                "anonymous": HTTPStrategy(
                    auth_kind="no_auth", request_forms={"get": set()}, source_text=True
                ),
                "userpass": HTTPStrategy(
                    auth_kind="username_password", request_forms={"get": set()}, source_text=True
                ),
            },
        )
    )


def _load(root: Path, family: Literal["ssh", "http"], *, anonymous: bool = False) -> LoadedProfile:
    root.mkdir()
    if family == "ssh":
        engine = "native"
        selector = ", driver: key"
        action = "type: cli, command: synthetic command"
        expression = "@section\nItem\n  Name: {{ name | required }}\n@end"
    else:
        engine = "jmespath"
        selector = "" if anonymous else ", authentication: bearer"
        action = "type: http, request: {path: /synthetic}"
        expression = "{name: read.name}"
    suffix = "anonymous" if anonymous else family
    (root / "profile.yaml").write_text(
        f"""spec_version: 1
id: example.{suffix}
version: '1.0.0'
metadata: {{name: Synthetic, vendor: example, platform_id: example, access_variant: {family}}}
connection: {{connector: {family}{selector}}}
actions:
  read: {{{action}, artifact: {{kind: status}}}}
features:
  check.global.status:
    inputs: [read]
    parser: {{engine: {engine}, template: status.template}}
    schema: status.json
""",
        encoding="utf-8",
    )
    (root / "status.template").write_text(
        f"<template>\n{expression}\n</template>\n", encoding="utf-8"
    )
    (root / "status.json").write_bytes(
        b'{"type":"object","additionalProperties":false,"properties":{"name":{"type":"string"}}}'
    )
    return load_profile(root)


def _compose(implementations: Sequence[Connector], *loaded: LoadedProfile) -> TransportComposition:
    return TransportComposition(
        implementations=implementations,
        prepared=PreparedProfileSet(candidates=loaded),
        parser_registry=ParserRegistry(
            engines={"jmespath": JMESPathParserEngine(), "native": NativeParserEngine()}
        ),
        load_limits=LoadLimits(),
        transport_limits=_LIMITS,
    )


def _target(kind: str) -> ConnectionTarget:
    if kind == "ssh-key":
        return ConnectionTarget(
            endpoint=SSHEndpoint(host="private.example.invalid"),
            authentication=SSHKeyAuth(
                username="synthetic", key_file="/unused/key", passphrase=SecretValue("sentinel")
            ),
        )
    if kind == "ssh-password":
        return ConnectionTarget(
            endpoint=SSHEndpoint(host="private.example.invalid"),
            authentication=UsernamePasswordAuth(
                username="synthetic", password=SecretValue("sentinel")
            ),
        )
    if kind == "https-bearer":
        return ConnectionTarget(
            endpoint=HTTPEndpoint(host="private.example.invalid", ca_file="/unused/ca"),
            authentication=BearerTokenAuth(token=SecretValue("sentinel")),
        )
    return ConnectionTarget(
        endpoint=HTTPEndpoint(host="private.example.invalid", scheme="http"),
        authentication=NoAuth(),
    )


@pytest.mark.parametrize("families", [(), ("ssh",), ("http",), ("ssh", "http")])
def test_registry_captures_exact_values_once(
    ssh: _RegistrationProbe, http: _RegistrationProbe, families: tuple[str, ...]
) -> None:
    probes = {"ssh": ssh, "http": http}
    supplied = [probes[family] for family in families]
    registry = ConnectorRegistry(supplied)
    supplied.clear()
    for family, probe, provider, selector in (
        ("ssh", ssh, registry.capabilities.ssh, "key"),
        ("http", http, registry.capabilities.http, "bearer"),
    ):
        if family not in families:
            assert provider is None and probe.provider_reads == probe.default_reads == 0
            continue
        assert provider is probe.descriptor
        resolved = registry.resolve(
            family=family, provider_id=provider.provider_id, selector=selector
        )
        assert resolved.connector is probe
        assert resolved.defaults is probe.defaults
        assert resolved.selector == selector
        assert probe.provider_reads == probe.default_reads == 1
        assert "sentinel" not in repr((registry, resolved))
    with pytest.raises(FrozenInstanceError):
        registry.capabilities = None


def test_reject_global_bad_configuration_even_without_profiles(ssh: _RegistrationProbe) -> None:
    with pytest.raises(NipStackCoreUsageError, match="one Connector per transport family"):
        _compose([ssh, ssh])
    for bad in ("sentinel", [object()]):
        with pytest.raises(NipStackCoreUsageError, match="Connector"):
            _compose(bad)
    bad_probe = _RegistrationProbe(ssh.descriptor)
    bad_probe.defaults = object.__new__(ConnectorTimeoutDefaults)
    with pytest.raises(NipStackCoreUsageError, match="transport timeout"):
        _compose([bad_probe])
    bad_probe.descriptor = "sentinel"
    with pytest.raises(NipStackCoreUsageError, match="requires a provider"):
        _compose([bad_probe])
    bad_probe.descriptor = object.__new__(SSHProvider)
    bad_probe.defaults = _DEFAULTS
    with pytest.raises(NipStackCoreUsageError, match="capability configuration") as error:
        _compose([bad_probe])
    assert "sentinel" not in str(error.value)
    with pytest.raises(NipStackCoreUsageError, match="transport timeout"):
        TransportComposition(
            implementations=(),
            prepared=PreparedProfileSet(candidates=()),
            parser_registry=ParserRegistry(engines={}),
            load_limits=LoadLimits(),
            transport_limits=object.__new__(TransportLimits),
        )


def test_binding_resolution_never_substitutes_or_uses_default(ssh: _RegistrationProbe) -> None:
    registry = ConnectorRegistry([ssh])
    for family, provider, selector in (
        ("http", "sentinel_ssh", "key"),
        ("ssh", "other_provider", "key"),
        ("ssh", "sentinel_ssh", "unknown"),
        ("ssh", "sentinel_ssh", "KEY"),
    ):
        with pytest.raises(RuntimeError, match="admitted Connector") as error:
            registry.resolve(family=family, provider_id=provider, selector=selector)
        assert "sentinel" not in str(error.value)


def test_empty_composition_preserves_both_unavailable_lookups(tmp_path: Path) -> None:
    composition = _compose((), _load(tmp_path / "ssh", "ssh"), _load(tmp_path / "http", "http"))
    assert not composition.profiles.profiles
    for profile_id in ("example.ssh", "example.http"):
        lookup = composition.profiles.lookup(profile_id)
        assert lookup.status == "UNAVAILABLE" and lookup.profile is None
        (issue,) = lookup.issues
        assert isinstance(issue, AdmissionIssue) and issue.code == "CONNECTOR_UNAVAILABLE"
        assert (
            build_execution_plan(
                composition.profiles, profile_id=profile_id, selection=FeatureSelection.all()
            )
            is lookup
        )


def test_only_exact_admitted_snapshot_resolves_with_no_rediscovery_or_io(
    tmp_path: Path, ssh: _RegistrationProbe, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = _load(tmp_path / "ssh", "ssh")
    first = _compose([ssh], loaded)
    replacement = _RegistrationProbe(ssh.descriptor)
    second = _compose([replacement], loaded)
    plan = build_execution_plan(
        first.profiles, profile_id="example.ssh", selection=FeatureSelection.all()
    )
    assert isinstance(plan, ExecutionPlan)
    target = _target("ssh-key")
    foreign = second.profiles.profiles["example.ssh"]
    assert foreign.binding == plan.profile.binding and foreign.loaded is plan.profile.loaded
    for owner, attribute in (
        (ProfileRegistry, "lookup"),
        (Path, "open"),
        (socket, "getaddrinfo"),
        (socket, "socket"),
        (SecretValue, "reveal"),
        (_admission, "prepare_feature"),
        (_feature_pipeline, "prepare_feature"),
        (type(plan.profile.features["check.global.status"]), "process"),
    ):
        monkeypatch.setattr(owner, attribute, _forbidden)
    ssh.descriptor = SSHProvider(provider_id="other", drivers={})
    ssh.defaults = replace(_DEFAULTS, connect_timeout=3)
    resolved = first.resolve_transport(plan.profile, target=target)
    assert resolved.selector == "key" and resolved.connector is ssh
    assert resolved.defaults is _DEFAULTS
    assert ssh.provider_reads == ssh.default_reads == 1
    assert plan.profile.loaded is loaded and plan.action_ids == ("read",)
    with pytest.raises(RuntimeError, match="does not belong"):
        first.resolve_transport(foreign, target=target)
    with pytest.raises(RuntimeError, match="does not belong"):
        second.resolve_transport(plan.profile, target=target)
    with pytest.raises(FrozenInstanceError):
        first.profiles = second.profiles
    with pytest.raises(TypeError):
        replace(first, profiles=second.profiles)


def test_contradictory_binding_does_not_select_another_existing_variant(
    tmp_path: Path, ssh: _RegistrationProbe, monkeypatch: pytest.MonkeyPatch
) -> None:
    composition = _compose([ssh], _load(tmp_path / "ssh", "ssh"))
    profile = composition.profiles.profiles["example.ssh"]
    original = profile.binding
    for corrupt in (replace(original, selector="password"), replace(original, family="http")):
        monkeypatch.setattr(profile.__class__, "binding", property(lambda _, value=corrupt: value))
        with pytest.raises(RuntimeError, match="contradicts"):
            composition.resolve_transport(profile, target=_target("ssh-key"))


def test_preflight_matches_exact_variant_and_never_uses_secrets(
    tmp_path: Path,
    ssh: _RegistrationProbe,
    http: _RegistrationProbe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = (
        _load(tmp_path / "ssh", "ssh"),
        _load(tmp_path / "http", "http"),
        _load(tmp_path / "anon", "http", anonymous=True),
    )
    composition = _compose([ssh, http], *loaded)
    targets = {kind: _target(kind) for kind in ("ssh-key", "ssh-password", "https-bearer", "http")}
    monkeypatch.setattr(SecretValue, "reveal", _forbidden)
    for profile_id, selector, kind in (
        ("example.ssh", "key", "ssh-key"),
        ("example.http", "bearer", "https-bearer"),
        ("example.anonymous", "anonymous", "http"),
    ):
        profile = composition.profiles.profiles[profile_id]
        assert composition.resolve_transport(profile, target=targets[kind]).selector == selector
        for other in targets.keys() - {kind}:
            with pytest.raises(TransportError) as error:
                composition.resolve_transport(profile, target=targets[other])
            failure = error.value
            assert (failure.code, failure.stage, failure.secondary_cleanup_failed) == (
                ErrorCode.TARGET_INVALID,
                ErrorStage.CONNECTION,
                False,
            )
            assert "private" not in str(failure)
        with pytest.raises(NipStackCoreUsageError, match="ConnectionTarget"):
            composition.resolve_transport(profile, target=object())
    with pytest.raises(NipStackCoreUsageError, match="only NoAuth"):
        replace(targets["https-bearer"], endpoint=targets["http"].endpoint)
    ssh_password = composition.connectors.resolve(
        family="ssh", provider_id="sentinel_ssh", selector="password"
    )
    ssh_password.require_target(targets["ssh-password"])
    https_password = composition.connectors.resolve(
        family="http", provider_id="sentinel_http", selector="userpass"
    )
    https_password.require_target(
        replace(targets["ssh-password"], endpoint=targets["https-bearer"].endpoint)
    )
