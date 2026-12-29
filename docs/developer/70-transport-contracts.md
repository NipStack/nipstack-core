# Internal transport boundary (70A and 70B)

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

The internal registry does not auto-register providers. With `implementations=()`,
valid SSH and HTTP candidates remain `UNAVAILABLE` with `CONNECTOR_UNAVAILABLE`,
and the 60B planner returns no plan. The public composition supplies only the SSH
provider. Tests also supply synthetic implementations or the
[internal HTTP Connector](100-http-connector.md) through the same composition
and gate.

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
| `CONNECTION` | `TARGET_INVALID`, `AUTHENTICATION_ERROR`, `RESOURCE_LIMIT_EXCEEDED` | `API_ERROR`, `CONNECTION_ERROR`, `CONNECTION_TIMEOUT`, `OPERATION_TIMEOUT` |
| `SESSION_SETUP` | `RESOURCE_LIMIT_EXCEEDED` | `SESSION_SETUP_ERROR`, `OPERATION_TIMEOUT` |
| `ACTION` | `AUTHENTICATION_ERROR`, `RESOURCE_LIMIT_EXCEEDED` | `COMMAND_ERROR`, `API_ERROR`, `OPERATION_TIMEOUT`, `CONNECTION_ERROR`, `CONNECTION_TIMEOUT` |
| `CLEANUP` | `CLEANUP_ERROR` | None |

An open or Action failure followed by an expected cleanup failure preserves
the primary classification with `secondary_cleanup_failed=True`. The flag
does not apply to a Target preflight failure, a sole cleanup failure or a
separate later close. A lone unexpected defect propagates; if cleanup also
fails and either ordinary failure is unexpected, an internal `ExceptionGroup`
retains both in order. A control signal such as `KeyboardInterrupt` or
`SystemExit` takes precedence; if both operations raise control signals,
the cleanup signal wins. Otherwise a primary `MemoryError` wins over a
cleanup `MemoryError` or ordinary failure, and a cleanup `MemoryError` wins
over an ordinary primary failure. This applies to exceptions reaching Core.

Only recognized adapter exceptions are normalized. Raise the fixed transport
error after leaving the handler for the raw failure; `from None` alone only
suppresses display of the retained context. Transport errors and notes carry no
identifiers, request or response content, credentials or third-party message.
Unexpected errors, tracebacks and reflection are not a public output surface.
The [80A acquisition phase](80-collection-acquisition.md) owns translation to
structured public error values, including fingerprint stage and the treatment
of final close failures.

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
80A resolves Session options and *every* planned Action timeout (including
fingerprint) before open. 70A provides only the pure individual resolutions.

