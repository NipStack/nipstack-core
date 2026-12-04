"""Qualify snapshot, metering and compatibility with the actual parsers."""

import json
import subprocess
import sys
import weakref
from datetime import UTC, datetime
from types import MappingProxyType

import pytest
import rfc8785
from jsonschema import Draft202012Validator, FormatChecker
from referencing.exceptions import Unresolvable

from nipstack_core import NipStackCoreUsageError, RawArtifact
from nipstack_core.parsers._registry import ParserRegistry, prepare_parser
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.parsers.native._adapter import NativeParserEngine
from nipstack_core.validation import _observation, _snapshot
from nipstack_core.validation._errors import ObservationSchemaError
from nipstack_core.validation._observation import prepare_observation_schema

_OBJECT = {"type": "object", "additionalProperties": True}
_ARRAY = {"type": "array"}


def _prepare(schema):
    return prepare_observation_schema(json.dumps(schema).encode())


def _reject(prepared, observation, code):
    with pytest.raises(ObservationSchemaError) as caught:
        prepared.validate(observation)
    assert caught.value.code == code
    assert caught.value.__cause__ is caught.value.__context__ is None
    return caught.value


def _unexpected(*args, **kwargs):
    pytest.fail("A blocked operation was called")


@pytest.mark.parametrize(
    ("engine", "body", "text", "expected"),
    [
        (
            "native",
            "@section\nSoftware\n  version {{ version | required }}\n@end\n",
            "Software\n  version LAB\n",
            {"version": "LAB"},
        ),
        (
            "native",
            "@record\nport {{ name }}\n  mtu {{ mtu | INT | to_int }}\n@end\n",
            "port et1\n  mtu 1500\n",
            ({"name": "et1", "mtu": 1500},),
        ),
        ("jmespath", "{version: read.software}", '{"software":"LAB"}', {"version": "LAB"}),
        (
            "jmespath",
            "read.ports[].{name: name, mtu: mtu}",
            '{"ports":[{"name":"et1","mtu":1500}]}',
            ({"name": "et1", "mtu": 1500},),
        ),
    ],
)
def test_real_parser_frozen_objects_and_arrays(engine, body, text, expected):
    registry = ParserRegistry(
        engines={
            "native": NativeParserEngine(),
            "jmespath": JMESPathParserEngine(),
        }
    )
    resource = f"<template>\n{body.rstrip()}\n</template>\n".encode()
    parser = prepare_parser(
        registry.require(engine), action_ids=("read",), resource=resource, max_resource_bytes=1024
    )
    artifact = RawArtifact(
        artifact_id="synthetic-artifact",
        action_id="read",
        kind="synthetic_response",
        content_type="text/plain",
        content=text,
        acquired_at=datetime(2026, 1, 1, tzinfo=UTC),
        duration_ms=0,
    )
    document = parser.parse({"read": artifact})
    assert document == expected
    if isinstance(expected, tuple):
        assert isinstance(document, tuple)
        assert isinstance(document[0], MappingProxyType)
        schema = {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "mtu"],
                "properties": {
                    "name": {"type": "string"},
                    "mtu": {"type": "integer", "minimum": 576},
                },
            },
        }
    else:
        assert isinstance(document, MappingProxyType)
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["version"],
            "properties": {"version": {"type": "string"}},
        }
    assert _prepare(schema).validate(document) is None
    assert document == expected


def test_typed_dynamic_mapping_with_ip_formats_and_nullable_values(monkeypatch):
    monkeypatch.setitem(FormatChecker.checkers, "date-time", (_unexpected, ()))
    routes = _prepare(
        {
            **_OBJECT,
            "propertyNames": {"minLength": 1, "maxLength": 20},
            "additionalProperties": {
                "type": ["array", "null"],
                "minItems": 1,
                "maxItems": 3,
                "items": {
                    "type": "object",
                    "required": ["v4", "v6"],
                    "additionalProperties": False,
                    "minProperties": 2,
                    "maxProperties": 3,
                    "properties": {
                        "v4": {"type": "string", "format": "ipv4"},
                        "v6": {"type": "string", "format": "ipv6"},
                        "metric": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 65535,
                            "exclusiveMinimum": 1,
                            "exclusiveMaximum": 100,
                            "multipleOf": 2.0,
                        },
                    },
                },
            },
        }
    )
    route = {"v4": "192.0.2.1", "v6": "2001:db8::1", "metric": 2}
    routes.validate({"default": (route,), "management": None})
    routes.validate({})
    for rejected in (
        {"": [route]},
        {"default": []},
        {"default": [{}]},
        {"default": [route | {"v4": "192.0.2.1/24"}]},
        {"default": [route | {"v6": "fe80::1%site"}]},
        {"default": [route | {"metric": True}]},
        {"default": [route | {"metric": 3}]},
        {"default": [route | {"metric": 100}]},
        {"default": [route | {"extra": "value"}]},
    ):
        _reject(routes, rejected, "OBSERVATION_INVALID")


