# Internal parser contracts (50A)

50A provides shared preparation, input validation and an immutable
[ParserRegistry](../../src/nipstack_core/parsers/_registry.py). It does not
register a production adapter. An empty registry is valid. `require()` resolves
only exact `native` and `jmespath` labels and distinguishes invalid identifiers
from known engines that have not been supplied. The registry owns a read-only
copy of the engine mapping, not copies of the engine objects. Engine providers
must keep their configuration stable.

| Engine | `input_format` | Input count |
| --- | --- | --- |
| Native | `text` | Exactly one |
| JMESPath | `json` | One or more, subject to future engine budgets |

Both capabilities require source text (`str`), not bytes or decoded JSON.
The [internal protocols](../../src/nipstack_core/parsers/_contracts.py) do not
introduce public exports, load plugins or validate Profiles.

## Preparation and execution

After resolving a supplied engine, `prepare_parser()` accepts an already
acquired resource, ordered Action IDs and an explicit byte ceiling for the
entire envelope. It checks Action ID syntax, uniqueness and cardinality, then
uses the [shared extractor](../../src/nipstack_core/parsers/template_resource.py)
before calling the engine with the exact body bytes and an immutable Action ID
tuple. The loader, envelope and engine budgets are separate. No paths or I/O
are involved here. Engine adapters own their compiled state and must not
recompile during parsing or retain per-invocation artifacts.

An adapter calls `validate_parser_inputs()` with its prepared Action ID tuple
before evaluating the template. The helper requires exactly those keys, each
with a `RawArtifact` whose `action_id` agrees with the key. It returns a fresh
mapping of available source strings in declaration order, without changing
whitespace or rejecting empty strings. `artifact_id`, `kind` and
`content_type` do not select an engine or change the data. The caller retains
acquisition provenance. The public artifact still accepts non-text JSON values
outside this parser boundary.

`PreparedParser.parse()` returns an owned, frozen `JSONDocument`. An empty
object or array is valid; a scalar or null output is an error. The actual
evaluation and enforcement of that output contract belong to the adapters.
The five shared `ParserError` codes are `INVALID_ARGUMENT`,
`ENGINE_UNAVAILABLE`, `INVALID_TEMPLATE`, `RESOURCE_LIMIT` and `INVALID_INPUT`.
Messages are fixed. Expected extractor failures are translated without
retaining the source exception; unexpected implementation failures propagate.

## JSON handoff and remaining gates

50A does not decode JSON. In 50C, JMESPath will build a context keyed by Action
ID, even for one input. An absent key or `RawArtifact.content=None` is an input
failure; source text `null` decodes to a present key with a null value. JSON
text `"null"` represents the string `null`; an empty source string is not a
JSON document, whereas `""` is a valid JSON string. Preserve other scalars,
empty containers and nested nulls without normalization. 50C owns JSON decoder
restrictions, evaluation and engine limits. The future HTTP connector (100)
will deliver bounded response text, not validate or decode JSON.

The parser receives unmasked artifacts. Public raw exposure still requires the
[existing double opt-in](20-public-contracts.md#exposure-and-credential-boundary):
exposed source text `null` is serialized as `"content": "null"` while masked
content is `"content": null`.

The Native adapter (50B), JMESPath adapter (50C), Observation Schema validation
and identity (50D), and offline composition (50E) remain separate. Static
compatibility with acquisitions and Profile activation remain future gates
(30D); the preparatory Profile set does not become an active registry.
