"""Validate complete acquired source text without interpreting the document."""

from dataclasses import dataclass, field
from typing import Literal

from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage

from ._failures import TransportError
from ._timeouts import _validate_source_limit


def action_decode_error(action_type: Literal["cli", "http"], /) -> TransportError:
    """Build the normalized failure to raise after leaving a decoder's handler."""
    if action_type == "cli":
        return TransportError(ErrorCode.COMMAND_ERROR, ErrorStage.ACTION)
    if action_type == "http":
        return TransportError(ErrorCode.API_ERROR, ErrorStage.ACTION)
    raise RuntimeError("The acquisition Action type is invalid.")


@dataclass(frozen=True, slots=True, init=False)
class AcquiredText:
    """Successful, complete Unicode source within the transport byte limit."""

    source: str = field(repr=False)

    def __init__(
        self, source: str, /, *, action_type: Literal["cli", "http"], max_source_bytes: int
    ) -> None:
        if not isinstance(source, str):
            raise RuntimeError("Acquired source must be text.")
        _validate_source_limit(max_source_bytes)
        size = str.__len__(source)
        if not str.isascii(source):
            length = size
            size = 0
            for index in range(length):
                point = ord(str.__getitem__(source, index))
                if 0xD800 <= point <= 0xDFFF:
                    raise action_decode_error(action_type)
                # Continue past the limit to give invalid Unicode precedence.
                size += 1 + (point >= 0x80) + (point >= 0x800) + (point >= 0x10000)
        if size > max_source_bytes:
            raise TransportError(ErrorCode.RESOURCE_LIMIT_EXCEEDED, ErrorStage.ACTION)
        object.__setattr__(self, "source", source)
