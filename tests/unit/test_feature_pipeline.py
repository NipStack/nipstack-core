"""Qualify offline Feature composition with real loaded resources and engines."""

import builtins
import io
import json
import os
import socket
from collections.abc import Mapping
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from unittest.mock import Mock

import pytest

from nipstack_core import FeatureResult, FeatureStatus, JSONDocument, JSONValue, RawArtifact
from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.execution import _feature_pipeline as pipeline
from nipstack_core.execution._feature_pipeline import (
    FeaturePreparationError,
    PreparedFeature,
    prepare_feature,
)
from nipstack_core.parsers._contracts import ParserError
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.parsers.jmespath import _adapter as jmespath_adapter
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.parsers.native._adapter import NativeParserEngine
from nipstack_core.profiles.loader import LoadedProfile, LoadLimits, load_profile
from nipstack_core.profiles.profile import FingerprintDefinition
from nipstack_core.profiles.registry import PreparedProfileSet
from nipstack_core.validation import _observation
from nipstack_core.validation._errors import ObservationSchemaError
from nipstack_core.validation._observation import PreparedObservationSchema

_P0 = Path(__file__).parents[1] / "profiles/cisco/nxos/cli/show_version/p0-01-n9k-software"
_VERSION = "check.global.show_version"
_DETAILS = "check.global.details"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_LIMITS = LoadLimits(max_resource_bytes=16 * 1024)
_VERSION_SCHEMA = (
    b'{"additionalProperties":false,"properties":{"version":{"type":"string"}},'
    b'"required":["version"],"type":"object"}'
)
_VERSION_DIGEST = "sha256:9fd4e5c53eb218ea17b297b3883c176272799e3297905709d56959a88903ac50"
_HTTP_DIGEST = "sha256:03dd6723fe19dd8abe2e4914be1144e3022d0f743e460a7411c672452ce45cf4"


def _artifact(action_id: str, content: JSONValue) -> RawArtifact:
    return RawArtifact(
        artifact_id=f"acquired-{action_id}",
        action_id=action_id,
        kind="synthetic_response",
        content_type="text/plain",
        content=content,
        acquired_at=_NOW,
        duration_ms=0,
    )


_INVENTORY = _artifact("inventory", '{"name":"LAB","rows":[]}')
_STATUS = _artifact("status", "null")
_HTTP_INPUTS = MappingProxyType({"inventory": _INVENTORY, "status": _STATUS})
_HTTP_OBSERVATION = {"name": "LAB", "status": None, "rows": ()}


def _load(root: Path, manifest: str, resources: Mapping[str, bytes]) -> LoadedProfile:
    root.mkdir()
    (root / "profile.yaml").write_text(
        "spec_version: 1\nversion: '1.0.0'\n" + manifest, encoding="utf-8"
    )
    for name, resource in resources.items():
        (root / name).write_bytes(resource)
    return load_profile(root, limits=_LIMITS)


@pytest.fixture
def ssh(tmp_path: Path) -> LoadedProfile:
    return _load(
        tmp_path / "ssh",
        f"""id: example.cli
metadata: {{name: Example CLI, vendor: example, platform_id: example, access_variant: cli}}
connection: {{connector: ssh}}
actions:
  show_version:
    type: cli
    command: show version
    artifact: {{kind: command_output}}
features:
  {_VERSION}:
    inputs: [show_version]
    parser: {{engine: native, template: version.template}}
    schema: version.json
""",
        {
            "version.template": (_P0 / "template.native").read_bytes(),
            "version.json": _VERSION_SCHEMA,
        },
    )


