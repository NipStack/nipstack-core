# 100B: Internal HTTP/1.1 Connector

The synchronous `HTTPConnector` is private. A test composition can admit
synthetic HTTP Profiles and pass complete response text through the existing
Runtime, JMESPath parser and Draft 2020-12 Observation Schema validator. The
public production composition remains SSH-only. No HTTP Profile ships with
this increment. See [Issue #66](https://github.com/NipStack/nipstack-core/issues/66)
and [ADR 0002](../adr/0002-internal-http11-transport.md).

## Architecture and requests

- [Authentication](../../src/nipstack_core/connectors/http/_auth.py) binds a
  credential to one Session. The immutable registry is the source of the
  `http` provider's capabilities. There is no default. The Profile selects
  `none` (`NoAuth`), `basic` (preemptive ASCII username/password, no colon in
  username), or `bearer` (the explicit RFC 6750 token). No challenge retry,
  cookie storage or credential discovery. Plaintext accepts only `NoAuth`.
- [Connector and Session](../../src/nipstack_core/connectors/http/_connector.py)
  bind the Target's origin, trust and auth; construct requests; and own the
  logical lifecycle. `open` does not resolve DNS or open a socket. Empty
  `setup` makes the Session `READY`. `SESSION_OPENED` is a logical event,
  not evidence of TCP or TLS success.
- [Socket and h11 adapter](../../src/nipstack_core/connectors/http/_h11.py)
  owns at most one live socket for the Session and delegates framing to
  public h11 interfaces. It tries the first TCP address returned by the OS
  resolver; it does not switch addresses or replay. The Action connects only
  when it has no reusable socket.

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
for this opt-out or plaintext.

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

The install check uses synthetic HTTP acquisition and preserves the SSH public
smoke. The HTTP loopback tests use test-only local peers and ephemeral TLS
certificates. They exercise chunked JSON with trailers over verified HTTPS,
then a distinct Action on the same TLS connection. Progressive body and
trailer delivery also test that periodic reads do not reset the Action
deadline. No live controller, vendor interoperability or public HTTP
support is qualified. G3-HTTP stays `NOT_VERIFIED`.
