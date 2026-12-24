"""Synchronous metadata-only observation state for one Collection."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from nipstack_core.contracts.events import EventKind, ExecutionControl, ExecutionEvent
from nipstack_core.contracts.operational_errors import (
    DiagnosticCode,
    ErrorCode,
    ErrorStage,
    NipStackCoreDiagnostic,
)
from nipstack_core.contracts.results import CollectionStatus, FeatureStatus

if TYPE_CHECKING:
    from ._acquisition import CollectionClock


class ObservationFault(RuntimeError):
    """An internal event defect, not a consumer callback failure."""


class ObservationClockFault(RuntimeError):
    """The Collection can no longer establish trustworthy timing."""


class CollectionObserver:
    __slots__ = ("_control", "_clock", "_collection_id", "profile_id", "diagnostics", "failed")

    def __init__(
        self, control: ExecutionControl | None, clock: CollectionClock, collection_id: str
    ) -> None:
        self._control = control
        self._clock = clock
        self._collection_id = collection_id
        self.profile_id: str | None = None
        self.diagnostics: list[NipStackCoreDiagnostic] = []
        self.failed = False

    @property
    def active(self) -> bool:
        return self._control is not None

    def now(self) -> datetime:
        try:
            return self._clock.now()
        except MemoryError:
            raise
        except Exception:
            self._control = None
        raise ObservationClockFault("Invalid Collection UTC time.") from None

    def ticks(self) -> int:
        try:
            return self._clock.ticks()
        except MemoryError:
            raise
        except Exception:
            self._control = None
        raise ObservationClockFault("Invalid Collection monotonic time.") from None

    def emit(
        self,
        kind: EventKind,
        /,
        *,
        timestamp: datetime | None = None,
        action_id: str | None = None,
        feature_id: str | None = None,
        status: CollectionStatus | FeatureStatus | None = None,
        error_code: ErrorCode | None = None,
        duration_ms: float | None = None,
    ) -> None:
        control = self._control
        if control is None:
            return
        at = self.now() if timestamp is None else timestamp
        try:
            event = ExecutionEvent(
                kind=kind,
                timestamp=at,
                collection_id=self._collection_id,
                profile_id=self.profile_id,
                action_id=action_id,
                feature_id=feature_id,
                status=status,
                error_code=error_code,
                duration_ms=duration_ms,
            )
            self._notify(control, event)
        except MemoryError:
            raise
        except Exception:
            self._control = None
            self.failed = True
        else:
            return
        raise ObservationFault("Could not dispatch a Collection execution event.")

    def _notify(self, control: ExecutionControl, event: ExecutionEvent) -> None:
        try:
            control.on_event(event)
        except MemoryError:
            raise
        except Exception:
            self._control = None
            self.diagnostics.append(
                NipStackCoreDiagnostic(
                    code=DiagnosticCode.EVENT_CALLBACK_FAILED, stage=ErrorStage.INTERNAL
                )
            )
