"""Exact parser resolution and common offline template preparation."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType

from nipstack_core.contracts.feature_selection import _matches_identifier

from ._contracts import (
    ParserCapabilities,
    ParserEngine,
    ParserEngineId,
    ParserError,
    PreparedParser,
)
from .template_resource import TemplateResourceError, extract_template_body

_CAPABILITIES: Mapping[ParserEngineId, ParserCapabilities] = MappingProxyType(
    {
        "native": ParserCapabilities(input_format="text", accepts_multiple_inputs=False),
        "jmespath": ParserCapabilities(input_format="json", accepts_multiple_inputs=True),
    }
)


@dataclass(frozen=True, slots=True, init=False, eq=False)
class ParserRegistry:
    """An owned engine mapping, not a discovery or Profile activation mechanism."""

    _engines: Mapping[ParserEngineId, ParserEngine] = field(repr=False)

    def __init__(self, *, engines: Mapping[ParserEngineId, ParserEngine]) -> None:
        object.__setattr__(self, "_engines", MappingProxyType(_checked_engines(engines)))

    def _validate_registrations(self) -> None:
        """Recheck the injected providers without exposing the registry mapping."""
        _checked_engines(getattr(self, "_engines", None))

    def require(self, engine_id: ParserEngineId, /) -> ParserEngine:
        """Resolve an exact V1 identifier or reject an invalid or unavailable engine."""
        if type(engine_id) is not str or engine_id not in _CAPABILITIES:
            raise ParserError("INVALID_ARGUMENT")
        engine = self._engines.get(engine_id)
        if engine is None:
            raise ParserError("ENGINE_UNAVAILABLE")
        return engine


def _checked_engines(
    engines: Mapping[ParserEngineId, ParserEngine] | None,
) -> dict[ParserEngineId, ParserEngine]:
    if not isinstance(engines, Mapping):
        raise ParserError("INVALID_ARGUMENT")
    copied: dict[ParserEngineId, ParserEngine] = {}
    for engine_id, engine in engines.items():
        if type(engine_id) is not str or engine_id not in _CAPABILITIES:
            raise ParserError("INVALID_ARGUMENT")
        if _get_capabilities(engine) != _CAPABILITIES[engine_id]:
            raise ParserError("INVALID_ARGUMENT")
        copied[engine_id] = engine
    return copied


def _get_capabilities(engine: ParserEngine) -> ParserCapabilities:
    capabilities = getattr(engine, "capabilities", None)
    if not isinstance(capabilities, ParserCapabilities) or not callable(
        getattr(engine, "prepare", None)
    ):
        raise ParserError("INVALID_ARGUMENT")
    return capabilities


def prepare_parser(
    engine: ParserEngine,
    *,
    action_ids: Sequence[str],
    resource: bytes,
    max_resource_bytes: int,
) -> PreparedParser:
    """Validate declarations and extract the template before engine preparation.

    Args:
        engine: The selected engine.
        action_ids: Ordered Action identifiers, copied into a tuple for preparation.
        resource: Bytes of the already acquired template envelope.
        max_resource_bytes: Positive limit for the full envelope, not the body alone.

    Raises:
        ParserError: Common preparation arguments, envelope or limit are invalid.
    """
    capabilities = _get_capabilities(engine)
    if isinstance(action_ids, (str, bytes)) or not isinstance(action_ids, Sequence):
        raise ParserError("INVALID_ARGUMENT")
    ids = tuple(action_ids)
    if (
        not ids
        or (not capabilities.accepts_multiple_inputs and len(ids) != 1)
        or any(
            not isinstance(action_id, str) or not _matches_identifier(action_id, 1)
            for action_id in ids
        )
        or len(set(ids)) != len(ids)
    ):
        raise ParserError("INVALID_ARGUMENT")

    try:
        body = extract_template_body(resource, max_bytes=max_resource_bytes)
    except TemplateResourceError as error:
        if error.code == "INVALID_ARGUMENT" or error.code == "RESOURCE_LIMIT":
            failure = ParserError(error.code)
        elif error.code == "INVALID_ENVELOPE" or error.code == "INVALID_ENCODING":
            failure = ParserError("INVALID_TEMPLATE")
        else:
            raise
    else:
        return engine.prepare(body=body, action_ids=ids)

    # Do not retain the extractor failure in the exception context.
    raise failure
