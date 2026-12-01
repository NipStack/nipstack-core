"""Exercise the shared boundary without assuming real engine adapters are available."""

import builtins
import io
import os
import socket
from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType

import pytest

from nipstack_core import JSONDocument, JSONValue, RawArtifact
from nipstack_core.contracts.json_data import _freeze_json_document
from nipstack_core.parsers._contracts import (
    ParserCapabilities,
    ParserEngine,
    ParserEngineId,
    ParserError,
    PreparedParser,
    validate_parser_inputs,
)
from nipstack_core.parsers._registry import ParserRegistry, prepare_parser

_BODY = b"  exact body\xc3\xa9\r\n\r\n"
_RESOURCE = b"<doc>\r\nSynthetic template.\r\n</doc>\r\n<template>\r\n" + _BODY + b"</template>\r\n"
_NATIVE = ParserCapabilities(input_format="text", accepts_multiple_inputs=False)
_JMESPATH = ParserCapabilities(input_format="json", accepts_multiple_inputs=True)


class _PreparedProbe:
    def __init__(self, action_ids: tuple[str, ...]) -> None:
        self.action_ids = action_ids
        self.evaluations = 0

    def parse(self, artifacts: Mapping[str, RawArtifact], /) -> JSONDocument:
        sources = validate_parser_inputs(self.action_ids, artifacts)
        self.evaluations += 1
        return _freeze_json_document(sources)


class _RecordingEngine:
    def __init__(self, capabilities: ParserCapabilities) -> None:
        self.capabilities = capabilities
        self.preparations: list[tuple[bytes, tuple[str, ...]]] = []
        self.prepared: _PreparedProbe | None = None

    def prepare(self, *, body: bytes, action_ids: tuple[str, ...]) -> PreparedParser:
        self.preparations.append((body, action_ids))
        self.prepared = _PreparedProbe(action_ids)
        return self.prepared


def _artifact(action_id: str, content: JSONValue) -> RawArtifact:
    return RawArtifact(
        artifact_id="raw-" + action_id,
        action_id=action_id,
        kind="synthetic_response",
        content_type="application/octet-stream",
        content=content,
        acquired_at=datetime(2026, 1, 1, tzinfo=UTC),
        duration_ms=0,
    )


def _deny_io(*args: object, **kwargs: object) -> None:
    pytest.fail("The in-memory parser boundary attempted I/O.")


def test_registry_resolves_owned_snapshot_only() -> None:
    native = _RecordingEngine(_NATIVE)
    supplied: dict[ParserEngineId, ParserEngine] = {"native": native}
    registry = ParserRegistry(engines=MappingProxyType(supplied))
    supplied.clear()
    supplied["jmespath"] = _RecordingEngine(_JMESPATH)

    assert registry.require("native") is native
    with pytest.raises(ParserError) as caught:
        registry.require("jmespath")
    assert caught.value.code == "ENGINE_UNAVAILABLE"
    with pytest.raises(ParserError) as caught:
        ParserRegistry(engines={}).require("native")
    assert caught.value.code == "ENGINE_UNAVAILABLE"
    with pytest.raises(AttributeError):
        registry._engines = supplied
    with pytest.raises(TypeError):
        registry._engines["jmespath"] = supplied["jmespath"]


@pytest.mark.parametrize("engine_id", ["Native", "native ", "synthetic_identifier", []])
def test_registry_rejects_invalid_identifiers_without_echo(engine_id: object) -> None:
    registry = ParserRegistry(engines={"native": _RecordingEngine(_NATIVE)})
    with pytest.raises(ParserError) as caught:
        registry.require(engine_id)
    assert caught.value.code == "INVALID_ARGUMENT"
    assert "synthetic_identifier" not in repr(caught.value)


@pytest.mark.parametrize(
    "engines",
    [
        [],
        {"unknown": _RecordingEngine(_NATIVE)},
        {"native": object()},
        {"native": _RecordingEngine(_JMESPATH)},
        {
            "jmespath": _RecordingEngine(
                ParserCapabilities(input_format="json", accepts_multiple_inputs=False)
            )
        },
    ],
)
def test_registry_rejects_invalid_engine_bindings(engines: object) -> None:
    with pytest.raises(ParserError) as caught:
        ParserRegistry(engines=engines)
    assert caught.value.code == "INVALID_ARGUMENT"


@pytest.mark.parametrize("input_format,multiple", [("decoded_json", True), ("text", 1)])
def test_capabilities_reject_unapproved_formats_or_an_implicit_bool(
    input_format: object, multiple: object
) -> None:
    with pytest.raises(ParserError) as caught:
        ParserCapabilities(input_format=input_format, accepts_multiple_inputs=multiple)
    assert caught.value.code == "INVALID_ARGUMENT"