def test_prefix_items_boolean_schemas_and_nested_literal_equality():
    prepared = _prepare(
        {
            "type": "array",
            "prefixItems": [
                {"const": {"v": [True, 1]}},
                {"enum": [{"v": [None, 1]}, {"v": []}]},
            ],
            "items": False,
        }
    )
    prepared.validate([])
    prepared.validate((MappingProxyType({"v": (True, 1.0)}), {"v": [None, 1.0]}))
    for rejected in (
        [{"v": [1, True]}],
        [{"v": [True, 1]}, {"v": [None, True]}],
        [{"v": [True, 1]}, {"v": []}, None],
    ):
        _reject(prepared, rejected, "OBSERVATION_INVALID")


@pytest.mark.parametrize(
    "document",
    [
        42,
        "not a document",
        None,
        [b"raw"],
        [set()],
        {1: "not a string key"},
        {"\ud800": None},
        ["\udfff"],
        [float("inf")],
        {"key": float("nan")},
    ],
)
def test_non_document_is_a_usage_error_before_upstream_validation(monkeypatch, document):
    prepared = _prepare(_ARRAY)
    monkeypatch.setattr(_observation.validators, "extend", _unexpected)
    with pytest.raises(NipStackCoreUsageError) as caught:
        prepared.validate(document)
    assert "not a string key" not in repr(caught.value)
    assert caught.value.__cause__ is caught.value.__context__ is None


def test_cycles_are_not_confused_with_shared_subtrees(monkeypatch):
    prepared = _prepare(_ARRAY)
    shared = [None]
    monkeypatch.setattr(_snapshot, "_MAX_VALUES", 5)
    prepared.validate([shared, shared])
    _reject(prepared, [shared, shared, None], "RESOURCE_LIMIT")
    shared.append(shared)
    with pytest.raises(NipStackCoreUsageError, match="cycles"):
        prepared.validate([shared])


def test_snapshot_container_depth_64_and_65():
    prepared = _prepare(_ARRAY)
    nested = None
    for _ in range(64):
        nested = [nested]
    prepared.validate(nested)
    _reject(prepared, [nested], "RESOURCE_LIMIT")


def test_snapshot_one_million_value_occurrences_counts_null_and_root():
    prepared = _prepare(_ARRAY)
    values = (None,) * 999_999
    prepared.validate(values)
    _reject(prepared, (*values, None), "RESOURCE_LIMIT")


