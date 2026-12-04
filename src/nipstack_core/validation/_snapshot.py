"""Owned temporary observation snapshots and validation input budgets."""

import json
from collections.abc import Mapping
from math import isfinite

from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.json_data import _validate_json_string

from ._errors import ObservationSchemaError

_MAX_DEPTH = 64
_MAX_VALUES = 1_000_000
_MAX_BYTES = 8 * 1024**2
_INTEGER_BOUND = 10**640


def snapshot_document(document: object) -> dict[str, object] | list[object]:
    """Copy JSON containers, checking usage and resource limits before validation."""
    if not isinstance(document, (Mapping, list, tuple)):
        raise NipStackCoreUsageError("An observation must have a JSON object or array root.")
    remaining = _MAX_VALUES
    ancestors: set[int] = set()

    def copy(value: object, depth: int) -> object:
        nonlocal remaining
        if not remaining:
            raise ObservationSchemaError("RESOURCE_LIMIT")
        remaining -= 1
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str):
            _validate_json_string(value)
            return value
        if isinstance(value, int):
            if not -_INTEGER_BOUND < value < _INTEGER_BOUND:
                raise ObservationSchemaError("RESOURCE_LIMIT")
            return value
        if isinstance(value, float):
            if not isfinite(value):
                raise NipStackCoreUsageError("Observation numbers must be finite.")
            return value
        if not isinstance(value, (Mapping, list, tuple)):
            raise NipStackCoreUsageError("The observation contains an unsupported JSON value.")
        identity = id(value)
        if identity in ancestors:
            raise NipStackCoreUsageError("The observation cannot contain cycles.")
        if depth >= _MAX_DEPTH:
            raise ObservationSchemaError("RESOURCE_LIMIT")
        ancestors.add(identity)
        try:
            if isinstance(value, Mapping):
                result: dict[str, object] = {}
                for key, child in value.items():
                    if not isinstance(key, str):
                        raise NipStackCoreUsageError("Observation object keys must be strings.")
                    _validate_json_string(key)
                    result[key] = copy(child, depth + 1)
                return result
            return [copy(child, depth + 1) for child in value]
        finally:
            ancestors.remove(identity)

    snapshot = copy(document, 0)
    assert isinstance(snapshot, (dict, list))
    remaining_bytes = _MAX_BYTES
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    for fragment in encoder.iterencode(snapshot):
        if len(fragment) > remaining_bytes:
            raise ObservationSchemaError("RESOURCE_LIMIT")
        remaining_bytes -= len(fragment) if fragment.isascii() else len(fragment.encode("utf-8"))
        if remaining_bytes < 0:
            raise ObservationSchemaError("RESOURCE_LIMIT")
    return snapshot