@pytest.fixture
def http(tmp_path: Path) -> LoadedProfile:
    # A large literal makes repeated enum checks reach 50D's real work budget.
    details_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["name", "status", "rows"],
        "properties": {
            "name": {"type": "string"},
            "status": {"type": "null"},
            "rows": {"type": "array", "items": {"enum": [None, [0] * 3999]}},
        },
    }
    return _load(
        tmp_path / "http",
        f"""id: example.api
metadata: {{name: Example API, vendor: example, platform_id: example, access_variant: api}}
connection: {{connector: http}}
actions:
  inventory:
    type: http
    request: {{path: /inventory}}
    artifact: {{kind: api_response}}
  status:
    type: http
    request: {{path: /status}}
    artifact: {{kind: api_response}}
features:
  {_VERSION}:
    inputs: [inventory]
    parser: {{engine: jmespath, template: version.template}}
    schema: version.json
  {_DETAILS}:
    inputs: [status, inventory]
    parser: {{engine: jmespath, template: details.template}}
    schema: details.json
""",
        {
            "version.template": b"<template>\n[inventory.name]\n</template>\n",
            "version.json": b'{"type":"array","items":{"type":["string","null"]}}',
            "details.template": (
                b"<template>\n{name: inventory.name, status: status, rows: inventory.rows}\n"
                b"</template>\n"
            ),
            "details.json": json.dumps(details_schema, separators=(",", ":")).encode(),
        },
    )


@pytest.fixture
def registry() -> ParserRegistry:
    return ParserRegistry(
        engines={"native": NativeParserEngine(), "jmespath": JMESPathParserEngine()}
    )


def _prepare(
    loaded: LoadedProfile, registry: ParserRegistry, feature_id: str = _VERSION
) -> PreparedFeature:
    return prepare_feature(
        loaded,
        feature_id=feature_id,
        parser_registry=registry,
        max_template_resource_bytes=_LIMITS.max_resource_bytes,
    )


def _unexpected(*args: object, **kwargs: object) -> None:
    pytest.fail("Feature composition called a blocked operation.")


