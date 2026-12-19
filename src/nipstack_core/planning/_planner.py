"""Build an immutable offline execution plan from one admitted Profile."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.feature_selection import FeatureSelection
from nipstack_core.contracts.identities import ProfileIdentity
from nipstack_core.profiles._admission import ProfileLookup, ProfileRegistry, ValidatedProfile

from ._resolver import resolve_features


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class ExecutionPlan:
    """An ordered acquisition sequence and Feature inputs bound to one admitted snapshot."""

    profile: ValidatedProfile = field(repr=False)
    action_ids: tuple[str, ...] = field(repr=False)
    feature_inputs: Mapping[str, tuple[str, ...]] = field(repr=False)
    fingerprint_action_id: str | None = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "feature_inputs", MappingProxyType(dict(self.feature_inputs)))

    @property
    def profile_identity(self) -> ProfileIdentity:
        definition = self.profile.loaded.definition
        return ProfileIdentity(profile_id=definition.profile_id, version=definition.version)


def build_execution_plan(
    registry: ProfileRegistry, /, *, profile_id: str, selection: FeatureSelection
) -> ExecutionPlan | ProfileLookup:
    """Plan once against the Registry, or return its unchanged non-admission lookup."""
    if not isinstance(registry, ProfileRegistry):
        raise NipStackCoreUsageError("Execution planning requires a ProfileRegistry.")
    if not isinstance(selection, FeatureSelection):
        raise NipStackCoreUsageError("Execution planning requires a FeatureSelection.")

    lookup = registry.lookup(profile_id)
    if lookup.status in ("UNKNOWN", "INVALID", "CONFLICT", "UNAVAILABLE"):
        return lookup

    profile = lookup.profile
    if lookup.status != "ADMITTED" or not isinstance(profile, ValidatedProfile):
        raise RuntimeError("Profile lookup did not provide an admitted Profile.")
    definition = profile.loaded.definition
    if lookup.issues or definition.profile_id != profile_id:
        raise RuntimeError("The admitted Profile lookup is inconsistent.")

    feature_inputs: dict[str, tuple[str, ...]] = {}
    required: set[str] = set()
    for feature_id in resolve_features(profile, selection):
        declared = definition.features.get(feature_id)
        prepared = profile.features[feature_id]
        if (
            declared is None
            or declared.feature_id != feature_id
            or prepared.feature_id != feature_id
        ):
            raise RuntimeError("A selected Feature does not match its declaration.")
        if not prepared.action_ids or prepared.action_ids != declared.inputs:
            raise RuntimeError("A selected Feature's prepared inputs do not match its declaration.")
        feature_inputs[feature_id] = prepared.action_ids
        required.update(prepared.action_ids)

    fingerprint = definition.fingerprint
    fingerprint_id = None if fingerprint is None else fingerprint.action_id
    first: tuple[str, ...] = ()
    if fingerprint_id is not None:
        if fingerprint_id not in definition.actions:
            raise RuntimeError("The fingerprint Action is not declared.")
        first = (fingerprint_id,)
        required.discard(fingerprint_id)
    if not required.issubset(definition.actions):
        raise RuntimeError("A required Feature input Action is not declared.")
    action_ids = first + tuple(
        action_id for action_id in definition.actions if action_id in required
    )

    return ExecutionPlan(
        profile=profile,
        action_ids=action_ids,
        feature_inputs=feature_inputs,
        fingerprint_action_id=fingerprint_id,
    )
