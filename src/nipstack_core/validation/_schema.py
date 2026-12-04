"""Strict Schema decoding, supported positions and bounded local references."""

import json
import re
from collections import deque
from math import isfinite
from typing import TypeAlias
from urllib.parse import unquote_to_bytes

from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.json_data import JSONValue, _validate_json_string

from ._errors import ObservationSchemaError

_Schema: TypeAlias = dict[str, JSONValue]
_Node: TypeAlias = _Schema | bool

_DIALECT = "https://json-schema.org/draft/2020-12/schema"
_STRUCTURE = frozenset({"$schema", "$defs"})
_ANNOTATIONS = frozenset({"$comment", "title", "description", "default", "examples", "deprecated"})
_OBJECT_KEYWORDS = frozenset(
    {
        "properties",
        "required",
        "additionalProperties",
        "propertyNames",
        "minProperties",
        "maxProperties",
    }
)
_KEYWORDS = (
    _STRUCTURE
    | _ANNOTATIONS
    | _OBJECT_KEYWORDS
    | {
        "$ref",
        "type",
        "const",
        "enum",
        "allOf",
        "items",
        "prefixItems",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "format",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
    }
)
_FORMATS = ("ipv4", "ipv6")
_ARRAY_LIMITS = {"allOf": 8, "enum": 32, "prefixItems": 32, "required": 128}
_MAX_SCHEMA_BYTES = 64 * 1024
_MAX_SOURCE_DEPTH = 32
_MAX_POSITIONS = 512
_MAX_REFERENCES = 128
_MAX_GRAPH_DEPTH = 32
_MAX_EXPANSION = 2048
_MAX_SAFE_INT = 2**53 - 1
_JSON_MARKER = re.compile(r'["\\{}\[\]]')
_URI_FRAGMENT = re.compile(r"(?:[A-Za-z0-9._~!$&'()*+,;=:@/?-]|%[0-9A-Fa-f]{2})+")
_INVALID_TILDE = re.compile(r"~(?![01])")


def decode_schema(source: bytes) -> _Schema:
    if not isinstance(source, bytes):
        raise NipStackCoreUsageError("An Observation Schema resource must be bytes.")
    if len(source) > _MAX_SCHEMA_BYTES:
        raise ObservationSchemaError("RESOURCE_LIMIT")
    try:
        text = source.decode("utf-8")
        _check_source_depth(text)
        document: object = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_int=_safe_integer,
            parse_float=_binary64,
        )
        _check_unicode(document)
    except (UnicodeDecodeError, json.JSONDecodeError, NipStackCoreUsageError):
        pass
    else:
        if isinstance(document, dict):
            return document
    raise ObservationSchemaError("INVALID_SCHEMA")


def _check_source_depth(text: str) -> None:
    depth = 0
    in_string = False
    skip_until = 0
    for match in _JSON_MARKER.finditer(text):
        if match.start() < skip_until:
            continue
        mark = match[0]
        if mark == '"':
            in_string = not in_string
        elif in_string:
            if mark == "\\":
                skip_until = match.start() + 2
        elif mark in "[{":
            depth += 1
            if depth > _MAX_SOURCE_DEPTH:
                raise ObservationSchemaError("RESOURCE_LIMIT")
        elif mark in "]}":
            depth -= 1


def _unique_object(pairs: list[tuple[str, JSONValue]]) -> _Schema:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ObservationSchemaError("INVALID_SCHEMA")
    return result


def _reject_constant(_: str) -> object:
    raise ObservationSchemaError("INVALID_SCHEMA")


def _safe_integer(token: str) -> int:
    if len(token) - token.startswith("-") <= 16:
        value = int(token)
        if -_MAX_SAFE_INT <= value <= _MAX_SAFE_INT:
            return value
    raise ObservationSchemaError("INVALID_SCHEMA")


def _binary64(token: str) -> int | float:
    value = float(token)
    if isfinite(value):
        if not value.is_integer():
            return value
        if -_MAX_SAFE_INT <= value <= _MAX_SAFE_INT:
            return int(value)
    raise ObservationSchemaError("INVALID_SCHEMA")


def _check_unicode(value: object) -> None:
    if isinstance(value, str):
        _validate_json_string(value)
    elif isinstance(value, dict):
        for key, child in value.items():
            _validate_json_string(key)
            _check_unicode(child)
    elif isinstance(value, list):
        for child in value:
            _check_unicode(child)


