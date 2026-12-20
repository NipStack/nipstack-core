"""Follow actual admitted plans through both simulated transport families."""

import builtins
import io
import os
import socket
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import pytest
from fakes.connector import ActionScript, FakeConnector, FakeSession, Scenario, Step

from nipstack_core import (
    ConnectionTarget,
    ErrorCode,
    ErrorStage,
    FeatureSelection,
    HTTPEndpoint,
    NoAuth,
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
from nipstack_core.connectors._contracts import Connector, Session, SessionState
from nipstack_core.connectors._failures import TransportError
from nipstack_core.connectors._text import AcquiredText
from nipstack_core.connectors._timeouts import (
    ConnectorTimeoutDefaults,
    TimeoutPolicyError,
    TransportLimits,
    resolve_action_timeout,
    resolve_session_options,
)
from nipstack_core.execution import _feature_pipeline
from nipstack_core.execution._composition import TransportComposition
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.parsers.native._adapter import NativeParserEngine
from nipstack_core.planning._planner import ExecutionPlan, build_execution_plan
from nipstack_core.profiles import (
    ActionDefinition,
    CLIActionDefinition,
    HTTPActionDefinition,
    loader,
)
from nipstack_core.profiles._admission import AdmissionIssue, ProfileRegistry
from nipstack_core.profiles.loader import LoadedProfile, LoadLimits, load_profile
from nipstack_core.profiles.registry import PreparedProfileSet

_FAMILIES = ("ssh", "http")
_SELECTED = FeatureSelection.features(
    "check.global.asecond",
    "config.global.shared",
    "check.global.shared",
    "check.global.zfirst",
)
_UNUSED = FeatureSelection.features("config.global.unused")
_LOAD_LIMITS = LoadLimits()
_TRANSPORT_LIMITS = TransportLimits(
    max_connect_timeout=5,
    max_operation_timeout=9,
    exceptional_cleanup_timeout=1,
    max_source_bytes=32,
)
_DEFAULTS = ConnectorTimeoutDefaults(connect_timeout=2, operation_timeout=6)


def _load(root: Path, family: Literal["ssh", "http"]) -> LoadedProfile:
    root.mkdir()
    if family == "ssh":
        engine = "native"
        selector = ", driver: simulated, session_setup: [setup_sentinel]"
        action = "type: cli, command: command_sentinel"
        context = ", context: {enter: [entry_sentinel], exit: [exit_sentinel]}"
        template = "@section\nItem\n  Name: {{ name | required }}\n@end"
    else:
        engine = "jmespath"
        selector = ", authentication: simulated"
        action = "type: http, request: {path: /request_sentinel}"
        context = ""
        template = "{name: identify.name || z_first.name || a_second.name}"
    features = {
        "check.global.shared": "identify",
        "check.global.zfirst": "z_first",
        "config.global.shared": "identify",
        "check.global.asecond": "a_second",
        "config.global.unused": "unused",
    }
    declarations = "".join(
        f"""  {feature_id}:
    inputs: [{action_id}]
    parser: {{engine: {engine}, template: status.template}}
    schema: status.json
"""
        for feature_id, action_id in features.items()
    )
    (root / "profile.yaml").write_text(
        f"""spec_version: 1
id: example.{family}
version: '1.0.0'
metadata: {{name: Synthetic, vendor: example, platform_id: example, access_variant: {family}}}
connection: {{connector: {family}, connect_timeout: 4, operation_timeout: 8{selector}}}
identification: {{action: identify, match: {{include: [does_not_match]}}}}
actions:
  z_first: {{{action}, artifact: {{kind: status}}}}
  unused: {{{action}, artifact: {{kind: status}}, operation_timeout: 10}}
  a_second: {{{action}, artifact: {{kind: status}}, operation_timeout: 4}}
  identify: {{{action}, artifact: {{kind: status}}{context}}}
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
    return load_profile(root, limits=_LOAD_LIMITS)


@pytest.fixture
def loaded(tmp_path: Path) -> tuple[LoadedProfile, LoadedProfile]:
    return _load(tmp_path / "ssh", "ssh"), _load(tmp_path / "http", "http")


def _fake(family: Literal["ssh", "http"]) -> FakeConnector:
    provider: SSHProvider | HTTPProvider
    if family == "ssh":
        provider = SSHProvider(
            provider_id="ssh_test",
            drivers={
                "simulated": SSHDriver(
                    auth_kinds={"username_password"},
                    operations={"session_setup", "context_enter", "context_exit"},
                    source_text=True,
                ),
            },
        )
        identify = ActionScript(
            source="not matched",
            enter=(Step(),),
            exit=(Step(),),
            baseline="restored_by_exit",
        )
    else:
        provider = HTTPProvider(
            provider_id="http_test",
            strategies={
                "simulated": HTTPStrategy(
                    auth_kind="no_auth",
                    request_forms={"get": set()},
                    source_text=True,
                ),
            },
        )
        identify = ActionScript(
            source="not matched", http_connect=Step(seconds=1), baseline="preserved"
        )
    return FakeConnector(
        provider=provider,
        timeouts=_DEFAULTS,
        scenario=Scenario(
            connect=Step() if family == "ssh" else None,
            setup=(Step(),) if family == "ssh" else (),
            actions={
                "identify": identify,
                "z_first": ActionScript(source=f"{family} first", baseline="preserved"),
                "a_second": ActionScript(source=f"{family} second", baseline="preserved"),
            },
        ),
    )


def _compose(
    loaded: Sequence[LoadedProfile], connectors: Sequence[Connector]
) -> TransportComposition:
    return TransportComposition(
        implementations=connectors,
        prepared=PreparedProfileSet(candidates=tuple(loaded)),
        parser_registry=ParserRegistry(
            engines={"native": NativeParserEngine(), "jmespath": JMESPathParserEngine()},
        ),
        load_limits=_LOAD_LIMITS,
        transport_limits=_TRANSPORT_LIMITS,
    )


def _target(family: Literal["ssh", "http"]) -> ConnectionTarget:
    if family == "ssh":
        return ConnectionTarget(
            endpoint=SSHEndpoint(host="host-sentinel.invalid", known_hosts_file="/unused/trust"),
            authentication=UsernamePasswordAuth(
                username="user_sentinel", password=SecretValue("secret_sentinel")
            ),
            connect_timeout=3,
            operation_timeout=7,
        )
    return ConnectionTarget(
        endpoint=HTTPEndpoint(host="host-sentinel.invalid", ca_file="/unused/ca"),
        authentication=NoAuth(),
        connect_timeout=3,
        operation_timeout=7,
    )


def _forbidden(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("Unexpected I/O, replanning or processing")


@pytest.mark.parametrize("family", _FAMILIES)
def test_real_plans_use_exact_admitted_transport_and_actions_without_processing(
    loaded: tuple[LoadedProfile, LoadedProfile],
    family: Literal["ssh", "http"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ssh, http = _fake("ssh"), _fake("http")
    composition = _compose(loaded, (ssh, http))
    assert not composition.profiles.issues
    assert composition.connectors.capabilities.ssh is ssh.provider
    assert composition.connectors.capabilities.http is http.provider
    profile_id = f"example.{family}"
    plan = build_execution_plan(composition.profiles, profile_id=profile_id, selection=_SELECTED)
    assert (
        isinstance(plan, ExecutionPlan)
        and plan.profile is composition.profiles.profiles[profile_id]
    )
    definition = plan.profile.loaded.definition
    assert tuple(definition.actions) == ("z_first", "unused", "a_second", "identify")
    assert plan.action_ids == ("identify", "z_first", "a_second")
    assert plan.fingerprint_action_id == "identify"
    ordered_inputs = tuple(plan.feature_inputs.items())
    assert ordered_inputs == (
        ("check.global.shared", ("identify",)),
        ("check.global.zfirst", ("z_first",)),
        ("config.global.shared", ("identify",)),
        ("check.global.asecond", ("a_second",)),
    )
    first, second = definition.actions["z_first"], definition.actions["a_second"]
    if isinstance(first, CLIActionDefinition) and isinstance(second, CLIActionDefinition):
        assert first.command == second.command
    else:
        assert isinstance(first, HTTPActionDefinition) and isinstance(second, HTTPActionDefinition)
        assert first.request == second.request

    attempted: list[ActionDefinition] = []
    execute = FakeSession.execute

    def observe(self: FakeSession, action: ActionDefinition, /, *, timeout: float) -> AcquiredText:
        attempted.append(action)
        return execute(self, action, timeout=timeout)

    target = _target(family)
    prepared_objects = tuple(plan.profile.features.values())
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
            (ProfileRegistry, "lookup"),
            (_feature_pipeline, "prepare_feature"),
            (_feature_pipeline.PreparedFeature, "process"),
        ):
            block.setattr(owner, name, _forbidden)
        block.setattr(FakeSession, "execute", observe)
        transport = composition.resolve_transport(plan.profile, target=target)
        connector: Connector = transport.connector
        options = resolve_session_options(
            target=target,
            connection=definition.connection,
            defaults=transport.defaults,
            limits=composition.transport_limits,
        )
        actions = tuple(definition.actions[action_id] for action_id in plan.action_ids)
        timeouts = tuple(
            resolve_action_timeout(
                action,
                target=target,
                connection=definition.connection,
                defaults=transport.defaults,
                limits=composition.transport_limits,
            )
            for action in actions
        )
        session: Session = connector.open(
            target=target, selector=transport.selector, options=options
        )
        initial_state = session.state
        assert initial_state is SessionState.OPEN
        try:
            session.setup(definition.connection.session_setup)
            sources = tuple(
                session.execute(action, timeout=timeout).source
                for action, timeout in zip(actions, timeouts, strict=True)
            )
        finally:
            session.close()

    fake, other = (ssh, http) if family == "ssh" else (http, ssh)
    assert connector is fake and not other.journal
    assert sources == ("not matched", f"{family} first", f"{family} second")
    assert len(attempted) == 3 and all(
        seen is action for seen, action in zip(attempted, actions, strict=True)
    )
    assert tuple(plan.feature_inputs.items()) == ordered_inputs
    assert all(
        before is after
        for before, after in zip(prepared_objects, plan.profile.features.values(), strict=True)
    )
    assert (
        options.connect_timeout,
        options.session_operation_timeout,
        options.exceptional_cleanup_timeout,
    ) == (3, 7, 1)
    assert fake.journal[0].options is options
    assert isinstance(session, FakeSession) and session.state is SessionState.CLOSED
    assert tuple(
        (event.action_id, event.budget) for event in session.journal if event.operation == "execute"
    ) == (("identify", 7), ("z_first", 7), ("a_second", 4))
    assert (
        tuple(event.action_id for event in session.journal if event.operation == "main")
        == plan.action_ids
    )
    assert "sentinel" not in repr((fake, fake.journal, session, session.journal))


def test_invalid_snapshot_target_or_action_budget_cannot_reach_open(
    loaded: tuple[LoadedProfile, LoadedProfile],
) -> None:
    ssh, http = _fake("ssh"), _fake("http")
    composition = _compose(loaded, (ssh, http))
    foreign = _compose(loaded, (_fake("ssh"), _fake("http")))
    profile_id = "example.ssh"
    plan = build_execution_plan(composition.profiles, profile_id=profile_id, selection=_UNUSED)
    assert isinstance(plan, ExecutionPlan) and "unused" in plan.action_ids
    foreign_profile = foreign.profiles.profiles[profile_id]
    assert (
        foreign_profile.binding == plan.profile.binding
        and foreign_profile.loaded is plan.profile.loaded
    )
    target = _target("ssh")
    with pytest.raises(RuntimeError, match="does not belong"):
        composition.resolve_transport(foreign_profile, target=target)
    with pytest.raises(TransportError) as failure:
        composition.resolve_transport(plan.profile, target=_target("http"))
    assert (failure.value.code, failure.value.stage) == (
        ErrorCode.TARGET_INVALID,
        ErrorStage.CONNECTION,
    )
    assert not failure.value.secondary_cleanup_failed
    transport = composition.resolve_transport(plan.profile, target=target)
    definition = plan.profile.loaded.definition
    with pytest.raises(TimeoutPolicyError) as rejected:
        options = resolve_session_options(
            target=target,
            connection=definition.connection,
            defaults=transport.defaults,
            limits=composition.transport_limits,
        )
        next_action = definition.actions["unused"]
        resolve_action_timeout(
            next_action,
            target=target,
            connection=definition.connection,
            defaults=transport.defaults,
            limits=composition.transport_limits,
        )
        transport.connector.open(target=target, selector=transport.selector, options=options)
    assert (rejected.value.source, rejected.value.kind) == ("ACTION", "OPERATION")
    assert not ssh.journal and not http.journal


def test_instantiated_production_composition_without_fakes_still_cannot_plan(
    loaded: tuple[LoadedProfile, LoadedProfile],
) -> None:
    composition = _compose(loaded, ())
    for candidate in loaded:
        profile_id = candidate.definition.profile_id
        lookup = composition.profiles.lookup(profile_id)
        assert lookup.status == "UNAVAILABLE" and lookup.profile is None
        (issue,) = lookup.issues
        assert isinstance(issue, AdmissionIssue) and issue.code == "CONNECTOR_UNAVAILABLE"
        assert (
            build_execution_plan(composition.profiles, profile_id=profile_id, selection=_SELECTED)
            is lookup
        )
