"""Measure compact JSON directly over validated FeatureData."""

import json
from collections.abc import Iterator, Mapping

from nipstack_core.contracts.json_data import JSONDocument, JSONValue

_STRING_CHUNK = 4096


def measure_feature_data(document: JSONDocument, limit: int, /) -> int | None:
    """Return the compact UTF-8 byte count, or None on definite individual overflow."""
    if not isinstance(document, (Mapping, list, tuple)):
        raise RuntimeError("Feature data must have a JSON object or array root.")
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    size = 0
    for count in _sizes(document, encoder):
        size += count
        if size > limit:
            return None
    return size


def _sizes(value: JSONValue, encoder: json.JSONEncoder) -> Iterator[int]:
    if isinstance(value, Mapping):
        yield 2
        for index, (key, child) in enumerate(value.items()):
            yield 1 + bool(index)
            yield from _string_sizes(key, encoder)
            yield from _sizes(child, encoder)
    elif isinstance(value, (tuple, list)):
        yield 2
        for index, child in enumerate(value):
            if index:
                yield 1
            yield from _sizes(child, encoder)
    elif isinstance(value, str):
        yield from _string_sizes(value, encoder)
    elif value is None or isinstance(value, (int, float)):
        yield len(encoder.encode(value))
    else:
        raise RuntimeError("Feature data contains an unsupported JSON value.")


def _string_sizes(value: str, encoder: json.JSONEncoder) -> Iterator[int]:
    if not isinstance(value, str):
        raise RuntimeError("Feature data object keys must be strings.")
    yield 2
    # JSON string escaping is local to each code point; count only one pair of quotes.
    for start in range(0, str.__len__(value), _STRING_CHUNK):
        fragment = encoder.encode(str.__getitem__(value, slice(start, start + _STRING_CHUNK)))
        yield (len(fragment) if fragment.isascii() else len(fragment.encode("utf-8"))) - 2
