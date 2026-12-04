"""Offline preparation, reference and A3 qualification for Observation Schemas."""

import builtins
import io
import json
import os
import socket
import struct
import urllib.request
from hashlib import sha256

import pytest
import rfc8785
from jsonschema import FormatChecker
from referencing.exceptions import NoSuchResource

from nipstack_core.validation import _observation, _schema
from nipstack_core.validation._errors import ObservationSchemaError
from nipstack_core.validation._observation import prepare_observation_schema

_DIALECT = "https://json-schema.org/draft/2020-12/schema"
_OBJECT = {"type": "object", "additionalProperties": True}
_ASCII = (
    b'{"additionalProperties":false,"properties":{"version":{"type":"string"}},'
    b'"required":["version"],"type":"object"}'
)
_ASCII_DIGEST = "sha256:9fd4e5c53eb218ea17b297b3883c176272799e3297905709d56959a88903ac50"


def _encoded(schema):
    return json.dumps(schema, ensure_ascii=False).encode()


def _prepare(schema):
    return prepare_observation_schema(_encoded(schema))


def _reject(schema, code="INVALID_SCHEMA"):
    with pytest.raises(ObservationSchemaError) as caught:
        _prepare(schema)
    assert caught.value.code == code
    assert caught.value.__cause__ is caught.value.__context__ is None


@pytest.mark.parametrize(
    "source",
    [
        b"\xef\xbb\xbf{}",
        b'{"description":"synthetic-\xff"}',
        b'{"type":"object",}',
        b'{"type":"array","default":{"name":1,"\\u006eame":2}}',
        b'{"type":"array","default":{ "\\ud800":1}}',
        b'{"type":"array","const":["\\udfff"]}',
        b'{"type":"array","default":"bad\\q"}',
        b'{"type":"array","default":[NaN]}',
        b'{"type":"array","default":-Infinity}',
        b'{"type":"array","default":Infinity}',
    ],
)
def test_rejects_bad_json_anywhere_without_source_exception(source):
    with pytest.raises(ObservationSchemaError) as caught:
        prepare_observation_schema(source)
    error = caught.value
    assert error.code == "INVALID_SCHEMA"
    assert "synthetic" not in repr(error)
    assert error.__cause__ is error.__context__ is None


@pytest.mark.parametrize(
    "schema",
    [
        True,
        False,
        None,
        "array",
        [],
        {},
        {"type": "null"},
        {"type": "integer"},
        {"type": ["array", "object"], "additionalProperties": True},
        {"allOf": [{"type": "array"}]},
        {"type": "array", "$schema": _DIALECT + "#"},
        {"type": "array", "minItems": -1},
        {"type": "array", "typex": "synthetic-key"},
        {"type": "array", "$defs": {"unused": {"minLength": -1}}},
        {"$defs": {"target": {"type": "array"}}, "$ref": "#/$defs/target", "maxItems": 3},
        {"$defs": {"target": True}, "$ref": "#/$defs/target"},
        {"$defs": {"target": {"type": "number"}}, "$ref": "#/$defs/target"},
        {"type": "array", "items": {"$schema": _DIALECT}},
        {"type": "array", "$defs": {"unused": {"$defs": {}}}},
    ],
)
def test_rejects_invalid_roots_and_meta_schema_shapes(schema):
    _reject(schema)


@pytest.mark.parametrize(
    "keyword",
    [
        "pattern",
        "patternProperties",
        "uniqueItems",
        "anyOf",
        "oneOf",
        "not",
        "if",
        "then",
        "else",
        "dependentRequired",
        "dependentSchemas",
        "contains",
        "minContains",
        "maxContains",
        "unevaluatedProperties",
        "unevaluatedItems",
        "$id",
        "$anchor",
        "$dynamicRef",
        "$dynamicAnchor",
        "$recursiveRef",
        "$recursiveAnchor",
        "$vocabulary",
        "definitions",
        "readOnly",
        "writeOnly",
        "contentSchema",
        "x-synthetic",
    ],
)
def test_unknown_or_deferred_keywords_rejected_at_schema_positions_only(keyword):
    _reject({"type": "array", "$defs": {"unused": {keyword: False}}})
    prepared = _prepare(
        {
            **_OBJECT,
            "$defs": {keyword: True},
            "properties": {keyword: {"const": {keyword: False}}},
            "default": {keyword: False},
            "examples": [{keyword: False}],
        }
    )
    prepared.validate({keyword: {keyword: False}})