def test_real_snapshots_with_same_feature_id_remain_independent_and_offline(
    ssh: LoadedProfile,
    http: LoadedProfile,
    registry: ParserRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _artifact("show_version", (_P0 / "input.txt").read_text(encoding="utf-8"))
    expected_cli = json.loads((_P0 / "expected.json").read_text(encoding="utf-8"))
    prepared_set = PreparedProfileSet(candidates=(ssh, http))
    original_resources = dict(ssh.resources), dict(http.resources)
    original_checks = prepared_set.deferred_checks
    (tmp_path / "ssh" / "version.template").write_bytes(b"not the original template")
    (tmp_path / "http" / "version.json").unlink()

    with monkeypatch.context() as patch:
        for module, attribute in (
            (builtins, "open"),
            (io, "open"),
            (os, "open"),
            (os, "stat"),
            (socket, "socket"),
            (socket, "getaddrinfo"),
        ):
            patch.setattr(module, attribute, _unexpected)
        native = _prepare(ssh, registry)
        api = _prepare(http, registry)
        cli_data = native.process({source.action_id: source})
        api_data = api.process({"inventory": _INVENTORY})
        api_null = api.process({"inventory": replace(_INVENTORY, content="null")})

    assert native.feature_id == api.feature_id == _VERSION
    assert native.action_ids == ("show_version",)
    assert api.action_ids == ("inventory",)
    assert cli_data == expected_cli
    assert api_data == ("LAB",)
    assert api_null == (None,)
    assert native.schema_identity.digest == _VERSION_DIGEST
    assert api.schema_identity.digest == _HTTP_DIGEST
    with pytest.raises(FrozenInstanceError):
        api.action_ids = ()
    assert (dict(ssh.resources), dict(http.resources)) == original_resources
    assert (
        prepared_set.deferred_checks
        == original_checks
        == (
            "CONNECTOR_CAPABILITIES",
            "PARSER_TEMPLATE_VALIDATION",
            "PARSER_INPUT_COMPATIBILITY",
            "FINGERPRINT_SEMANTICS",
            "OBSERVATION_SCHEMA_VALIDATION",
            "SCHEMA_IDENTITY",
            "ACTIVATION_GATE",
        )
    )
    for loaded in (ssh, http):
        lookup = prepared_set.lookup(loaded.definition.profile_id)
        assert lookup.status == "PREPARED"
        assert lookup.profile is loaded


@pytest.mark.parametrize(
    ("step", "code", "message"),
    [
        (0, "FEATURE_NOT_FOUND", "The selected Feature is not declared in the Profile."),
        (1, "ACTION_NOT_FOUND", "A selected Feature input Action is not declared in the Profile."),
        (
            2,
            "TEMPLATE_NOT_FOUND",
            "The selected Feature template is missing from the Profile snapshot.",
        ),
        (
            3,
            "SCHEMA_NOT_FOUND",
            "The selected Feature Schema is missing from the Profile snapshot.",
        ),
    ],
    ids=[
        "exact-feature-id",
        "action-before-resources",
        "template-before-schema",
        "schema-before-engine",
    ],
)
def test_local_resolution_precedes_engine_lookup(
    ssh: LoadedProfile, step: int, code: str, message: str
) -> None:
    candidate = LoadedProfile(
        definition=replace(ssh.definition, actions=ssh.definition.actions if step >= 2 else {}),
        resources={"version.template": ssh.resources["version.template"]} if step == 3 else {},
    )
    with pytest.raises(FeaturePreparationError) as raised:
        prepare_feature(
            candidate,
            feature_id=_VERSION.upper() if step == 0 else _VERSION,
            parser_registry=ParserRegistry(engines={}),
            max_template_resource_bytes=1,
        )
    assert raised.value.code == code
    assert raised.value.args == (message,)
    assert raised.value.__cause__ is raised.value.__context__ is None


def test_preparation_ignores_unselected_references_and_fingerprint(
    ssh: LoadedProfile, registry: ParserRegistry
) -> None:
    unrelated = replace(
        ssh.definition.features[_VERSION],
        feature_id=_DETAILS,
        inputs=("undeclared_action",),
        schema="absent.json",
    )
    candidate = replace(
        ssh,
        definition=replace(
            ssh.definition,
            features={**ssh.definition.features, _DETAILS: unrelated},
            fingerprint=FingerprintDefinition(action_id="undeclared_action", include=("Example",)),
        ),
    )
    feature = _prepare(candidate, registry)
    assert feature.schema_identity.digest == _VERSION_DIGEST


@pytest.mark.parametrize(
    "override", [{"loaded": None}, {"feature_id": ["wrong-shape"]}, {"parser_registry": {}}]
)
def test_invalid_preparation_argument_shapes_are_usage_errors(
    ssh: LoadedProfile, registry: ParserRegistry, override: dict[str, object]
) -> None:
    arguments = {
        "loaded": ssh,
        "feature_id": _VERSION,
        "parser_registry": registry,
        "max_template_resource_bytes": _LIMITS.max_resource_bytes,
    }
    with pytest.raises(NipStackCoreUsageError) as raised:
        prepare_feature(**(arguments | override))
    assert "wrong-shape" not in str(raised.value)


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("empty-registry", "ENGINE_UNAVAILABLE"),
        ("other-engine", "ENGINE_UNAVAILABLE"),
        ("empty-template", "INVALID_TEMPLATE"),
        ("invalid-body", "INVALID_TEMPLATE"),
        ("envelope-limit", "RESOURCE_LIMIT"),
        ("invalid-limit", "INVALID_ARGUMENT"),
    ],
)
def test_parser_preparation_failures_prevent_schema_preparation(
    ssh: LoadedProfile,
    registry: ParserRegistry,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    code: str,
) -> None:
    limit = len(ssh.resources["version.template"])
    if failure == "empty-registry":
        registry = ParserRegistry(engines={})
    elif failure == "other-engine":
        registry = ParserRegistry(engines={"jmespath": JMESPathParserEngine()})
    elif failure == "empty-template":
        ssh = replace(ssh, resources={**ssh.resources, "version.template": b""})
    elif failure == "invalid-body":
        ssh = replace(
            ssh, resources={**ssh.resources, "version.template": b"<template>\n?\n</template>"}
        )
    elif failure == "envelope-limit":
        limit -= 1
    else:
        limit = 0
    monkeypatch.setattr(pipeline, "prepare_observation_schema", _unexpected)
    with pytest.raises(ParserError) as raised:
        prepare_feature(
            ssh, feature_id=_VERSION, parser_registry=registry, max_template_resource_bytes=limit
        )
    assert raised.value.code == code