`SessionOptions` carries the connection, setup/close and exceptional cleanup
timeouts and the source limit. `execute()` receives the normal timeout for
that Action. One normal logical deadline covers enter, main and normal exit;
each step uses the time remaining. An allowed exceptional cleanup gets a separate,
finite window for partial open or safe context exit, never a second attempt
at an exit that already started. It cannot turn an expired Action into a
success. Final close has its own budget and does not replay context exit.
See the [SSH adapter guide](90-ssh-connector.md#timeouts-and-source-acceptance)
for the distinction between library phase timeouts, logical expiry checks and
an interruptible deadline.

HTTP uses `http_action_connect_budget()` to pick the lesser of the connection
timeout and remaining operation duration. The operation deadline governs on
equality; otherwise expiration of the shorter connection bound yields
`CONNECTION_TIMEOUT`. Connection does not restart the operation clock.
The stage is `ACTION` for Action acquisition and `CONNECTION` for private
[APIC login](100-http-connector.md#apic-cookie-authentication-internal).
The latter uses the Session operation timeout and can also report
`API_ERROR / CONNECTION` for rejected HTTP/AAA responses. Final APIC close
uses the smaller of the Session operation and exceptional cleanup durations
as one shared deadline for logout and local closure.

[`AcquiredText`](../../src/nipstack_core/connectors/_text.py) stores only the
final string returned by the backend, hidden from `repr`. Empty text and the four
characters `null` are successes. Core adds no stripping, normalization, JSON
decoding, replacement or truncation. Check Unicode scalar validity before
rejecting UTF-8 size excess (`RESOURCE_LIMIT_EXCEEDED / ACTION`). Counting
requires no full encoded copy. Wrong source type is an invariant failure.
Transport decoding errors or invalid Unicode use `COMMAND_ERROR / ACTION`
for CLI or `API_ERROR / ACTION` for HTTP, not parser errors.

This size limit applies to the finished string. SSH accepts Netmiko's native
CLI framing and normalization, which may also discard undecodable bytes or
fragmented valid non-ASCII characters. It checks accepted size after reception,
not bytes buffered by Netmiko. This SSH exception does not change HTTP decoding
or reading requirements. Neither a finite option nor a probe proves hard
wall-clock, memory or device guarantees. Adapters own authentication/trust,
baseline evidence and cleanup; 80 owns RawArtifacts, retention and Collection
budgets, fingerprint evaluation and orchestration.

## Checkout-only simulated transport (70B)

[`tests/fakes/`](../../tests/fakes/) provides `FakeConnector` and `FakeSession`.
In tests, pass a Fake, an actual SSH or HTTP capability descriptor and
explicit synthetic timeout defaults to the normal composition: construct the
Fake with the descriptor, defaults and scenario, then put that instance in
`TransportComposition(implementations=..., ...)`. Prepare and admit Profiles
normally, resolve the exact admitted snapshot and Target, and use the existing
helpers for Session options and Action timeouts. Nothing activates a Fake
by Profile name, CLI flag or public API.

A `Scenario` snapshots its Action mapping and step sequences. Key scripts
only by exact synthetic Action ID; never use credentials or other sensitive
values as IDs. `ActionScript(source="", baseline="preserved")` is an example
of a fixed outcome on an already connected Session. A sequence of scripts
gives consecutive outcomes for that ID, independently for every Session.
Missing or exhausted scripts and incompatible declarations fail the test.
Each `Step` describes simulated seconds and an optional code or closed
synthetic fault; each failure is newly constructed.

For CLI, supply one step per declared setup, enter or exit command. The Fake
does not interpret command text. `baseline="preserved"` is evidence that the
baseline never became uncertain; `baseline="restored_by_exit"` requires all
exit steps to complete successfully. `cleanup_safe=True` permits those steps
once after a failed enter or main. If baseline is uncertain after main and any
applicable exit, the Action fails without returning source. If no operation
failed, an unconfirmed baseline in the apparently successful scenario is an
internal test defect, not `CLEANUP_ERROR`. If enter or main actually failed,
the expected primary classification remains; a genuine failed exit retains
its cleanup classification. A normal exit
already attempted is never started again. SSH uses an explicit connect step;
HTTP can connect on open or explicitly on its first request. Already connected
Sessions do not simulate another connection. Every caller still runs explicit
setup, including empty setup, and closes each successfully opened Session.

### Scenarios to reuse in Collector tests

| Scenario | Expected observation |
| --- | --- |
| Two interleaved Sessions; fixed and finite scripts | Independent Session state and cursors; repeat calls to the same ID remain visible |
| Connection or auth failure after taking ownership | No Session returned; applicable `open_cleanup` runs under the exceptional budget; double failure keeps the primary classification |
| Setup failure, or execute before setup | Failed setup taints the Session; forbidden execute creates no Action effect |
| Failed CLI entry or main | Main is skipped after failed entry; only safe, applicable exit runs under the exceptional budget |
| Expiry in main before exit | Successful exceptional exit can restore `READY`; the expired Action still fails |
| Main succeeds, then normal exit fails or expires | No acquisition; Session becomes `TAINTED`; neither exceptional exit nor close replays exit |
| Expected primary and cleanup errors, defects, or signals | Secondary-cleanup flag, ordered internal exception group, or preserved signal as appropriate; later close failure is separate |
| Deferred HTTP connection | `http_action_connect_budget()` chooses the shorter bound; elapsed connection time reduces the Action budget |
| Complete, empty, Unicode or oversized source | `AcquiredText` preserves successful source and rejects invalid Unicode or excess bytes without truncation |
| Repeated close or Action after failure/closure | Every invocation is visible; close has at most one effect, and forbidden Action calls have none |

The Connector journal observes opening attempts. Each Session journal
separates interface `call` entries from `effect` entries such as entry, main
and exit. The immutable snapshots record synthetic operation labels, IDs and
ordinals, and safe numeric budgets, not Targets, credentials, source, command
or request contents. A step that reaches its remaining budget expires during
that step; there is no real clock, sleep, or new normal budget between steps.
Final close uses the Session operation timeout, not the exceptional exit
window. The Fake neither orders nor deduplicates Actions.

Run the
[scenario tests](../../tests/test_fake_connector.py) and
[integration tests](../../tests/test_fake_transport_integration.py) with
`uv run --no-sync pytest -q tests/test_fake_connector.py tests/test_fake_transport_integration.py`.
The integration tests load and admit synthetic SSH/Native and HTTP/JMESPath
Profiles and follow actual plans using the exact declared Actions. They
exercise shared inputs, identical requests under different IDs, an unused
Action, and a fingerprint Action also used by Features. They block I/O,
secret inspection, re-preparation and Feature processing after admission
and planning. The Fake does not know which Action is the fingerprint.

The wheel and sdist ship no Fake. The sdist excludes `tests/fakes/` and
its directly dependent test modules. Independent installed-package smokes
verify the [internal Runtime](80-collection-acquisition.md) with an empty
provider composition: neither SSH nor HTTP can be planned. The checkout's
G2 tests use the Fake to qualify simulated sequencing, cancellation, full-plan
preflight, fingerprint matching, retention, observation and results. Separate
[SSH](90-ssh-connector.md) and [HTTP](100-http-connector.md) loopback tests
qualify the real protocol stacks; they are not proof of vendor compatibility.