def test_prepare_and_parse_preserve_order_text_and_isolation_without_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _RecordingEngine(_JMESPATH)
    registry = ParserRegistry(engines={"jmespath": engine})
    ids = ["read_null", "read_string", "read_empty"]
    artifacts = {
        "read_empty": _artifact("read_empty", ""),
        "read_string": _artifact("read_string", '"null"'),
        "read_null": _artifact("read_null", "null"),
    }
    original = artifacts.copy()

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", _deny_io)
        patch.setattr(io, "open", _deny_io)
        patch.setattr(os, "open", _deny_io)
        patch.setattr(socket, "socket", _deny_io)
        prepared = prepare_parser(
            registry.require("jmespath"),
            action_ids=ids,
            resource=_RESOURCE,
            max_resource_bytes=len(_RESOURCE),
        )
        ids.reverse()
        first = prepared.parse(MappingProxyType(artifacts))
        assert artifacts == original
        artifacts["read_empty"] = _artifact("read_empty", " \t{}\r\n")
        second = prepared.parse(artifacts)

    expected_order = ("read_null", "read_string", "read_empty")
    assert engine.preparations == [(_BODY, expected_order)]
    assert isinstance(first, Mapping)
    assert tuple(first.items()) == (
        ("read_null", "null"),
        ("read_string", '"null"'),
        ("read_empty", ""),
    )
    assert second == {"read_null": "null", "read_string": '"null"', "read_empty": " \t{}\r\n"}


@pytest.mark.parametrize(
    ("capabilities", "ids"),
    [
        (_NATIVE, ("first", "second")),
        (_JMESPATH, ()),
        (_JMESPATH, ("read", "read")),
        (_JMESPATH, ("read.status",)),
        (_JMESPATH, ("Read",)),
        (_JMESPATH, (1,)),
        (_JMESPATH, "read"),
    ],
)
def test_invalid_action_declarations_do_not_reach_engine(
    capabilities: ParserCapabilities, ids: object
) -> None:
    engine = _RecordingEngine(capabilities)
    with pytest.raises(ParserError) as caught:
        prepare_parser(
            engine, action_ids=ids, resource=_RESOURCE, max_resource_bytes=len(_RESOURCE)
        )
    assert caught.value.code == "INVALID_ARGUMENT"
    assert not engine.preparations


@pytest.mark.parametrize(
    ("resource", "limit", "code"),
    [
        ("synthetic_path", len(_RESOURCE), "INVALID_ARGUMENT"),
        (_RESOURCE, True, "INVALID_ARGUMENT"),
        (_RESOURCE, len(_RESOURCE) - 1, "RESOURCE_LIMIT"),
        (b"synthetic_invalid_template", 100, "INVALID_TEMPLATE"),
        (b"<template>\n\xffsynthetic_invalid_template\n</template>", 100, "INVALID_TEMPLATE"),
    ],
)
def test_extractor_failures_are_sanitized_and_precede_engine_preparation(
    resource: object, limit: int, code: str
) -> None:
    engine = _RecordingEngine(_NATIVE)
    with pytest.raises(ParserError) as caught:
        prepare_parser(engine, action_ids=["read"], resource=resource, max_resource_bytes=limit)
    assert caught.value.code == code
    assert "synthetic_" not in str(caught.value) + repr(caught.value)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert not engine.preparations


def test_unexpected_engine_failure_propagates_unchanged() -> None:
    failure = RuntimeError("synthetic adapter bug")

    class _BrokenEngine:
        capabilities = _NATIVE

        def prepare(self, *, body: bytes, action_ids: tuple[str, ...]) -> PreparedParser:
            raise failure

    with pytest.raises(RuntimeError) as caught:
        prepare_parser(
            _BrokenEngine(),
            action_ids=("read",),
            resource=_RESOURCE,
            max_resource_bytes=len(_RESOURCE),
        )
    assert caught.value is failure


@pytest.mark.parametrize(
    "entries",
    [
        None,
        {},
        {"read": _artifact("read", ""), "unexpected": _artifact("unexpected", "")},
        {"unexpected": _artifact("unexpected", "")},
        {"read": "synthetic_payload"},
        {"read": _artifact("wrong_action", "")},
        {"read": _artifact("read", None)},
        {"read": _artifact("read", {"synthetic_payload": True})},
    ],
)
def test_invalid_parser_inputs_do_not_reach_evaluation(entries: object) -> None:
    engine = _RecordingEngine(_NATIVE)
    prepared = prepare_parser(
        engine, action_ids=("read",), resource=_RESOURCE, max_resource_bytes=len(_RESOURCE)
    )
    with pytest.raises(ParserError) as caught:
        prepared.parse(entries)
    assert caught.value.code == "INVALID_INPUT"
    assert "synthetic_payload" not in repr(caught.value)
    assert "wrong_action" not in repr(caught.value)
    assert engine.prepared is not None
    assert engine.prepared.evaluations == 0
    assert prepared.parse({"read": _artifact("read", "")}) == {"read": ""}
    assert engine.prepared.evaluations == 1


def test_mapping_defaults_cannot_replace_missing_action_keys() -> None:
    class _InputsWithDefaults(dict[str, RawArtifact]):
        get = Mapping.get

        def __missing__(self, action_id: str) -> RawArtifact:
            return _artifact(action_id, "null")

    artifacts = _InputsWithDefaults(unexpected=_artifact("unexpected", "null"))
    with pytest.raises(ParserError) as caught:
        validate_parser_inputs(("read",), artifacts)
    assert caught.value.code == "INVALID_INPUT"
