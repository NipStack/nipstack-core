# Internal parsers, Observation Schemas and Feature composition (50A-50E)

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
the aggregate cost across Features, and 30D does not extend those guarantees.
Revisit trust and confinement in Runtime, including unusually large responses.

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

## Observation Schema preparation (50D)

Use the internal [Observation Schema validator](../../src/nipstack_core/validation/_observation.py)
with already acquired Schema bytes and a parsed `JSONDocument`:

```python
from nipstack_core.validation._observation import prepare_observation_schema

schema = prepare_observation_schema(
    b'{"type":"object","additionalProperties":false,'
    b'"properties":{"version":{"type":"string"}},"required":["version"]}'
)
schema.validate({"version": "LAB"})
identity = schema.identity
```

The same prepared Schema accepts observations from both engines. Preparation
checks the Schema once and owns its decoded data. Validation copies the
observation to temporary ordinary dictionaries and lists. There is no
coercion, default injection, filtering or mutation. Success returns `None`;
mismatch or a budget failure does not consume or invalidate the prepared
Schema. No observation is stored on the prepared instance.

### Supported Draft 2020-12 subset

| Family | Allowed keywords |
| --- | --- |
| Structure and references | `$schema`, `$defs`, `$ref` |
| General assertions | `type`, `const`, `enum`, `allOf` |
| Objects | `properties`, `required`, `additionalProperties`, `propertyNames`, `minProperties`, `maxProperties` |
| Arrays | `items`, `prefixItems`, `minItems`, `maxItems` |
| Strings | `minLength`, `maxLength`, `format` |
| Numbers | `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `multipleOf` |
| Annotations | `$comment`, `title`, `description`, `default`, `examples`, `deprecated` |

`$schema` and `$defs` are root-only. The dialect is always Draft 2020-12:
`$schema` is optional and, if supplied, must be exactly
`https://json-schema.org/draft/2020-12/schema`. The root must declare
`type: "object"` or `type: "array"`, or be a chain of local `$ref` wrappers
whose only assertion is the reference and whose target declares such a type.
Subschemas can be Boolean or use type unions. The meta-schema checks supported
keyword values; names and literal or annotation data are not interpreted as
keywords.

Each node that declares `object` (including in a union) or uses an object
constraint, even just `required` or `propertyNames` without a `type`, must
declare `additionalProperties`. `false` closes the object, `true` deliberately
opens it, and a Schema value supports typed dynamic maps. The policy applies
only at its own node; `allOf` does not merge property declarations. Boolean
subschemas need no policy. `multipleOf` requires a positive integer divisor
after decoding. Only `ipv4` and `ipv6` are asserted, for addresses without
prefix lengths or zone identifiers. Optional format dependencies do not
change the supported set.

There are no user regular expressions, alternate dialects, anchors,
recursive or external references, custom keywords or format plugins.
`uniqueItems`, fractional `multipleOf`, `anyOf`, `oneOf`, conditionals,
dependencies, `contains` and `unevaluated*` remain unsupported. This is not a
general-purpose Draft 2020-12 implementation.

### Local references and identity

References must be URI fragments starting with literal `#/`. Decode `%HH`
once as strict UTF-8 before splitting the pointer. The segments must be
`$defs` and a direct member name. Decode `~1` before `~0` in that name.
For example `#/$defs/a~1b` addresses `a/b`; `a%2Fb` would add a segment.
Non-ASCII names use percent-encoded UTF-8, and names are not normalized.
Check every reference, including those in unused definitions. The closed
registry denies retrieval; the independent fragment policy also prevents
observation Schemas from referencing embedded official meta-schema resources.
After imports, preparing and validating require no file or network retrieval.

The entire Schema must be strict UTF-8 JSON without a BOM, duplicate keys,
isolated surrogates or non-finite numbers. Integer values must be within
`±(2^53-1)`, including numbers written with fractions or exponents that
decode to integral binary64 values. The same decoded values are validated
and hashed; `1`, `1.0` and `1e0` are equivalent. `1e-400` and `-1e-400`
round to zero, so neither can be a `multipleOf` divisor. `5e-324` stays
nonzero. This domain applies to the Schema, not to observation integers.

After all preparation checks, `rfc8785` canonicalizes the full Schema,
including annotations, unused definitions and original reference strings. It
sorts names by UTF-16 code units, preserves array order and exact Unicode,
and does not inject `$schema`. SHA-256 covers only the resulting UTF-8 bytes.
The existing `SchemaIdentity` reports `sha256:<lowercase hex>` and
`schema-c14n-v1`. The label is not part of the hashed bytes. The identity
represents canonical content, not semantic equivalence.

### Limits, work reservations and diagnostics

| Inclusive budget | Maximum | Enforcement point |
| --- | ---: | --- |
| Schema source and lexical depth | 65,536 bytes; 32 containers | Before decoding |
| Schema positions and `$ref` occurrences | 512; 128 | Preparation, including unused definitions and Boolean positions |
| Entries per `allOf`, `enum`, `prefixItems`, `required` | 8; 32; 32; 128 | Preparation |
| Graph path depth and expanded size | 32; 2,048 positions | Preparation, per document or definition root |
| Observation depth and value occurrences | 64 containers; 1,000,000 values | During snapshot |
| Observation integer digits | 640, excluding sign | Before decimal conversion |
| Compact observation JSON | 8,388,608 UTF-8 bytes | Fragment-based measurement before validation |
| Validation work | 4,000,000 units | Before delegation to each upstream handler |
| Exposed validation diagnostics and user regex | 1; 0 | Failure; preparation |

