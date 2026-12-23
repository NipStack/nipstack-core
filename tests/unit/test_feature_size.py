"""Qualify the retention byte count independently of the Collector."""

import json

import pytest

from nipstack_core.contracts.json_data import JSONDocument, _freeze_json_document
from nipstack_core.execution._feature_size import measure_feature_data


@pytest.mark.parametrize(
    "plain",
    [
        {},
        [],
        {
            'clé😀"\\\t': [
                -0.0,
                1e-7,
                -2e99,
                -100,
                10**300,
                True,
                False,
                None,
                {"nested": ["e\u0301", "\b\f\r\n\t\u0000\u001f", "\u2028中", {}]},
            ]
        },
        {("a" * 4095) + 'é"😀\\\x01\n' + ("b" * 8192): ("x" * 8191) + '😀\n\\"é'},
    ],
)
def test_compact_utf8_matches_reference_on_owned_frozen_documents(plain: JSONDocument) -> None:
    expected = len(
        json.dumps(
            plain, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=False
        ).encode("utf-8")
    )
    frozen = _freeze_json_document(plain)
    assert measure_feature_data(frozen, expected) == expected
    assert measure_feature_data(frozen, expected - 1) is None


def test_unencodable_string_is_not_a_retention_rejection() -> None:
    with pytest.raises(UnicodeEncodeError):
        measure_feature_data(("\ud800",), 100)
