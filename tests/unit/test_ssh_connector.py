"""Deterministic SSH contract evidence at the native driver boundary."""

import re
import socket
from collections import deque
from dataclasses import dataclass, field
from logging import getLogger
from pathlib import Path

import pytest
from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException, ReadTimeout
from paramiko import SSHClient

from nipstack_core import (
    CollectionRequest,
    CollectionStatus,
    ConnectionTarget,
    DiagnosticCode,
    ErrorCode,
    ErrorStage,
    EventKind,
    FeatureSelection,
    FeatureStatus,
    HTTPEndpoint,
    NipStackCoreUsageError,
    NoAuth,
    RawArtifactPolicy,
    RetryHint,
    SecretValue,
    SSHEndpoint,
    UsernamePasswordAuth,
)
from nipstack_core.connectors._contracts import SessionState
from nipstack_core.connectors._failures import TransportError
from nipstack_core.connectors._timeouts import (
    ConnectorTimeoutDefaults,
    SessionOptions,
    TransportLimits,
)
from nipstack_core.connectors.ssh import _connector
from nipstack_core.connectors.ssh._connector import SSHConnector
from nipstack_core.execution._acquisition import RuntimeLimits
from nipstack_core.execution._composition import TransportComposition
from nipstack_core.execution._runtime import Runtime
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.native import _adapter
from nipstack_core.profiles.actions import (
    ArtifactDefinition,
    CLIActionDefinition,
    CLIContextDefinition,
)
from nipstack_core.profiles.loader import LoadLimits, load_profile
from nipstack_core.profiles.registry import PreparedProfileSet

DEFAULTS = ConnectorTimeoutDefaults(connect_timeout=10, operation_timeout=20)
OPTIONS = SessionOptions(
    connect_timeout=10,
    session_operation_timeout=20,
    exceptional_cleanup_timeout=3,
    max_source_bytes=8,
)
TARGET = ConnectionTarget(
    endpoint=SSHEndpoint(host="test.invalid", known_hosts_file="/synthetic/known_hosts"),
    authentication=UsernamePasswordAuth(username="test", password=SecretValue("synthetic")),
)
DIAGNOSTIC = "       ^\n% Invalid input detected at '^' marker."


@dataclass
class Driver:
    now: float = 100
    responses: deque = field(default_factory=deque)
    failure: dict = field(default_factory=dict)
    delays: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)
    prompt: str = "fixture#"
    prompts: dict = field(default_factory=dict)

    def clock(self) -> float:
        return self.now

    def record(self, name: str, *args: object) -> None:
        self.calls.append((name, *args))
        self.now += self.delays.get(name, 0)
        failure = self.failure.get(name)
        if failure is not None:
            raise failure

    def connect(self, timeout: float) -> None:
        self.record("connect", timeout)

    def prepare(self) -> None:
        self.record("prepare")

    def find_prompt(self, *, pattern: str) -> str:
        self.record("prompt")
        assert re.fullmatch(pattern, self.prompt) is not None
        return self.prompt

    def send_command(self, command_string: str, *, expect_string, read_timeout, **parsers):
        assert parsers == {"use_textfsm": False, "use_ttp": False, "use_genie": False}
        assert re.fullmatch(expect_string, "\nfixture#")
        assert not re.search(expect_string, "fixture#")  # Not the lone echoed command.
        assert not re.search(expect_string, "\nfixture#\nordinary data")
        self.record(command_string, read_timeout)
        self.prompt = self.prompts.get(command_string, self.prompt)
        return self.responses.popleft()

    def finish(self, *, synchronized: bool) -> None:
        self.record("close", synchronized)


@pytest.fixture
def transport(monkeypatch) -> tuple[SSHConnector, Driver]:
    driver = Driver()

    def factory(**kwargs):
        assert kwargs["endpoint"] is TARGET.endpoint
        assert kwargs["authentication"] is TARGET.authentication
        assert kwargs["device_type"] == "cisco_nxos"
        assert kwargs["remaining"]() == OPTIONS.connect_timeout
        assert kwargs["blocking_timeout"] == OPTIONS.connect_timeout
        driver.record("construct")
        return driver

    monkeypatch.setattr(_connector, "_new_backend", factory)
    return SSHConnector(timeouts=DEFAULTS, _clock=driver.clock), driver


