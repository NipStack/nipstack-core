"""Qualify the real Native engine through the shared parser boundary."""

import builtins
import io
import json
import os
import socket
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from unittest.mock import Mock

import pytest

from nipstack_core import JSONValue, RawArtifact
from nipstack_core.parsers import _registry
from nipstack_core.parsers._contracts import ParserError, PreparedParser
from nipstack_core.parsers._registry import ParserRegistry, prepare_parser
from nipstack_core.parsers.native import _adapter
from nipstack_core.parsers.native._adapter import NativeParserEngine
from nipstack_core.parsers.native.model import NativeLimits

_CORPUS = Path(__file__).parents[1] / "profiles/cisco/nxos/cli"
_BODY = b"@record\r\nitem {{ id }}\r\n  value {{ value | phrase | required }}\r\n@end\r\n"
_RESOURCE = (
    b"<doc>\r\nSynthetic adapter test.\r\n</doc>\r\n<template>\r\n" + _BODY + b"</template>\r\n"
)


def _artifact(content: JSONValue, *, action_id: str = "read") -> RawArtifact:
    return RawArtifact(
        artifact_id="raw-" + action_id,
        action_id=action_id,
        kind="synthetic_response",
        content_type="application/json",
        content=content,
        acquired_at=datetime(2026, 1, 1, tzinfo=UTC),
        duration_ms=0,
    )


def _prepare(resource: bytes = _RESOURCE) -> PreparedParser:
    registry = ParserRegistry(engines={"native": NativeParserEngine()})
    return prepare_parser(
        registry.require("native"),
        action_ids=("read",),
        resource=resource,
        max_resource_bytes=len(resource),
    )


def _unexpected_call(*args: object, **kwargs: object) -> None:
    pytest.fail("The parser boundary performed I/O or invoked a blocked engine operation.")


@pytest.mark.parametrize(
    "case",
    [
        "show_version/p0-01-n9k-software",
        "show_version/p0-02-n7k-software",
        "interfaces/p1-01-l2-access-trunk",
        "interfaces/p1-02-l3-vrf-boundary",
        "interfaces/p1-03-port-channel-reference",
        "interfaces/p1-04-ethernet-port-channel-boundary",
        "static_routes/p2-02-two-vrf-sections",
        "static_routes/p2-03-route-form-alternatives",
    ],
)
def test_native_adapter_matches_approved_oracle(case: str) -> None:
    directory = _CORPUS / case
    oracle = "expected.hierarchical.json" if case.startswith("static_routes/") else "expected.json"
    expected = json.loads((directory / oracle).read_text(encoding="utf-8"))
    prepared = _prepare((directory / "template.native").read_bytes())
    text = (directory / "input.txt").read_bytes().decode("utf-8")
    actual = prepared.parse({"read": _artifact(text)})
    assert json.dumps(actual, default=dict, sort_keys=True, allow_nan=False) == json.dumps(
        expected, sort_keys=True, allow_nan=False
    )


def test_native_registration_does_not_make_jmespath_available() -> None:
    engine = NativeParserEngine()
    registry = ParserRegistry(engines={"native": engine})
    assert registry.require("native") is engine
    with pytest.raises(ParserError) as caught:
        registry.require("jmespath")
    assert caught.value.code == "ENGINE_UNAVAILABLE"


@pytest.mark.parametrize(
    ("ids", "resource", "limit", "code"),
    [
        ((), _RESOURCE, len(_RESOURCE), "INVALID_ARGUMENT"),
        (("read", "second"), _RESOURCE, len(_RESOURCE), "INVALID_ARGUMENT"),
        (("Read",), _RESOURCE, len(_RESOURCE), "INVALID_ARGUMENT"),
        (("read",), b"no template envelope", 1024, "INVALID_TEMPLATE"),
        (("read",), _RESOURCE, len(_RESOURCE) - 1, "RESOURCE_LIMIT"),
    ],
)
def test_common_preparation_rejects_before_compiling(
    monkeypatch: pytest.MonkeyPatch,
    ids: tuple[str, ...],
    resource: bytes,
    limit: int,
    code: str,
) -> None:
    monkeypatch.setattr(_adapter, "compile_native", _unexpected_call)
    registry = ParserRegistry(engines={"native": NativeParserEngine()})
    with pytest.raises(ParserError) as caught:
        prepare_parser(
            registry.require("native"), action_ids=ids, resource=resource, max_resource_bytes=limit
        )
    assert caught.value.code == code


