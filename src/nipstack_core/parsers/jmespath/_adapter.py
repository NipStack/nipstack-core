"""Connect JMESPath to the common offline parser boundary."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from nipstack_core.contracts.artifacts import RawArtifact
from nipstack_core.contracts.json_data import JSONDocument

from .._contracts import ParserCapabilities, ParserError, PreparedParser, validate_parser_inputs
from ._data import decode_sources, freeze_result
from ._expression import evaluate, prepare_expression

if TYPE_CHECKING:
    from jmespath.visitor import _TreeNode

_CAPABILITIES = ParserCapabilities(input_format="json", accepts_multiple_inputs=True)
_MAX_INPUTS = 8


class JMESPathParserEngine:
    """Stateless adapter for explicit registration under the ``jmespath`` engine ID."""

    __slots__ = ()

    @property
    def capabilities(self) -> ParserCapabilities:
        return _CAPABILITIES

    def prepare(self, *, body: bytes, action_ids: tuple[str, ...]) -> PreparedParser:
        """Compile a body and Action IDs validated by shared preparation."""
        ids = tuple(action_ids)
        if not ids or not isinstance(body, bytes):
            raise ParserError("INVALID_ARGUMENT")
        if len(ids) > _MAX_INPUTS:
            raise ParserError("RESOURCE_LIMIT")
        return _PreparedJMESPathParser(ids, prepare_expression(body))


@dataclass(frozen=True, slots=True)
class _PreparedJMESPathParser:
    _action_ids: tuple[str, ...] = field(repr=False)
    _tree: _TreeNode = field(repr=False)

    def parse(self, artifacts: Mapping[str, RawArtifact], /) -> JSONDocument:
        sources = validate_parser_inputs(self._action_ids, artifacts)
        context = decode_sources(sources)
        return freeze_result(evaluate(self._tree, context))