@pytest.mark.parametrize(
    "node",
    [
        {"type": "object"},
        {"type": ["null", "object"]},
        {"properties": {}},
        {"required": ["key"]},
        {"propertyNames": {"minLength": 1}},
        {"minProperties": 0},
        {"maxProperties": 5},
    ],
)
def test_requires_own_property_policy_in_allof_and_untyped_object_subschemas(node):
    _reject({**_OBJECT, "allOf": [node]})
    prepared = _prepare({"type": "array", "items": {**node, "additionalProperties": True}})
    prepared.validate([{"key": "value"}])
    if "type" not in node:
        prepared.validate([None])


def test_closed_branch_does_not_inherit_properties_from_other_branches():
    prepared = _prepare(
        {
            **_OBJECT,
            "allOf": [
                {"properties": {"key": True}, "additionalProperties": True},
                {"additionalProperties": False},
            ],
        }
    )
    prepared.validate({})
    with pytest.raises(ObservationSchemaError, match="does not conform"):
        prepared.validate({"key": "value"})


@pytest.mark.parametrize("value", ["date-time", "made-up", ["ipv4"], 3])
def test_unsupported_formats_are_not_silently_ignored(value):
    _reject({"type": "array", "items": {"format": value}})


@pytest.mark.parametrize("value", [0, -1, 0.1, True, "2", None])
def test_multiple_of_divisor_must_be_positive_integral(value):
    _reject({"type": "array", "items": {"multipleOf": value}})


def test_official_meta_schema_does_not_depend_on_optional_format_checkers(monkeypatch):
    for name in ("uri", "uri-reference"):
        monkeypatch.setitem(FormatChecker.checkers, name, (_unexpected, ()))
    _prepare(
        {
            "$schema": _DIALECT,
            "$defs": {"target": {"type": "array"}},
            "$ref": "#/$defs/target",
        }
    ).validate([])


@pytest.mark.parametrize(
    ("name", "ref"),
    [
        ("ascii", "#/$defs/ascii"),
        ("a/b", "#/$defs/a~1b"),
        ("a/b", "#/$defs/a%7E1b"),
        ("a~b", "#/$defs/a~0b"),
        ("~1", "#/$defs/~01"),
        ("%2F", "#/$defs/%252F"),
        ("", "#/$defs/"),
        ("\u00e9", "#/%24defs%2F%c3%a9"),
        ("e\u0301", "#/$defs/e%cc%81"),
        ("\U0001f600", "#/$defs/%F0%9F%98%80"),
        ("x# y", "#/$defs/x%23%20y"),
        ("$schema", "#/$defs/$schema"),
    ],
)
def test_preflight_names_match_actual_local_resolution(name, ref):
    definitions = {"\u00e9": False, "e\u0301": False}
    definitions[name] = {"type": "array", "items": {"const": "matched"}}
    prepared = _prepare(
        {
            "$schema": _DIALECT,
            "$defs": definitions | {"wrapper": {"$ref": ref, "title": "Wrapper"}},
            "$ref": "#/$defs/wrapper",
        }
    )
    prepared.validate(["matched"])
    with pytest.raises(ObservationSchemaError) as caught:
        prepared.validate(["other"])
    assert caught.value.code == "OBSERVATION_INVALID"
    assert caught.value.schema_keyword == "const"


@pytest.mark.parametrize(
    "ref",
    [
        "https://example.invalid/synthetic-sensitive",
        _DIALECT,
        "file:///synthetic-sensitive",
        "synthetic-sensitive.json",
        "#",
        "#anchor",
        "#%2F$defs/present",
        "#/$defs/missing",
        "#/properties/x",
        "#/$defs/a%2Fb",
        "#/$defs/x%2",
        "#/$defs/%FF",
        "#/$defs/%ZZ",
        "#/$defs/~2",
        "#/$defs/x#y",
        "#/$defs/a b",
        "#/$defs/\u00e9",
    ],
)
def test_validates_references_in_unused_defs_before_canonicalization(monkeypatch, ref):
    monkeypatch.setattr(rfc8785, "dumps", _unexpected)
    with pytest.raises(ObservationSchemaError) as caught:
        _prepare(
            {
                "type": "array",
                "$defs": {
                    "present": True,
                    "a/b": True,
                    "%ZZ": True,
                    "\ufffd": True,
                    "~2": True,
                    "a b": True,
                    "x#y": True,
                    "\u00e9": True,
                    "unused": {"$ref": ref},
                },
            }
        )
    assert caught.value.code == "INVALID_SCHEMA"
    assert caught.value.schema_keyword == "$ref"
    assert ref not in str(caught.value)
    assert caught.value.__cause__ is caught.value.__context__ is None


def _unexpected(*args, **kwargs):
    pytest.fail("I/O or a blocked operation was called")


