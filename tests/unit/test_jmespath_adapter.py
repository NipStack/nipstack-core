"""Offline qualification of the real JMESPath registry adapter."""

import builtins
import io
import json
import os
import socket
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from types import MappingProxyType
from unittest.mock import Mock

import jmespath
import pytest
from jmespath.visitor import TreeInterpreter

from nipstack_core.contracts.artifacts import RawArtifact
from nipstack_core.contracts.json_data import JSONValue
from nipstack_core.parsers._contracts import ParserError, PreparedParser
from nipstack_core.parsers._registry import ParserRegistry, prepare_parser
from nipstack_core.parsers.jmespath import _data, _expression
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.parsers.native._adapter import NativeParserEngine

_MIB = 1024**2


def _artifact(content: JSONValue, action_id: str = "read") -> RawArtifact:
    return RawArtifact(
        artifact_id="synthetic-artifact",
        action_id=action_id,
        kind="synthetic_response",
        content_type="text/plain",
        content=content,
        acquired_at=datetime(2026, 1, 1, tzinfo=UTC),
        duration_ms=0,
    )


def _prepare(body: str, *action_ids: str) -> PreparedParser:
    suffix = "" if body.endswith("\n") else "\n"
    resource = f"<template>\n{body}{suffix}</template>\n".encode()
    registry = ParserRegistry(engines={"jmespath": JMESPathParserEngine()})
    return prepare_parser(
        registry.require("jmespath"),
        action_ids=action_ids or ("read",),
        resource=resource,
        max_resource_bytes=len(resource),
    )


def _parse(body: str, text: str) -> JSONValue:
    return _prepare(body).parse({"read": _artifact(text)})


def _unexpected_call(*args: object, **kwargs: object) -> None:
    pytest.fail("A rejected input reached the next phase or a parser performed I/O")


def _assert_error(caught: pytest.ExceptionInfo[ParserError], code: str) -> None:
    error = caught.value
    assert error.code == code
    assert error.args == ParserError(error.code).args
    assert "synthetic" not in repr(error)
    assert error.__cause__ is error.__context__ is None


@pytest.mark.parametrize(
    ("body", "inputs", "expected"),
    [
        (
            "{model: info.platform.model, version: info.version}",
            {"info": '{"platform":{"model":"LAB-1"},"version":"2.0"}'},
            '{"model":"LAB-1","version":"2.0"}',
        ),
        (
            "sort_by(ports.items[?state == 'up'], &name)[].{name: name, mtu: mtu}",
            {
                "ports": '{"items":[{"name":"e2","state":"up","mtu":9000},'
                '{"name":"e3","state":"down","mtu":1500},'
                '{"name":"e1","state":"up","mtu":1500}]}'
            },
            '[{"name":"e1","mtu":1500},{"name":"e2","mtu":9000}]',
        ),
        (
            "{device: inventory.name, active: sort_by(ports[?up], &id)[].id, "
            "routes: sort(routes.items[].prefix)}",
            {
                "inventory": '{"name":"lab"}',
                "ports": '[{"id":"e2","up":true},{"id":"e1","up":true}]',
                "routes": '{"items":[{"prefix":"192.0.2.0/24"},{"prefix":"192.0.0.0/24"}]}',
            },
            '{"device":"lab","active":["e1","e2"],"routes":["192.0.0.0/24","192.0.2.0/24"]}',
        ),
        (
            "{null_value: reading, values: data, text: label, counter: zero, flag: flag, "
            "empty_text: empty_text, distinct: zero != flag}",
            {
                "reading": "null",
                "data": "[null,{},[],[null]]",
                "label": '"null"',
                "zero": "0",
                "flag": "false",
                "empty_text": '""',
            },
            '{"null_value":null,"values":[null,{},[],[null]],"text":"null",'
            '"counter":0,"flag":false,"empty_text":"","distinct":true}',
        ),
        ("read", {"read": "{}"}, "{}"),
        ("read", {"read": "[]"}, "[]"),
    ],
    ids=("inventory", "interfaces", "composition", "scalar-null", "empty-object", "empty-array"),
)
def test_jmespath_golden(body: str, inputs: dict[str, str], expected: str) -> None:
    prepared = _prepare(body, *inputs)
    actual = prepared.parse({key: _artifact(inputs[key], key) for key in reversed(inputs)})
    assert json.dumps(actual, default=dict, sort_keys=True, allow_nan=False) == json.dumps(
        json.loads(expected), sort_keys=True
    )