Graph analysis rejects cycles and uses a bottom-up calculation over the
actual positions, without expanding an evaluation tree. Repeated reference
edges count on each expanded path. `$defs` membership alone does not count
as applying that definition. Observation values include containers and
nulls; object keys count only toward compact UTF-8 bytes, including required
escaping. Shared acyclic subtrees count by occurrence.

Each upstream handler costs one unit plus the following reservation, debited
together before delegation. Child handlers debit the same budget under
`$ref` and `allOf`; unused reservations are not refunded. Non-applicable
object or array handlers cost only the base unit.

| Handler | Additional units |
| --- | --- |
| `properties`, `required` | Number of declarations, whether present or not |
| `additionalProperties` | Number of instance keys for a Boolean policy; twice that for a Schema object policy |
| `propertyNames` | Number of instance keys |
| `items` | Array length minus declared `prefixItems`, floored at zero, even when `items` is false |
| `prefixItems` | Minimum of declared prefix count and array length |
| `allOf` | Number of branches, including Boolean schemas |
| `enum`, `const` | Total weight of all candidates, or weight of the single literal, respectively |

Literal weights count values (including containers) and object keys, and
are precomputed. Other handlers charge only the base unit; annotations do
not invoke handlers. The pinned `jsonschema`/`referencing` versions own
assertion and resolution behavior, and `rfc8785` owns canonicalization.
Requalify the adapter on upgrades; `types-jsonschema` is development-only.

Expected internal codes are `INVALID_SCHEMA`, `OBSERVATION_INVALID` and
`RESOURCE_LIMIT`. Invalid Python arguments (including cycles, invalid keys
and scalar roots) raise `NipStackCoreUsageError` instead of an assertion
failure. The validator stops at the first yielded failure and exposes a fixed
message and at most one supported keyword, no raw error text, data or path.
Unexpected faults are not observation mismatches.

The limits are **not a sandbox, time limit or CPU/RSS cap**. Some checks are
after allocation. A single handler can perform expensive comparisons, sort
keys or construct a large error before yielding. The work counter estimates
work and does not bound aggregate cost across Features. Revisit trust and
confinement for Profile activation and Runtime.

## Offline Feature composition (50E)

[prepare_feature()](../../src/nipstack_core/execution/_feature_pipeline.py)
prepares one already selected Feature. The caller supplies a `LoadedProfile`,
the exact Feature ID, an explicitly populated `ParserRegistry` and a byte
limit for the complete template envelope, including any `<doc>` section.
The registry is wired at the call site, as in the adapter examples above;
there is no default factory or fallback.

Given `loaded`, the `limits` used to load it, a `registry` with the declared
engine, and an already acquired, unmasked `artifact` for `show_version`:

```python
from nipstack_core.execution._feature_pipeline import prepare_feature

prepared = prepare_feature(
    loaded,
    feature_id="check.global.show_version",
    parser_registry=registry,
    max_template_resource_bytes=limits.max_resource_bytes,
)
document = prepared.process({"show_version": artifact})
identity = prepared.schema_identity
```

Preparation checks the selected Feature and its ordered Action IDs, then
locates its template and Schema by exact key in the same snapshot. It resolves
the engine and prepares the parser before preparing the Schema. An absent
resource key is a resolution error; empty bytes go to the relevant component
for validation. The supplied envelope limit is forwarded unchanged and may be
stricter than the load limit. `LoadedProfile` neither records the limits used
nor attests secure-loader provenance. No prepared Feature is returned unless
both components are ready. Preparation does not check unrelated Features or the
Fingerprint. Different snapshots can define the same Feature ID independently.

`process()` requires the exact declared Action IDs as mapping keys, not
artifact IDs. It delegates input validation to the parser. In particular,
JMESPath sees an Action-ID-keyed context even for one input; source text `null`
is not masked `content=None`. Parsing runs before Schema validation. On success,
the method returns the same frozen document object the parser produced, with
no copy, coercion or filtering. Neither failure returns an observation.
`schema_identity` is the already computed identity of the prepared Schema.
The future orchestrator, not this pipeline, constructs `FeatureResult` with
status, timestamps and source artifact references.

Missing declarations or resources raise a fixed `FeaturePreparationError`
(`FEATURE_NOT_FOUND`, `ACTION_NOT_FOUND`, `TEMPLATE_NOT_FOUND` or
`SCHEMA_NOT_FOUND`). Invalid preparation argument shapes raise
`NipStackCoreUsageError`; the shared parser preparation still owns invalid
envelope limits. `ParserError` and `ObservationSchemaError` propagate unchanged,
including their separate `RESOURCE_LIMIT` failures. A missing or invalid
artifact is a parser input error, not a decision about acquisition or skipping.

After loading and dependency imports, the built-in components prepare and
process offline without filesystem or network access. Source file changes are
invisible to the loaded snapshot. Prepared components can be used again after
failure, and multiple Features can use the same acquired artifact without
sharing per-call state. This does not promise concurrent safety, shared
decoding, an aggregate budget or a hard time, CPU or memory bound. It does not
qualify arbitrary untrusted Profiles.

## Remaining gates

The future HTTP connector (100) delivers bounded response text, not validated
or decoded JSON.

The parser receives unmasked artifacts. Public raw exposure still requires the
[existing double opt-in](20-public-contracts.md#exposure-and-credential-boundary):
exposed source text `null` is serialized as `"content": "null"` while masked
content is `"content": null`.

The [30D offline gate](30-profile-models.md#30d-offline-validation-and-admission)
checks static acquisition compatibility and admits whole Profiles against
explicit capability descriptors. A prepared Feature alone does not admit a
Profile or change any of the seven set-wide 30C deferred checks. Explicitly
injected test capabilities are not production capabilities (A4); actual
Connector registration and runtime checks remain future work.
