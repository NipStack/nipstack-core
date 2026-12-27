"""Qualify the public facade with the real production composition, offline."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from importlib import metadata, resources
from inspect import Parameter, Signature, signature
from pathlib import Path
from shutil import copytree
from threading import Barrier

import pytest
from test_nxos_bundled_profile import (
    ACTION,
    FEATURE,
    IDENTITY,
    MISMATCH,
    PARSE_ERROR,
    PROFILE,
    PROFILE_ROOT,
    SCHEMA,
    SCHEMA_ERROR,
    TEMPLATE,
)
from test_nxos_bundled_profile import no_network as no_network
from test_nxos_bundled_profile import oracles as oracles
from test_nxos_bundled_profile import sources as sources
from test_ssh_connector import TARGET, Driver

import nipstack_core as core
from nipstack_core.connectors._timeouts import ConnectorTimeoutDefaults, SessionOptions
from nipstack_core.connectors.ssh import _connector
from nipstack_core.execution import _production
from nipstack_core.execution._feature_pipeline import PreparedFeature
from nipstack_core.execution._runtime import Runtime
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.native._adapter import NativeParserEngine
from nipstack_core.profiles import loader

INSTALLATION_ERROR = "The bundled NipStack Core SSH Profile is unavailable or invalid."
ROOT = Path(__file__).absolute().parents[2]


class Observer:
    def __init__(self, *, cancel: bool = False, at_start: Barrier | None = None) -> None:
        self.events: list[core.ExecutionEvent] = []
        self.cancel = cancel
        self.at_start = at_start

    def should_cancel(self) -> bool:
        return self.cancel

    def on_event(self, event: core.ExecutionEvent) -> None:
        self.events.append(event)
        if event.kind is core.EventKind.COLLECTION_STARTED and self.at_start is not None:
            self.at_start.wait()


def request_for(observer: Observer | None = None, **overrides) -> core.CollectionRequest:
    request = core.CollectionRequest(
        profile_id=PROFILE,
        target=TARGET,
        selection=core.FeatureSelection.features(FEATURE),
        execution_control=observer,
    )
    return replace(request, **overrides)


def reject_open(*args, **kwargs):
    pytest.fail("No backend must be created for preflight or initialization")


@pytest.fixture(autouse=True)
def cold_runtime(monkeypatch) -> None:
    monkeypatch.setattr(_production, "_runtime", None)
    monkeypatch.setattr(_connector, "_new_backend", reject_open)


@pytest.fixture
def copied_profile(tmp_path, monkeypatch):
    package = tmp_path / "private-synthetic-installation"
    copy = copytree(PROFILE_ROOT, package / "cisco/nxos/cli")

    def installed(anchor):
        assert anchor == "nipstack_core.resources.profiles"
        return package

    monkeypatch.setattr(resources, "files", installed)
    return copy


def test_root_import_is_isolated(tmp_path) -> None:
    probe = """
import importlib.metadata
import importlib.resources
import sys

def forbidden(*args, **kwargs):
    raise AssertionError("Distribution or Profile accessed during root import")

class GuardImports:
    def find_spec(self, fullname, path=None, target=None):
        prefixes = (
            "netmiko", "paramiko", "re2", "nipstack_core.profiles",
            "nipstack_core.resources", "nipstack_core.connectors",
            "nipstack_core.parsers", "nipstack_core.execution._runtime",
        )
        assert not any(fullname == p or fullname.startswith(p + ".") for p in prefixes), fullname

def audit(event, args):
    assert not event.startswith("socket."), event
    if event == "open":
        name = args[0]
        assert not isinstance(name, str) or not name.endswith(
            ("profile.yaml", "/template.native", "/schema.json")
        ), name

importlib.metadata.version = forbidden
importlib.metadata.distribution = forbidden
importlib.resources.files = forbidden
sys.meta_path.insert(0, GuardImports())
sys.addaudithook(audit)
sys.path.insert(0, sys.argv[1])

from nipstack_core import collect
from nipstack_core.execution import _production

