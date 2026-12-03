"""Strict JSON decoding and document budgets for the JMESPath adapter."""

import json
import re
from collections.abc import Iterable
from math import isfinite
from typing import Literal, TypeAlias

from nipstack_core.contracts.json_data import JSONDocument, _freeze_json_document

from .._contracts import ParserError

_Rejection: TypeAlias = Literal["INVALID_TEMPLATE", "PARSE_FAILED"]

_MAX_SOURCE_BYTES = 8 * 1024**2
_MAX_TOTAL_SOURCE_BYTES = 16 * 1024**2
_MAX_OUTPUT_BYTES = 8 * 1024**2
_MAX_JSON_VALUES = 1_000_000
_MAX_JSON_DEPTH = 64
_MAX_INTEGER_DIGITS = 512
_INTEGER_BOUND = 10**_MAX_INTEGER_DIGITS
_JSON_MARKER = re.compile(r'["\\{}\[\]]')
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def decode_sources(sources: dict[str, str]) -> dict[str, object]:
    total = 0
    for text in sources.values():
        if len(text) > _MAX_SOURCE_BYTES:
            raise ParserError("RESOURCE_LIMIT")
        try:
            size = len(text) if text.isascii() else len(text.encode("utf-8"))
        except UnicodeEncodeError:
            pass
        else:
            total += size
            if size > _MAX_SOURCE_BYTES or total > _MAX_TOTAL_SOURCE_BYTES:
                raise ParserError("RESOURCE_LIMIT")
            continue
        raise ParserError("PARSE_FAILED")

    decoded = {action_id: decode_json(text, "PARSE_FAILED") for action_id, text in sources.items()}
    check_json_values(decoded.values(), "PARSE_FAILED")
    return decoded


def decode_json(text: str, rejected: _Rejection) -> object:
    _check_source_depth(text)

    def object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ParserError(rejected)
        return result

    def reject_constant(_: str) -> object:
        raise ParserError(rejected)

    def finite_float(token: str) -> float:
        value = float(token)
        if not isfinite(value):
            raise ParserError(rejected)
        return value

    try:
        decoded: object = json.loads(
            text,
            object_pairs_hook=object_pairs,
            parse_constant=reject_constant,
            parse_float=finite_float,
            parse_int=_parse_int,
        )
    except json.JSONDecodeError:
        pass
    else:
        return decoded
    raise ParserError(rejected)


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
            if depth > _MAX_JSON_DEPTH:
                raise ParserError("RESOURCE_LIMIT")
        elif mark in "]}":
            depth -= 1


def check_integer_token(token: str) -> None:
    if len(token) - token.startswith("-") > _MAX_INTEGER_DIGITS:
        raise ParserError("RESOURCE_LIMIT")


def _parse_int(token: str) -> int:
    check_integer_token(token)
    return int(token)


def check_json_string(value: object, rejected: _Rejection) -> None:
    if not isinstance(value, str) or _SURROGATE.search(value):
        raise ParserError(rejected)


def check_json_values(values: Iterable[object], rejected: _Rejection) -> None:
    remaining = _MAX_JSON_VALUES
    ancestors: set[int] = set()

    def visit(value: object, depth: int) -> None:
        nonlocal remaining
        if remaining == 0:
            raise ParserError("RESOURCE_LIMIT")
        remaining -= 1
        if value is None or isinstance(value, bool):
            return
        if isinstance(value, str):
            check_json_string(value, rejected)
        elif isinstance(value, int):
            if not -_INTEGER_BOUND < value < _INTEGER_BOUND:
                raise ParserError("RESOURCE_LIMIT")
        elif isinstance(value, float):
            if not isfinite(value):
                raise ParserError(rejected)
        elif isinstance(value, (dict, list)):
            if depth >= _MAX_JSON_DEPTH:
                raise ParserError("RESOURCE_LIMIT")
            identity = id(value)
            if identity in ancestors:
                raise ParserError(rejected)
            ancestors.add(identity)
            try:
                if isinstance(value, dict):
                    for key, child in value.items():
                        check_json_string(key, rejected)
                        visit(child, depth + 1)
                else:
                    for child in value:
                        visit(child, depth + 1)
            finally:
                ancestors.remove(identity)
        else:
            raise ParserError(rejected)

    for value in values:
        visit(value, 0)


def freeze_result(result: object) -> JSONDocument:
    if not isinstance(result, (dict, list)):
        raise ParserError("PARSE_FAILED")
    check_json_values((result,), "PARSE_FAILED")
    remaining = _MAX_OUTPUT_BYTES
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    for fragment in encoder.iterencode(result):
        if len(fragment) > remaining:
            raise ParserError("RESOURCE_LIMIT")
        remaining -= len(fragment) if fragment.isascii() else len(fragment.encode("utf-8"))
        if remaining < 0:
            raise ParserError("RESOURCE_LIMIT")
    return _freeze_json_document(result)
