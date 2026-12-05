"""Compose one selected Feature from already acquired Profile resources."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from nipstack_core.contracts.artifacts import RawArtifact
from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.identities import SchemaIdentity
from nipstack_core.contracts.json_data import JSONDocument
from nipstack_core.parsers._contracts import PreparedParser
from nipstack_core.parsers._registry import ParserRegistry, prepare_parser
from nipstack_core.profiles._load_types import LoadedProfile
from nipstack_core.validation._observation import (
    PreparedObservationSchema,
    prepare_observation_schema,
)

_PreparationCode = Literal[
    "FEATURE_NOT_FOUND",
    "ACTION_NOT_FOUND",
    "TEMPLATE_NOT_FOUND",
    "SCHEMA_NOT_FOUND",
]
_MESSAGES: Mapping[_PreparationCode, str] = {
    "FEATURE_NOT_FOUND": "The selected Feature is not declared in the Profile.",
    "ACTION_NOT_FOUND": "A selected Feature input Action is not declared in the Profile.",
    "TEMPLATE_NOT_FOUND": "The selected Feature template is missing from the Profile snapshot.",
    "SCHEMA_NOT_FOUND": "The selected Feature Schema is missing from the Profile snapshot.",
}


class FeaturePreparationError(Exception):
    """A missing declaration or resource in the selected Profile snapshot."""

    def __init__(self, code: _PreparationCode) -> None:
        self.code = code
        super().__init__(_MESSAGES[code])


@dataclass(frozen=True, slots=True, eq=False)
class PreparedFeature:
    """Reusable offline components for one Feature, not evidence of Profile activation."""

    feature_id: str
    action_ids: tuple[str, ...]
    _parser: PreparedParser = field(repr=False)
    _schema: PreparedObservationSchema = field(repr=False)

    @property
    def schema_identity(self) -> SchemaIdentity:
        return self._schema.identity

    def process(self, artifacts: Mapping[str, RawArtifact], /) -> JSONDocument:
        """Return the parser's document only after it passes Schema validation."""
        document = self._parser.parse(artifacts)
        self._schema.validate(document)
        return document


def prepare_feature(
    loaded: LoadedProfile,
    *,
    feature_id: str,
    parser_registry: ParserRegistry,
    max_template_resource_bytes: int,
) -> PreparedFeature:
    """Prepare one exact Feature from a single snapshot without acquiring resources."""
    if not isinstance(loaded, LoadedProfile):
        raise NipStackCoreUsageError("Feature preparation requires a LoadedProfile.")
    if type(feature_id) is not str:
        raise NipStackCoreUsageError("Feature ID must be a string.")
    if not isinstance(parser_registry, ParserRegistry):
        raise NipStackCoreUsageError("Feature preparation requires a ParserRegistry.")

    profile = loaded.definition
    feature = profile.features.get(feature_id)
    if feature is None:
        raise FeaturePreparationError("FEATURE_NOT_FOUND")
    action_ids = tuple(feature.inputs)
    if any(action_id not in profile.actions for action_id in action_ids):
        raise FeaturePreparationError("ACTION_NOT_FOUND")
    template = loaded.resources.get(feature.parser.template)
    if template is None:
        raise FeaturePreparationError("TEMPLATE_NOT_FOUND")
    schema_resource = loaded.resources.get(feature.schema)
    if schema_resource is None:
        raise FeaturePreparationError("SCHEMA_NOT_FOUND")

    parser = prepare_parser(
        parser_registry.require(feature.parser.engine),
        action_ids=action_ids,
        resource=template,
        max_resource_bytes=max_template_resource_bytes,
    )
    schema = prepare_observation_schema(schema_resource)
    return PreparedFeature(feature.feature_id, action_ids, parser, schema)
