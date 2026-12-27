"""The explicitly composed, lazily initialized production collection path."""

from threading import Lock
from typing import TYPE_CHECKING

from nipstack_core.contracts import CollectionRequest, CollectionResult, NipStackCoreUsageError

if TYPE_CHECKING:
    from nipstack_core.profiles._load_types import LoadedProfile, LoadLimits

    from ._runtime import Runtime

_PROFILE_PACKAGE = "nipstack_core.resources.profiles"
_PROFILE_ID = "cisco.nxos.cli"
_PROFILE_VERSION = "1.0.0"
_FEATURE_ID = "check.platform.system"
_INSTALLATION_ERROR = "The bundled NipStack Core SSH Profile is unavailable or invalid."

_initialization_lock = Lock()
_runtime: "Runtime | None" = None


def collect(request: CollectionRequest) -> CollectionResult:
    """Run a synchronous Collection with an explicitly selected bundled Profile.

    The first call prepares the installed production composition without network
    I/O. The Runtime then owns the Collection, including any needed SSH Session.

    Args:
        request: The target, Profile ID, Feature selection and collection options.

    Returns:
        The Runtime's result, including structured operational failures.

    Raises:
        NipStackCoreUsageError: The argument is not a CollectionRequest.
        RuntimeError: The installed production composition cannot be initialized.
    """
    if not isinstance(request, CollectionRequest):
        raise NipStackCoreUsageError("Collection execution requires a CollectionRequest.")
    return _get_runtime().collect(request)


def _get_runtime() -> "Runtime":
    global _runtime
    with _initialization_lock:
        if _runtime is None:
            _runtime = _build_runtime()
        return _runtime


def _load_bundled_profile(limits: "LoadLimits") -> "LoadedProfile":
    from importlib.resources import files
    from pathlib import Path

    from nipstack_core.profiles.loader import ProfileLoadError, load_profile

    try:
        package = files(_PROFILE_PACKAGE)
        if isinstance(package, Path) and package.is_absolute():
            return load_profile(package.joinpath("cisco", "nxos", "cli"), limits=limits)
    except (ProfileLoadError, FileNotFoundError, NotADirectoryError):
        pass
    except ModuleNotFoundError as error:
        if error.name not in {"nipstack_core.resources", _PROFILE_PACKAGE}:
            raise
    # Raise outside the handler so the original exception is not attached.
    raise RuntimeError(_INSTALLATION_ERROR)


def _build_runtime() -> "Runtime":
    from nipstack_core.connectors._timeouts import ConnectorTimeoutDefaults, TransportLimits
    from nipstack_core.connectors.ssh._connector import SSHConnector
    from nipstack_core.parsers._registry import ParserRegistry
    from nipstack_core.parsers.native._adapter import NativeParserEngine
    from nipstack_core.profiles.loader import LoadLimits
    from nipstack_core.profiles.registry import PreparedProfileSet

    from ._acquisition import RuntimeLimits
    from ._composition import TransportComposition
    from ._runtime import Runtime

    load_limits = LoadLimits()
    loaded = _load_bundled_profile(load_limits)
    if (loaded.definition.profile_id, loaded.definition.version) != (_PROFILE_ID, _PROFILE_VERSION):
        raise RuntimeError(_INSTALLATION_ERROR)

    prepared = PreparedProfileSet(candidates=(loaded,))
    if prepared.issues or tuple(prepared.profiles) != (_PROFILE_ID,):
        raise RuntimeError(_INSTALLATION_ERROR)
    if prepared.profiles[_PROFILE_ID] is not loaded:
        raise RuntimeError(_INSTALLATION_ERROR)

    composition = TransportComposition(
        implementations=(
            SSHConnector(
                timeouts=ConnectorTimeoutDefaults(connect_timeout=10, operation_timeout=30)
            ),
        ),
        prepared=prepared,
        parser_registry=ParserRegistry(engines={"native": NativeParserEngine()}),
        load_limits=load_limits,
        transport_limits=TransportLimits(
            max_connect_timeout=30,
            max_operation_timeout=120,
            exceptional_cleanup_timeout=3,
            max_source_bytes=8 * 1024**2,
        ),
    )
    if composition.profiles.issues or tuple(composition.profiles.profiles) != (_PROFILE_ID,):
        raise RuntimeError(_INSTALLATION_ERROR)
    admitted = composition.profiles.profiles[_PROFILE_ID]
    binding = admitted.binding
    if (
        admitted.loaded is not loaded
        or (binding.family, binding.provider_id, binding.selector) != ("ssh", "ssh", "cisco_nxos")
        or tuple(admitted.features) != (_FEATURE_ID,)
    ):
        raise RuntimeError(_INSTALLATION_ERROR)
    return Runtime(composition=composition, limits=RuntimeLimits())
