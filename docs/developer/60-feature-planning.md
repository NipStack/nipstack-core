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

## Deterministic execution plans (60B)

The internal [`build_execution_plan()`](../../src/nipstack_core/planning/_planner.py)
takes a `ProfileRegistry`, an exact `profile_id` and an explicit
`FeatureSelection`. It makes one Registry lookup. For `UNKNOWN`, `INVALID`,
`CONFLICT` or `UNAVAILABLE`, it returns that same `ProfileLookup` with its
existing issues and does not resolve Features. For `ADMITTED`, it calls the
60A resolver with the exact returned `ValidatedProfile`. It propagates
`SelectionResolutionError` unchanged; there is no partial plan or fallback.
Wrong argument shapes and broken invariants remain distinct from these
outcomes. Selected prepared Feature IDs and ordered inputs must agree with
their declarations, and all required Actions must exist. An inconsistency
fails rather than causing a reload, repair or new preparation.

The frozen `ExecutionPlan` retains the admitted Profile by reference and
derives `profile_identity` from its declared ID and version. The keys of its
owned read-only `feature_inputs` mapping are the selected Feature IDs in
declaration order. Its values are the original prepared input tuples, not
the acquisition order. The plan holds no request, Target, credentials,
artifacts, results or runtime controls.

`action_ids` is the one authoritative acquisition sequence. It contains
only the union of selected inputs plus the optional fingerprint Action.
Deduplication uses Action ID only: two IDs with the same command or request
remain distinct. The fingerprint, if declared, is first and appears once;
all other required IDs follow Action declaration order. For example, if
`check.interfaces.status` declares inputs `(a_inventory, z_status)` and the
Profile declares Actions `(z_status, unused, a_inventory, identify)` with
fingerprint `identify`, the plan is `(identify, z_status, a_inventory)`.
The Feature still has inputs `(a_inventory, z_status)`. Without a declared
fingerprint, `identify` has no special role.

To compare plan structure, compare `profile_identity`, the ordered
`tuple(feature_inputs.items())`, `action_ids` and `fingerprint_action_id`.
Association with the same admitted snapshot is a separate check:
`first.profile is second.profile`. Rebuilding a Registry can produce the
same structure with different prepared components; there is no cache or
structural equality for those components.

Positive tests inject only isolated, synthetic acquisition descriptors (A4).
The installed smoke uses the normal builder with the empty capability
snapshot and confirms that both SSH and HTTP Profiles remain `UNAVAILABLE`.
Planning neither runs Actions nor proves transport or device readiness.

## Internal Runtime consumption

The acquisition engine traverses `action_ids` once and uses
`fingerprint_action_id` as a role, not a second acquisition instruction.
It evaluates the first acquisition as the fingerprint when declared,
before proceeding and reuses its artifact for any Feature that lists the
same input ID. [Workstream 80](80-collection-acquisition.md) owns matching,
acquisition attempt limits, processing, and public operational error translation (including
`SELECTION_INVALID` at `PLANNING`). The Runtime keeps the Registry and its
corresponding capability registrations in the same composition.