@pytest.mark.parametrize("resource", [b"", b'{"type":"string"}'])
def test_schema_failure_follows_successful_parser_preparation(
    ssh: LoadedProfile, registry: ParserRegistry, monkeypatch: pytest.MonkeyPatch, resource: bytes
) -> None:
    prepare_parser = Mock(wraps=pipeline.prepare_parser)
    monkeypatch.setattr(pipeline, "prepare_parser", prepare_parser)
    limit = len(ssh.resources["version.template"])
    with pytest.raises(ObservationSchemaError) as raised:
        prepare_feature(
            replace(ssh, resources={**ssh.resources, "version.json": resource}),
            feature_id=_VERSION,
            parser_registry=registry,
            max_template_resource_bytes=limit,
        )
    assert raised.value.code == "INVALID_SCHEMA"
    prepare_parser.assert_called_once()
    feature = prepare_feature(
        ssh,
        feature_id=_VERSION,
        parser_registry=registry,
        max_template_resource_bytes=limit,
    )
    assert feature.schema_identity.digest == _VERSION_DIGEST


@pytest.mark.parametrize(
    "artifacts",
    [
        {"inventory": _INVENTORY},
        _HTTP_INPUTS | {"extra": _artifact("extra", "null")},
        _HTTP_INPUTS | {"status": _INVENTORY},
        _HTTP_INPUTS | {"status": replace(_STATUS, content=None)},
        _HTTP_INPUTS | {"status": replace(_STATUS, content={"decoded": None})},
    ],
    ids=["missing", "extra", "mismatched-action", "masked", "non-text"],
)
def test_processing_preserves_the_exact_parser_input_boundary(
    http: LoadedProfile, registry: ParserRegistry, artifacts: Mapping[str, RawArtifact]
) -> None:
    feature = _prepare(http, registry, _DETAILS)
    with pytest.raises(ParserError) as raised:
        feature.process(artifacts)
    assert raised.value.code == "INVALID_INPUT"


