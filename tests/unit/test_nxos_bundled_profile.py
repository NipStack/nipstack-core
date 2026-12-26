"""Qualify the bundled NX-OS Profile without a network connection."""

import json
import socket
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_ssh_connector import DEFAULTS, TARGET, Driver

from nipstack_core import (
    CollectionRequest,
    CollectionStatus,
    ErrorCode,
    ErrorStage,
    EventKind,
    ExecutionEvent,
    FeatureSelection,
    FeatureStatus,
    ProfileIdentity,
    RawArtifact,
    RawArtifactPolicy,
    SchemaIdentity,
)
from nipstack_core.connectors._timeouts import TransportLimits
from nipstack_core.connectors.ssh import _connector
from nipstack_core.connectors.ssh._connector import SSHConnector
from nipstack_core.contracts.json_data import JSONDocument
from nipstack_core.execution._acquisition import RuntimeLimits
from nipstack_core.execution._composition import TransportComposition
from nipstack_core.execution._feature_pipeline import PreparedFeature
from nipstack_core.execution._runtime import Runtime
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.native import _adapter
from nipstack_core.parsers.native.compiler import compile_native
from nipstack_core.parsers.native.model import CompiledNativeTemplate, NativeError
from nipstack_core.parsers.native.runtime import parse_native
from nipstack_core.parsers.template_resource import extract_template_body
from nipstack_core.profiles import (
    ArtifactDefinition,
    CLIActionDefinition,
    ConnectionDefinition,
    FeatureDefinition,
    FingerprintDefinition,
    ParserDefinition,
    ProfileMetadata,
)
from nipstack_core.profiles._load_types import LoadedProfile
from nipstack_core.profiles.loader import LoadLimits, load_profile
from nipstack_core.profiles.registry import PreparedProfileSet
from nipstack_core.validation._errors import ObservationSchemaError
from nipstack_core.validation._observation import prepare_observation_schema

PROFILE = "cisco.nxos.cli"
FEATURE = "check.platform.system"
ACTION = "show_version"
TEMPLATE = "features/check/platform/system/template.native"
SCHEMA = "features/check/platform/system/schema.json"
IDENTITY = SchemaIdentity(
    digest="sha256:149e656799d46e53af0530440c0d64b3a4cdae37c13eb132e18e45c0cf3c051b"
)
BANNER = "Cisco Nexus Operating System (NX-OS) Software"
ROOT = Path(__file__).absolute().parents[2]
CORPUS = ROOT / "tests/profiles/cisco/nxos/cli"
SYSTEM = CORPUS / "system"
PROFILE_ROOT = ROOT / "src/nipstack_core/resources/profiles/cisco/nxos/cli"
P0 = ("p0-01-n9k-software", "p0-02-n7k-software")
MISMATCH = (ErrorCode.FINGERPRINT_MISMATCH, ErrorStage.FINGERPRINT)
PARSE_ERROR = (ErrorCode.PARSE_ERROR, ErrorStage.PARSING)
SCHEMA_ERROR = (ErrorCode.SCHEMA_VALIDATION_ERROR, ErrorStage.VALIDATION)


@pytest.fixture(scope="module", autouse=True)
def no_network() -> Iterator[None]:
    def reject(*args: object, **kwargs: object) -> None:
        pytest.fail("NX-OS Profile qualification must not access the network")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "socket", reject)
        patch.setattr(socket, "getaddrinfo", reject)
        patch.setattr(socket, "gethostbyname", reject)
        patch.setattr(socket, "gethostbyname_ex", reject)
        yield


@pytest.fixture(scope="module")
def bundled() -> LoadedProfile:
    return load_profile(PROFILE_ROOT)


def compose(profile: LoadedProfile, *implementations: SSHConnector) -> TransportComposition:
    return TransportComposition(
        implementations=implementations,
        prepared=PreparedProfileSet(candidates=(profile,)),
        parser_registry=ParserRegistry(engines={"native": _adapter.NativeParserEngine()}),
        load_limits=LoadLimits(),
        transport_limits=TransportLimits(
            max_connect_timeout=10,
            max_operation_timeout=20,
            exceptional_cleanup_timeout=3,
            max_source_bytes=4096,
        ),
    )


