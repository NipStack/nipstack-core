# Internal parser contracts and adapters (50A-50C)

50A provides shared preparation, input validation and an immutable
[ParserRegistry](../../src/nipstack_core/parsers/_registry.py). It registers no
engine by default. An empty registry is valid. `require()` resolves
only exact `native` and `jmespath` labels and distinguishes invalid identifiers
from known engines that have not been supplied. The registry owns a read-only
copy of the engine mapping, not copies of the engine objects. Engine providers
must keep their configuration stable.

| Engine | `input_format` | Input count |
| --- | --- | --- |
| Native | `text` | Exactly one |
| JMESPath | `json` | One to eight |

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
claimed. Registration is explicit, with no default factory or fallback. A
registry supplied only with Native still reports `jmespath` as unavailable.

## Explicit JMESPath integration (50C)

Use the [JMESPath adapter](../../src/nipstack_core/parsers/jmespath/_adapter.py)
with the same registry and preparation helper. To make both engines available,
supply both explicitly:

```python
from nipstack_core.parsers._registry import ParserRegistry, prepare_parser
from nipstack_core.parsers.jmespath._adapter import JMESPathParserEngine
from nipstack_core.parsers.native._adapter import NativeParserEngine

registry = ParserRegistry(
    engines={"native": NativeParserEngine(), "jmespath": JMESPathParserEngine()}
)
prepared = prepare_parser(
    registry.require("jmespath"),
    action_ids=("inventory",),
    resource=b"<template>\n{device: inventory.name}\n</template>\n",
    max_resource_bytes=8192,
)
document = prepared.parse({"inventory": inventory_artifact})
```

The evaluation root is always an object keyed by Action ID, even with one
input. The adapter checks all source sizes before decoding, decodes each
source once per invocation into ordinary Python JSON values, then evaluates
the complete context in declaration order. It retains no artifacts, decoded
values or results between calls. An absent key or `RawArtifact.content=None`
is an input failure; the source text `null` decodes to a present key with a
null value. JSON text `"null"` represents the string `null`; an empty source
string is invalid JSON, whereas `""` is a valid empty JSON string. Other
scalars, empty containers and nested nulls are preserved. In the result, empty
objects and arrays are valid but scalar or null roots fail.

The strict decoder rejects duplicate object keys (including equivalent escaped
keys), non-finite constants and float overflow, malformed JSON and isolated
Unicode surrogates in keys or values. Valid escaped surrogate pairs are
accepted. Finite floats retain Python rounding and underflow behavior. Integer
digits are bounded independently of Python's process-wide limit; there is no
JCS safe-integer restriction on observation values.

### Supported expressions and version pin

The adapter uses the MIT-licensed `jmespath==1.1.0`. `types-jmespath` is
development-only. Requalify the pinned AST structure, function signatures and
visitor behavior on upgrade. The upstream compiler is called once per
preparation; the adapter owns a private copy of the validated tree so it does
not share mutable AST state with the upstream cache. Neither evaluation nor a
failed invocation recompiles or mutates it. A fresh visitor counts visits and
delegates to standard upstream evaluation on each invocation. No concurrent
safety is claimed.

Backtick literals must be strict JSON. The lexical checks respect quoted
identifiers, raw strings and escapes. Preparation rejects unknown functions,
wrong arities, zero slice steps and `merge`, even in branches that might not
be evaluated. `merge` is disabled because this upstream release does not
check each variadic argument's type. Expression references are allowed only as
direct arguments at positions that accept them, such as `map` and `sort_by`.
No custom functions are supported. Data-dependent type errors remain runtime
errors. The upstream grammar still accepts certain non-standard comma forms
(for example, `length(inventory,)`); this is not full independent grammar
validation.

### JMESPath limits

These are inclusive engine limits, separate from the caller's envelope and
resource loader ceilings. Native limits are unchanged.

| Budget | Maximum | Enforcement point |
| --- | ---: | --- |
| Exact expression body | 4,096 UTF-8 bytes | Before compilation |
| Expression delimiter nesting | 48 | Before compilation, outside strings and literals |
| Compiled AST | 512 nodes and depth 48, root included | After compilation, before retention |
| Declared Action inputs | 8 (minimum 1) | Preparation |
| Individual JSON source | 8,388,608 UTF-8 bytes | Before any source decode |
| All JSON sources | 16,777,216 UTF-8 bytes | Before any source decode |
| JSON container depth | 64 | Source precheck before decoding; result before freezing |
| Input JSON values | 1,000,000 across all sources | After decoding, before evaluation |
| Output JSON values | 1,000,000 | After evaluation, before freezing |
| Decimal integer digits | 512, excluding sign | Before source, literal, index and slice conversion; before decimal conversion of output integers |
| AST visits | 2,000,000 per invocation | Before the excess visit, including projections and expression references |
| Output size | 8,388,608 UTF-8 bytes | After evaluation, before freezing |

JSON value counts include containers, scalars and nulls. Keys count toward
bytes, not values. The Action ID wrapper is excluded from input value and
depth budgets, but counts normally if returned. Shared output subtrees
count by occurrence; cycles and unsupported values fail. Output is frozen
only after validation. The size check counts compact JSON UTF-8 with standard
escaping, including keys and punctuation, without building a complete extra
serialized document or applying an input-to-output ratio.

These checks do **not** sandbox the evaluator or guarantee a timeout, CPU
ceiling or peak RSS. Source strings are already acquired when size is
checked; decoded value counts are checked after allocation. Compiler
recursion can still occur after lexical checking and is a resource failure.
A single visit can perform expensive work, such as sorting, joining or
serialization. Intermediate results and individual output encoding fragments
may be allocated before a limit can reject them. These budgets do not bound
the aggregate cost across Features. Revisit trust and confinement for
Profile activation (30D) and Runtime, including unusually large responses.

## Errors

| Internal `ParserError` code | Meaning |
| --- | --- |
| `INVALID_ARGUMENT` | Invalid engine label, declaration, arity or argument |
| `ENGINE_UNAVAILABLE` | Known engine was not supplied |
| `INVALID_TEMPLATE` | Invalid resource envelope or body rejected by the compiler |
| `RESOURCE_LIMIT` | Envelope limit or engine resource failure, including compiler recursion |
| `INVALID_INPUT` | Artifact mapping or source representation failed common validation |
| `PARSE_FAILED` | Source decoding, evaluation or result validation failed |

Messages are fixed. Expected extractor and engine failures are translated
without retaining the source exception or copying engine-specific metadata.
Invalid regex or a malformed JSON literal is a template failure, not evidence
of a budget overrun. Numeric overflow alone is not a budget overrun. Unexpected
implementation failures propagate.

## Remaining gates

The future HTTP connector (100) delivers bounded response text, not validated
or decoded JSON.

The parser receives unmasked artifacts. Public raw exposure still requires the
[existing double opt-in](20-public-contracts.md#exposure-and-credential-boundary):
exposed source text `null` is serialized as `"content": "null"` while masked
content is `"content": null`.

Observation Schema validation and identity (50D) and offline composition of
real parser and schema components (50E) remain separate. Static compatibility
with acquisitions and Profile activation remain future gates (30D); explicit
registration of either engine does not activate a Profile.
