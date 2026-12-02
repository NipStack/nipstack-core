"""Connect the Native engine to the common offline parser boundary."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from nipstack_core.contracts.artifacts import RawArtifact
from nipstack_core.contracts.json_data import JSONDocument

from .._contracts import ParserCapabilities, ParserError, PreparedParser, validate_parser_inputs
from .compiler import compile_native
from .model import CompiledNativeTemplate, NativeError
from .runtime import parse_native

_CAPABILITIES = ParserCapabilities(input_format="text", accepts_multiple_inputs=False)


class NativeParserEngine:
    """Stateless adapter for explicit registration under the ``native`` engine ID."""

    __slots__ = ()

    @property
    def capabilities(self) -> ParserCapabilities:
        return _CAPABILITIES

    def prepare(self, *, body: bytes, action_ids: tuple[str, ...]) -> PreparedParser:
        """Compile a body and Action IDs validated by shared preparation."""
        ids = tuple(action_ids)
        if len(ids) != 1:
            raise ParserError("INVALID_ARGUMENT")
        try:
            template = compile_native(body)
        except NativeError as error:
            failure = _translate_native_error(error, rejected="INVALID_TEMPLATE")
        else:
            return _PreparedNativeParser(ids, template)

        # Raise outside the handler so the source exception is not retained.
        raise failure


@dataclass(frozen=True, slots=True)
class _PreparedNativeParser:
    _action_ids: tuple[str, ...] = field(repr=False)
    _template: CompiledNativeTemplate = field(repr=False)

    def parse(self, artifacts: Mapping[str, RawArtifact], /) -> JSONDocument:
        sources = validate_parser_inputs(self._action_ids, artifacts)
        text = sources[self._action_ids[0]]
        try:
            return parse_native(self._template, text)
        except NativeError as error:
            failure = _translate_native_error(error, rejected="PARSE_FAILED")
        raise failure


def _translate_native_error(
    error: NativeError, *, rejected: Literal["INVALID_TEMPLATE", "PARSE_FAILED"]
) -> ParserError:
    if error.code == "INVALID_ARGUMENT" or error.code == "RESOURCE_LIMIT":
        return ParserError(error.code)
    return ParserError(rejected)
