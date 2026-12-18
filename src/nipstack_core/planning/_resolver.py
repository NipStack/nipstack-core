"""Strict, offline Feature selection against one admitted Profile."""

from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.feature_selection import FeatureSelection, FeatureSelectionKind
from nipstack_core.profiles._admission import ValidatedProfile


class SelectionResolutionError(Exception):
    """A requested mode or Feature is not declared in the selected Profile."""

    def __init__(self) -> None:
        super().__init__("The selection is not available in the Profile.")


def resolve_features(profile: ValidatedProfile, selection: FeatureSelection, /) -> tuple[str, ...]:
    """Return exact Feature IDs in declaration order or reject the whole selection."""
    if not isinstance(profile, ValidatedProfile):
        raise NipStackCoreUsageError("Feature resolution requires a ValidatedProfile.")
    if not isinstance(selection, FeatureSelection):
        raise NipStackCoreUsageError("Feature resolution requires a FeatureSelection.")

    # Admission prepares in lexical order; declarations retain the source order.
    declared = profile.loaded.definition.features
    if not declared:
        raise RuntimeError("An admitted Profile has no declared Features.")

    if selection.kind is FeatureSelectionKind.ALL:
        resolved = tuple(declared)
    elif selection.kind is FeatureSelectionKind.MODES:
        requested = set(selection.values)
        matched: set[str] = set()
        selected: list[str] = []
        for feature_id in declared:
            mode = feature_id.partition(".")[0]
            if mode in requested:
                matched.add(mode)
                selected.append(feature_id)
        if matched != requested:
            raise SelectionResolutionError()
        resolved = tuple(selected)
    elif selection.kind is FeatureSelectionKind.FEATURES:
        if any(feature_id not in declared for feature_id in selection.values):
            raise SelectionResolutionError()
        requested = set(selection.values)
        resolved = tuple(feature_id for feature_id in declared if feature_id in requested)
    else:
        raise RuntimeError("The selection has an unsupported kind.")

    if not resolved:
        raise RuntimeError("Feature resolution produced no Feature IDs.")
    if any(feature_id not in profile.features for feature_id in resolved):
        raise RuntimeError("A resolved Feature has no prepared component.")
    return resolved