def action(enter=(), exit=()) -> CLIActionDefinition:
    context = CLIContextDefinition(enter=enter, exit=exit) if enter or exit else None
    return CLIActionDefinition(
        action_id="observation",
        command="observe",
        artifact=ArtifactDefinition(kind="test"),
        context=context,
    )


def open_session(connector: SSHConnector):
    return connector.open(target=TARGET, selector="cisco_nxos", options=OPTIONS)


def test_local_selection_and_lifecycle(transport) -> None:
    connector, driver = transport
    assert connector.provider.default_driver is None and tuple(connector.provider.drivers) == (
        "cisco_nxos",
    )
    with pytest.raises(NipStackCoreUsageError):
        connector.open(target=TARGET, selector="unqualified", options=OPTIONS)
    with pytest.raises(TransportError) as rejected:
        connector.open(
            target=ConnectionTarget(
                endpoint=HTTPEndpoint(host="test.invalid"), authentication=NoAuth()
            ),
            selector="cisco_nxos",
            options=OPTIONS,
        )
    assert rejected.value.code is ErrorCode.TARGET_INVALID
    assert driver.calls == []
    first = open_session(connector)
    assert first.state is SessionState.OPEN
    with pytest.raises(RuntimeError):
        first.execute(action(), timeout=2)
    initial = list(driver.calls)
    first.setup(())
    with pytest.raises(RuntimeError):
        first.setup(("setup",))
    assert driver.calls == initial
    first.close()
    first.close()
    assert driver.calls == [*initial, ("close", True)] and first.state is SessionState.CLOSED


@pytest.mark.parametrize(
    ("step", "fault", "code"),
    [
        ("connect", NetmikoAuthenticationException("sentinel"), ErrorCode.AUTHENTICATION_ERROR),
        ("connect", NetmikoTimeoutException("sentinel"), ErrorCode.CONNECTION_ERROR),
        ("prepare", ReadTimeout("sentinel"), ErrorCode.CONNECTION_TIMEOUT),
        ("prompt", ValueError("sentinel"), ErrorCode.CONNECTION_ERROR),
    ],
)
def test_partial_open_releases_once_with_sanitized_failure(transport, step, fault, code) -> None:
    connector, driver = transport
    driver.failure[step] = fault
    driver.failure["close"] = OSError("secondary sentinel")
    with pytest.raises(TransportError) as caught:
        open_session(connector)
    failure = caught.value
    assert (failure.code, failure.stage, failure.secondary_cleanup_failed) == (
        code,
        ErrorStage.CONNECTION,
        True,
    )
    assert failure.__context__ is None and failure.__cause__ is None
    assert "sentinel" not in str(failure)
    assert driver.calls[-1] == ("close", False)
    assert [name for name, *_ in driver.calls].count("close") == 1


@pytest.mark.parametrize(
    ("stage", "step", "delay"),
    [
        ("open", "connect", 10),
        ("setup", "init", 20),
        ("action", "observe", 4),
        ("action", "observe", 5),
        ("close", "close", 20),
    ],
)
def test_success_at_the_deadline_is_rejected_and_not_repeated(
    transport, stage, step, delay
) -> None:
    connector, driver = transport
    driver.delays[step] = delay
    driver.responses.extend([""] * 3)
    with pytest.raises(TransportError) as caught:
        session = open_session(connector)
        session.setup(("init", "not run") if stage == "setup" else ())
        if stage == "action":
            session.execute(action(exit=("not run",)), timeout=4)
        session.close()
    assert (
        caught.value.code
        is {
            "open": ErrorCode.CONNECTION_TIMEOUT,
            "setup": ErrorCode.OPERATION_TIMEOUT,
            "action": ErrorCode.OPERATION_TIMEOUT,
            "close": ErrorCode.CLEANUP_ERROR,
        }[stage]
    )
    assert not any(name == "not run" for name, *_ in driver.calls)
    if stage == "open":
        assert driver.calls[-1] == ("close", False)
        assert not any(name == "prepare" for name, *_ in driver.calls)
    else:
        assert session.state is (SessionState.CLOSED if stage == "close" else SessionState.TAINTED)
        driver.delays.clear()
        session.close()
        assert [name for name, *_ in driver.calls].count("close") == 1


