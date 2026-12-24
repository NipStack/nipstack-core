"""Reusable internal entry point for the admitted Collection pipeline."""

from dataclasses import dataclass, field
from importlib import metadata
from uuid import uuid4

from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.identities import _validate_text
from nipstack_core.contracts.requests import CollectionRequest
from nipstack_core.contracts.results import CollectionResult

from ._acquisition import CollectionClock, RuntimeLimits
from ._collector import execute_collection
from ._composition import TransportComposition
from ._observation import CollectionObserver


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class Runtime:
    """Hold one exact composition; allocate execution state for each call."""

    composition: TransportComposition = field(repr=False)
    limits: RuntimeLimits
    _version: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.composition, TransportComposition) or not isinstance(
            self.limits, RuntimeLimits
        ):
            raise NipStackCoreUsageError("Runtime requires TransportComposition and RuntimeLimits.")
        object.__setattr__(self, "_version", _installed_version())

    def collect(self, request: CollectionRequest, /) -> CollectionResult:
        if not isinstance(request, CollectionRequest):
            raise NipStackCoreUsageError("Collection execution requires a CollectionRequest.")
        collection_id = str(uuid4())
        clock = CollectionClock()
        return execute_collection(
            request,
            composition=self.composition,
            limits=self.limits,
            clock=clock,
            collection_id=collection_id,
            nipstack_core_version=self._version,
            observer=CollectionObserver(request.execution_control, clock, collection_id),
        )


def _installed_version() -> str:
    try:
        version = metadata.version("nipstack-core")
        _validate_text(version, "nipstack_core_version")
    except MemoryError:
        raise
    except Exception:
        # Distribution providers and metadata parsers may expose local paths.
        failure = RuntimeError(
            "Installed NipStack Core version metadata is unavailable or invalid."
        )
    else:
        return version
    raise failure from None
