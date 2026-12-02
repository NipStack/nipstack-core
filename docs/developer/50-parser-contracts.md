# Internal parser contracts and Native adapter (50A-50B)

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

## Explicit Native integration (50B)

Given already acquired template `resource` bytes and an unmasked `artifact`
for the declared Action, use the internal registry and preparation helper:

```python
from nipstack_core.parsers._registry import ParserRegistry, prepare_parser
from nipstack_core.parsers.native._adapter import NativeParserEngine

registry = ParserRegistry(engines={"native": NativeParserEngine()})
prepared = prepare_parser(
    registry.require("native"),
    action_ids=("read",),
    resource=resource,
    max_resource_bytes=4096,
)
document = prepared.parse({"read": artifact})
```

The adapter advertises `text` and exactly one input. It compiles the exact
body once using unchanged [Native defaults](40-native-parser.md#errors-limits-and-isolation),
then stores the compiled template and Action ID tuple as frozen state. Each
execution validates the artifact mapping and passes its source string to
Native unchanged, returning the engine's frozen document directly. The
prepared parser remains reusable after failed invocations and retains no
artifacts or input text. No concurrent RE2 safety or hard CPU/RSS ceiling is
claimed. Registration is explicit, with no default factory or fallback;
`jmespath` remains known but unavailable.

| Internal `ParserError` code | Meaning |
| --- | --- |
| `INVALID_ARGUMENT` | Invalid engine label, declaration, arity or argument |
| `ENGINE_UNAVAILABLE` | Known engine was not supplied |
| `INVALID_TEMPLATE` | Invalid resource envelope or body rejected by the compiler |
| `RESOURCE_LIMIT` | Envelope limit or explicit engine budget failure |
| `INVALID_INPUT` | Artifact mapping or source representation failed common validation |
| `PARSE_FAILED` | Native rejected the supplied source text during parsing |

Messages are fixed. Expected extractor and Native failures are translated
without retaining the source exception or copying engine-specific metadata.
Invalid regex is a template failure, not evidence of a budget overrun.
Unexpected implementation failures propagate.

## JSON handoff and remaining gates

50A and 50B do not decode JSON. In 50C, JMESPath will build a context keyed by Action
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

The JMESPath adapter (50C), Observation Schema validation and identity (50D),
and offline composition of real parser and schema components (50E) remain
separate. Static compatibility with acquisitions and Profile activation remain
future gates (30D); explicit Native registration does not activate a Profile.