def test_preparation_and_validation_perform_no_reference_io_after_import(monkeypatch):
    resource = b'{"$ref":"#/$defs/root","$defs":{"root":{"type":"array","items":true}}}'
    with monkeypatch.context() as patch:
        for module, attribute in (
            (builtins, "open"),
            (io, "open"),
            (os, "open"),
            (socket, "socket"),
            (urllib.request, "urlopen"),
        ):
            patch.setattr(module, attribute, _unexpected)
        with pytest.raises(NoSuchResource):
            _observation._REGISTRY.get_or_retrieve("https://example.invalid/missing")
        prepare_observation_schema(resource).validate(["ok"])


def test_source_size_and_lexical_depth_are_checked_before_json_loads(monkeypatch):
    prefix = b'{"type":"array","description":"'
    suffix = b'"}'
    padding = 65_536 - len(prefix) - len(suffix)
    source = prefix + b"\xc3\xa9" * (padding // 2) + b"x" * (padding % 2) + suffix
    escaped = json.dumps(r"\"[" * 64).encode()
    depth_32 = b'{"type":"array","default":' + b"[" * 31 + escaped + b"]" * 31 + b"}"
    depth_33 = depth_32.replace(b":" + b"[", b":[[", 1)[:-1] + b"]}"
    prepare_observation_schema(source).validate([])
    prepare_observation_schema(depth_32).validate([])
    monkeypatch.setattr(_schema.json, "loads", _unexpected)
    for rejected in (source + b" ", depth_33):
        with pytest.raises(ObservationSchemaError) as caught:
            prepare_observation_schema(rejected)
        assert caught.value.code == "RESOURCE_LIMIT"


@pytest.mark.parametrize(
    ("keyword", "allowed", "excess"),
    [
        ("allOf", [True] * 8, True),
        ("prefixItems", [True] * 32, True),
        ("enum", [[i] for i in range(32)], [32]),
        ("required", [f"p{i}" for i in range(128)], "p128"),
    ],
)
def test_schema_array_budgets_are_inclusive(keyword, allowed, excess):
    root = _OBJECT if keyword == "required" else {"type": "array"}
    _prepare(root | {keyword: allowed})
    _reject(root | {keyword: [*allowed, excess]}, "RESOURCE_LIMIT")


@pytest.mark.parametrize(
    ("schema", "code"),
    [
        ({"type": "array", "minItems": -1}, "INVALID_SCHEMA"),
        ({"type": "array", "allOf": [True] * 9}, "RESOURCE_LIMIT"),
    ],
)
def test_invalid_meta_schema_or_budget_never_reaches_canonicalization(monkeypatch, schema, code):
    monkeypatch.setattr(rfc8785, "dumps", _unexpected)
    _reject(schema, code)


def test_schema_position_and_reference_occurrence_budgets():
    # Root + 511 Boolean positions. None are application edges.
    definitions = {f"x{i}": False for i in range(511)}
    root = {"type": "array", "$defs": definitions}
    _prepare(root).validate([])
    _reject(root | {"$defs": definitions | {"extra": True}}, "RESOURCE_LIMIT")

    refs = {f"x{i}": {"$ref": "#/$defs/target"} for i in range(128)}
    root = {"type": "array", "$defs": refs | {"target": True}}
    _prepare(root).validate([])
    _reject(root | {"$ref": "#/$defs/target"}, "RESOURCE_LIMIT")


def test_unused_definition_depth_and_cycles():
    definitions = {"leaf": True}
    target = "leaf"
    for i in range(31):
        definitions[str(i)] = {"$ref": f"#/$defs/{target}"}
        target = str(i)
    root = {"type": "array", "$defs": definitions}
    _prepare(root).validate([])
    _reject(root | {"$ref": f"#/$defs/{target}"}, "RESOURCE_LIMIT")  # root + 32 nodes
    cycle = {"x": {"$ref": "#/$defs/y"}, "y": {"$ref": "#/$defs/x"}}
    _reject({"type": "array", "$defs": cycle})
    _reject({"type": "array", "$defs": cycle, "$ref": "#/$defs/x"})


def test_expansion_counts_repeated_use_not_distinct_vertices():
    # Each step adds a parent, two ref nodes and two applications of the previous tree.
    definitions = {"0": True}
    for i in range(9):
        definitions[str(i + 1)] = {"allOf": [{"$ref": f"#/$defs/{i}"}] * 2}
    # E(9) = 2,045. Application of ref + true under the root yields 2,048.
    root = {"type": "array", "$defs": definitions, "allOf": [{"$ref": "#/$defs/9"}, True]}
    _prepare(root).validate([])
    _reject(root | {"allOf": [*root["allOf"], True]}, "RESOURCE_LIMIT")


def test_ascii_reference_and_identity_depends_on_complete_decoded_content():
    assert prepare_observation_schema(_ASCII).identity.digest == _ASCII_DIGEST
    assert prepare_observation_schema(_ASCII).identity.algorithm == "schema-c14n-v1"
    baseline = json.loads(_ASCII)
    reordered = {key: baseline[key] for key in reversed(baseline)}
    assert _prepare(reordered).identity.digest == _ASCII_DIGEST
    assert _prepare(baseline | {"$schema": _DIALECT}).identity.digest != _ASCII_DIGEST
    assert _prepare(baseline | {"description": "Annotation"}).identity.digest != _ASCII_DIGEST
    assert _prepare(baseline | {"$defs": {"unused": True}}).identity.digest != _ASCII_DIGEST
    assert (
        _prepare(baseline | {"examples": [1, 2]}).identity
        != _prepare(baseline | {"examples": [2, 1]}).identity
    )
    assert (
        _prepare(baseline | {"description": "\u00e9"}).identity
        != _prepare(baseline | {"description": "e\u0301"}).identity
    )
    refs = {**baseline, "$defs": {"x": True}}
    assert (
        _prepare(refs | {"$ref": "#/$defs/x"}).identity
        != _prepare(refs | {"$ref": "#/$defs/%78"}).identity
    )


def test_canonical_utf8_against_independently_specified_bytes(monkeypatch):
    source = (
        rb'{"type":"object","additionalProperties":true,"examples":[{"\ue000":1.0,'
        rb'"\ud83d\ude00":-0.0,"e\u0301":-1e-400,"\u00e9":333333333.33333329,'
        rb'"escaped":"\u000f\n\/\"\\","tiny":5e-324},[2,1]]}'
    )
    canonical = (
        '{"additionalProperties":true,"examples":[{'
        r'"escaped":"\u000f\n/\"\\",'
        '"e\u0301":0,"tiny":5e-324,'
        '"\u00e9":333333333.3333333,"\U0001f600":0,"\ue000":1},[2,1]],"type":"object"}'
    ).encode()
    dumps = rfc8785.dumps
    seen = []

    def record(value):
        result = dumps(value)
        seen.append(result)
        return result

    monkeypatch.setattr(rfc8785, "dumps", record)
    prepared = prepare_observation_schema(source)
    prepared.validate({})
    assert seen == [canonical]
    assert prepared.identity.digest == "sha256:" + sha256(canonical).hexdigest()


@pytest.mark.parametrize(
    ("binary_hex", "expected"),
    [
        ("8000000000000000", b"0"),
        ("0000000000000001", b"5e-324"),
        ("4340000000000000", b"9007199254740992"),
        ("4430000000000000", b"295147905179352830000"),
        ("44b52d02c7e14af6", b"1e+23"),
        ("7fefffffffffffff", b"1.7976931348623157e+308"),
    ],
)
def test_rfc_8785_appendix_b_library_vectors(binary_hex, expected):
    (number,) = struct.unpack(">d", bytes.fromhex(binary_hex))
    assert rfc8785.dumps(number) == expected


@pytest.mark.parametrize(
    ("spellings", "value"),
    [
        ((b"1", b"1.0", b"1e0"), 1),
        ((b"0", b"-0", b"-0.0", b"1e-400", b"-1e-400"), 0),
        ((b"9007199254740991", b"9007199254740991.0", b"9007199254740990.9"), 9007199254740991),
        ((b"-9007199254740991", b"-9.007199254740991e15"), -9007199254740991),
        ((b"5e-324",), 5e-324),
    ],
)
def test_validation_and_hash_use_same_binary64_decoded_value(spellings, value):
    ids = set()
    for spelling in spellings:
        prepared = prepare_observation_schema(
            b'{"type":"array","items":{"const":' + spelling + b"}}"
        )
        prepared.validate([value])
        ids.add(prepared.identity)
        with pytest.raises(ObservationSchemaError, match="does not conform"):
            prepared.validate([value + 1])
    assert len(ids) == 1


@pytest.mark.parametrize(
    "token",
    [
        b"9007199254740992",
        b"9007199254740992.0",
        b"9007199254740993e0",
        b"9007199254740991.5",
        b"-9007199254740992",
        b"-9.007199254740992e15",
        b"1e400",
        b"9" * 5000,
    ],
)
def test_a3_domain_applies_even_in_annotations_before_hashing(monkeypatch, token):
    monkeypatch.setattr(rfc8785, "dumps", _unexpected)
    with pytest.raises(ObservationSchemaError) as caught:
        prepare_observation_schema(b'{"type":"array","examples":[{"value":' + token + b"}]}")
    assert caught.value.code == "INVALID_SCHEMA"
    assert caught.value.__cause__ is caught.value.__context__ is None


def test_multiple_of_underflow_is_not_a_positive_divisor():
    with pytest.raises(ObservationSchemaError) as caught:
        prepare_observation_schema(b'{"type":"array","items":{"multipleOf":1e-400}}')
    assert caught.value.schema_keyword == "multipleOf"
