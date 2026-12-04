"""Internal preparation and validation of Draft 2020-12 Observation Schemas."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType
from typing import TypeAlias

import rfc8785
from jsonschema import Draft202012Validator, FormatChecker, validators
from jsonschema.exceptions import ValidationError
from jsonschema.protocols import Validator
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import SchemaRegistry

from nipstack_core.contracts.identities import SchemaIdentity
from nipstack_core.contracts.json_data import JSONDocument

from ._errors import ObservationSchemaError
from ._schema import _FORMATS, _KEYWORDS, _Node, _Schema, check_schema_policy, decode_schema
from ._snapshot import snapshot_document

_MAX_VALIDATION_WORK = 4_000_000
_Handler: TypeAlias = Callable[[Validator, object, object, _Node], Iterable[ValidationError] | None]


# An explicit Registry defaults to denial, unlike jsonschema's implicit registry.
_REGISTRY: SchemaRegistry = Registry()
_FORMAT_CHECKER = FormatChecker(formats=_FORMATS)


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class PreparedObservationSchema:
    """An owned, reusable Schema and its canonical content identity."""

    identity: SchemaIdentity
    _schema: _Schema
    _literal_weights: Mapping[tuple[int, str], int]

    def validate(self, document: JSONDocument, /) -> None:
        """Validate a temporary snapshot without replacing the observation.

        Raises:
            NipStackCoreUsageError: The argument is not a JSON document.
            ObservationSchemaError: The observation fails an assertion or exceeds a limit.
        """
        snapshot = snapshot_document(document)
        remaining = _MAX_VALIDATION_WORK

        def wrap(keyword: str, handler: _Handler) -> _Handler:
            def metered(
                validator: Validator, value: object, instance: object, schema: _Node
            ) -> Iterable[ValidationError] | None:
                nonlocal remaining
                assert isinstance(schema, dict)
                cost = 1 + _reservation(keyword, value, instance, schema, self._literal_weights)
                if cost > remaining:
                    raise ObservationSchemaError("RESOURCE_LIMIT", schema_keyword=keyword)
                remaining -= cost
                return handler(validator, value, instance, schema)

            return metered

        # No version registration; descendants without a dialect keep this invocation's class.
        metered_validator: type[Draft202012Validator] = validators.extend(  # type: ignore[no-untyped-call]
            Draft202012Validator,
            {
                key: wrap(key, handler)
                for key, handler in Draft202012Validator.VALIDATORS.items()
                if key in _KEYWORDS
            },
        )
        validator = metered_validator(
            self._schema, registry=_REGISTRY, format_checker=_FORMAT_CHECKER
        )
        try:
            error = next(validator.iter_errors(snapshot), None)
        except Unresolvable:
            pass
        else:
            if error is None:
                return
            keyword = _diagnostic_keyword(error)
            del error
            raise ObservationSchemaError("OBSERVATION_INVALID", schema_keyword=keyword)
        raise RuntimeError("A prepared Observation Schema reference could not be resolved.")


def prepare_observation_schema(source: bytes, /) -> PreparedObservationSchema:
    """Prepare already acquired Schema bytes offline, before exposing an identity."""
    schema = decode_schema(source)
    weights = check_schema_policy(schema)
    meta = Draft202012Validator(
        Draft202012Validator.META_SCHEMA, registry=_REGISTRY, format_checker=None
    )
    error = next(meta.iter_errors(schema), None)
    if error is not None:
        keyword = _diagnostic_keyword(error)
        del error
        raise ObservationSchemaError("INVALID_SCHEMA", schema_keyword=keyword)
    identity = SchemaIdentity(digest="sha256:" + sha256(rfc8785.dumps(schema)).hexdigest())
    return PreparedObservationSchema(identity, schema, MappingProxyType(weights))


def _diagnostic_keyword(error: ValidationError) -> str | None:
    keyword: object = error.validator
    if isinstance(keyword, str) and keyword in _KEYWORDS:
        return keyword
    return None


def _reservation(
    keyword: str,
    value: object,
    instance: object,
    schema: _Schema,
    literal_weights: Mapping[tuple[int, str], int],
) -> int:
    if keyword in ("const", "enum"):
        return literal_weights[(id(schema), keyword)]
    if keyword == "allOf":
        assert isinstance(value, list)
        return len(value)
    if isinstance(instance, dict):
        if keyword in ("properties", "required"):
            assert isinstance(value, (dict, list))
            return len(value)
        if keyword == "additionalProperties":
            return len(instance) * (2 if isinstance(value, dict) else 1)
        if keyword == "propertyNames":
            return len(instance)
    elif isinstance(instance, list):
        if keyword == "items":
            prefix = schema.get("prefixItems", [])
            assert isinstance(prefix, list)
            return max(0, len(instance) - len(prefix))
        if keyword == "prefixItems":
            assert isinstance(value, list)
            return min(len(instance), len(value))
    return 0
