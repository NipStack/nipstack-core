# Internal Collection acquisition (80A)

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

## Qualification boundary

Offline tests admit synthetic SSH/Native and HTTP/JMESPath Profiles and inject
the [checkout-only Fake](70-transport-contracts.md#checkout-only-simulated-transport-70b)
at the transport boundary. The Fake treats an apparently successful Action
without baseline evidence as a scenario defect, not a fabricated cleanup
failure. Production composition still has no registered providers.

80B owns Feature processing and result assembly, structured-data budgets and
raw exposure. 80C owns complete Runtime, Collection metadata, synchronous
events and G2. No real transport, remote logout, instantaneous interruption,
or hard CPU, memory or time limit is demonstrated here.