@pytest.fixture(scope="module")
def prepared(bundled: LoadedProfile) -> PreparedFeature:
    registry = compose(bundled, SSHConnector(timeouts=DEFAULTS)).profiles
    return registry.profiles[PROFILE].features[FEATURE]


@pytest.fixture(scope="module")
def native(bundled: LoadedProfile) -> CompiledNativeTemplate:
    return compile_native(extract_template_body(bundled.resources[TEMPLATE], max_bytes=4096))


@pytest.fixture(scope="module")
def sources() -> dict[str, str]:
    base = {}
    for case, suffix in (("S01", "n5k"), ("S02", "n7k"), ("S03", "n9k"), ("S04", "aci")):
        raw = (SYSTEM / f"{case.lower()}-{suffix}.txt").read_bytes()
        assert raw.endswith(b"\n") and b"\r" not in raw
        base[case] = raw.decode("ascii")
    s02, s03, s04 = (base[case] for case in ("S02", "S03", "S04"))
    version_line = "  system:    version 8.4(2)\n"
    image_line = "  system image file is: bootflash:/synthetic-n7k.bin\n"
    return base | {
        "S05": s04.replace("/bootflash/", "bootflash:/"),
        "S06": s02.replace("bootflash:/", "usb1:/"),
        "S07": s02.removesuffix(image_line),
        "S08": s02.replace(BANNER, BANNER.lower()),
        "S09": s02.replace(version_line, version_line * 2),
        "S10": s02.replace(version_line, version_line + "  NXOS: version 10.2(3)F\n"),
        "S11": s02.replace(version_line, "  system:    version\n"),
        "S12": s02.replace(version_line, "  kickstart: version 8.4(2)\n")
        + "Hardware\n"
        + version_line,
        "S13": s03.replace("Release]", "Release"),
        "S14": s03.replace("10.4(2b)", "10.4 (2b)"),
        "S15": s02.replace("\nSoftware\n", "\nHardware\n"),
    }


@pytest.fixture(scope="module")
def oracles() -> dict[str, dict[str, str]]:
    return json.loads((SYSTEM / "expected.json").read_text(encoding="ascii"))


def assert_observation(prepared: PreparedFeature, source: str, expected: Mapping[str, str]) -> None:
    artifact = RawArtifact(
        artifact_id=ACTION,
        action_id=ACTION,
        kind="command_output",
        content_type="text/plain",
        content=source,
        acquired_at=datetime(2026, 1, 1, tzinfo=UTC),
        duration_ms=0,
    )
    document = prepared.process({ACTION: artifact})
    assert isinstance(document, Mapping)
    assert document == expected
    assert type(document["version"]) is str


def test_exact_profile_resources_and_admission(bundled: LoadedProfile) -> None:
    assert {
        path.relative_to(PROFILE_ROOT).as_posix()
        for path in PROFILE_ROOT.rglob("*")
        if path.is_file()
    } == {"profile.yaml", TEMPLATE, SCHEMA}
    assert bundled.resources == {
        reference: (PROFILE_ROOT / reference).read_bytes() for reference in (TEMPLATE, SCHEMA)
    }
    definition = bundled.definition
    assert (definition.spec_version, definition.profile_id, definition.version) == (
        1,
        PROFILE,
        "1.0.0",
    )
    assert definition.metadata == ProfileMetadata(
        name="Cisco Nexus NX-OS CLI", vendor="Cisco", platform_id="cisco.nxos", access_variant="cli"
    )
    assert definition.connection == ConnectionDefinition(connector="ssh", driver="cisco_nxos")
    assert definition.fingerprint == FingerprintDefinition(
        action_id=ACTION, include=(BANNER, "image file is: bootflash:/"), exclude=("aci-n9000",)
    )
    assert definition.actions == {
        ACTION: CLIActionDefinition(
            action_id=ACTION,
            command="show version",
            artifact=ArtifactDefinition(kind="command_output", expose_by_default=False),
        )
    }
    assert definition.features == {
        FEATURE: FeatureDefinition(
            feature_id=FEATURE,
            inputs=(ACTION,),
            parser=ParserDefinition(engine="native", template=TEMPLATE),
            schema=SCHEMA,
        )
    }
    composition = compose(bundled, SSHConnector(timeouts=DEFAULTS))
    assert not composition.profiles.issues
    ssh = composition.connectors.capabilities.ssh
    assert ssh is not None
    assert ssh.drivers["cisco_nxos"].source_text
    lookup = composition.profiles.lookup(PROFILE)
    assert lookup.status == "ADMITTED" and lookup.profile is not None
    admitted = lookup.profile
    assert admitted.loaded is bundled
    assert (admitted.binding.family, admitted.binding.provider_id, admitted.binding.selector) == (
        "ssh",
        "ssh",
        "cisco_nxos",
    )
    assert tuple(admitted.features) == (FEATURE,)
    feature = admitted.features[FEATURE]
    assert feature.action_ids == (ACTION,)
    assert feature.schema_identity.algorithm == "schema-c14n-v1"
    assert feature.schema_identity == IDENTITY