@pytest.mark.parametrize(
    ("enter", "exit"),
    [(("one", "two"), ("end one", "end two")), (("one",), ()), ((), ("end one",))],
)
def test_context_steps_share_a_normal_budget(transport, enter, exit) -> None:
    connector, driver = transport
    steps = (*enter, "observe", *exit)
    driver.delays.update(dict.fromkeys(steps, 1))
    driver.responses.extend("null" if name == "observe" else "" for name in steps)
    session = open_session(connector)
    session.setup(())
    assert session.execute(action(enter, exit), timeout=8).source == "null"
    assert [(name, value) for name, *args in driver.calls if name in steps for value in args] == [
        (name, 8 - index) for index, name in enumerate(steps)
    ]
    assert session.state is SessionState.READY
    session.close()


@pytest.mark.parametrize(
    ("where", "end_failure", "expected", "state", "secondary"),
    [
        ("enter", None, ["one", "two", "restore"], SessionState.READY, False),
        ("main", None, ["one", "two", "observe", "restore"], SessionState.READY, False),
        ("main", DIAGNOSTIC, ["one", "two", "observe", "restore"], SessionState.TAINTED, True),
        (
            "normal-exit",
            DIAGNOSTIC,
            ["one", "two", "observe", "restore"],
            SessionState.TAINTED,
            False,
        ),
        ("uncertain", None, ["one", "two", "observe"], SessionState.TAINTED, False),
    ],
)
def test_context_failure_keeps_cause_and_never_repeats_exit(
    transport, where, end_failure, expected, state, secondary
) -> None:
    connector, driver = transport
    driver.responses.extend(
        ["", DIAGNOSTIC, ""]
        if where == "enter"
        else ["", "", DIAGNOSTIC if where == "main" else "", end_failure or ""]
    )
    driver.delays["one"] = 1
    driver.prompts = {"one": "fixture(config)#", "restore": "fixture#"}
    if where == "uncertain":
        driver.failure["observe"] = ReadTimeout("sentinel")
    session = open_session(connector)
    session.setup(())
    with pytest.raises(TransportError) as caught:
        session.execute(action(("one", "two"), ("restore",)), timeout=9)
    assert caught.value.code is {
        "normal-exit": ErrorCode.CLEANUP_ERROR,
        "uncertain": ErrorCode.OPERATION_TIMEOUT,
    }.get(where, ErrorCode.COMMAND_ERROR)
    assert caught.value.secondary_cleanup_failed is secondary
    assert session.state is state
    commands = [(name, val) for name, *args in driver.calls if name in expected for val in args]
    assert [name for name, _ in commands] == expected
    if where in {"enter", "main"}:
        assert commands[-1] == ("restore", 3)
    session.close()
    assert driver.calls[-1] == ("close", state is SessionState.READY)


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("", None),
        ("é\nabc ", None),
        ("éééé", None),
        ("ééééx", ErrorCode.RESOURCE_LIMIT_EXCEEDED),
        ("invalid\n" + "\ud800", ErrorCode.COMMAND_ERROR),
        ("x failed", None),
        ("'% Incomplete command'", ErrorCode.RESOURCE_LIMIT_EXCEEDED),
    ],
)
def test_backend_text_is_preserved_and_validated_after_reception(transport, source, code) -> None:
    connector, driver = transport
    session = open_session(connector)
    session.setup(())
    driver.responses.append(source)
    if code is None:
        assert session.execute(action(), timeout=2).source is source
    else:
        with pytest.raises(TransportError) as caught:
            session.execute(action(), timeout=2)
        assert caught.value.code is code and caught.value.stage is ErrorStage.ACTION
        if code is ErrorCode.RESOURCE_LIMIT_EXCEEDED:
            assert caught.value.retry_hint is RetryHint.NEVER
    assert session.state is SessionState.READY
    session.close()