def test_real_processing_order_identity_and_reuse_after_failures(
    http: LoadedProfile, registry: ParserRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared_schemas: list[PreparedObservationSchema] = []

    def observe_preparation(resource: bytes) -> PreparedObservationSchema:
        schema = _observation.prepare_observation_schema(resource)
        prepared_schemas.append(schema)
        return schema

    monkeypatch.setattr(pipeline, "prepare_observation_schema", observe_preparation)
    single = _prepare(http, registry)
    multi = _prepare(http, registry, _DETAILS)
    single_schema, multi_schema = prepared_schemas
    assert single.schema_identity is single_schema.identity
    identity = multi_schema.identity
    assert multi.schema_identity is identity
    monkeypatch.setattr(pipeline, "prepare_parser", _unexpected)
    monkeypatch.setattr(pipeline, "prepare_observation_schema", _unexpected)
    monkeypatch.setattr(jmespath_adapter, "prepare_expression", _unexpected)
    monkeypatch.setattr(_observation, "decode_schema", _unexpected)
    monkeypatch.setattr(_observation.rfc8785, "dumps", _unexpected)

    parsed: list[tuple[Mapping[str, RawArtifact], JSONDocument]] = []
    validated: list[JSONDocument] = []
    component_errors: list[Exception] = []
    parse = jmespath_adapter._PreparedJMESPathParser.parse
    validate = PreparedObservationSchema.validate

    def observe_parse(
        parser: jmespath_adapter._PreparedJMESPathParser,
        artifacts: Mapping[str, RawArtifact],
    ) -> JSONDocument:
        try:
            document = parse(parser, artifacts)
        except ParserError as error:
            component_errors.append(error)
            raise
        parsed.append((artifacts, document))
        return document

    def observe_validation(schema: PreparedObservationSchema, document: JSONDocument) -> None:
        assert document is parsed[-1][1]
        validated.append(document)
        try:
            validate(schema, document)
        except ObservationSchemaError as error:
            component_errors.append(error)
            raise

    monkeypatch.setattr(jmespath_adapter._PreparedJMESPathParser, "parse", observe_parse)
    monkeypatch.setattr(PreparedObservationSchema, "validate", observe_validation)
    failures = (
        ("status", "{", ParserError, "PARSE_FAILED", None),
        ("status", "false", ObservationSchemaError, "OBSERVATION_INVALID", "type"),
        ("status", " " * (8 * 1024**2) + "null", ParserError, "RESOURCE_LIMIT", None),
        (
            "inventory",
            json.dumps({"name": "LAB", "rows": [None] * 1000}),
            ObservationSchemaError,
            "RESOURCE_LIMIT",
            "enum",
        ),
    )
    shared_input = {"inventory": _INVENTORY}
    for action_id, content, error_type, code, keyword in failures:
        bad_inputs = _HTTP_INPUTS | {action_id: replace(_HTTP_INPUTS[action_id], content=content)}
        validation_count = len(validated)
        with pytest.raises(error_type) as raised:
            multi.process(bad_inputs)
        assert raised.value is component_errors[-1]
        assert raised.value.code == code
        if isinstance(raised.value, ObservationSchemaError):
            assert len(validated) == validation_count + 1
            assert raised.value.schema_keyword == keyword
        else:
            assert len(validated) == validation_count

        previous_counts = len(parsed), len(validated)
        assert single.process(shared_input) == ("LAB",)
        assert parsed[-1][0] is shared_input
        document = multi.process(_HTTP_INPUTS)
        assert parsed[-1][0] is _HTTP_INPUTS
        assert document is parsed[-1][1] is validated[-1]
        assert (len(parsed), len(validated)) == (previous_counts[0] + 2, previous_counts[1] + 2)
        assert document == _HTTP_OBSERVATION
        assert multi.schema_identity is identity
    assert _HTTP_INPUTS["inventory"] is _INVENTORY
    assert _INVENTORY.content == '{"name":"LAB","rows":[]}'
    assert _STATUS.content == "null"

    finished = _NOW + timedelta(seconds=1)
    result = FeatureResult(
        feature_id=multi.feature_id,
        status=FeatureStatus.SUCCESS,
        data=document,
        schema_identity=multi.schema_identity,
        started_at=_NOW,
        finished_at=finished,
        source_artifact_refs=[
            _HTTP_INPUTS[action_id].artifact_id for action_id in multi.action_ids
        ],
    )
    assert result.schema_identity is identity
    assert (result.started_at, result.finished_at) == (_NOW, finished)
    assert multi.action_ids == ("status", "inventory")
    assert result.source_artifact_refs == ("acquired-status", "acquired-inventory")
    assert result.data == document
    assert isinstance(result.data, MappingProxyType)
    assert isinstance(document, MappingProxyType)


@pytest.mark.parametrize(
    ("operation", "error"),
    [
        ("prepare_parser", ParserError("INVALID_TEMPLATE")),
        ("prepare_observation_schema", ObservationSchemaError("INVALID_SCHEMA")),
        ("prepare_observation_schema", RuntimeError("Unexpected implementation failure.")),
    ],
)
def test_preparation_propagates_component_exceptions_unchanged(
    ssh: LoadedProfile,
    registry: ParserRegistry,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    error: Exception,
) -> None:
    monkeypatch.setattr(pipeline, operation, Mock(side_effect=error))
    with pytest.raises(type(error)) as raised:
        _prepare(ssh, registry)
    assert raised.value is error


def test_invalid_parser_document_is_not_schema_nonconformity(
    http: LoadedProfile, registry: ParserRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    feature = _prepare(http, registry)
    monkeypatch.setattr(jmespath_adapter._PreparedJMESPathParser, "parse", Mock(return_value=42))
    with pytest.raises(NipStackCoreUsageError):
        feature.process({"inventory": _INVENTORY})


def test_unexpected_processing_fault_propagates_unchanged(
    http: LoadedProfile, registry: ParserRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    feature = _prepare(http, registry)
    failure = RuntimeError("Unexpected implementation failure.")
    monkeypatch.setattr(PreparedObservationSchema, "validate", Mock(side_effect=failure))
    with pytest.raises(RuntimeError) as raised:
        feature.process({"inventory": _INVENTORY})
    assert raised.value is failure