def check_schema_policy(schema: _Schema) -> dict[tuple[int, str], int]:
    """Check all Schema positions and return the preparation-time literal costs."""
    nodes: list[_Node] = [schema]
    children: list[list[int]] = [[]]
    definitions: dict[str, int] = {}
    references: dict[int, str] = {}
    weights: dict[tuple[int, str], int] = {}

    def add_node(value: object) -> int:
        if not isinstance(value, (dict, bool)):
            raise ObservationSchemaError("INVALID_SCHEMA")
        if len(nodes) == _MAX_POSITIONS:
            raise ObservationSchemaError("RESOURCE_LIMIT")
        nodes.append(value)
        children.append([])
        return len(nodes) - 1

    for index, node in enumerate(nodes):
        if isinstance(node, bool):
            continue
        _check_keywords(node, root=index == 0)
        if "$defs" in node:
            declared = node["$defs"]
            if not isinstance(declared, dict):
                raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="$defs")
            for name, definition in declared.items():
                definitions[name] = add_node(definition)
        if "$ref" in node:
            if len(references) == _MAX_REFERENCES:
                raise ObservationSchemaError("RESOURCE_LIMIT")
            references[index] = _definition_name(node["$ref"])
        if "const" in node:
            weights[(id(node), "const")] = _literal_weight(node["const"])
        if "enum" in node:
            candidates = node["enum"]
            assert isinstance(candidates, list)
            weights[(id(node), "enum")] = sum(_literal_weight(value) for value in candidates)
        children[index].extend(add_node(child) for child in _subschemas(node))

    for index, name in references.items():
        if name not in definitions:
            raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="$ref")
        children[index].append(definitions[name])
    _check_expansion(children)

    node = schema
    index = 0
    while node.get("type") not in ("object", "array"):
        if node.keys() - _STRUCTURE - _ANNOTATIONS != {"$ref"}:
            raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="type")
        index = definitions[references[index]]
        target = nodes[index]
        if isinstance(target, bool):
            raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="type")
        node = target
    return weights


def _check_keywords(node: _Schema, *, root: bool) -> None:
    if node.keys() - _KEYWORDS or (not root and node.keys() & _STRUCTURE):
        raise ObservationSchemaError("INVALID_SCHEMA")
    if "$schema" in node and node["$schema"] != _DIALECT:
        raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="$schema")
    types = node.get("type")
    declares_object = types == "object" or (isinstance(types, list) and "object" in types)
    if "additionalProperties" not in node and (declares_object or node.keys() & _OBJECT_KEYWORDS):
        raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="additionalProperties")
    if "format" in node and node["format"] not in _FORMATS:
        raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="format")
    if "multipleOf" in node:
        divisor = node["multipleOf"]
        if isinstance(divisor, bool) or not isinstance(divisor, int) or divisor <= 0:
            raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="multipleOf")
    for keyword, max_entries in _ARRAY_LIMITS.items():
        if keyword in node:
            entries = node[keyword]
            if not isinstance(entries, list):
                raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword=keyword)
            if len(entries) > max_entries:
                raise ObservationSchemaError("RESOURCE_LIMIT", schema_keyword=keyword)


def _subschemas(node: _Schema) -> list[object]:
    children: list[object] = []
    for keyword in ("additionalProperties", "propertyNames", "items"):
        if keyword in node:
            children.append(node[keyword])
    properties = node.get("properties", {})
    if not isinstance(properties, dict):
        raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="properties")
    children.extend(properties.values())
    for keyword in ("prefixItems", "allOf"):
        branches = node.get(keyword, [])
        assert isinstance(branches, list)
        children.extend(branches)
    return children


def _literal_weight(value: object) -> int:
    if isinstance(value, dict):
        return 1 + len(value) + sum(_literal_weight(child) for child in value.values())
    if isinstance(value, list):
        return 1 + sum(_literal_weight(child) for child in value)
    return 1


def _definition_name(reference: object) -> str:
    if isinstance(reference, str) and reference.startswith("#/"):
        fragment = reference[1:]
        if _URI_FRAGMENT.fullmatch(fragment):
            try:
                pointer = unquote_to_bytes(fragment).decode("utf-8")
            except UnicodeDecodeError:
                pass
            else:
                parts = pointer.split("/")
                if (
                    len(parts) == 3
                    and parts[:2] == ["", "$defs"]
                    and not _INVALID_TILDE.search(parts[2])
                ):
                    return parts[2].replace("~1", "/").replace("~0", "~")
    raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="$ref")


def _check_expansion(children: list[list[int]]) -> None:
    parents: list[list[int]] = [[] for _ in children]
    remaining = [len(edges) for edges in children]
    for parent, edges in enumerate(children):
        for child in edges:
            parents[child].append(parent)

    ready = deque(index for index, count in enumerate(remaining) if not count)
    depths, expansions = [0] * len(children), [0] * len(children)
    visited = 0
    while ready:
        node = ready.popleft()
        visited += 1
        edges = children[node]
        depths[node] = min(_MAX_GRAPH_DEPTH + 1, 1 + max((depths[i] for i in edges), default=0))
        expansions[node] = min(_MAX_EXPANSION + 1, 1 + sum(expansions[i] for i in edges))
        for parent in parents[node]:
            remaining[parent] -= 1
            if not remaining[parent]:
                ready.append(parent)
    if visited != len(children):
        raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword="$ref")
    if max(depths) > _MAX_GRAPH_DEPTH or max(expansions) > _MAX_EXPANSION:
        raise ObservationSchemaError("RESOURCE_LIMIT")