@pytest.mark.parametrize("ids", [(), ("read", "second")])
def test_direct_preparation_rejects_unsupported_cardinality(
    monkeypatch: pytest.MonkeyPatch, ids: tuple[str, ...]
) -> None:
    monkeypatch.setattr(_adapter, "compile_native", _unexpected_call)
    with pytest.raises(ParserError) as caught:
        NativeParserEngine().prepare(body=_BODY, action_ids=ids)
    assert caught.value.code == "INVALID_ARGUMENT"


@pytest.mark.parametrize(
    "artifacts",
    [
        {},
        {"read": _artifact(""), "second": _artifact("", action_id="second")},
        {"read": _artifact("", action_id="second")},
        {"read": _artifact(None)},
        {"read": _artifact({"decoded": "value"})},
    ],
)
def test_invalid_artifacts_never_reach_native(
    monkeypatch: pytest.MonkeyPatch, artifacts: Mapping[str, RawArtifact]
) -> None:
    prepared = _prepare()
    monkeypatch.setattr(_adapter, "parse_native", _unexpected_call)
    with pytest.raises(ParserError) as caught:
        prepared.parse(artifacts)
    assert caught.value.code == "INVALID_INPUT"


def test_prepared_native_reuses_compiled_state_after_failures_without_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extract = Mock(wraps=_registry.extract_template_body)
    compile_body = Mock(wraps=_adapter.compile_native)
    run = Mock(wraps=_adapter.parse_native)
    monkeypatch.setattr(_registry, "extract_template_body", extract)
    monkeypatch.setattr(_adapter, "compile_native", compile_body)
    monkeypatch.setattr(_adapter, "parse_native", run)
    good = "item A\r\n  value  first \t\r\n"
    malformed = "item synthetic_input"
    over_budget = " " * (NativeLimits().max_line_characters + 1)
    recovery = "item B\n  value second\n"
    artifacts = {"read": _artifact(good)}
    original = artifacts.copy()

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", _unexpected_call)
        patch.setattr(io, "open", _unexpected_call)
        patch.setattr(os, "open", _unexpected_call)
        patch.setattr(socket, "socket", _unexpected_call)
        prepared = _prepare()
        first = prepared.parse(MappingProxyType(artifacts))
        with pytest.raises(ParserError) as rejected:
            prepared.parse({"read": _artifact(malformed)})
        with pytest.raises(ParserError) as limited:
            prepared.parse({"read": _artifact(over_budget)})
        recovered = prepared.parse({"read": _artifact(recovery)})
        empty = prepared.parse({"read": _artifact("")})

    extract.assert_called_once_with(_RESOURCE, max_bytes=len(_RESOURCE))
    compile_body.assert_called_once_with(_BODY)
    calls = run.call_args_list
    assert [call.args[1] for call in calls] == [good, malformed, over_budget, recovery, ""]
    assert all(call.args[0] is calls[0].args[0] for call in calls)
    assert artifacts == original
    assert first == ({"id": "A", "value": " first \t"},)
    assert isinstance(first, tuple)
    assert isinstance(first[0], MappingProxyType)
    assert recovered == ({"id": "B", "value": "second"},)
    assert empty == ()
    assert rejected.value.code == "PARSE_FAILED"
    assert limited.value.code == "RESOURCE_LIMIT"
    for error in (rejected.value, limited.value):
        assert error.__cause__ is error.__context__ is None
        assert malformed not in str(error) + repr(error)


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"@synthetic_template\n", "INVALID_TEMPLATE"),
        (b"\xef\xbb\xbf" + _BODY, "INVALID_TEMPLATE"),
        (
            b'@section\nRoot\n  value {{ value | regex="(?=synthetic_template)" }}\n@end\n',
            "INVALID_TEMPLATE",
        ),
        (_BODY + b"#" * (NativeLimits().max_line_characters + 1) + b"\n", "RESOURCE_LIMIT"),
    ],
)
def test_native_compilation_failures_are_classified_and_sanitized(body: bytes, code: str) -> None:
    with pytest.raises(ParserError) as caught:
        _prepare(b"<template>\n" + body + b"</template>\n")
    assert caught.value.code == code
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "synthetic_template" not in str(caught.value) + repr(caught.value)


@pytest.mark.parametrize("operation", ["compile_native", "parse_native"])
def test_unexpected_engine_failures_propagate(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    failure = RuntimeError("Synthetic engine failure")
    prepared = _prepare()
    monkeypatch.setattr(_adapter, operation, Mock(side_effect=failure))
    with pytest.raises(RuntimeError) as caught:
        if operation == "compile_native":
            _prepare()
        else:
            prepared.parse({"read": _artifact("item A\n  value first\n")})
    assert caught.value is failure
