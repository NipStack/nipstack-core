# Bundled NX-OS CLI Profile (90C)

[`cisco.nxos.cli`](../../src/nipstack_core/resources/profiles/cisco/nxos/cli/)
is declarative package data. Profile version `1.0.0` is independent of the
package version and manifest `spec_version: 1`. It selects the internal
[`ssh` / `cisco_nxos` connector](90-ssh-connector.md) explicitly, with no
default, fallback, endpoint, credentials, connection policy or setup commands.

| Resource relative to the Profile root | Role |
| --- | --- |
| `profile.yaml` | Declares one `show_version` Action (`show version`), its fingerprint and one `check.platform.system` Feature. |
| `features/check/platform/system/template.native` | Native projection of the active system software version token. |
| `features/check/platform/system/schema.json` | Draft 2020-12 object Schema: required nonempty string `version`, no other property. |

The canonical identity of this Schema is `schema-c14n-v1` /
`sha256:149e656799d46e53af0530440c0d64b3a4cdae37c13eb132e18e45c0cf3c051b`.
The admission gate computes it from the actual resource. The Feature name
describes a system observation, not an acquisition command or a promise of
full system inventory; see the [open naming convention](30-profile-models.md#feature-naming-and-categorization).

## Version and identification boundaries

Inside the `Software` section, Native captures one nonempty compact token
from `NXOS: version` or `system: version`. It preserves the token literally
and ignores at most one separate nonempty bracketed annotation. BIOS,
kickstart, the image path and other sections cannot supply the version.
Duplicate selected lines or sections fail; missing `Software` fails parsing.
If `Software` is present but no version is emitted, the Schema rejects the
empty object. A targeted empty value, a malformed separate annotation or
internal whitespace in a purported version is not silently truncated.

Extraction is positional, not a firmware grammar. `pending`, `[Lab]` and
`10.2(1)[Lab]` can be the literal token. An unrelated `NXOS: broken` line need
not fail if a valid selected `system` line is present. Native cannot compose
`Software` and `Hardware` into one flat object from multiple top-level sections
today; any such support is a separate improvement, not a post-processing step.

The required fingerprint looks for both `Cisco Nexus Operating System (NX-OS)
Software` and `image file is: bootflash:/`, and rejects `aci-n9000` even
when both positives occur. These are case-sensitive literal substrings.
Different paths, whitespace, case or incomplete output may reject a
standalone device; the same marker in a kickstart line can cause a false
positive, and a stray exclusion can cause a false negative. The banner is
shared with ACI. This is neither mode detection for all releases nor
authentication, and it does not alter SSH host trust. Fingerprint and Feature
reuse one accepted Action Artifact. A mismatch skips parsing and retains
only masked Artifact metadata. Raw content is also hidden after a match,
including with `PROFILE_DEFAULT`.

## Explicit offline admission

There is no discovery or public loader for bundled Profiles. The
[90D production composition](90-production-ssh.md) selects this Profile
explicitly and uses the existing
[secure directory loader and admission path](30-profile-models.md#30d-offline-validation-and-admission):

1. Select the explicit Profile directory. In a standard on-disk installation
   this is `resources.files("nipstack_core.resources.profiles").joinpath("cisco", "nxos", "cli")`
   from `importlib`. Require an absolute filesystem `Path` and pass it
   directly to `load_profile` without resolving symlinks or extracting files.
   Zip-import and non-filesystem resources are not qualified.
2. Prepare the loaded snapshot with `PreparedProfileSet`. Use
   `TransportComposition` with the actual `SSHConnector` and a
   `ParserRegistry` containing `NativeParserEngine`. Admission binds
   `cisco_nxos` and prepares the template and Schema offline without opening
   a Session. An explicit candidate without the Connector is unavailable,
   not unknown.

The [checkout tests](../../tests/unit/test_nxos_bundled_profile.py) exercise
the [approved synthetic corpus](../../tests/profiles/cisco/nxos/cli/system/)
and historical P0 parser oracles. They use the real Runtime and replace only
the SSH backend with a controlled test driver, with sockets and DNS
prohibited. The [installed smoke test](../../tests/packaging/smoke_installed.py)
checks explicit loading, admission and isolated processing from both the
direct wheel and a wheel rebuilt from sdist. This is separate from the 90B
transport proof. 90D activates the Profile for public `collect()`, without
changing its parsing rules, Schema or oracles. The bundled template's optional
`<doc>` header is not compiled. Catalog belongs to 110. Offline success does
not validate device compatibility or G3-SSH.