def test_explicit_engine_registration() -> None:
    native, json_engine = NativeParserEngine(), JMESPathParserEngine()
    registry = ParserRegistry(engines={"native": native, "jmespath": json_engine})
    assert registry.require("native") is native
    assert registry.require("jmespath") is json_engine
    for engine_id in ("native", "jmespath"):
        with pytest.raises(ParserError) as caught:
            ParserRegistry(engines={}).require(engine_id)
        _assert_error(caught, "ENGINE_UNAVAILABLE")


def test_declarations_fail_before_compilation(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = JMESPathParserEngine()
    monkeypatch.setattr(jmespath, "compile", _unexpected_call)
    for action_ids, resource, code in (
        ((), b"<template>\n@\n</template>\n", "INVALID_ARGUMENT"),
        (("read", "read"), b"<template>\n@\n</template>\n", "INVALID_ARGUMENT"),
        (("Bad",), b"<template>\n@\n</template>\n", "INVALID_ARGUMENT"),
        (("read",), b"synthetic bare body", "INVALID_TEMPLATE"),
    ):
        with pytest.raises(ParserError) as caught:
            prepare_parser(engine, action_ids=action_ids, resource=resource, max_resource_bytes=256)
        _assert_error(caught, code)
    with pytest.raises(ParserError) as caught:
        engine.prepare(body=b"@", action_ids=())
    _assert_error(caught, "INVALID_ARGUMENT")


def test_action_count_inclusive_for_both_preparation_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = tuple(f"a{i}" for i in range(8))
    artifacts = {action_id: _artifact(str(i), action_id) for i, action_id in enumerate(ids)}
    assert _prepare("@", *ids).parse(artifacts) == dict(zip(ids, range(8), strict=True))
    engine = JMESPathParserEngine()
    assert engine.prepare(body=b"@", action_ids=ids).parse(artifacts) == dict(
        zip(ids, range(8), strict=True)
    )
    monkeypatch.setattr(jmespath, "compile", _unexpected_call)
    with pytest.raises(ParserError) as caught:
        _prepare("@", *ids, "excess")
    _assert_error(caught, "RESOURCE_LIMIT")
    with pytest.raises(ParserError) as caught:
        engine.prepare(body=b"@", action_ids=(*ids, "excess"))
    _assert_error(caught, "RESOURCE_LIMIT")


def test_invalid_artifact_mappings_fail_before_decoding(monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = _prepare("@")
    monkeypatch.setattr(_data, "decode_json", _unexpected_call)
    for artifacts in (
        {},
        {"read": _artifact(None)},
        {"read": _artifact({})},
        {"read": _artifact("null", "other")},
        {"read": _artifact("null"), "other": _artifact("null", "other")},
    ):
        with pytest.raises(ParserError) as caught:
            prepared.parse(artifacts)
        _assert_error(caught, "INVALID_INPUT")


@pytest.mark.parametrize(
    "source",
    [
        "",
        '{"synthetic":}',
        '[{"synthetic":1,"synthetic":2}]',
        r'{"synthetic":1,"\u0073ynthetic":2}',
        "NaN",
        "Infinity",
        "-Infinity",
        '{"synthetic":1e400}',
        r'["\ud800"]',
        r'{"\udfff":0}',
    ],
)
def test_strict_source_json(source: str) -> None:
    with pytest.raises(ParserError) as caught:
        _parse("@", source)
    _assert_error(caught, "PARSE_FAILED")


def test_finite_floats_unicode_and_wide_integers_remain_valid() -> None:
    digits = "9" * 512
    text = r'{"\uD83D\uDE00":"\uD83D\uDE00","escaped":"\\\"[[[","tiny":1e-400,"wide":-'
    assert _parse("read", text + digits + "}") == {
        "😀": "😀",
        "escaped": '\\"[[[',
        "tiny": 0.0,
        "wide": -int(digits),
    }


@pytest.mark.parametrize(
    "literal",
    [
        "`synthetic`",
        "`",
        '`[{"synthetic":1,"synthetic":2}]`',
        r'`{"synthetic":1,"\u0073ynthetic":2}`',
        '`{"synthetic":}`',
        "`NaN`",
        "`Infinity`",
        "`-Infinity`",
        "`[1e400]`",
        r'`["\ud800"]`',
        r'`{"\udfff":0}`',
    ],
)
def test_bad_literals_are_rejected_before_upstream_compile(
    monkeypatch: pytest.MonkeyPatch, literal: str
) -> None:
    monkeypatch.setattr(jmespath, "compile", _unexpected_call)
    with pytest.raises(ParserError) as caught:
        _prepare(f"read || {literal}")
    _assert_error(caught, "INVALID_TEMPLATE")


def test_expression_scanner_respects_quotes_and_escapes() -> None:
    identifier = "field" + "9" * 513
    body = (
        r"""{"sig\"name": "read[]]", raw: 'a\'([`', fixed: `["tick\`","\\","\uD83D\uDE00"]`,"""
        f" missing: {identifier}, bounds: read[-2:4:2], first: read[0]}}"
    )
    assert _parse(body, "[1,2,3,4]") == {
        'sig"name': None,
        "raw": "a'([`",
        "fixed": ("tick`", "\\", "😀"),
        "missing": None,
        "bounds": (3,),
        "first": 1,
    }


@pytest.mark.parametrize(
    "body",
    [
        "read.[",
        "read || synthetic_unknown()",
        "read || length()",
        "read || length(read, read)",
        "read || not_null()",
        "read || merge(read, read)",
        "read || [&read]",
        "read || [to_string(&read)]",
        "read || map(read && &name, read)",
        "read || map(&to_string(&name), read)",
        "read || sort_by(read, &name, &name)",
        "read || read[::0]",
        r'read || "\ud800"',
        r'read || {"\udfff": read}',
    ],
)
def test_invalid_expression_even_in_unused_branch(body: str) -> None:
    with pytest.raises(ParserError) as caught:
        _prepare(body)
    _assert_error(caught, "INVALID_TEMPLATE")


def test_valid_variadic_arity() -> None:
    assert _parse("[not_null(read), not_null(read, `0`)]", "null") == (None, 0)


def test_pinned_compiler_retains_upstream_comma_behavior() -> None:
    assert _parse("[length(read,), contains(read `0`)]", "[0,1]") == (2, True)


def test_exact_utf8_expression_size(monkeypatch: pytest.MonkeyPatch) -> None:
    body = "['é']" + " " * (4096 - len("['é']\n".encode())) + "\n"
    assert _parse(body, "null") == ("é",)
    monkeypatch.setattr(jmespath, "compile", _unexpected_call)
    with pytest.raises(ParserError) as caught:
        _prepare(" " + body)
    _assert_error(caught, "RESOURCE_LIMIT")


def test_exact_delimiter_depth_excludes_strings(monkeypatch: pytest.MonkeyPatch) -> None:
    inner = r"""['(([{', "([", `["[[["]`]"""
    # The inner multi-select list contributes one delimiter level.
    body = "(" * 47 + inner + ")" * 47
    assert _parse(body, "null") == ("(([{", None, ("[[[",))
    monkeypatch.setattr(jmespath, "compile", _unexpected_call)
    with pytest.raises(ParserError) as caught:
        _prepare("(" + body + ")")
    _assert_error(caught, "RESOURCE_LIMIT")


def test_exact_ast_node_count() -> None:
    body = "[" + ",".join(f"read.f{i}" for i in range(170)) + ",read]"
    assert _parse(body, "{}") == (None,) * 170 + ({},)
    with pytest.raises(ParserError) as caught:
        _prepare(body[:-1] + ",read]")
    _assert_error(caught, "RESOURCE_LIMIT")


def test_exact_ast_depth_distinct_from_delimiter_depth() -> None:
    assert _parse("to_array(" + "!" * 46 + "read)", "null") == (False,)
    with pytest.raises(ParserError) as caught:
        _prepare("to_array(" + "!" * 47 + "read)")
    _assert_error(caught, "RESOURCE_LIMIT")


def test_compiler_recursion_is_sanitized_without_changing_python_settings() -> None:
    with pytest.raises(ParserError) as caught:
        _prepare("!" * 1500 + "read")
    _assert_error(caught, "RESOURCE_LIMIT")


@pytest.mark.parametrize(
    ("expression", "result"),
    [
        ("[read[$]]", (None,)),
        ("read[-$:$]", (1, 2, 3)),
        ("read[-$::]", (1, 2, 3)),
        ("read[::$]", (1,)),
        ("read[::-$]", (3,)),
        ("[`-$`]", (-int("9" * 512),)),
    ],
)
def test_exact_integer_lexeme_limit_before_upstream_compile(
    monkeypatch: pytest.MonkeyPatch, expression: str, result: JSONValue
) -> None:
    digits = "9" * 512
    assert _parse(expression.replace("$", digits), "[1,2,3]") == result
    monkeypatch.setattr(jmespath, "compile", _unexpected_call)
    with pytest.raises(ParserError) as caught:
        _prepare(expression.replace("$", digits + "9"))
    _assert_error(caught, "RESOURCE_LIMIT")


def test_input_and_output_integer_limits() -> None:
    digits = "9" * 512
    assert _parse("[read]", "-" + digits) == (-int(digits),)
    with pytest.raises(ParserError) as caught:
        _parse("[read]", "-" + digits + "9")
    _assert_error(caught, "RESOURCE_LIMIT")
    prepared = _prepare("[sum(read)]")
    assert prepared.parse({"read": _artifact(f"[{digits},0]")}) == (int(digits),)
    with pytest.raises(ParserError) as caught:
        prepared.parse({"read": _artifact(f"[{digits},1]")})
    _assert_error(caught, "RESOURCE_LIMIT")


def test_all_source_byte_limits_checked_before_first_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = '"é"' + " " * (8 * _MIB - 4)
    first, second = _artifact(text, "first"), _artifact(text, "second")
    two = _prepare("{first: first, second: second}", "first", "second")
    three = _prepare("{first: first}", "first", "second", "third")
    assert two.parse({"first": first, "second": second}) == {"first": "é", "second": "é"}
    extra_byte = replace(second, content=text + " ")
    monkeypatch.setattr(_data, "decode_json", _unexpected_call)
    with pytest.raises(ParserError) as caught:
        two.parse({"first": first, "second": extra_byte})
    _assert_error(caught, "RESOURCE_LIMIT")
    with pytest.raises(ParserError) as caught:
        three.parse({"first": first, "second": second, "third": _artifact("0", "third")})
    _assert_error(caught, "RESOURCE_LIMIT")


def test_source_and_output_depth_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "[" * 64 + "null" + "]" * 64
    artifact = _artifact(text)
    prepared = _prepare("read")
    expected: JSONValue = None
    for _ in range(64):
        expected = (expected,)
    assert prepared.parse({"read": artifact}) == expected
    with pytest.raises(ParserError) as caught:
        _prepare("@").parse({"read": artifact})
    _assert_error(caught, "RESOURCE_LIMIT")
    assert _parse(f"`{text}`", "null") == expected
    with pytest.raises(ParserError) as caught:
        _prepare(f"`[{text}]`")
    _assert_error(caught, "RESOURCE_LIMIT")
    monkeypatch.setattr(json, "loads", _unexpected_call)
    with pytest.raises(ParserError) as caught:
        prepared.parse({"read": _artifact(f"[{text}]")})
    _assert_error(caught, "RESOURCE_LIMIT")


def test_input_values_are_counted_across_actions() -> None:
    prepared = _prepare("[length(first), length(second)]", "first", "second")
    interior = "0," * 499_998 + "0"
    artifacts = {key: _artifact(f"[{interior}]", key) for key in ("first", "second")}
    assert prepared.parse(artifacts) == (499_999, 499_999)
    artifacts["second"] = _artifact(f"[{interior},0]", "second")
    with pytest.raises(ParserError) as caught:
        prepared.parse(artifacts)
    _assert_error(caught, "RESOURCE_LIMIT")


def test_output_values_count_repeated_subtrees_by_occurrence() -> None:
    artifacts = {"read": _artifact("[" + "0," * 499_997 + "0]")}
    result = _prepare("[read, read, `null`]").parse(artifacts)
    assert isinstance(result, tuple)
    assert result[:2] == ((0,) * 499_998,) * 2
    assert result[0] is not result[1]
    with pytest.raises(ParserError) as caught:
        _prepare("[read, read, `null`, `null`]").parse(artifacts)
    _assert_error(caught, "RESOURCE_LIMIT")


def test_output_byte_limit_counts_utf8_and_required_escapes() -> None:
    prefix = r'"\n\\\"é'
    size = len(r'{"clé\"":"\n\\\"é"}'.encode())
    text = prefix + "x" * (8 * _MIB - size) + '"'
    prepared = _prepare(r'{"clé\"": read}')
    artifact = _artifact(text)
    assert prepared.parse({"read": artifact}) == {'clé"': '\n\\"é' + "x" * (8 * _MIB - size)}
    with pytest.raises(ParserError) as caught:
        prepared.parse({"read": replace(artifact, content=text[:-1] + 'x"')})
    _assert_error(caught, "RESOURCE_LIMIT")


def test_exact_default_visit_budget() -> None:
    artifacts = {"read": _artifact("[" + "0," * 499_997 + "0]")}
    prefix = "map(&[@,@,@], read) | "
    assert _prepare(prefix + "[`0`,`0`,`0`]").parse(artifacts) == (0, 0, 0)
    with pytest.raises(ParserError) as caught:
        _prepare(prefix + "[`0`,`0`,`0`,`0`]").parse(artifacts)
    _assert_error(caught, "RESOURCE_LIMIT")


@pytest.mark.parametrize(
    ("body", "visits", "expected"),
    [
        ("map(&name, read)", 6, ("c", "b", "a")),
        ("sort_by(read, &name)[].name", 12, ("a", "b", "c")),
    ],
)
def test_visits_stop_before_excess_including_expression_references(
    monkeypatch: pytest.MonkeyPatch, body: str, visits: int, expected: JSONValue
) -> None:
    prepared = _prepare(body)
    artifacts = {"read": _artifact('[{"name":"c"},{"name":"b"},{"name":"a"}]')}
    visit = Mock(wraps=TreeInterpreter.visit)

    def observe(self: TreeInterpreter, node: object, value: object) -> object:
        return visit(self, node, value)

    monkeypatch.setattr(TreeInterpreter, "visit", observe)
    monkeypatch.setattr(_expression, "_MAX_AST_VISITS", visits - 1)
    with pytest.raises(ParserError) as caught:
        prepared.parse(artifacts)
    _assert_error(caught, "RESOURCE_LIMIT")
    assert visit.call_count == visits - 1
    visit.reset_mock()
    monkeypatch.setattr(_expression, "_MAX_AST_VISITS", visits)
    assert prepared.parse(artifacts) == expected
    assert visit.call_count == visits


@pytest.mark.parametrize(
    ("body", "source"),
    [
        ("read", "null"),
        ("read", "false"),
        ("read", "42"),
        ("read", '"synthetic"'),
        ("[length(read)]", "2"),
        ("[contains(read, `0`)]", '"synthetic"'),
        ("[read < 'synthetic']", "2"),
        ("[min_by(read, &value)]", '[{"value":1},{"value":"synthetic"}]'),
        ("[max_by(read, &value)]", '[{"value":1},{"value":"synthetic"}]'),
        ("[ceil(to_number(read))]", '"NaN"'),
        ("[floor(to_number(read))]", '"Infinity"'),
        ("[avg(read)]", "[1" + "0" * 400 + "]"),
        ("[sum(read)]", "[1" + "0" * 400 + ",1.0]"),
        ("[sum(read)]", "[1e308,1e308]"),
    ],
)
def test_invalid_outputs_and_expected_upstream_failures(body: str, source: str) -> None:
    with pytest.raises(ParserError) as caught:
        _parse(body, source)
    _assert_error(caught, "PARSE_FAILED")


def test_upstream_serialization_digit_failure_with_lower_interpreter_limit() -> None:
    check = """
from datetime import UTC, datetime
from nipstack_core import RawArtifact
from nipstack_core.parsers._contracts import ParserError
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine

prepared = JMESPathParserEngine().prepare(
    body=b'[to_string(sum(map(&to_number(@), read)))]', action_ids=('read',),
)
digits = '9' * 640
artifact = RawArtifact(
    artifact_id='synthetic', action_id='read', kind='synthetic', content_type='text/plain',
    content=f'["{digits}","{digits}"]', acquired_at=datetime(2026, 1, 1, tzinfo=UTC),
    duration_ms=0,
)
try:
    prepared.parse({'read': artifact})
except ParserError as error:
    assert error.code == 'PARSE_FAILED'
    assert error.__context__ is error.__cause__ is None
else:
    raise AssertionError('Expected sanitized evaluation failure')
"""
    subprocess.run(
        [sys.executable, "-I", "-X", "int_max_str_digits=640", "-c", check],
        check=True,
        capture_output=True,
        text=True,
    )


def test_result_guard_rejects_unsupported_values_before_freezing() -> None:
    cycle: list[object] = []
    cycle.append(cycle)
    for result in (cycle, [object()], [b"bytes"], [float("inf")], {"\ud800": 0}, ["\udfff"]):
        with pytest.raises(ParserError) as caught:
            _data.freeze_result(result)
        _assert_error(caught, "PARSE_FAILED")


def test_prepared_state_owns_ast_and_never_exposes_literal_containers() -> None:
    body = '`{"kept":["synthetic-private"]}`\n'
    upstream = jmespath.compile(body)
    prepared = _prepare(body)
    assert "synthetic" not in repr(prepared)
    # Mutate the upstream cached object after preparation, not the owned copy.
    literal = upstream.parsed["value"]
    original = literal["kept"]
    try:
        literal["kept"] = ["changed"]
        first = prepared.parse({"read": _artifact("null")})
        second = prepared.parse({"read": _artifact("{}")})
    finally:
        literal["kept"] = original
    assert isinstance(first, MappingProxyType)
    assert first == second == {"kept": ("synthetic-private",)}
    assert first is not second
    assert first["kept"] is not second["kept"]


def test_same_parser_recovers_without_io_recompilation_or_partial_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = "{keys: keys(@), rows: sort_by(read, &name)} \r\n"
    compile_spy = Mock(wraps=jmespath.compile)
    decode_spy = Mock(wraps=_data.decode_json)
    execute_spy = Mock(wraps=TreeInterpreter.visit)
    monkeypatch.setattr(jmespath, "compile", compile_spy)
    monkeypatch.setattr(_data, "decode_json", decode_spy)

    def observe(self: TreeInterpreter, node: object, value: object) -> object:
        return execute_spy(self, node, value)

    monkeypatch.setattr(TreeInterpreter, "visit", observe)
    first_sources = {"extra": _artifact("null", "extra"), "read": _artifact('[{"name":"a"}]')}
    artifacts = MappingProxyType(first_sources)
    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", _unexpected_call)
        patch.setattr(io, "open", _unexpected_call)
        patch.setattr(os, "open", _unexpected_call)
        patch.setattr(socket, "socket", _unexpected_call)
        prepared = _prepare(body, "read", "extra")
        first = prepared.parse(artifacts)
        assert [call.args[0] for call in decode_spy.call_args_list] == ['[{"name":"a"}]', "null"]
        execute_spy.reset_mock()
        with pytest.raises(ParserError) as decode_error:
            prepared.parse({**artifacts, "extra": _artifact("synthetic malformed", "extra")})
        _assert_error(decode_error, "PARSE_FAILED")
        execute_spy.assert_not_called()
        with pytest.raises(ParserError) as evaluation_error:
            prepared.parse({**artifacts, "read": _artifact("0")})
        _assert_error(evaluation_error, "PARSE_FAILED")
        with pytest.raises(ParserError) as budget_error:
            prepared.parse({**artifacts, "read": _artifact("[" * 65 + "]" * 65)})
        _assert_error(budget_error, "RESOURCE_LIMIT")
        recovered = prepared.parse({**artifacts, "read": _artifact('[{"name":"b"}]')})

    compile_spy.assert_called_once_with(body)
    assert artifacts == first_sources
    assert first == {"keys": ("read", "extra"), "rows": ({"name": "a"},)}
    assert recovered == {"keys": ("read", "extra"), "rows": ({"name": "b"},)}
    assert isinstance(first, MappingProxyType)
    assert isinstance(first["rows"], tuple)
    assert isinstance(first["rows"][0], MappingProxyType)


@pytest.mark.parametrize(
    "failure", [TypeError("unexpected"), ValueError("unexpected"), RuntimeError()]
)
def test_unexpected_evaluation_errors_propagate(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    prepared = _prepare("@")
    monkeypatch.setattr(TreeInterpreter, "visit_current", Mock(side_effect=failure))
    artifacts: Mapping[str, RawArtifact] = {"read": _artifact("null")}
    with pytest.raises(type(failure)) as caught:
        prepared.parse(artifacts)
    assert caught.value is failure


def test_unexpected_compiler_error_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    failure = ValueError("unexpected")
    monkeypatch.setattr(jmespath, "compile", Mock(side_effect=failure))
    with pytest.raises(ValueError) as caught:
        _prepare("@")
    assert caught.value is failure