def test_explicit_candidate_without_ssh_is_unavailable(bundled: LoadedProfile) -> None:
    composition = compose(bundled)
    lookup = composition.profiles.lookup(PROFILE)
    assert lookup.status == "UNAVAILABLE" and lookup.profile is None
    (issue,) = lookup.issues
    assert issue.code == "CONNECTOR_UNAVAILABLE"
    assert composition.profiles.lookup("example.unknown").status == "UNKNOWN"
    result = Runtime(composition=composition, limits=RuntimeLimits()).collect(
        CollectionRequest(
            profile_id=PROFILE, target=TARGET, selection=FeatureSelection.features(FEATURE)
        )
    )
    assert result.status is CollectionStatus.FAILED and result.error is not None
    assert (result.error.code, result.error.stage) == (
        ErrorCode.PROFILE_UNAVAILABLE,
        ErrorStage.PROFILE,
    )
    assert not result.features and not result.artifacts


@pytest.mark.parametrize("case", P0)
def test_official_parser_preserves_historical_p0(prepared: PreparedFeature, case: str) -> None:
    directory = CORPUS / "show_version" / case
    expected = json.loads((directory / "expected.json").read_text(encoding="ascii"))
    assert_observation(prepared, (directory / "input.txt").read_text(encoding="ascii"), expected)


@pytest.mark.parametrize("case", ["S01", "S02", "S03", "S04"])
def test_bundled_parser_and_schema(
    prepared: PreparedFeature,
    sources: dict[str, str],
    oracles: dict[str, dict[str, str]],
    case: str,
) -> None:
    assert_observation(prepared, sources[case], oracles[case])


@pytest.mark.parametrize(
    "version",
    ["10.2(1)", "9.3(10)", "10.2(3)F", "7.0(3)I7(4)", "7.0(3)F3(5)", "7.3(2)D1(1)", "6.2(8)"],
)
@pytest.mark.parametrize("label", ["NXOS", "system"])
@pytest.mark.parametrize("suffix", ["", "  [Synthetic release] \t"], ids=["bare", "annotated"])
def test_compact_version_forms(
    prepared: PreparedFeature, version: str, label: str, suffix: str
) -> None:
    assert_observation(
        prepared, f"Software\n  {label}: version\t  {version}{suffix}\n", {"version": version}
    )


@pytest.mark.parametrize(
    ("case", "native_code"),
    [
        ("S09", "DUPLICATE_CAPTURE"),
        ("S10", "DUPLICATE_CAPTURE"),
        ("S11", "MALFORMED_LINE"),
        ("S13", "MALFORMED_LINE"),
        ("S14", "MALFORMED_LINE"),
        ("S15", "MISSING_SECTION"),
    ],
)
def test_corpus_native_errors(
    native: CompiledNativeTemplate, sources: dict[str, str], case: str, native_code: str
) -> None:
    with pytest.raises(NativeError) as failure:
        parse_native(native, sources[case])
    assert failure.value.code == native_code


def test_corpus_missing_version_is_empty_before_validation(
    native: CompiledNativeTemplate, sources: dict[str, str]
) -> None:
    assert parse_native(native, sources["S12"]) == {}


def test_bios_and_kickstart_do_not_supply_a_system_version(native: CompiledNativeTemplate) -> None:
    source = "Software\n  BIOS: version 08.10\n  kickstart: version 7.1(1)N9(9)\n"
    assert parse_native(native, source) == {}


