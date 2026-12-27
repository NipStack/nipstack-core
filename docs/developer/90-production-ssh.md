# Public collection and production SSH composition (90D)

`nipstack_core.collect(request: CollectionRequest) -> CollectionResult` is
synchronous and handles one logical target. The caller selects the Profile
and Features explicitly. The initial path supports only the
[bundled standalone NX-OS Profile](90-nxos-profile.md), `cisco.nxos.cli` 1.0.0
and `check.platform.system`, which returns `{"version": "<token>"}`. Neither
production HTTP nor Catalog is active. The fingerprint is a literal
compatibility check, not endpoint authentication or universal ACI detection.

## Secure request example

See [Getting Started](../getting-started.md) for a runnable public API
example using a verified `known_hosts` file and an authorized read-only
account.

The default raw policy is `NONE`. The official Profile also opts out of raw
exposure under `PROFILE_DEFAULT`. A successful acquisition still yields
masked Artifact metadata for provenance. Do not log a whole request/result
or `result.to_dict()`; the target descriptor and FeatureData can be sensitive.
Handle usage errors separately from structured operational conditions. For
safe reporting use fixed statuses, codes and stages, not native tracebacks
or CLI text. A connection error alone does not identify the exact SSH cause.

The account needs permission for `show version` and the nonpersistent
[native terminal preparation and cleanup](90-ssh-connector.md#ordered-cli-and-ownership).
One observation Action does not mean one shell exchange. Strict SSH trust,
explicit authentication and driver ownership are unchanged. A successful
Collection may still report cleanup diagnostics; review them before claiming
a clean run.

## Lifecycle and failure boundary

The [production module](../../src/nipstack_core/execution/_production.py)
does not initialize at import. The first valid call selects the exact
on-disk Profile directory, passes it through the secure loader, prepares its
snapshot, and admits it with the real SSH Connector (`cisco_nxos`) and Native.
It builds the existing private Runtime only after successful admission.
The current supported installation layout is on disk under Linux with
the secure loader's filesystem requirements. ZIP imports, directory
discovery and alternate resource roots are not supported.

One validated immutable composition is published per process. The lock
guards publication only. It is not held during callbacks or acquisition;
all Collections have their own execution state and Sessions. This makes no
new thread-safety promise about arbitrary callbacks or the transport. Cold
preparation and lock wait are outside Runtime events and durations.

An unavailable or rejected official bundle raises a sanitized `RuntimeError`
before events or network operations. The Runtime likewise reports invalid
installed version metadata explicitly. Nothing is cached on failure; only
a later explicit call may retry initialization. An unknown requested Profile
in a healthy installation instead yields `PROFILE_NOT_FOUND / PROFILE`.
There is no Session reuse, automatic retry, fallback, or public reset.
The same registry can later serve a read-only Catalog.

## Timeouts and limits

| Production SSH policy | Value |
| --- | ---: |
| Default connection / operation | 10 s / 30 s |
| Inclusive connection / operation ceiling | 30 s / 120 s |
| Exceptional cleanup | 3 s |
| Accepted final source | 8 MiB |

Session timeouts resolve as Target > Profile > Connector default; Actions
resolve as Action > Target > Profile > Connector default. The first value
is checked against its ceiling; it is neither clamped nor skipped. All
applicable timeouts are resolved before opening. Normal close has its own
operation budget. The existing Runtime limits remain 8 MiB per accepted
Artifact, 32 MiB cumulative raw, 8 MiB per FeatureData and 64 MiB cumulative
FeatureData. Loader, parser and Schema limits are unchanged. Time budgets
are logical, not hard wall-clock deadlines. Source acceptance checks the
final UTF-8 text, not wire bytes or buffered RAM.

## Qualification

- **L1:** Existing Profile, Native and Schema corpus and regression oracles.
- **L2:** Actual production composition and public `collect()` with a
  controlled SSH backend. Verify one Action shared by fingerprint and
  Feature, masking, structured failures and local close before parsing.
- **L3:** Pinned Netmiko and Paramiko against a synthetic IPv4 loopback
  peer; opt in using `NIPSTACK_SSH_LOOPBACK=1`. This exercises native SSH
  framing, not device firmware. Installed smoke verifies both the direct
  wheel and the wheel rebuilt from sdist without contacting a target.
- **L4:** Separately authorized, operator-run virtual NX-OS collection on the
  exact identified candidate wheel. Use one authorized read-only account,
  strict independently verified host trust, explicit password
  authentication, default timeouts and raw policy, one explicit Feature,
  and an independent oracle for the active software version.

For the live gate require successful Collection and Feature with no
diagnostics, the expected schema and masked provenance, one observation
Action, and `SESSION_CLOSED` before `FEATURE_STARTED`. The event records the
completed local close attempt, not remote logout. Publish only sanitized
evidence: candidate hashes and versions, tested scope, safe events/durations
and whether the version matched. Stop on failure without relaxing trust,
permissions or Profile rules. Extra scenarios change one option at a time
and require separate approval.

### 90D lab evidence

The owner ran [90D](https://github.com/NipStack/nipstack-core/issues/64) on
one authorized standalone virtual NX-OS instance, using the installed
`nipstack-core` 0.1.0 candidate wheel (SHA-256
`34ae25fc2ab08ec13ec0e2f2647d2c631c504859a6541cb3305082b889a55ea2`),
Python 3.12.16, Netmiko 4.8.0, and Paramiko 5.1.0.

| Scenario | Result |
| --- | --- |
| M01: strict host trust, password, exact Feature selection, default timeouts and raw policy | PASS |
| M02: 45 s operation timeout | PASS |
| M03: 15 s connection timeout | PASS |
| M04: `PROFILE_DEFAULT`, with raw content still masked | PASS |
| M05: selection by mode `check` | PASS |
| M06: explicit selection of all Features | PASS |
| M07: explicit RSA client key | PASS after correcting the private-key path; the first attempt supplied the `.pub` path and failed authentication |

Successful runs matched the independent version, shared one masked Artifact
between fingerprint and Feature, and reported local closure before Feature
processing. M02 and M03 demonstrate successful use of the supplied values,
not deadline enforcement under a stall. The mandatory M01 qualifies G3-SSH
for the tested candidate, virtual instance, firmware, and password method;
M07 adds evidence for the tested RSA client key on that same instance. Remote
logout is not independently verified. Other firmware, physical devices,
and G3 with HTTP are not qualified by this campaign.
