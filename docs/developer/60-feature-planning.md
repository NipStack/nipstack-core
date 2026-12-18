# Feature resolution and planning (60)

## Strict Feature resolution (60A)

The internal [`resolve_features()`](../../src/nipstack_core/planning/_resolver.py)
takes one `ValidatedProfile` from the [30D admission gate](30-profile-models.md#30d-offline-validation-and-admission)
and one explicit [`FeatureSelection`](20-public-contracts.md#explicit-selection).
It returns a tuple of distinct, exact Feature IDs in the Profile's declaration
order. This is the order of `profile.loaded.definition.features`, not the
lexical order of the prepared `profile.features` mapping.

| Selection | Result |
| --- | --- |
| `FeatureSelection.all()` | Every declared Feature. |
| `FeatureSelection.modes("check", "config")` | All Features whose first ID segment equals a requested mode, provided every requested mode exists. |
| `FeatureSelection.features("check.global.version", "config.routing.bgp")` | Only the requested IDs, provided every requested ID exists. |

`check` and `config` are the current V1 functional modes. The resolver does not
hardcode a mode list: it compares the requested mode with the first segment of
each declared ID. Group and final segments have no special meaning. The public
factories already validate syntax and remove repetitions. Equivalent requests,
even in a different order or of different kinds, produce the same tuple when
they select the same IDs. There is no default selection, wildcard, alias,
normalization or fallback.

An unknown mode or Feature raises `SelectionResolutionError` with a fixed
message and no attached selection. A mixed valid/unknown request yields no
partial result. Wrong argument shapes raise `NipStackCoreUsageError`; calls
outside the signature raise Python's `TypeError`. A broken admission invariant,
such as an empty declaration or a selected ID without its prepared component,
fails separately. The resolver neither repairs nor revalidates the Profile.

Resolution never changes the snapshot, rereads resources, prepares or processes
a Feature, or performs I/O. Tests exercise actual admission with isolated
synthetic descriptors (A4); this does not establish production transport
capabilities. The installed-package smoke checks the module's installed
location without injecting a provider.

## Remaining work

60B will resolve the Profile through the Registry and use this resolver to
build the immutable plan, including Action union, input order and the
fingerprint Action's role. 60A does none of these. Public operational error
translation (including `SELECTION_INVALID` at `PLANNING`) and acquisition
remain work for the future Collector.
