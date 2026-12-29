# 100B–100C: Internal HTTP/1.1 Connector

The synchronous `HTTPConnector` is private. A test composition can admit
synthetic HTTP Profiles and pass complete response text through the existing
Runtime, JMESPath parser and Draft 2020-12 Observation Schema validator. The
public production composition remains SSH-only. No HTTP Profile ships with
these increments. See [100B](https://github.com/NipStack/nipstack-core/issues/66),
[100C](https://github.com/NipStack/nipstack-core/issues/68) and
[ADR 0002](../adr/0002-internal-http11-transport.md).

## Architecture and requests

- [Authentication](../../src/nipstack_core/connectors/http/_auth.py) binds a
  credential to one Session. The immutable registry is the source of the
  `http` provider's capabilities. There is no default. The Profile selects
  `none` (`NoAuth`), `basic` (preemptive ASCII username/password, no colon in
  username), `bearer` (the explicit RFC 6750 token), or `apic_cookie`
  (`UsernamePasswordAuth`). No challenge retry, generic cookie storage or
  credential discovery. Plaintext accepts only `NoAuth`.
- [Connector and Session](../../src/nipstack_core/connectors/http/_connector.py)
  bind the Target's origin, trust and auth; construct requests; and own the
  logical lifecycle. For `none`, `basic` and `bearer`, `open` remains local;
  `SESSION_OPENED` then does not imply TCP or TLS success. For `apic_cookie`,
  `open` authenticates before it returns the `OPEN` Session. Empty `setup`
  always stays local and makes the Session `READY`.
- [Socket and h11 adapter](../../src/nipstack_core/connectors/http/_h11.py)
  owns at most one live socket for the Session and delegates framing to
  public h11 interfaces. It tries the first TCP address returned by the OS
  resolver; it does not switch addresses or replay. After open, a distinct
  Action connects only when it has no reusable socket.

The consumer fixes scheme, host and effective port. The Profile contributes
only the [validated static request](30-profile-models.md#http-declarations).
The authority uses the original host, including a terminal DNS dot, brackets
for IPv6, and a port only when nondefault. The same supplied hostname is used
for resolution and TLS, with no hostname fallback. The path is transmitted
without decoding or joining. Ordered query pairs are UTF-8 percent-encoded
(`%20` for space, `%2B` for plus, `%25` for percent). Profile headers may only
supply `Accept` and `Content-Type`; surrounding optional whitespace is removed
on serialization. Core owns authority, auth, framing and `Accept-Encoding:
identity`. GET has no body. POST can be empty or carry compact UTF-8 JSON;
absent, `{}` and `[]` are distinct. A present JSON body defaults to
`application/json` if no Content-Type was declared. GET/POST do not prove
nonmutating semantics. Origin construction does not protect universally
against SSRF, DNS rebinding or server-specific path interpretation.

## TLS

Each HTTPS Session has an explicit client `SSLContext`: TLS 1.2 or later,
HTTP/1.1 ALPN (a peer need not negotiate ALPN), certificate and hostname/IP SAN
verification enabled, and no Common Name fallback. Verified mode uses certifi
or a supplied CA file, never both. A missing, inaccessible, invalid or
CA-empty custom file fails closed. System trust, `SSL_CERT_FILE`, `SSL_CERT_DIR`,
`SSLKEYLOGFILE` and proxy settings are not loaded. There is no downgrade or
certificate revocation checking. Explicit `verify_tls=False` skips certificate
and identity checks, not encryption. The Runtime reports `INSECURE_TRANSPORT`
once per applicable Collection for this opt-out or plaintext.

## APIC cookie authentication (internal)

Select `connection.authentication: apic_cookie` in an internal Profile and
supply `UsernamePasswordAuth` with an HTTPS `HTTPEndpoint`. Verified TLS
with a suitable CA is recommended. Explicit `verify_tls=False` is supported
with the same opt-out as other HTTPS strategies; the connection is encrypted
but the peer is not authenticated. An active interceptor could obtain the
password and token. There is no retry with altered trust and no HTTP downgrade.

Core sends one JSON `POST /api/aaaLogin.json` without Cookie or Authorization.
The `aaaUser.attributes` object carries `name` and `pwd` exactly as supplied,
encoded as strict UTF-8 JSON. A compatible AAA-qualified name such as
`apic:<domain>\<user>` is left unchanged; Core never discovers or selects a
domain. The only token source is `imdata[0].aaaLogin.attributes.token`. A
valid login has exactly one `aaaLogin` entry. `Set-Cookie` is ignored, even
if repeated or inconsistent. Core sends exactly one
`Cookie: APIC-cookie=<token>` on subsequent requests to the same origin.
Action responses cannot change the token. A new connection for a distinct
Action after known clean closure uses that same Session's token.

Login and logout use the same HTTP framing, MIME, encoding and metadata
rules as Actions, but each AAA response may contain at most the smaller of
the Session source limit and 256 KiB. AAA JSON rejects duplicate keys,
malformed input, nonfinite numbers and ambiguous/error envelopes.
Container depth is at most 48, counting the root as one. A token is 1–4,096
ASCII characters total, matching `[A-Za-z0-9._~+/-]+={0,2}` in full.
These are local acceptance policies, not vendor-wide guarantees or hard
CPU/memory bounds.

The Session keeps only the username needed for logout and the accepted token,
not the password, credential object, login payload or AAA response. Neither
AAA exchange is an Action, event, artifact, fingerprint input or Feature
input. Expected errors do not include the AAA traffic. Core neither promises
memory erasure nor filters arbitrary secrets reflected by a server in an
ordinary Action response. The original Target is caller-owned.

There is no token refresh, timer, automatic reauthentication, fallback or
Action replay. Core ignores lifetime metadata such as `refreshTimeoutSeconds`.
On an Action, 401 taints the Session; an isolated 403 may leave it `READY`
after safe abandonment, but does not establish expiration. A subsequent
distinct Action may still use the token under the existing `READY` rules.

Closing an authenticated `OPEN` or `READY` Session attempts one JSON
`POST /api/aaaLogout.json` only if a reusable connection is still owned.
It sends the same username and cookie, but no password. An accepted logout
needs a complete strict JSON response with `imdata: []`; a no-body response
is not accepted. No reconnect or retry is performed. A tainted Session, a
login that never completed, or a Session without a reusable socket does not
send logout. Core still consumes its locally owned resources and clears
auth and TLS references. An accepted logout does not establish immediate
server-side invalidation; failed or skipped logout and incomplete login can
leave remote state until expiration.

## Framing and acceptance

- Require a complete HTTP/1.1 `Content-Length` or chunked message, with no
  conflicting lengths, `Content-Length` plus `Transfer-Encoding`, or
  close-delimited body. Do not read a declared oversize body or drain a
  rejected response. A read that produced the headers may already contain
  some body bytes; rejected body bytes are neither interpreted nor exposed.
- Allow at most eight informational responses, without further requests;
  reject 101 and 206. Accept 204 with absent or zero length and 205 only
  with explicit zero length. Neither accepts transfer coding or permits reuse.
- h11 parses chunked data and trailers. Ignore valid unrelated trailers.
  Reject framing, content coding/type/range, auth, cookie and connection
  fields, including names nominated by `Connection`. Never merge trailers
  with headers. h11 can normalize identical lengths and discards chunk
  extensions without validating their full syntax. Core checks h11 events,
  not raw wire syntax for extensions or all identical duplicates.
- Only absent `Content-Encoding` or a single `identity` is accepted. A
  nonempty success requires one `application/json` or concrete
  `application/*+json` media type, with absent or a single UTF-8 charset.
  Decode strict UTF-8 with no initial BOM and return exact text, including
  whitespace. Empty results may omit Content-Type. Invalid JSON that passed
  transport checks belongs to the parser. `RawArtifact.content_type` remains
  `text/plain`: it describes the internal textual representation, not the
  original MIME header.
- Reuse only after `EndOfMessage`, successful acceptance, both h11 sides
  `DONE`, no pre-read residual data or close requirement, and successful cycle
  reset. An unexpected EOF/failure on a stale connection is not retried.

## Budgets

The HTTP composition uses `HTTP_LIMITS` with 10 s / 30 s connect / operation
defaults, inclusive 30 s / 120 s ceilings, 3 s cleanup and 8 MiB of accepted
source bytes. The existing Target/Profile/Action precedence applies. One
monotonic Action deadline includes connection, send, receive, decode and final
acceptance. The narrower connection subdeadline covers DNS, TCP and TLS; the
Action deadline takes precedence on equality. Blocking phases recheck the
remaining time; each receive resets its socket timeout to the balance. This
does not promise interruptible DNS, OS or CPU execution.

APIC login uses the Session operation timeout, not an Action override. One
budget covers request serialization, connection (with the same narrower
subdeadline and equality rule), I/O and strict AAA validation. A late login
is not published. Final APIC close uses one budget:
`min(session_operation_timeout, exceptional_cleanup_timeout)`. Serialization,
logout I/O and validation, and physical closure share this deadline. Physical
close is still attempted if the budget expires; there is no fresh budget or
hard real-time guarantee for that call.

Each receive is at most 16 KiB. h11 limits incomplete events to 64 KiB.
Independently, each complete header and trailer block is limited to 64 KiB,
and all informational headers, final headers and chunked trailers sum to at
most 128 KiB. Count each normalized field as `len(name) + len(value) + 4`
(`: ` and CRLF), plus two bytes for the terminating CRLF. For a response
block, include the normalized status line: `12 + len(version) + len(reason)`.
An empty chunked trailer block counts two bytes. These are acceptance limits,
not measurements of wire bytes or total memory. For unknown body length,
count each h11 `Data` event before appending; accept only on `EndOfMessage`.

## Failures and ownership

| Condition | Code / stage | Session disposition |
| --- | --- | --- |
| Local Target, credential, strategy or trust error | `TARGET_INVALID / CONNECTION` | No Session |
| DNS, TCP, TLS, reset or premature EOF | `CONNECTION_ERROR / ACTION` | `TAINTED` |
| Connection subdeadline or Action/read/write deadline | `CONNECTION_TIMEOUT` or `OPERATION_TIMEOUT` `/ ACTION` | `TAINTED` |
| HTTP 401 | `AUTHENTICATION_ERROR / ACTION` | `TAINTED` |
| HTTP 403, redirect or other isolated status rejection | `API_ERROR / ACTION` | `READY` only after successful abandonment |
| Invalid framing, coding, MIME or UTF-8 | `API_ERROR / ACTION` | `TAINTED` |
| Source or metadata rejection | `RESOURCE_LIMIT_EXCEEDED / ACTION` | `READY` only after successful abandonment |
| Standalone cleanup failure | `CLEANUP_ERROR / CLEANUP` | `TAINTED` during an Action; `CLOSED` on final close |

During APIC login no Session is published on failure. Local target, trust or
credential encoding failures are `TARGET_INVALID / CONNECTION`. DNS, TCP,
TLS, reset or premature EOF map to `CONNECTION_ERROR / CONNECTION`, as does a
standalone close failure after an otherwise accepted nonreusable login
response. The connection subdeadline maps to `CONNECTION_TIMEOUT /
CONNECTION`; the login deadline and read/write timeouts map to
`OPERATION_TIMEOUT / CONNECTION`. A 401 maps to `AUTHENTICATION_ERROR /
CONNECTION`. A 403 or other rejected status, invalid framing/MIME/UTF-8, or
rejected AAA JSON, envelope or token maps to `API_ERROR / CONNECTION`;
vendor error strings do not establish credential failure. Body or metadata
limits map to `RESOURCE_LIMIT_EXCEEDED / CONNECTION`. The Runtime preserves
the code/stage on the collection error and adds its existing cleanup
diagnostic for a secondary failure. Expected logout or local failure during
final close yields one `CLEANUP_ERROR / CLEANUP`; the Runtime reports
`CLEANUP_FAILED` without replacing the primary failure or acquired data.

On failure the transport closes any owned socket without draining, TLS
shutdown negotiation or further protocol traffic. After a successful TLS
wrap, the TLS socket owns the descriptor; on partial opening the owner still
receives one cleanup attempt. Expected cleanup failures preserve the primary
code and add the existing secondary-cleanup flag. Final close consumes the
Session even on failure and is idempotent. Expected backend exceptions and
payload-bearing protocol information are not attached to failures or logged.

## Qualification

Run the existing [CI commands](../../.github/workflows/ci.yml) on Python 3.11,
3.12 and 3.15, including the RE2 source bootstrap for 3.15. Ordinary tests use
deterministic peers without I/O. The following invocations isolate actual
loopback and packaging qualification:

```sh
NIPSTACK_HTTP_LOOPBACK=1 uv run --no-sync pytest -q tests/test_http_loopback.py
NIPSTACK_SSH_LOOPBACK=1 uv run --no-sync pytest -q tests/test_ssh_loopback.py
uv build --python 3.12
uv run --no-sync python tests/packaging/check_distributions.py dist
```

The install check uses offline synthetic `none` and `apic_cookie` acquisition
through the actual Runtime and preserves the public SSH smoke. The opt-in
HTTP suite uses test-only local peers and ephemeral TLS certificates. Both
verified HTTPS and explicit verification opt-out passed synthetic qualification.
The suite also covers token isolation,
fixed-length and chunked AAA with trailers, clean reuse/reconnect, deadlines,
rejections and closure. It also runs APIC through the real Runtime, JMESPath
and Observation Schema validation and checks TLS diagnostics independently
of direct Session tests. Progressive body and trailer delivery test that
periodic reads do not reset the Action deadline.

### Limited live APIC qualification (M01)

On 2026-12-29, the owner tested the installed `nipstack_core-0.1.0-py3-none-any.whl`
against the Cisco APIC DevNet sandbox. Candidate wheel SHA-256:
`ca118076220a3e274484b50d58ab31a584ee614fd9c0162c68f26dcf547c4096`.

- **Verified TLS:** certificate validation rejected the untrusted peer before
  login, as expected. Successful live APIC acquisition with verified TLS
  remains `NOT_VERIFIED`.
- **Explicit `verify_tls=False`:** M01 passed in the tested sandbox. One
  login, one read-only Action and one accepted logout completed. The
  observation and artifact provenance were correct, AAA traffic was absent
  from artifacts, exactly one `INSECURE_TRANSPORT` diagnostic was reported,
  and local resources closed. This mode does not verify peer identity.

Remote token invalidation and exact live response framing, MIME, charset
and `Set-Cookie` behavior remain `NOT_VERIFIED`. The owner deferred M02 and
M03 (`NOT_RUN`). This result is limited to the tested sandbox and explicit
trust opt-out; it does not qualify public HTTP support. G3-HTTP remains
`NOT_VERIFIED`.