@pytest.mark.parametrize(
    "case", ["no path", "missing", "empty", "malformed", "ignored", "unreadable"]
)
def test_invalid_trust_fails_before_start(tmp_path: Path, monkeypatch, case) -> None:
    def offline(*args, **kwargs):
        pytest.fail("Trust preflight must not resolve or contact the target.")

    def unreadable(_client, _path):
        raise PermissionError("Synthetic trust file is unreadable.")

    monkeypatch.setattr(socket, "getaddrinfo", offline)
    path = tmp_path / "known"
    if case == "unreadable":
        path.touch()
        monkeypatch.setattr(SSHClient, "load_host_keys", unreadable)
    elif case in {"empty", "malformed", "ignored"}:
        path.write_bytes(
            {"empty": b"", "malformed": b"\xff", "ignored": b"# no loaded keys\n"}[case]
        )
    target = ConnectionTarget(
        endpoint=SSHEndpoint(
            host="test.invalid", known_hosts_file=None if case == "no path" else str(path)
        ),
        authentication=TARGET.authentication,
    )
    with pytest.raises(TransportError) as caught:
        SSHConnector(timeouts=DEFAULTS).open(target=target, selector="cisco_nxos", options=OPTIONS)
    assert caught.value.code is ErrorCode.TARGET_INVALID and caught.value.__context__ is None


def test_partial_constructor_releases_owned_filter_without_network(monkeypatch) -> None:
    logger = getLogger("netmiko")
    original = logger.addFilter
    previous_filters = tuple(logger.filters)
    injected = MemoryError()

    def fail_registered(filter):
        original(filter)
        raise injected

    def unexpected(*args):
        pytest.fail("No network effect is allowed in the driver constructor.")

    monkeypatch.setattr(logger, "addFilter", fail_registered)
    monkeypatch.setattr(_connector.NetmikoNXOS, "establish_connection", unexpected)
    target = ConnectionTarget(
        endpoint=SSHEndpoint(host="test.invalid", verify_host_key=False),
        authentication=TARGET.authentication,
    )
    with pytest.raises(MemoryError) as caught:
        SSHConnector(timeouts=DEFAULTS).open(target=target, selector="cisco_nxos", options=OPTIONS)
    assert caught.value is injected and tuple(logger.filters) == previous_filters


@pytest.mark.parametrize("baseline", ["fixture#", "fixture(config)#"])
def test_rejected_context_without_necessary_or_possible_exit(transport, baseline) -> None:
    connector, driver = transport
    session = open_session(connector)
    session.setup(())
    driver.responses.append(DIAGNOSTIC)
    driver.prompts = {"observe": baseline}
    if baseline != "fixture#":
        driver.failure["prompt"] = ReadTimeout("unrecognized prompt")
    with pytest.raises(TransportError) as caught:
        session.execute(action(exit=("restore",)), timeout=4)
    assert (
        caught.value.code is ErrorCode.COMMAND_ERROR and not caught.value.secondary_cleanup_failed
    )
    assert all(name != "restore" for name, *_ in driver.calls)
    assert session.state is (SessionState.READY if baseline == "fixture#" else SessionState.TAINTED)
    session.close()


def test_context_without_restored_baseline_taints_but_is_not_cleanup_error(transport) -> None:
    connector, driver = transport
    driver.prompts["enter"] = "fixture(config)#"
    driver.responses.extend(["", "", ""])
    session = open_session(connector)
    session.setup(())
    with pytest.raises(TransportError) as caught:
        session.execute(action(("enter",), ("unsuccessful restore",)), timeout=4)
    assert (
        caught.value.code is ErrorCode.COMMAND_ERROR and not caught.value.secondary_cleanup_failed
    )
    assert session.state is SessionState.TAINTED
    calls = list(driver.calls)
    with pytest.raises(RuntimeError):
        session.execute(action(), timeout=4)
    assert driver.calls == calls
    session.close()
    assert driver.calls == [*calls, ("close", False)]


@pytest.mark.parametrize("exceptional", [False, True])
def test_expiry_after_first_exit_does_not_replay_or_run_the_next_step(
    transport, exceptional
) -> None:
    connector, driver = transport
    driver.prompts = {"enter": "fixture(config)#"}
    driver.responses.extend(["", DIAGNOSTIC if exceptional else "", ""])
    driver.delays["first exit"] = 3
    session = open_session(connector)
    session.setup(())
    with pytest.raises(TransportError) as caught:
        session.execute(action(("enter",), ("first exit", "second exit")), timeout=3)
    assert caught.value.code is (
        ErrorCode.COMMAND_ERROR if exceptional else ErrorCode.CLEANUP_ERROR
    )
    assert caught.value.secondary_cleanup_failed is exceptional
    assert session.state is SessionState.TAINTED
    session.close()
    assert [name for name, *_ in driver.calls].count("first exit") == 1
    assert not any(name == "second exit" for name, *_ in driver.calls)
    assert driver.calls[-1] == ("close", False)