@pytest.mark.parametrize(
    ("body", "native_code"),
    [
        ("  NXOS: version 10.2(1)\n  NXOS: version 10.2(3)F\n", "DUPLICATE_CAPTURE"),
        ("  NXOS: version 10.2(1)\n  system: version 10.2(1)\n", "DUPLICATE_CAPTURE"),
        ("  NXOS: version 10.2(1)\nSoftware\n  system: version 10.2(1)\n", "DUPLICATE_SECTION"),
        ("  NXOS: version 10.2(1) []\n", "MALFORMED_LINE"),
        ("  NXOS: version 10.2(1) [Nested [Lab]]\n", "MALFORMED_LINE"),
        ("  NXOS: version 10.2(1) [Lab] [Build]\n", "MALFORMED_LINE"),
        ("  NXOS: version 10.2(1) extra\n", "MALFORMED_LINE"),
        ("  system: version \t\n", "MALFORMED_LINE"),
    ],
)
def test_additional_selected_pattern_failures(
    native: CompiledNativeTemplate, body: str, native_code: str
) -> None:
    with pytest.raises(NativeError) as failure:
        parse_native(native, f"Software\n{body}")
    assert failure.value.code == native_code


@pytest.mark.parametrize("token", ["pending", "[Lab]", "10.2(1)[Lab]"])
def test_version_is_a_positional_token_not_a_firmware_validator(
    prepared: PreparedFeature, token: str
) -> None:
    assert_observation(prepared, f"Software\n  NXOS: version {token}\n", {"version": token})


def test_unrelated_line_and_bare_version_with_trailing_whitespace(
    prepared: PreparedFeature,
) -> None:
    assert_observation(
        prepared,
        "Software\n  NXOS: broken\n  system: version 10.2(1)  \t\n",
        {"version": "10.2(1)"},
    )


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"version": ""},
        {"version": 123},
        {"version": True},
        {"version": "10.2(1)", "extra": False},
        [],
    ],
    ids=["missing", "empty", "number", "boolean", "extra", "array"],
)
def test_observation_schema_rejects_out_of_contract_data(
    bundled: LoadedProfile, document: JSONDocument
) -> None:
    schema = prepare_observation_schema(bundled.resources[SCHEMA])
    with pytest.raises(ObservationSchemaError) as failure:
        schema.validate(document)
    assert failure.value.code == "OBSERVATION_INVALID"


class _Events:
    def __init__(self) -> None:
        self.values: list[ExecutionEvent] = []

    def should_cancel(self) -> bool:
        return False

    def on_event(self, event: ExecutionEvent) -> None:
        self.values.append(event)


