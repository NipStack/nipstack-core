"""Sanitized internal Observation Schema failures."""

from typing import Literal

_Code = Literal["INVALID_SCHEMA", "OBSERVATION_INVALID", "RESOURCE_LIMIT"]

_MESSAGES: dict[_Code, str] = {
    "INVALID_SCHEMA": "The Observation Schema is invalid or unsupported.",
    "OBSERVATION_INVALID": "The observation does not conform to its Schema.",
    "RESOURCE_LIMIT": "An Observation Schema validation resource limit was exceeded.",
}


class ObservationSchemaError(Exception):
    """An expected failure without raw Schema, observation or path information."""

    def __init__(self, code: _Code, *, schema_keyword: str | None = None) -> None:
        super().__init__(_MESSAGES[code])
        self.code = code
        self.schema_keyword = schema_keyword