assert collect is _production.collect and _production._runtime is None
"""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(ROOT / "src")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_public_signature_and_invalid_calls_do_not_initialize(monkeypatch) -> None:
    assert set(core.__all__) == {*core.contracts.__all__, "collect"}
    assert signature(core.collect) == Signature(
        [Parameter("request", Parameter.POSITIONAL_OR_KEYWORD, annotation=core.CollectionRequest)],
        return_annotation=core.CollectionResult,
    )
    monkeypatch.setattr(_production, "_build_runtime", reject_open)
    for args, kwargs in (((), {}), ((object(), object()), {}), ((), {"target": TARGET})):
        with pytest.raises(TypeError):
            core.collect(*args, **kwargs)
    with pytest.raises(core.NipStackCoreUsageError, match="requires a CollectionRequest"):
        core.collect(object())
    assert _production._runtime is None


def test_exact_admission_and_runtime_reuse_with_fresh_collection_state(monkeypatch) -> None:
    loads = []
    parser_registrations = []
    executions = []
    load = loader.load_profile
    initialize_parsers = ParserRegistry.__init__
    run = Runtime.collect

    def load_once(root, *, limits):
        assert root == PROFILE_ROOT
        snapshot = load(root, limits=limits)
        loads.append(snapshot)
        return snapshot

    def record_engines(registry, *, engines):
        assert tuple(engines) == ("native",)
        assert type(engines["native"]) is NativeParserEngine
        initialize_parsers(registry, engines=engines)
        parser_registrations.append(registry)

    def record_collect(runtime, request):
        result = run(runtime, request)
        executions.append((runtime, request, result))
        return result

    monkeypatch.setattr(loader, "load_profile", load_once)
    monkeypatch.setattr(ParserRegistry, "__init__", record_engines)
    monkeypatch.setattr(Runtime, "collect", record_collect)
    first, second = (request_for(Observer(cancel=True)) for _ in range(2))
    one = core.collect(first)
    two = core.collect(request=second)
    runtime = _production._runtime
    assert runtime is not None and len(executions) == 2
    for actual, execution, request in zip((one, two), executions, (first, second), strict=True):
        assert execution[0] is runtime and execution[1] is request and execution[2] is actual
        assert actual.status is core.CollectionStatus.CANCELLED
        assert actual.error is not None and actual.error.code is core.ErrorCode.CANCELLED
        assert not actual.diagnostics
    assert one.execution.collection_id != two.execution.collection_id

    assert len(loads) == len(parser_registrations) == 1
    composition = runtime.composition
    assert not composition.profiles.issues and tuple(composition.profiles.profiles) == (PROFILE,)
    admitted = composition.profiles.profiles[PROFILE]
    assert admitted.loaded is loads[0] and loads[0].definition.version == "1.0.0"
    assert (admitted.binding.family, admitted.binding.provider_id, admitted.binding.selector) == (
        "ssh",
        "ssh",
        "cisco_nxos",
    )
    assert tuple(admitted.features) == (FEATURE,)
    assert admitted.features[FEATURE].schema_identity == IDENTITY
    assert admitted.features[FEATURE].action_ids == (ACTION,)
    assert tuple(admitted.loaded.definition.actions) == (ACTION,)
    assert composition.connectors.capabilities.http is None
    transport = composition.resolve_transport(admitted, target=TARGET)
    assert type(transport.connector) is _connector.SSHConnector
    assert transport.defaults == ConnectorTimeoutDefaults(connect_timeout=10, operation_timeout=30)
    limits = composition.transport_limits
    assert (limits.max_connect_timeout, limits.max_operation_timeout) == (30, 120)
    assert (limits.exceptional_cleanup_timeout, limits.max_source_bytes) == (3, 8 * 1024**2)
    assert (
        runtime.limits.max_artifact_bytes,
        runtime.limits.max_collection_raw_bytes,
        runtime.limits.max_feature_data_bytes,
        runtime.limits.max_collection_feature_data_bytes,
    ) == tuple(n * 1024**2 for n in (8, 32, 8, 64))


def test_concurrent_first_calls_build_once_and_callbacks_do_not_hold_lock(monkeypatch) -> None:
    before_lock = Barrier(2, timeout=5)
    in_callback = Barrier(2, timeout=5)
    lock = _production._initialization_lock
    built = []
    build = _production._build_runtime

    class ObservedLock:
        def __enter__(self):
            before_lock.wait()
            lock.acquire()

        def __exit__(self, *exc_info):
            lock.release()

    def record_runtime():
        assert _production._runtime is None
        runtime = build()
        built.append(runtime)
        return runtime

    monkeypatch.setattr(_production, "_initialization_lock", ObservedLock())
    monkeypatch.setattr(_production, "_build_runtime", record_runtime)
    observers = [Observer(cancel=True, at_start=in_callback) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(core.collect, request_for(observer)) for observer in observers]
        results = [future.result(timeout=10) for future in futures]
    assert len(built) == 1 and _production._runtime is built[0]
    assert len({result.execution.collection_id for result in results}) == 2
    assert all(result.status is core.CollectionStatus.CANCELLED for result in results)
    assert all(not result.diagnostics for result in results)
    assert all(o.events[-1].kind is core.EventKind.COLLECTION_FINISHED for o in observers)


def assert_installation_failure(request, observer) -> None:
    with pytest.raises(RuntimeError) as rejected:
        core.collect(request)
    error = rejected.value
    assert type(error) is RuntimeError and error.args == (INSTALLATION_ERROR,)
    assert error.__cause__ is None and error.__context__ is None
    assert _production._runtime is None and not observer.events


def test_failed_load_is_not_cached_and_only_a_later_call_retries(copied_profile) -> None:
    manifest = copied_profile / "profile.yaml"
    original = manifest.read_bytes()
    manifest.unlink()
    observer = Observer(cancel=True)
    request = request_for(observer)
    assert_installation_failure(request, observer)
    manifest.write_bytes(original)
    result = core.collect(request)
    assert result.status is core.CollectionStatus.CANCELLED and observer.events


@pytest.mark.parametrize(
    ("path", "edit"),
    [
        ("profile.yaml", lambda text: "synthetic-invalid: ["),
        ("profile.yaml", lambda text: text.replace("id: cisco.nxos.cli", "id: lab.nxos.cli")),
        ("profile.yaml", lambda text: text.replace("version: '1.0.0'", "version: '1.0.1'")),
        (
            "profile.yaml",
            lambda text: text.replace("check.platform.system:", "check.platform.other:"),
        ),
        (
            "profile.yaml",
            lambda text: text.replace("driver: cisco_nxos", "driver: synthetic_other"),
        ),
        (TEMPLATE, lambda text: "synthetic invalid template"),
        (SCHEMA, lambda text: "synthetic invalid schema"),
        (SCHEMA, None),
    ],
)
def test_rejected_bundle_is_a_sanitized_installation_failure(copied_profile, path, edit) -> None:
    changed = copied_profile / path
    if edit is None:
        changed.unlink()
    else:
        original = changed.read_text(encoding="utf-8")
        updated = edit(original)
        assert original != updated
        changed.write_text(updated, encoding="utf-8")
    observer = Observer()
    assert_installation_failure(request_for(observer), observer)


def test_missing_prepared_snapshot_resources_are_not_admitted(monkeypatch) -> None:
    loaded = loader.load_profile(PROFILE_ROOT)
    monkeypatch.setattr(loader, "load_profile", lambda *a, **kw: replace(loaded, resources={}))
    observer = Observer()
    assert_installation_failure(request_for(observer), observer)


@pytest.mark.parametrize("location", [object(), Path("relative")])
def test_non_absolute_filesystem_resource_roots_are_rejected(monkeypatch, location) -> None:
    monkeypatch.setattr(resources, "files", lambda anchor: location)
    monkeypatch.setattr(loader, "load_profile", reject_open)
    observer = Observer()
    assert_installation_failure(request_for(observer), observer)


def test_missing_resource_package_is_a_sanitized_installation_failure(monkeypatch) -> None:
    def missing(anchor):
        raise ModuleNotFoundError("synthetic private path", name=anchor)

    monkeypatch.setattr(resources, "files", missing)
    observer = Observer()
    assert_installation_failure(request_for(observer), observer)


def test_runtime_metadata_failure_keeps_its_existing_sanitized_error(monkeypatch) -> None:
    def missing(name):
        assert name == "nipstack-core"
        raise metadata.PackageNotFoundError("synthetic private path")

    monkeypatch.setattr(metadata, "version", missing)
    observer = Observer()
    with pytest.raises(RuntimeError) as rejected:
        core.collect(request_for(observer))
    assert rejected.value.args == (
        "Installed NipStack Core version metadata is unavailable or invalid.",
    )
    assert rejected.value.__cause__ is None and rejected.value.__context__ is None
    assert _production._runtime is None and not observer.events


@pytest.mark.parametrize("failure_kind", [MemoryError, KeyboardInterrupt, LookupError])
def test_unexpected_failures_propagate_without_publication(monkeypatch, failure_kind) -> None:
    failure = failure_kind("synthetic failure")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(loader, "load_profile", fail)
    observer = Observer()
    with pytest.raises(failure_kind) as rejected:
        core.collect(request_for(observer))
    assert rejected.value is failure
    assert _production._runtime is None and not observer.events


@pytest.mark.parametrize(
    ("scenario", "code", "stage"),
    [
        ("unknown-http", core.ErrorCode.PROFILE_NOT_FOUND, core.ErrorStage.PROFILE),
        ("wrong-target", core.ErrorCode.TARGET_INVALID, core.ErrorStage.CONNECTION),
        ("unknown-feature", core.ErrorCode.SELECTION_INVALID, core.ErrorStage.PLANNING),
        ("connect-over-ceiling", core.ErrorCode.TARGET_INVALID, core.ErrorStage.CONNECTION),
        ("operation-over-ceiling", core.ErrorCode.TARGET_INVALID, core.ErrorStage.CONNECTION),
        ("cancel", core.ErrorCode.CANCELLED, core.ErrorStage.CANCELLATION),
    ],
)
def test_public_preopen_results(scenario, code, stage) -> None:
    observer = Observer(cancel=scenario == "cancel")
    http = core.ConnectionTarget(
        endpoint=core.HTTPEndpoint(host="test.invalid"), authentication=core.NoAuth()
    )
    request = request_for(observer)
    request = {
        "unknown-http": replace(request, profile_id="lab.nxos.http", target=http),
        "wrong-target": replace(request, target=http),
        "unknown-feature": replace(request, selection=core.FeatureSelection.features("x.y.z")),
        "connect-over-ceiling": replace(request, target=replace(TARGET, connect_timeout=30.0001)),
        "operation-over-ceiling": replace(
            request, target=replace(TARGET, operation_timeout=120.0001)
        ),
        "cancel": request,
    }[scenario]
    result = core.collect(request)
    assert result.error is not None and (result.error.code, result.error.stage) == (code, stage)
    assert not result.artifacts and not result.diagnostics
    assert all(event.kind is not core.EventKind.SESSION_OPENED for event in observer.events)
    assert observer.events[-1].kind is core.EventKind.COLLECTION_FINISHED


def set_profile_timeouts(root, *, connection="", action="") -> None:
    manifest = root / "profile.yaml"
    original = manifest.read_text(encoding="ascii")
    manifest.write_text(
        original.replace("  driver: cisco_nxos\n", "  driver: cisco_nxos\n" + connection).replace(
            "    command: show version\n", "    command: show version\n" + action
        ),
        encoding="ascii",
    )


@pytest.mark.parametrize(
    ("case", "target_options", "expected"),
    [
        ("default", {}, (10, 30, 30)),
        ("ceiling", {"connect_timeout": 30, "operation_timeout": 120}, (30, 120, 120)),
        ("profile", {}, (17, 43, 43)),
        ("target", {"connect_timeout": 19, "operation_timeout": 47}, (19, 47, 47)),
        ("action", {"connect_timeout": 19, "operation_timeout": 47}, (19, 47, 51)),
        ("profile-over", {}, core.ErrorCode.PROFILE_INVALID),
        ("action-over", {}, core.ErrorCode.PROFILE_INVALID),
        ("session-over", {"operation_timeout": 121}, core.ErrorCode.TARGET_INVALID),
    ],
)
def test_timeout_policy_reaches_the_real_connector(
    request, monkeypatch, sources, case, target_options, expected
) -> None:
    if case not in {"default", "ceiling"}:
        candidate = request.getfixturevalue("copied_profile")
        set_profile_timeouts(
            candidate,
            connection=(
                f"  connect_timeout: {31 if case == 'profile-over' else 17}\n"
                "  operation_timeout: 43\n"
            ),
            action={
                "action": "    operation_timeout: 51\n",
                "action-over": "    operation_timeout: 121\n",
                "session-over": "    operation_timeout: 51\n",
            }.get(case, ""),
        )
    collected = request_for(target=replace(TARGET, **target_options))
    if isinstance(expected, core.ErrorCode):
        result = core.collect(collected)
        assert result.error is not None and result.error.code is expected
        assert result.error.stage is (
            core.ErrorStage.CONNECTION
            if expected is core.ErrorCode.TARGET_INVALID
            else core.ErrorStage.PROFILE
        )
        return

    connect, operation, action = expected
    opened = []
    executed = []
    driver = Driver()
    driver.responses.append(sources["S02"])
    open_ssh = _connector.SSHConnector.open
    execute = _connector.SSHSession.execute

    def observe_open(connector, *, target, selector, options):
        opened.append(options)
        return open_ssh(connector, target=target, selector=selector, options=options)

    def observe_execute(session, definition, *, timeout):
        executed.append((definition.action_id, timeout))
        return execute(session, definition, timeout=timeout)

    monkeypatch.setattr(_connector.SSHConnector, "open", observe_open)
    monkeypatch.setattr(_connector.SSHSession, "execute", observe_execute)
    monkeypatch.setattr(_connector, "_new_backend", lambda **kwargs: driver)
    assert core.collect(collected).status is core.CollectionStatus.SUCCESS
    assert opened == [
        SessionOptions(
            connect_timeout=connect,
            session_operation_timeout=operation,
            exceptional_cleanup_timeout=3,
            max_source_bytes=8 * 1024**2,
        )
    ]
    assert executed == [(ACTION, action)]
    assert 0 < driver.calls[0][1] <= connect
    assert 0 < next(call[1] for call in driver.calls if call[0] == "show version") <= action


@pytest.mark.parametrize("policy", list(core.RawArtifactPolicy))
@pytest.mark.parametrize(
    ("case", "expected_error"),
    [("S02", None), ("S04", MISMATCH), ("S09", PARSE_ERROR), ("S12", SCHEMA_ERROR)],
)
def test_public_collection_uses_one_shared_artifact_and_closes_before_processing(
    monkeypatch, sources, oracles, policy, case, expected_error
) -> None:
    observer = Observer()
    driver = Driver()
    driver.responses.append(sources[case])
    processed = []
    process = PreparedFeature.process

    def create_backend(**kwargs):
        assert (
            kwargs["device_type"] == "cisco_nxos"
            and kwargs["authentication"] is TARGET.authentication
        )
        driver.record("construct")
        return driver

    def observe_processing(prepared, artifacts):
        assert driver.calls[-1] == ("close", True)
        assert tuple(artifacts) == (ACTION,)
        processed.append(prepared.feature_id)
        return process(prepared, artifacts)

    monkeypatch.setattr(_connector, "_new_backend", create_backend)
    monkeypatch.setattr(PreparedFeature, "process", observe_processing)
    result = core.collect(request_for(observer, raw_artifact_policy=policy))
    assert [call[0] for call in driver.calls] == [
        "construct",
        "connect",
        "prepare",
        "prompt",
        "show version",
        "close",
    ]
    assert not driver.responses and driver.calls[-1] == ("close", True)
    assert not result.diagnostics
    assert result.profile == core.ProfileIdentity(profile_id=PROFILE, version="1.0.0")
    assert tuple(result.artifacts) == (ACTION,) and tuple(result.features) == (FEATURE,)
    artifact = result.artifacts[ACTION]
    feature = result.features[FEATURE]
    assert (artifact.artifact_id, artifact.action_id) == (ACTION, ACTION)
    assert (artifact.kind, artifact.content_type, artifact.content) == (
        "command_output",
        "text/plain",
        None,
    )
    assert feature.schema_identity == IDENTITY and feature.source_artifact_refs == (ACTION,)
    assert [event.kind.value for event in observer.events] == [
        "COLLECTION_STARTED",
        "PLAN_READY",
        "SESSION_OPENED",
        "ACTION_STARTED",
        "ACTION_FINISHED",
        "FINGERPRINT_FINISHED",
        "SESSION_CLOSED",
        *([] if expected_error == MISMATCH else ["FEATURE_STARTED"]),
        "FEATURE_FINISHED",
        "COLLECTION_FINISHED",
    ]
    assert [event.action_id for event in observer.events[3:6]] == [ACTION] * 3
    assert all(event.collection_id == result.execution.collection_id for event in observer.events)
    assert all(
        "fixture#" not in repr(event) and "test.invalid" not in repr(event)
        for event in observer.events
    )
    if expected_error == MISMATCH:
        assert not processed and result.error is feature.error
        assert feature.status is core.FeatureStatus.SKIPPED and feature.data is None
        assert observer.events[5].error_code is core.ErrorCode.FINGERPRINT_MISMATCH
    else:
        assert processed == [FEATURE] and result.error is None
        assert observer.events[5].error_code is None
    if expected_error is None:
        assert result.status is core.CollectionStatus.SUCCESS and feature.error is None
        assert feature.status is core.FeatureStatus.SUCCESS and feature.data == oracles[case]
    else:
        assert result.status is core.CollectionStatus.FAILED and feature.error is not None
        assert (feature.error.code, feature.error.stage) == expected_error
        assert feature.data is None
        message = str(feature.error) + repr(feature.error)
        assert "test.invalid" not in message and sources[case] not in message