def test_snapshot_compact_size_includes_utf8_keys_and_escapes():
    prepared = _prepare(_OBJECT)
    # {"\u00e9":""} uses 9 bytes; quote/newline consume 4 escaped bytes.
    remaining = 8_388_608 - 13
    text = '"\n' + "\u00e9" * (remaining // 2) + "x" * (remaining % 2)
    prepared.validate({"\u00e9": text})
    _reject(prepared, {"\u00e9": text + "x"}, "RESOURCE_LIMIT")


def test_signed_integer_budget_with_minimum_interpreter_setting():
    script = """
import sys
from nipstack_core.validation._errors import ObservationSchemaError
from nipstack_core.validation._observation import prepare_observation_schema

assert sys.get_int_max_str_digits() == sys.int_info.str_digits_check_threshold == 640
prepared = prepare_observation_schema(b'{"type":"array","items":{"type":"integer","multipleOf":2}}')
for sign in (-1, 1):
    prepared.validate([sign * (10**640 - 2)])
    try:
        prepared.validate([sign * 10**640])
    except ObservationSchemaError as exc:
        assert exc.code == "RESOURCE_LIMIT" and exc.__context__ is None
    else:
        raise AssertionError("A 641-digit integer was accepted")
assert sys.get_int_max_str_digits() == 640
"""
    subprocess.run(
        [sys.executable, "-I", "-X", "int_max_str_digits=640", "-c", script],
        check=True,
    )


@pytest.mark.parametrize(
    ("schema", "doc", "cost", "last_keyword", "success"),
    [
        ({**_OBJECT, "properties": {"a": True, "b": False}}, {}, 5, "properties", True),
        ({**_OBJECT, "required": ["a", "b"]}, {"a": 1, "b": 2}, 7, "required", True),
        (_OBJECT, {"a": 1, "b": 2}, 4, "additionalProperties", True),
        (
            {**_OBJECT, "properties": {"a": True}, "additionalProperties": False},
            {"a": 1},
            5,
            "properties",
            True,
        ),
        (
            {**_OBJECT, "additionalProperties": {"type": "number"}},
            {"a": 1, "b": 2},
            8,
            "type",
            True,
        ),
        ({**_OBJECT, "propertyNames": {"minLength": 1}}, {"a": 1, "b": 2}, 9, "minLength", True),
        ({**_ARRAY, "items": True}, [0, 0, 0], 5, "items", True),
        ({**_ARRAY, "prefixItems": [True], "items": False}, [0, 0, 0], 6, "items", False),
        ({**_ARRAY, "prefixItems": [True, True, True]}, [0], 3, "prefixItems", True),
        ({**_ARRAY, "allOf": [True, {"title": "not a handler"}, True]}, [], 5, "allOf", True),
        ({**_OBJECT, "enum": [{"a": [1, True]}, {"b": None}]}, {"a": [1, True]}, 12, "enum", True),
        ({**_OBJECT, "const": {"a": [1, True]}}, {"a": [1, True]}, 9, "const", True),
    ],
)
def test_keyword_reservations_debit_exactly(monkeypatch, schema, doc, cost, last_keyword, success):
    prepared = _prepare(schema)
    monkeypatch.setattr(_observation, "_MAX_VALIDATION_WORK", cost)
    if success:
        prepared.validate(doc)
    else:
        _reject(prepared, doc, "OBSERVATION_INVALID")
    monkeypatch.setattr(_observation, "_MAX_VALIDATION_WORK", cost - 1)
    assert _reject(prepared, doc, "RESOURCE_LIMIT").schema_keyword == last_keyword


@pytest.mark.parametrize(
    ("child", "cost"),
    [
        ({"properties": {"a": True}, "additionalProperties": True}, 5),
        ({"required": ["a"], "additionalProperties": True}, 5),
        ({"additionalProperties": {"const": [1, 2, 3]}}, 4),
        ({"propertyNames": {"minLength": 1}, "additionalProperties": False}, 5),
        ({"items": False}, 4),
        ({"prefixItems": [False, False]}, 4),
    ],
)
def test_inapplicable_type_costs_only_the_base_unit(monkeypatch, child, cost):
    prepared = _prepare({**_ARRAY, "items": child})
    monkeypatch.setattr(_observation, "_MAX_VALIDATION_WORK", cost)
    prepared.validate([None])
    monkeypatch.setattr(_observation, "_MAX_VALIDATION_WORK", cost - 1)
    _reject(prepared, [None], "RESOURCE_LIMIT")


@pytest.mark.parametrize("explicit_dialect", [False, True])
def test_counter_shares_work_through_nested_refs_and_allof(monkeypatch, explicit_dialect):
    schema = {
        "$ref": "#/$defs/bundle",
        "$defs": {
            "bundle": {
                "type": "object",
                "properties": {"rows": {"$ref": "#/$defs/rows"}, "kind": {"enum": ["if", "route"]}},
                "required": ["kind", "rows"],
                "additionalProperties": {"const": {"x": [1, True]}},
                "propertyNames": {"minLength": 1},
            },
            "rows": {
                "allOf": [
                    {
                        "type": "array",
                        "prefixItems": [{"$ref": "#/$defs/row"}],
                        "items": {"$ref": "#/$defs/row"},
                    },
                    {"type": "array", "minItems": 2},
                ]
            },
            "row": {"type": "integer"},
        },
    }
    if explicit_dialect:
        schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    prepared = _prepare(schema)
    data = {"rows": (7, 11, 13), "kind": "if", "other": {"x": (1, True)}}
    monkeypatch.setattr(_observation, "_MAX_VALIDATION_WORK", 49)
    prepared.validate(data)
    monkeypatch.setattr(_observation, "_MAX_VALIDATION_WORK", 48)
    assert _reject(prepared, data, "RESOURCE_LIMIT").schema_keyword == "minLength"
    monkeypatch.setattr(_observation, "_MAX_VALIDATION_WORK", 49)
    prepared.validate(data)


def test_default_four_million_ceiling_predebits_and_prepared_schema_recovers(monkeypatch):
    # Root type (1), items (1,000), 999 enum calls (4,002 each), root const (1,001).
    good = [None] * 999
    schema = {**_ARRAY, "items": {"enum": [None, [0] * 3999]}, "const": good}
    at_limit = _prepare(schema)
    first_excess = _prepare(schema | {"minItems": 1})
    monkeypatch.setattr(_observation, "decode_schema", _unexpected)
    monkeypatch.setattr(rfc8785, "dumps", _unexpected)
    monkeypatch.setitem(Draft202012Validator.VALIDATORS, "minItems", _unexpected)

    original_identity = at_limit.identity
    at_limit.validate(good)
    _reject(at_limit, [False], "OBSERVATION_INVALID")
    _reject(at_limit, [*good, None], "RESOURCE_LIMIT")
    assert _reject(first_excess, good, "RESOURCE_LIMIT").schema_keyword == "minItems"
    at_limit.validate(good)
    assert at_limit.identity is original_identity


def test_fail_fast_exposes_single_sanitized_keyword_and_no_mutation(monkeypatch):
    prepared = _prepare(
        {
            **_OBJECT,
            "required": ["missing-synthetic"],
            "maxProperties": 0,
            "title": "Synthetic example",
            "description": "Annotation only",
            "$comment": "No observation changes",
            "deprecated": True,
            "examples": [{"x": "y"}],
            "default": {"x": "y"},
        }
    )
    monkeypatch.setitem(Draft202012Validator.VALIDATORS, "maxProperties", _unexpected)
    doc = {"secret-synthetic": ["payload-synthetic"]}
    error = _reject(prepared, doc, "OBSERVATION_INVALID")
    assert str(error) == "The observation does not conform to its Schema."
    assert error.schema_keyword == "required"
    assert "synthetic" not in repr(error)
    assert doc == {"secret-synthetic": ["payload-synthetic"]}


def test_prepared_state_does_not_retain_observations():
    class Dict(dict):
        pass

    prepared = _prepare(_OBJECT)
    object_reference = Dict({"x": ["unchanged"]})
    lifetime = weakref.ref(object_reference)
    prepared.validate(object_reference)
    del object_reference
    assert lifetime() is None


def test_reference_failure_after_preparation_is_a_sanitized_invariant_failure(monkeypatch):
    prepared = _prepare(
        {
            "$defs": {"target": _ARRAY},
            "$ref": "#/$defs/target",
        }
    )

    def broken_lookup(*args):
        raise Unresolvable(ref="synthetic-sensitive-reference")

    monkeypatch.setattr(type(_observation._REGISTRY.resolver()), "lookup", broken_lookup)
    with pytest.raises(RuntimeError, match="prepared Observation Schema") as caught:
        prepared.validate([])
    assert "synthetic-sensitive-reference" not in str(caught.value)
    assert caught.value.__context__ is caught.value.__cause__ is None


def test_unexpected_library_failure_is_not_an_observation_error(monkeypatch):
    prepared = _prepare(_ARRAY)

    def broken_keyword(*args):
        raise LookupError("internal implementation bug")

    monkeypatch.setitem(Draft202012Validator.VALIDATORS, "type", broken_keyword)
    with pytest.raises(LookupError, match="internal implementation bug"):
        prepared.validate([])