def assert_collection(
    bundled: LoadedProfile,
    source: str,
    policy: RawArtifactPolicy,
    expected_error: tuple[ErrorCode, ErrorStage] | None,
    expected_data: Mapping[str, str] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = Driver()
    driver.responses.append(source)

    def new_backend(**options: object) -> Driver:
        assert options["device_type"] == "cisco_nxos"
        assert options["endpoint"] is TARGET.endpoint
        driver.record("construct")
        return driver

    parsed: list[bool] = []
    parse = _adapter.parse_native

    def track(template: CompiledNativeTemplate, text: str) -> JSONDocument:
        assert driver.calls[-1] == ("close", True)
        assert text == source
        parsed.append(True)
        return parse(template, text)

    monkeypatch.setattr(_connector, "_new_backend", new_backend)
    monkeypatch.setattr(_adapter, "parse_native", track)
    composition = compose(bundled, SSHConnector(timeouts=DEFAULTS, _clock=driver.clock))
    events = _Events()
    result = Runtime(composition=composition, limits=RuntimeLimits()).collect(
        CollectionRequest(
            profile_id=PROFILE,
            target=TARGET,
            selection=FeatureSelection.features(FEATURE),
            raw_artifact_policy=policy,
            execution_control=events,
        )
    )
    assert [name for name, *_ in driver.calls] == [
        "construct",
        "connect",
        "prepare",
        "prompt",
        "show version",
        "close",
    ]
    assert not driver.responses and driver.calls[-1] == ("close", True)
    assert result.profile == ProfileIdentity(profile_id=PROFILE, version="1.0.0")
    assert tuple(result.artifacts) == (ACTION,) and tuple(result.features) == (FEATURE,)
    artifact = result.artifacts[ACTION]
    assert (artifact.artifact_id, artifact.action_id) == (ACTION, ACTION)
    assert (artifact.kind, artifact.content_type, artifact.content) == (
        "command_output",
        "text/plain",
        None,
    )

    feature = result.features[FEATURE]
    assert feature.schema_identity == IDENTITY
    assert feature.source_artifact_refs == (ACTION,)
    kinds = [
        EventKind.COLLECTION_STARTED,
        EventKind.PLAN_READY,
        EventKind.SESSION_OPENED,
        EventKind.ACTION_STARTED,
        EventKind.ACTION_FINISHED,
        EventKind.FINGERPRINT_FINISHED,
        EventKind.SESSION_CLOSED,
    ]
    if expected_error != MISMATCH:
        kinds.append(EventKind.FEATURE_STARTED)
    kinds.extend((EventKind.FEATURE_FINISHED, EventKind.COLLECTION_FINISHED))
    assert [event.kind for event in events.values] == kinds
    for event in events.values[3:6]:
        assert event.action_id == ACTION
    assert events.values[5].error_code is (
        ErrorCode.FINGERPRINT_MISMATCH if expected_error == MISMATCH else None
    )

    if expected_error == MISMATCH:
        assert result.status is CollectionStatus.FAILED and result.error is not None
        assert (result.error.code, result.error.stage) == expected_error
        assert feature.status is FeatureStatus.SKIPPED and feature.data is None
        assert feature.error == result.error
        assert not parsed
    elif expected_error is not None:
        assert result.status is CollectionStatus.FAILED and result.error is None
        assert feature.status is FeatureStatus.FAILED and feature.data is None
        assert feature.error is not None
        assert (feature.error.code, feature.error.stage) == expected_error and parsed == [True]
    else:
        assert result.status is CollectionStatus.SUCCESS and result.error is None
        assert feature.status is FeatureStatus.SUCCESS and feature.error is None
        assert feature.data == expected_data and isinstance(feature.data, Mapping)
        assert type(feature.data["version"]) is str and parsed == [True]


@pytest.mark.parametrize("policy", list(RawArtifactPolicy))
@pytest.mark.parametrize(
    ("case", "failure"),
    [
        ("S01", None),
        ("S02", None),
        ("S03", None),
        ("S04", MISMATCH),
        ("S05", MISMATCH),
        ("S06", MISMATCH),
        ("S07", MISMATCH),
        ("S08", MISMATCH),
        ("S09", PARSE_ERROR),
        ("S10", PARSE_ERROR),
        ("S11", PARSE_ERROR),
        ("S12", SCHEMA_ERROR),
        ("S13", PARSE_ERROR),
        ("S14", PARSE_ERROR),
        ("S15", PARSE_ERROR),
    ],
    ids=[f"S{index:02d}" for index in range(1, 16)],
)
def test_offline_runtime_corpus(
    bundled: LoadedProfile,
    sources: dict[str, str],
    oracles: dict[str, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    failure: tuple[ErrorCode, ErrorStage] | None,
    policy: RawArtifactPolicy,
) -> None:
    expected = oracles[case] if failure is None else None
    assert_collection(bundled, sources[case], policy, failure, expected, monkeypatch)


@pytest.mark.parametrize("case", ["no_banner", *P0])
def test_runtime_rejects_missing_fingerprint_markers(
    bundled: LoadedProfile, sources: dict[str, str], case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = (
        sources["S02"].removeprefix(f"{BANNER}\n")
        if case == "no_banner"
        else (CORPUS / "show_version" / case / "input.txt").read_text(encoding="ascii")
    )
    assert_collection(bundled, source, RawArtifactPolicy.NONE, MISMATCH, None, monkeypatch)


def test_fingerprint_can_match_a_path_from_kickstart(
    bundled: LoadedProfile, sources: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = sources["S04"].replace(
        "  system image file is: /bootflash/aci-n9000-synthetic.bin",
        "  kickstart image file is: bootflash:/synthetic-kickstart.bin\n"
        "  system image file is: /bootflash/synthetic-other.bin",
    )
    assert_collection(
        bundled, source, RawArtifactPolicy.NONE, None, {"version": "15.2(6c)"}, monkeypatch
    )
