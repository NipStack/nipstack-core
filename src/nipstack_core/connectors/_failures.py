"""Expected transport failures and preservation of primary cleanup failures."""

from collections.abc import Callable
from typing import Never

from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage, RetryHint

_ALLOWED = {
    ErrorStage.CONNECTION: frozenset(
        {
            ErrorCode.TARGET_INVALID,
            ErrorCode.AUTHENTICATION_ERROR,
            ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            ErrorCode.API_ERROR,
            ErrorCode.CONNECTION_ERROR,
            ErrorCode.CONNECTION_TIMEOUT,
            ErrorCode.OPERATION_TIMEOUT,
        }
    ),
    ErrorStage.SESSION_SETUP: frozenset(
        {
            ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            ErrorCode.SESSION_SETUP_ERROR,
            ErrorCode.OPERATION_TIMEOUT,
        }
    ),
    ErrorStage.ACTION: frozenset(
        {
            ErrorCode.AUTHENTICATION_ERROR,
            ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            ErrorCode.COMMAND_ERROR,
            ErrorCode.API_ERROR,
            ErrorCode.OPERATION_TIMEOUT,
            ErrorCode.CONNECTION_ERROR,
            ErrorCode.CONNECTION_TIMEOUT,
        }
    ),
    ErrorStage.CLEANUP: frozenset({ErrorCode.CLEANUP_ERROR}),
}
_NEVER = frozenset(
    {
        ErrorCode.TARGET_INVALID,
        ErrorCode.AUTHENTICATION_ERROR,
        ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        ErrorCode.CLEANUP_ERROR,
    }
)


class TransportError(Exception):
    """An expected failure with no attached input or third-party exception."""

    def __init__(
        self, code: ErrorCode, stage: ErrorStage, /, *, secondary_cleanup_failed: bool = False
    ) -> None:
        if (
            not isinstance(code, ErrorCode)
            or not isinstance(stage, ErrorStage)
            or code not in _ALLOWED.get(stage, ())
            or type(secondary_cleanup_failed) is not bool
            or (secondary_cleanup_failed and not _can_have_secondary(code, stage))
        ):
            raise NipStackCoreUsageError("The transport failure classification is invalid.")
        super().__init__(code.value.replace("_", " ").capitalize() + ".")
        self._code = code
        self._stage = stage
        self._secondary_cleanup_failed = secondary_cleanup_failed

    @property
    def code(self) -> ErrorCode:
        return self._code

    @property
    def stage(self) -> ErrorStage:
        return self._stage

    @property
    def retry_hint(self) -> RetryHint:
        return RetryHint.NEVER if self.code in _NEVER else RetryHint.UNKNOWN

    @property
    def secondary_cleanup_failed(self) -> bool:
        return self._secondary_cleanup_failed


def _can_have_secondary(code: ErrorCode, stage: ErrorStage) -> bool:
    return (
        stage in (ErrorStage.CONNECTION, ErrorStage.ACTION) and code is not ErrorCode.TARGET_INVALID
    )


def raise_after_cleanup(primary: BaseException, cleanup: Callable[[], None], /) -> Never:
    """Run one applicable cleanup, then raise without replacing the primary failure.

    Call after leaving the handler that caught the primary. The caller owns
    applicability, resource limits and state; this does not decide when to clean up.
    """
    if isinstance(primary, TransportError) and (
        not _can_have_secondary(primary.code, primary.stage) or primary.secondary_cleanup_failed
    ):
        raise RuntimeError("The transport failure cannot have a secondary cleanup.") from primary
    try:
        cleanup()
    except BaseException as caught:
        secondary = caught
    else:
        raise primary

    if not isinstance(secondary, Exception):
        raise secondary
    if not isinstance(primary, Exception):
        primary.add_note("Transport cleanup also failed.")
        raise primary
    if isinstance(primary, MemoryError):
        raise primary
    if isinstance(secondary, MemoryError):
        raise secondary
    if isinstance(secondary, TransportError) and secondary.code is not ErrorCode.CLEANUP_ERROR:
        invalid = RuntimeError("Transport cleanup must report a cleanup failure.")
        invalid.__cause__ = secondary
        secondary = invalid
    if isinstance(primary, TransportError) and isinstance(secondary, TransportError):
        raise TransportError(primary.code, primary.stage, secondary_cleanup_failed=True)
    raise ExceptionGroup("Transport operation and cleanup both failed.", [primary, secondary])
