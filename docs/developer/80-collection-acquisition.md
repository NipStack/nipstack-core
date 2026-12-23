# Internal Collection acquisition and processing (80A–80B)

[`acquire()`](../../src/nipstack_core/execution/_acquisition.py) is the
internal acquisition phase for one `CollectionRequest` and one explicit
`TransportComposition`. It returns an `AcquisitionReport` after attempting
the applicable Session close. It is not a public `collect()` implementation.

## Preflight and Session ownership

Build one plan with the real Planner and its single exact registry lookup,
then resolve the transport against the same admitted snapshot and Target.
Resolve Session options and every planned Action timeout, fingerprint
included, before opening. Use the [70A precedence](70-transport-contracts.md#timeout-policy-and-source-text);
neither unused Actions nor masked timeout candidates can reject a Collection.
Preflight does not connect, reveal secrets, or read trust files.

An unknown ID is `PROFILE_NOT_FOUND`; invalid or conflicting admission is
`PROFILE_INVALID`; unavailable capabilities are `PROFILE_UNAVAILABLE`.
These are `PROFILE / NEVER` errors. Selection failure is
`SELECTION_INVALID / PLANNING / NEVER`. An incompatible Target or a selected
Target timeout over policy is `TARGET_INVALID / CONNECTION / NEVER`.
A selected Profile or Action timeout over policy is `PROFILE_INVALID /
PROFILE / NEVER`. A selected Connector default over policy raises a fixed
`NipStackCoreUsageError`; unrelated internal usage errors are defects.

After preflight, a Connector can open at most one Session. It owns cleanup of
unsuccessful partial open. Once it returns a Session, acquisition owns one close
even if the Session's initial state or setup is invalid. Run explicit setup,
including empty setup, then attempt each required Action ID at most once in
plan order. A shared input, including a shared fingerprint, is acquired once;
identical requests under distinct IDs are still separate acquisitions.

## Fingerprint, retention and timing

If declared, the first Action is the fingerprint. Immediately after accepting
its complete text, require every include and no exclude using case-sensitive
literal substring matching. A mismatch stops with `FINGERPRINT_MISMATCH` and
keeps the accepted Artifact in the internal report. An acquisition, cleanup,
or budget failure is not a mismatch: preserve its code and retry hint and
use stage `FINGERPRINT` for expected failures. No further acquisition or
future Feature processing is allowed while a required fingerprint remains
unconfirmed. Without a declaration, there is no implicit fingerprint.

The private immutable `RuntimeLimits` uses positive integer byte limits:

| Limit | Default | Enforced in 80A |
| --- | ---: | --- |
| `max_artifact_bytes` | 8 MiB | Yes |
| `max_collection_raw_bytes` | 32 MiB | Yes |
| `max_feature_data_bytes` | 8 MiB | No |
| `max_collection_feature_data_bytes` | 64 MiB | No |

Count exact UTF-8 bytes without a full encoded copy. Both raw limits are
inclusive, independent of the transport source limit, and checked in the
order shown. Outside the fingerprint, individual rejection is local and
consumes no budget. Cumulative rejection stops acquisition; it discards the
triggering Artifact without discarding earlier accepted ones.

Each accepted `RawArtifact` has its Action ID as Artifact ID, its declared
kind, and `text/plain` for the retained representation. Content is the
complete unmasked string for either transport, including empty text,
whitespace, Unicode and the four characters `null`. No JSON decoding or
truncation occurs. Its UTC completion timestamp is nondecreasing within the
Collection despite wall-clock rollback. Duration uses monotonic elapsed time
across `execute()`, including context operations; regression of sampled
monotonic time is an internal defect. A caller can supply and reuse one
per-Collection clock across phases.

## Safe stop and handoff

Poll `should_cancel()` after successful preflight immediately before open,
and before each Action (first after successful setup). There is no polling
during blocking transport work, after a fatal stop or final Action, or during
close. Only exact `True` and `False` are accepted. Cancellation and ordinary
callback failure stop further acquisitions without blocking otherwise eligible
inputs. No events are dispatched.

An expected isolated Action failure in `READY` is local; `TAINTED` stops
acquisition with the primary cause. Secondary partial-open/context cleanup
failure is a separate `CLEANUP_FAILED` diagnostic. Expected final close
failure is diagnostic only. An unexpected final close failure also creates
a cleanup diagnostic (with `cause_code=INTERNAL_ERROR`), preserves any first
global cause and conservatively blocks processing. Unexpected ordinary
defects are translated to `INTERNAL_ERROR / INTERNAL / UNKNOWN` at the
acquisition boundary; mixed transport faults are not flattened into an
expected failure. Signals propagate after applicable close, with a close
signal taking precedence over a primary signal.

The immutable report retains the exact admitted plan if one was built. Its
ordered outcome mapping contains either an accepted Artifact or a structured
failure for each attempted ID. A planned but absent ID was not attempted;
an ID outside the plan was not required. There is no separate Artifact map.
Fingerprint state, first global cause, ordered diagnostics and the processing
barrier are distinct: an eligible Collection may still lack some or all Feature
inputs. There is no retained Session, request, Target, execution control or raw
exception. The report's display hides the plan and outcomes; the actual
unmasked Artifacts may contain sensitive data and must not be logged.

## Feature processing and error precedence (80B)

The internal [`execute_collection()`](../../src/nipstack_core/execution/_collector.py)
calls `acquire()` once with the exact composition, clock and limits. After
the applicable close attempt, it visits Features in plan order and passes
each eligible `PreparedFeature` only its complete, unmasked inputs, in
declared input order. `process()` runs the already prepared parser and
validates the output once. No local step plans, admits, compiles, opens a
Session or polls cancellation again. Valid empty objects and arrays are
successful observations.

Every resolved Feature has one result. A Feature that cannot start is
`SKIPPED`; the first applicable condition wins:

1. An actual failed input becomes `DEPENDENCY_FAILED`, using the first
   failure in declared input order, even if cancellation followed.
2. Otherwise, input not attempted due to accepted cancellation is `CANCELLED`.
3. Otherwise, input not attempted due to another stop is `DEPENDENCY_FAILED`,
   using the first missing input and the global stop cause. An unexplained
   missing input is an internal invariant defect, not a dependency failure.
4. With complete inputs, a required unconfirmed fingerprint preserves the
   cause explaining non-confirmation and blocks local work.
5. Otherwise, an internal processing barrier produces `INTERNAL_ERROR`.

`DEPENDENCY_FAILED` preserves the underlying stage, retry hint and
`cause_code`; `action_id` is included only if valid for the bounded public
context. Other eligible Features may still process after an acquisition
stop, including cancellation or a control failure. Expected close failures
are diagnostic; an unexpected close defect blocks processing. First global
cause, ordered diagnostics and signal propagation are preserved.

An attempted Feature can fail independently. Ordinary parser rejection is
`PARSE_ERROR` at `PARSING`; observation rejection is
`SCHEMA_VALIDATION_ERROR` at `VALIDATION`. A resource limit is
`RESOURCE_LIMIT_EXCEEDED` at the stage that rejected the data. These
failures have `NEVER` retry hints. Prepared-component contract violations
and other isolable defects are `INTERNAL_ERROR / INTERNAL / UNKNOWN`,
not bad source data. If trustworthy assembly is impossible, execution
raises rather than inventing provenance or metadata.

### FeatureData retention

The same `RuntimeLimits` also caps validated data at **8 MiB per Feature**
and **64 MiB per Collection** by default. Raw, transport, parser and Schema
budgets remain independent. The measure is UTF-8 byte length after compact
standard JSON encoding: `ensure_ascii=False`, `allow_nan=False`,
`separators=(",", ":")`, `sort_keys=False`. It includes keys, escaping and
punctuation but not the envelope, raw content or a trailing newline. The
counter walks the immutable containers and encodes bounded string fragments
instead of creating an extra complete JSON document.

Measure after Schema validation and before the successful `FeatureResult`
constructor. Check the inclusive individual limit before the remaining
Collection budget. Charge only after successful construction; the same
document retained by two Features is charged twice. With 12 bytes of
Collection capacity, a 10-byte success leaves room for a 2-byte result after
a 7-byte rejection. These are logical payload limits, not memory, CPU or
wall-clock bounds.

### Provenance and raw projection

All Feature statuses carry the exact prepared `SchemaIdentity`. For failed
and skipped Features this identifies the intended Schema, not proof of
validation. References contain the actual accepted Artifact IDs in declared
input order, even when another input failed or the content is masked.

After local processing, project all accepted Artifacts in acquisition
order, including an independent fingerprint. Content is visible only with
`PROFILE_DEFAULT` and the exact admitted Action's `expose_by_default: true`.
A required unconfirmed fingerprint masks every Artifact. A processing
barrier alone does not change permission if provenance is reliable.
Masking sets content to `None` without changing metadata, references or the
internal Artifact. Visible `""` and `"null"` remain literal strings.
Neither permitted raw content nor observations are anonymized.

### Collection result and timing

A global `CANCELLED` yields `CANCELLED`; another global error yields
`FAILED`. Otherwise all Features succeeding yields `SUCCESS`, a mixture
with at least one success yields `PARTIAL`, and all failures or skips yield
`FAILED` with no global error. A failed or cancelled Collection can contain
successful Features. Without a plan there are no Features or Artifacts, no
Profile version, and the original global cause remains.

The caller supplies the Collection ID and actual NipStack Core version, as
well as the clock and limits. Validate these inputs before acquisition.
Preserve `correlation_id` and use the credential-free Target descriptor.
Collection time uses monotonic elapsed milliseconds across acquisition,
close, local work, FeatureResult construction and preparation of assembly;
it excludes the final CollectionResult defensive construction and
serialization. UTC timestamps are nondecreasing. Feature timing begins
just before local work and ends after the retention decision, before
defensive copying. A skip samples UTC once for both timestamps.

## Qualification boundary

Offline tests admit synthetic SSH/Native and HTTP/JMESPath Profiles and inject
the [checkout-only Fake](70-transport-contracts.md#checkout-only-simulated-transport-70b)
at the transport boundary. The Fake treats an apparently successful Action
without baseline evidence as a scenario defect, not a fabricated cleanup
failure. Production composition still has no registered providers.

80C owns complete Runtime integration, automatic UUID4 and installed-version
resolution, synchronous events, insecure-transport diagnostics and G2.
Neither phase here exports a public `collect()`. There is no real transport,
remote logout, instantaneous interruption or hard CPU, memory or time limit
demonstrated by these tests.
