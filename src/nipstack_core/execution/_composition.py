"""Associate one offline admission snapshot with its exact Connectors."""

from collections.abc import Sequence
from dataclasses import dataclass, field

from nipstack_core.connectors._contracts import Connector
from nipstack_core.connectors._registry import ConnectorRegistry, ResolvedConnector
from nipstack_core.connectors._timeouts import TransportLimits
from nipstack_core.contracts.connection_target import ConnectionTarget
from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.profiles._admission import ProfileRegistry, ValidatedProfile
from nipstack_core.profiles._load_types import LoadLimits
from nipstack_core.profiles.registry import PreparedProfileSet


@dataclass(frozen=True, slots=True, init=False, eq=False)
class TransportComposition:
    """Construct both registries together; do not reattach a foreign snapshot."""

    connectors: ConnectorRegistry = field(repr=False)
    profiles: ProfileRegistry = field(repr=False)
    transport_limits: TransportLimits

    def __init__(
        self,
        *,
        implementations: Sequence[Connector],
        prepared: PreparedProfileSet,
        parser_registry: ParserRegistry,
        load_limits: LoadLimits,
        transport_limits: TransportLimits,
    ) -> None:
        if type(transport_limits) is not TransportLimits:
            raise NipStackCoreUsageError("Transport composition requires TransportLimits.")
        transport_limits._validated()
        connectors = ConnectorRegistry(implementations)
        profiles = ProfileRegistry(
            prepared=prepared,
            parser_registry=parser_registry,
            capabilities=connectors.capabilities,
            limits=load_limits,
        )
        object.__setattr__(self, "connectors", connectors)
        object.__setattr__(self, "profiles", profiles)
        object.__setattr__(self, "transport_limits", transport_limits)

    def resolve_transport(
        self, profile: ValidatedProfile, /, *, target: ConnectionTarget
    ) -> ResolvedConnector:
        """Resolve the transport of this exact admitted Profile; never open it."""
        if not isinstance(profile, ValidatedProfile):
            raise NipStackCoreUsageError("Transport resolution requires a ValidatedProfile.")
        definition = profile.loaded.definition
        if self.profiles.profiles.get(definition.profile_id) is not profile:
            raise RuntimeError("The Profile does not belong to this admission composition.")
        binding = profile.binding
        connection = definition.connection
        declared = connection.driver if connection.connector == "ssh" else connection.authentication
        if binding.family != connection.connector or (
            declared is not None and binding.selector != declared
        ):
            raise RuntimeError("The admitted Connector binding contradicts the Profile.")
        resolved = self.connectors.resolve(
            family=binding.family, provider_id=binding.provider_id, selector=binding.selector
        )
        resolved.require_target(target)
        return resolved
