"""Internal preparation and execution boundary for V1 parsers."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol, TypeAlias

from nipstack_core.contracts.artifacts import RawArtifact
from nipstack_core.contracts.json_data import JSONDocument

ParserEngineId: TypeAlias = Literal["native", "jmespath"]
ParserErrorCode: TypeAlias = Literal[
    "INVALID_ARGUMENT",
    "ENGINE_UNAVAILABLE",
    "INVALID_TEMPLATE",
    "RESOURCE_LIMIT",
    "INVALID_INPUT",
    "PARSE_FAILED",
]

_MESSAGES: Mapping[ParserErrorCode, str] = {
    "INVALID_ARGUMENT": "Parser arguments are invalid.",
    "ENGINE_UNAVAILABLE": "The declared parser engine is unavailable.",
    "INVALID_TEMPLATE": "The parser template is invalid.",
    "RESOURCE_LIMIT": "A parser resource limit was exceeded.",
    "INVALID_INPUT": "Parser inputs do not match the declared Actions or lack source text.",
    "PARSE_FAILED": "The parser could not produce a document from the supplied source text.",
}


class ParserError(Exception):
    """An expected boundary failure with a closed code and a fixed message."""

    def __init__(self, code: ParserErrorCode) -> None:
        self.code = code
        super().__init__(_MESSAGES[code])


@dataclass(frozen=True, slots=True, kw_only=True)
class ParserCapabilities:
    """Expected source text format and supported input cardinality."""

    input_format: Literal["text", "json"]
    accepts_multiple_inputs: bool

    def __post_init__(self) -> None:
        if (
            type(self.input_format) is not str
            or self.input_format not in ("text", "json")
            or type(self.accepts_multiple_inputs) is not bool
        ):
            raise ParserError("INVALID_ARGUMENT")


class PreparedParser(Protocol):
    """Reusable compiled state with owned Action IDs and no per-Collection state."""

    def parse(self, artifacts: Mapping[str, RawArtifact], /) -> JSONDocument:
        """Validate inputs before evaluation and return an owned, frozen document."""
        ...


class ParserEngine(Protocol):
    """An explicitly supplied engine with stable capabilities and configuration."""

    @property
    def capabilities(self) -> ParserCapabilities: ...

    def prepare(self, *, body: bytes, action_ids: tuple[str, ...]) -> PreparedParser:
        """Prepare exact body bytes offline using the validated, ordered Action IDs."""
        ...


def validate_parser_inputs(
    action_ids: tuple[str, ...], artifacts: Mapping[str, RawArtifact], /
) -> dict[str, str]:
    """Return a fresh mapping of source text in prepared Action order.

    Args:
        action_ids: Nonempty, unique Action IDs from shared preparation.
        artifacts: Exactly those acquired, unmasked inputs, keyed by Action ID.

    Raises:
        ParserError: The keys, artifact values or available source text do not match.
    """
    if not isinstance(artifacts, Mapping) or len(artifacts) != len(action_ids):
        raise ParserError("INVALID_INPUT")
    expected_ids = set(action_ids)
    if any(not isinstance(key, str) or key not in expected_ids for key in artifacts):
        raise ParserError("INVALID_INPUT")
    sources: dict[str, str] = {}
    for action_id in action_ids:
        artifact = artifacts.get(action_id)
        if not isinstance(artifact, RawArtifact) or artifact.action_id != action_id:
            raise ParserError("INVALID_INPUT")
        content = artifact.content
        if not isinstance(content, str):
            raise ParserError("INVALID_INPUT")
        sources[action_id] = content
    return sources