def test_unexpected_open_failure_is_not_an_operational_error(transport) -> None:
    connector, driver = transport
    driver.failure["prepare"] = ValueError("Synthetic internal defect.")
    with pytest.raises(ValueError) as caught:
        open_session(connector)
    assert caught.value is driver.failure["prepare"]
    assert driver.calls[-1] == ("close", False)


def test_independent_sessions_consume_only_their_own_setup_and_close(monkeypatch) -> None:
    left, right = Driver(), Driver()
    backends = iter((left, right))
    monkeypatch.setattr(_connector, "_new_backend", lambda **_: next(backends))
    connector = SSHConnector(timeouts=DEFAULTS)
    a, b = open_session(connector), open_session(connector)
    left.responses.append(DIAGNOSTIC)
    with pytest.raises(TransportError) as setup:
        a.setup(("setup",))
    assert (setup.value.code, setup.value.stage) == (
        ErrorCode.SESSION_SETUP_ERROR,
        ErrorStage.SESSION_SETUP,
    )
    assert a.state is SessionState.TAINTED and b.state is SessionState.OPEN
    a.close()
    b.setup(())
    right.responses.append("")
    assert b.execute(action(), timeout=2).source == ""
    assert left.calls[-1] == ("close", False)
    b.close()
    assert right.calls[-1] == ("close", True)


