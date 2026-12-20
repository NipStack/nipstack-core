# Internal transport boundary (70A)

70A defines synchronous transport contracts and offline checks. It does not
open a connection or acquire data. All types here are internal; the public
request, Target, error and artifact contracts are unchanged.

## Registration and preflight

[`ConnectorRegistry`](../../src/nipstack_core/connectors/_registry.py) takes an
explicit sequence of implementations. It captures each actual Connector, its
provider descriptor and its timeout defaults once, rejecting malformed
registrations and duplicate families. There is at most one provider each for
SSH and HTTP. Its `CapabilitySnapshot` uses the original 30D descriptors; it
does not infer support from library names or select among competing providers.

[`TransportComposition`](../../src/nipstack_core/execution/_composition.py)
passes that projected snapshot and the supplied preparation, parser and
load-limit inputs to the existing 30D gate. It keeps both registries immutable
and does not accept a ready-made ProfileRegistry. `resolve_transport()` checks
that the supplied Profile **is** the admitted object in this composition, then
uses the exact family, provider and selector in its binding. It neither looks
up the Profile again nor resolves defaults again. To change an implementation,
build a new composition and admit again, even if the descriptor is unchanged.
The pairing is not a sandbox or proof that an injected adapter honors its claims.

Preflight compares the Target's endpoint family and credential type with the
selected SSH driver's supported kinds or HTTP strategy's single kind. Plaintext
HTTP accepts only `NoAuth`, as in the public Target contract. Preflight neither
reveals secrets nor reads trust files, resolves DNS, verifies trust or opens a
Session. A valid but incompatible Target yields `TARGET_INVALID / CONNECTION`;
misuse and broken invariants have distinct error paths.

There are no built-in registrations. With `implementations=()`, valid SSH and
HTTP candidates remain `UNAVAILABLE` with `CONNECTOR_UNAVAILABLE`, and the
60B planner returns no plan. Only repository tests explicitly inject synthetic
implementations (A4), through the same composition and gate.

## Session ownership and state

The [`Connector` and `Session` protocols and lifecycle guard](../../src/nipstack_core/connectors/_contracts.py)
separate reusable Connector configuration from resources and state exclusive
to one Collection. `open(target=..., selector=..., options=...)` transfers
ownership only when it returns a new `OPEN` Session. On partial failure the
Connector cleans up applicable resources. Logical HTTP opening need not send
a request. The future Collector owns final closure after successful open.

| Operation | `OPEN` | `READY` | `TAINTED` | `CLOSED` |
| --- | --- | --- | --- | --- |
| Setup | Success to `READY`, failure to `TAINTED` | Forbidden | Forbidden | Forbidden |
| Execute | Forbidden | Success or established isolated failure stays `READY`; uncertain state to `TAINTED` | Forbidden | Forbidden |
| Close | To `CLOSED` | To `CLOSED` | To `CLOSED` | No effect |

Run setup once even with no commands; empty setup requires no network work.
An invalid state or wrong Action family fails before side effects. The guard
allows an isolated expected failure to preserve `READY` only when the adapter
explicitly confirms a usable baseline and no cleanup failed. An unexpected
failure is conservatively tainted. The first close consumes the session even
if cleanup fails; it does not promise confirmed remote closure. Subsequent
close calls do nothing. The guard assumes sequential, non-reentrant use.

The adapter owns CLI `enter`, main command and `exit` in declared order. Never
execute the main command after failed entry. After a failure, attempt the
declared exit only if it applies, the channel is usable and no part of exit
has been attempted. Never invent recovery commands, retry an exit, or rerun
it from `close()`. Enter-only and exit-only declarations remain valid. If the
baseline cannot be established, the Action fails and the Session is tainted.
A failed exit prevents successful text even if the main command produced it.
Baseline refers to usability for the next Action, not rollback of remote effects.

## Expected failures and cleanup

[`TransportError` and `raise_after_cleanup`](../../src/nipstack_core/connectors/_failures.py)
use a closed internal matrix. The hint is derived, never a retry policy.

