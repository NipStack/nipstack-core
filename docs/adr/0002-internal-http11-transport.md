# ADR 0002: Use h11 for the internal HTTP/1.1 transport

**Status:** Accepted in [Issue #66](https://github.com/NipStack/nipstack-core/issues/66).

## Context

The internal HTTP Connector must read fixed-length and chunked responses within
one Action deadline, including any trailers, independently of vendor behavior.
The Connector must own trust, connection cleanup, response acceptance and safe
errors, but must not implement HTTP framing. In qualification, CPython
`http.client` and urllib3 accepted malformed or incomplete trailers that the
event-based implementation rejected. HTTPX introduced a broader client stack;
HTTPcore DEBUG output in the comparison included response headers.

## Decision

- Use [h11 0.16.0](https://pypi.org/project/h11/0.16.0/) for request serialization,
  response framing and cycle state. Use CPython sockets and an explicit
  `SSLContext` for TCP/TLS, with [certifi 2026.11.20](https://pypi.org/project/certifi/2026.11.20/)
  as the default trust source. Do not consult implicit CA sources or proxies.
- Require `Content-Length` or HTTP/1.1 chunked framing, apart from the
  explicit empty 204 policy. Reject ambiguous framing, close-delimited bodies,
  compression and upgrades. Accept only a complete h11 message and apply
  separate source, metadata and logical time budgets.
- Do not add a wire parser just to tighten h11's grammar. h11 ignores chunk
  extensions; their syntax is not validated by Core, and the same events may
  represent a valid or an invalid extension. Reject detectable malformed
  framing, invalid accepted metadata and incomplete messages. Do not infer
  raw header multiplicity from normalized events.
- Keep the Connector private. In 100B, add no public activation, official
  Profile, replay, vendor login or new error types. The later private APIC
  login approved in [Issue #68](https://github.com/NipStack/nipstack-core/issues/68)
  reuses the same transport without changing the framing decision.

## Consequences

Core owns socket and TLS lifecycle and must test the actual stack as well as
deterministic failure paths. Peers that require unsupported framing, coding
or authentication cannot be collected with this Connector. Loopback evidence
does not qualify an APIC controller or any real vendor. See the
[HTTP Connector guide](../developer/100-http-connector.md) for acceptance rules
and verification commands.
