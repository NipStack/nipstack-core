# Internal Collection Runtime, acquisition and processing (80A–80C)

The private [`Runtime`](../../src/nipstack_core/execution/_runtime.py) is the
entry point for G2. Construct it with one `TransportComposition` and one
`RuntimeLimits`, then call `runtime.collect(request)`. The immutable envelope
retains those exact objects and the installed `nipstack-core` version, resolved
once at construction. Missing or invalid metadata fails explicitly; there is
no invented version. A change to sources or Connector capabilities requires a
new composition and Runtime. The future Catalog can use `composition.profiles`;
there is no second Registry or readmission on collection.

Every valid call creates a UUID4, one clock, one diagnostics sequence, and fresh
observation and execution state, with one applicable Session. Neither consumed
budgets nor callback failures carry over, even if successive calls reuse the
same consumer control. The configuration envelope makes no promise about
thread safety or reentrancy of injected components.

[`acquire()`](../../src/nipstack_core/execution/_acquisition.py) is the
internal acquisition phase for one `CollectionRequest` and one explicit
`TransportComposition`. It returns an `AcquisitionReport` after attempting
the applicable Session close. It is not a public `collect()` implementation.
The [90D public facade](90-production-ssh.md) delegates to this same Runtime.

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
kind, and `text/plain` for the retained representation. Content is the final, unmasked string accepted at the Core transport boundary,
including empty text, whitespace, Unicode and the four characters `null`.
There is no additional JSON decoding or truncation. For
[SSH](90-ssh-connector.md), the upstream Netmiko representation does not
preserve all wire bytes: native processing can normalize CLI framing and drop
undecodable or fragmented non-ASCII input. An SSH response rejected by the
adapter's logical deadline or size check never becomes an Artifact. Its UTC
completion timestamp is nondecreasing within the
Collection despite wall-clock rollback. Duration uses monotonic elapsed time
across `execute()`, including context operations; regression of sampled
monotonic time is an internal defect. A caller can supply and reuse one
per-Collection clock across phases.

## Safe stop and handoff

Poll `should_cancel()` after successful preflight immediately before open,
and before each Action (first after successful setup). There is no polling
during blocking transport work, after a fatal stop or final Action, or during
close. A logical SSH deadline cannot interrupt a native call, and source
acceptance and raw retention limits do not bound that call's buffered memory.
Only exact `True` and `False` are accepted. Cancellation and ordinary
`should_cancel()` failure stop further acquisitions without blocking otherwise
eligible inputs. Direct acquisition without an observer does not dispatch
events.

An expected isolated Action failure in `READY` is local; `TAINTED` stops
acquisition with the primary cause. Secondary partial-open/context cleanup
failure is a separate `CLEANUP_FAILED` diagnostic. Expected final close
failure is diagnostic only. `SESSION_CLOSED` marks the consumed local attempt,
not confirmed remote logout. Failures hidden by native SSH disconnect cannot
produce diagnostics. An unexpected final close failure also creates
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

The Runtime supplies the Collection ID, installed version, clock and limits
to the existing Collector. Direct internal callers supply these explicitly.
The result retains the exact request `correlation_id` in `ExecutionMetadata`
and uses the credential-free Target descriptor.

## Synchronous observation (80C)