| Stage | `NEVER` | `UNKNOWN` |
| --- | --- | --- |
| `CONNECTION` | `TARGET_INVALID`, `AUTHENTICATION_ERROR`, `RESOURCE_LIMIT_EXCEEDED` | `CONNECTION_ERROR`, `CONNECTION_TIMEOUT`, `OPERATION_TIMEOUT` |
| `SESSION_SETUP` | `RESOURCE_LIMIT_EXCEEDED` | `SESSION_SETUP_ERROR`, `OPERATION_TIMEOUT` |
| `ACTION` | `AUTHENTICATION_ERROR`, `RESOURCE_LIMIT_EXCEEDED` | `COMMAND_ERROR`, `API_ERROR`, `OPERATION_TIMEOUT`, `CONNECTION_ERROR`, `CONNECTION_TIMEOUT` |
| `CLEANUP` | `CLEANUP_ERROR` | None |

An open or Action failure followed by an expected cleanup failure preserves
the primary classification with `secondary_cleanup_failed=True`. The flag
does not apply to a Target preflight failure, a sole cleanup failure or a
separate later close. A lone unexpected defect propagates; if cleanup also
fails and either ordinary failure is unexpected, an internal `ExceptionGroup`
retains both in order. `KeyboardInterrupt` and `SystemExit` remain signals:
a primary signal wins over ordinary cleanup failure with a fixed note, and
a signal during cleanup propagates as such.

Only recognized adapter exceptions are normalized. Raise the fixed transport
error after leaving the handler for the raw failure; `from None` alone only
suppresses display of the retained context. Transport errors and notes carry no
identifiers, request or response content, credentials or third-party message.
Unexpected errors, tracebacks and reflection are not a public output surface.
Workstream 80 owns public error/diagnostic translation, including fingerprint
stage and the treatment of final close failures.

## Timeout policy and source text

[`resolve_session_options()` and `resolve_action_timeout()`](../../src/nipstack_core/connectors/_timeouts.py)
select the first defined value and then enforce its inclusive ceiling:

| Operation | Priority |
| --- | --- |
| Connection | Target, Profile, Connector connection default |
| Action | Action, Target, Profile, Connector operation default |
| Setup and normal close | Target, Profile, Connector operation default |

Required durations are positive finite seconds and source limits are positive
integer bytes. Global configuration errors differ from `TimeoutPolicyError`,
which identifies only the selected origin and timeout kind. There is no
clamping, fallback past a rejected value, unlimited value or production default.
80 will resolve Session options and *every* planned Action timeout (including
fingerprint) before open. 70A provides only the pure individual resolutions.

`SessionOptions` carries the connection, setup/close and exceptional cleanup
timeouts and the source limit. `execute()` receives the normal timeout for
that Action. One normal deadline covers enter, main and normal exit; each
step uses the time remaining. An allowed exceptional cleanup gets a separate,
finite window for partial open or safe context exit, never a second attempt
at an exit that already started. It cannot turn an expired Action into a
success. Final close has its own budget and does not replay context exit.

For HTTP connection deferred to an Action, use `http_action_connect_budget()`
to pick the lesser of the connection timeout and remaining Action duration.
The Action deadline governs on equality (`OPERATION_TIMEOUT / ACTION`);
otherwise expiration of the shorter connection bound is
`CONNECTION_TIMEOUT / ACTION`. Connection does not restart the Action clock.

[`AcquiredText`](../../src/nipstack_core/connectors/_text.py) stores only the
original complete source string, hidden from `repr`. Empty text and the four
characters `null` are successes. No stripping, normalization, JSON decoding,
replacement or truncation takes place. Check Unicode scalar validity before
rejecting UTF-8 size excess (`RESOURCE_LIMIT_EXCEEDED / ACTION`). Counting
requires no full encoded copy. Wrong source type is an invariant failure.
Transport decoding errors or invalid Unicode use `COMMAND_ERROR / ACTION`
for CLI or `API_ERROR / ACTION` for HTTP, not parser errors.

This size limit applies to the finished string. Real adapters (90/100) still
own byte decoding, bounded reading/decompression, authentication/trust,
deadline enforcement, evidence of baseline and applicable cleanup. A finite
option value or a test probe does not prove wall-clock, CPU, memory, security
or vendor guarantees. 80 owns RawArtifacts, retention and Collection budgets,
fingerprint evaluation and orchestration. The complete test-only Fake and
its integrated behavior qualification remain in 70B.
