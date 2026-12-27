# ADR 0001: Activate `collect()` with the bundled SSH composition

**Status:** Accepted in [Issue #64](https://github.com/NipStack/nipstack-core/issues/64).

## Context

80C delivered the internal collection pipeline, 90B the SSH Connector, and
90C the first official NX-OS Profile. The package still needs a production
entry point. Eager initialization would make importing contracts depend on a
working installation of the transport, parser and bundled resources.
Rebuilding on every request would repeat offline admission and compilation
and impede reuse of the same registry by a future Catalog.

## Decision

- **D1:** Export only `collect(request: CollectionRequest) -> CollectionResult`
  as a new root API. Delegate to the existing Runtime without rewriting
  results or exposing internal objects.
- **D2:** Build on demand and publish one validated immutable composition per
  process under a private lock. Release the lock before collection, do not
  cache failures, and never share a Session between Collections.
- **D3:** Load and admit only the explicitly selected, on-disk bundled
  `cisco.nxos.cli` 1.0.0 Profile, using the real SSH Connector (`cisco_nxos`)
  and Native. Fail closed with a sanitized initialization error if the
  official Profile cannot be served.
- **D4:** Use 10 s / 30 s SSH connection / operation defaults, 30 s / 120 s
  ceilings, a 3 s exceptional cleanup budget and 8 MiB accepted source.
  Keep existing timeout precedence and independent Runtime, loader, parser
  and Schema limits. These are not hard wall-clock or memory bounds.
- **D5:** Qualify the offline pipeline, pinned SSH libraries against a
  synthetic loopback peer, and installed distributions before the live gate.
  G3-SSH additionally requires a separately authorized, secure virtual NX-OS
  collection on the identified candidate wheel. Further live options are
  independent; G3 with HTTP is not covered.
- **D6:** Put only the production assembly and root entry point into service.
  Keep the underlying pipeline, Connector, Native engine, Profile parsing
  rules and Schema unchanged. No discovery, fallback, HTTP registration or
  Catalog.

## Consequences

Contract imports do not initialize production services. The first valid
request may spend additional time preparing and validating the installation
before Collection events or timing begin. A failed installation does not
produce a partial registry. Future HTTP support can extend this composition,
and a future read-only Catalog can use its existing validated ProfileRegistry
instead of constructing another. See the
[production SSH guide](../developer/90-production-ssh.md) for usage and
verification boundaries.