@pytest.mark.parametrize(
    ("problem", "policy"),
    [
        (None, RawArtifactPolicy.NONE),
        (None, RawArtifactPolicy.PROFILE_DEFAULT),
        (ErrorCode.COMMAND_ERROR, RawArtifactPolicy.NONE),
        (ErrorCode.OPERATION_TIMEOUT, RawArtifactPolicy.NONE),
        (ErrorCode.RESOURCE_LIMIT_EXCEEDED, RawArtifactPolicy.NONE),
        (ErrorCode.CLEANUP_ERROR, RawArtifactPolicy.NONE),
    ],
)
def test_real_runtime_consumes_ssh_input_once_preserving_provenance(
    tmp_path: Path, monkeypatch, problem, policy
) -> None:
    first, second = "check.global.identity", "check.global.read"
    (tmp_path / "profile.yaml").write_text(
        f"""spec_version: 1
id: example.ssh
version: '1.0.0'
metadata: {{name: Synthetic, vendor: example, platform_id: example, access_variant: ssh}}
connection: {{connector: ssh, driver: cisco_nxos, session_setup: [initialize]}}
identification: {{action: identify, match: {{include: [MATCH]}}}}
actions:
  identify: {{type: cli, command: identify, artifact: {{kind: identity, expose_by_default: true}}}}
  read:
    type: cli
    command: read_sentinel
    context: {{enter: [enter], exit: [restore]}}
    artifact: {{kind: observation}}
features:
  {first}:
    inputs: [identify]
    parser: {{engine: native, template: fixture.template}}
    schema: fixture.json
  {second}:
    inputs: [read]
    parser: {{engine: native, template: fixture.template}}
    schema: fixture.json
""",
        encoding="ascii",
    )
    (tmp_path / "fixture.template").write_text(
        "<template>\n@section\nItem\n  Name: {{ name | required }}\n@end\n</template>\n",
        encoding="ascii",
    )
    (tmp_path / "fixture.json").write_text(
        '{"type":"object","required":["name"],"additionalProperties":false,'
        '"properties":{"name":{"type":"string"}}}',
        encoding="ascii",
    )
    identity, text = "Item\n  Name: MATCH\n", "Item\n  Name: data_sentinel\n"
    driver = Driver()
    driver.responses.extend(
        (
            "",
            identity,
            "",
            {ErrorCode.COMMAND_ERROR: DIAGNOSTIC, ErrorCode.RESOURCE_LIMIT_EXCEEDED: "x" * 65}.get(
                problem, text
            ),
            DIAGNOSTIC if problem is ErrorCode.CLEANUP_ERROR else "",
        )
    )
    driver.prompts = {"enter": "fixture(config)#", "restore": "fixture#"}
    if problem is ErrorCode.OPERATION_TIMEOUT:
        driver.delays["read_sentinel"] = DEFAULTS.operation_timeout + 1

    def new_backend(**kwargs):
        assert not kwargs["endpoint"].verify_host_key and kwargs["device_type"] == "cisco_nxos"
        driver.record("construct")
        return driver

    monkeypatch.setattr(_connector, "_new_backend", new_backend)
    parsed = []
    parse = _adapter.parse_native

    def track(template, source):
        assert driver.calls[-1][0] == "close"
        parsed.append(source)
        return parse(template, source)

    monkeypatch.setattr(_adapter, "parse_native", track)
    runtime = Runtime(
        limits=RuntimeLimits(),
        composition=TransportComposition(
            implementations=(SSHConnector(timeouts=DEFAULTS, _clock=driver.clock),),
            prepared=PreparedProfileSet(candidates=(load_profile(tmp_path),)),
            parser_registry=ParserRegistry(engines={"native": _adapter.NativeParserEngine()}),
            load_limits=LoadLimits(),
            transport_limits=TransportLimits(
                max_connect_timeout=10,
                max_operation_timeout=20,
                max_source_bytes=64,
                exceptional_cleanup_timeout=3,
            ),
        ),
    )
    assert not runtime.composition.profiles.issues
    events = []

    class Control:
        def should_cancel(self) -> bool:
            return False

        def on_event(self, event) -> None:
            events.append(event)

    request = CollectionRequest(
        profile_id="example.ssh",
        selection=FeatureSelection.features(first, second),
        target=ConnectionTarget(
            endpoint=SSHEndpoint(host="test.invalid", verify_host_key=False),
            authentication=TARGET.authentication,
        ),
        raw_artifact_policy=policy,
        execution_control=Control(),
    )
    result = runtime.collect(request)
    assert result.status is {
        None: CollectionStatus.SUCCESS,
        ErrorCode.OPERATION_TIMEOUT: CollectionStatus.FAILED,
        ErrorCode.CLEANUP_ERROR: CollectionStatus.FAILED,
    }.get(problem, CollectionStatus.PARTIAL)
    assert tuple(result.artifacts) == (("identify", "read") if problem is None else ("identify",))
    assert result.artifacts["identify"].content == (
        identity if policy is RawArtifactPolicy.PROFILE_DEFAULT else None
    )
    assert result.features[first].data == {"name": "MATCH"}
    assert result.features[first].source_artifact_refs == ("identify",)
    if problem is None:
        assert result.artifacts["read"].content is None
        assert result.features[second].data == {"name": "data_sentinel"}
        assert result.features[second].source_artifact_refs == ("read",)
        assert parsed == [identity, text]
    else:
        assert result.features[second].status is FeatureStatus.SKIPPED
        error = result.features[second].error
        assert error is not None
        assert error.context == {"cause_code": problem.value, "action_id": "read"}
        assert parsed == [identity]
    assert [item.code for item in result.diagnostics].count(DiagnosticCode.INSECURE_TRANSPORT) == 1
    assert [name for name, *_ in driver.calls if name not in {"prepare", "prompt"}] == [
        "construct",
        "connect",
        "initialize",
        "identify",
        "enter",
        "read_sentinel",
        *(["restore"] if problem is not ErrorCode.OPERATION_TIMEOUT else []),
        "close",
    ]
    assert driver.calls[-1] == (
        "close",
        problem not in {ErrorCode.OPERATION_TIMEOUT, ErrorCode.CLEANUP_ERROR},
    )
    assert [(event.kind, event.action_id, event.error_code) for event in events[:8]] == [
        (EventKind.COLLECTION_STARTED, None, None),
        (EventKind.PLAN_READY, None, None),
        (EventKind.SESSION_OPENED, None, None),
        (EventKind.ACTION_STARTED, "identify", None),
        (EventKind.ACTION_FINISHED, "identify", None),
        (EventKind.FINGERPRINT_FINISHED, "identify", None),
        (EventKind.ACTION_STARTED, "read", None),
        (EventKind.ACTION_FINISHED, "read", problem),
    ]
    assert [event.kind for event in events[8:]] == [
        EventKind.SESSION_CLOSED,
        EventKind.FEATURE_STARTED,
        EventKind.FEATURE_FINISHED,
        *([EventKind.FEATURE_STARTED] if problem is None else []),
        EventKind.FEATURE_FINISHED,
        EventKind.COLLECTION_FINISHED,
    ]
    assert {event.collection_id for event in events} == {result.execution.collection_id}
    assert all(token not in repr((events, result)) for token in ("read_sentinel", "data_sentinel"))