See [public contracts](20-public-contracts.md#metadata-only-observations) for
the value shape. An active dispatcher emits only at the following points,
never by replaying a report. Every event has the same Collection UUID and
a UTC timestamp. Events always omit `correlation_id`. `profile_id` is absent
until a plan exists and then is the exact admitted ID. `action_id` and
`feature_id` are the exact planned IDs only on their respective rows below.
All other inapplicable fields are `None`.

| Event | Boundary and cardinality | Additional metadata |
| --- | --- | --- |
| `COLLECTION_STARTED` | Once, before acquisition after validation | Exact result start UTC |
| `PLAN_READY` | At most once, after plan and initial fingerprint state, before Target and timeouts | Does not imply preflight accepted |
| `SESSION_OPENED` | At most once, after ownership transfer and `OPEN` check, before setup in the close-protected region | Does not universally imply remote connection or authentication; the internal APIC strategy completes login before ownership transfer |
| `ACTION_STARTED` | After the existing checkpoint, once per reached Action | Action ID |
| `ACTION_FINISHED` | Once per invoked Action with an established outcome, before fingerprint evaluation | Action ID, outcome code if failed, `execute()` duration if reliable |
| `FINGERPRINT_FINISHED` | At most once, after the actual fingerprint decision or failed fingerprint Action | Fingerprint Action ID, actual failure code or `FINGERPRINT_MISMATCH` if applicable |
| `SESSION_CLOSED` | At most once, after the owned close attempt and classification | `CLEANUP_ERROR`, `INTERNAL_ERROR` or no code; not a guarantee of logout |
| `FEATURE_STARTED` | Once per eligible Feature, before local work | Feature ID |
| `FEATURE_FINISHED` | Once per constructed FeatureResult, after any budget debit | Feature ID, exact finish UTC and status, local code if any, duration if attempted and reliable |
| `COLLECTION_FINISHED` | Once per valid assembled CollectionResult if still observing | Exact execution finish UTC and duration, Collection status and global code only |

Starting means entry to the invocation point, not proof of invocation. Skips
emit only Feature finish, and an uninvoked fingerprint emits no fingerprint
event. A fingerprint mismatch follows an error-free Action finish. Connector
cleanup of a failed partial open does not emit Session events. Interrupted
paths never synthesize missing pairs or a terminal event.

The composer must vet technical IDs in trusted Profile definitions. Admission
ensures consistency but cannot detect a secret disguised as a valid ID.
Dependency errors retain the bounded B1 Action context. Observation does not
copy arbitrary request IDs, raw or parsed content, commands, paths, headers,
URLs, credentials, exception details or correlation IDs. No telemetry or logging
configuration is added.

### Consumer and internal failures

The adapter resolves and invokes `on_event` synchronously at dispatch. Missing,
non-callable or ordinarily failing callbacks add exactly one
`EVENT_CALLBACK_FAILED / INTERNAL` diagnostic with empty context and disable
later dispatch for that Collection only. Return values are ignored. Slow
callbacks delay the caller; they do not generate new cancellation polls.
`should_cancel()` remains independent and is observed only at its existing
checkpoints.

Internal event faults stop remaining acquisition/processing safely and disable
observation. If a reliable result remains possible, record
`INTERNAL_ERROR / INTERNAL / UNKNOWN` only when there is no earlier global
cause. Keep established outcomes, provenance and diagnostics and skip
remaining Features according to the existing dependency and barrier rules.
Do not manufacture an outcome at a start boundary before invocation. Timing,
identity or provenance defects that make a reliable result impossible
propagate with sanitized information. `KeyboardInterrupt`, `SystemExit` and
`MemoryError` propagate with applicable cleanup and existing precedence; no
new events are emitted while unwinding a signal.

Diagnostics are returned in production order, not sorted. For example, a
pre-open callback fault precedes a later transport warning, and a cleanup
diagnostic precedes a fault in the Session close callback. The Collector
constructs a valid result before the terminal event. If the terminal consumer
callback fails ordinarily, only the defensive result envelope is recopied
with its new diagnostic, without repeating work or emission. An internal
terminal-event defect instead applies the global internal-error rule if no
earlier cause exists.

### Clock boundaries

Use a single Collection clock: UTC never decreases, and monotonic rollback
is an error, not a zero duration. Collection duration includes acquisition,
close, local work, FeatureResult construction, preparation of result assembly,
and all callbacks before finish. It excludes the final CollectionResult
construction, the terminal callback, exceptional diagnostic recopy and
serialization. Action duration measures only `execute()` (including
its internal cleanup) and not raw counting, fingerprinting or callbacks.
The Artifact UTC records acquisition completion; the Action finish event
records the retention decision. The Feature interval follows the start
callback and runs to the retention decision before defensive copying; Feature
finish reuses the result UTC. A skip samples UTC once and has no duration.
No observation-only samples are taken without active dispatch.

### Insecure transport warning

After preflight and a negative pre-open cancellation checkpoint, record
one `INSECURE_TRANSPORT / CONNECTION` diagnostic with empty context immediately
before attempting open for SSH with host-key verification disabled, HTTPS with
TLS verification disabled, or permitted plaintext HTTP with `NoAuth` even
though its TLS options are neutral. No warning is emitted if open is never
reached; once recorded it survives ordinary open or later failure. It is
independent of callbacks and status. The warning describes configuration,
not connection, authentication or successful trust verification. It never
permits authenticated plaintext or reads trust material.

## Qualification boundary

Offline tests admit synthetic SSH/Native and HTTP/JMESPath Profiles and inject
the [checkout-only Fake](70-transport-contracts.md#checkout-only-simulated-transport-70b)
at the transport boundary. The Fake treats an apparently successful Action
without baseline evidence as a scenario defect, not a fabricated cleanup
failure. These G2 tests do not use the 90D production composition.

The [G2 checkout tests](../../tests/test_runtime_integration.py) exercise
`runtime.collect()` with actual admission, planning, both parser families and
Schema validation. They use independent result/event oracles and inspect the
transport journal at delivery. The Fake-dependent suites are excluded from
the sdist; [pure Runtime tests](../../tests/unit/test_runtime.py) remain.
[Installed smokes](../../tests/packaging/smoke_installed.py) run on isolated
direct and sdist-rebuilt wheels and verify that an explicitly empty internal
composition still returns `PROFILE_UNAVAILABLE` for both families.

For empirical comparisons outside CI, run synthetic SSH/Native and
HTTP/JMESPath workloads with shared inputs at small, usual and near-budget
sizes, including success and rejection. Compare no control, a minimal
callback and a deterministic CPU callback without sleeps. Measure cold
composition and Runtime construction, repeated collection on that snapshot,
and serialization separately. Warm up and record individual
`perf_counter_ns` / `process_time_ns` samples, medians and IQRs. In separate
runs report `tracemalloc` peaks (Python allocations only) and peak RSS
(whole process). Record environment, dependency versions, sizes, limits,
event counts, and repetitions; validate outputs outside timed intervals.
There is no CI timing threshold or CPU, memory or time guarantee.

`Runtime` remains private. Offline G2 is not G3, a claim of network
compatibility, instantaneous interruption, remote logout, or V1 release
authorization. Final qualification requires independent review and passing CI
for the delivered main commit.
