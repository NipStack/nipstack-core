# Getting Started

Use NipStack Core to read the active software version of one authorized
standalone Cisco Nexus NX-OS target. The bundled `cisco.nxos.cli` 1.0.0
Profile provides the `check.platform.system` Feature. This guide uses the
public Python API and an installed wheel; it does not need a source checkout.

## 1. Install the wheel

Use a fresh directory on Linux with `uv` and Python 3.12. Put a compatible
`nipstack-core` wheel there and verify its SHA-256 against the value supplied
by a trusted source. Replace both placeholders below before running.

```sh
WHEEL='./<wheel-filename>.whl'
EXPECTED_SHA256='<trusted SHA-256>'

printf '%s  %s\n' "$EXPECTED_SHA256" "$WHEEL" | sha256sum --check - &&
  uv venv --python 3.12 .venv &&
  uv pip install --python .venv/bin/python "$WHEEL"
```

If the checksum or installation fails, stop. Check the installation without
contacting a device:

```sh
.venv/bin/python -I -c 'from importlib.metadata import version; from nipstack_core import collect; assert callable(collect); print(version("nipstack-core"))'
```

## 2. Verify the SSH host key

Confirm the authorized host, port and read-only account. The account needs
permission for `show version` and the driver's
[nonpersistent terminal preparation and cleanup](developer/90-ssh-connector.md#ordered-cli-and-ownership).

Obtain the SSH **host public key** and verify its fingerprint through an
independent trusted source, such as the management console or an administrator's
inventory. Put the verified public key in a `known_hosts` file you manage and
protect from unauthorized writes. Use the exact host string you will pass to
Python: `host` at port 22, or `[host]:port` at another port. To check the stored
fingerprint locally, run `ssh-keygen -E sha256 -lf /absolute/path/to/known_hosts`
and compare it with the trusted value. Do not accept a first-contact key
without verifying it.

Pass the file's absolute path explicitly. One file can contain verified entries
for multiple targets; NipStack Core does not implicitly load the system or
user's trust store. Do not disable host-key verification to work around a
missing or changed key: username and password authenticate you to the server,
not the server to you.

## 3. Collect one observation

Save this as `collect_version.py` beside the virtual environment. It uses
port 22 and the default timeouts and raw policy. For an authorized nondefault
port, set `port` explicitly on `SSHEndpoint` and use the matching
`[host]:port` trust entry.

```python
from getpass import GetPassWarning, getpass
from warnings import simplefilter

import nipstack_core as core

simplefilter("error", GetPassWarning)

feature_id = "check.platform.system"
result = core.collect(
    core.CollectionRequest(
        profile_id="cisco.nxos.cli",
        target=core.ConnectionTarget(
            endpoint=core.SSHEndpoint(
                host=input("NX-OS host: "),
                known_hosts_file=input("Absolute known_hosts path: "),
                verify_host_key=True,
            ),
            authentication=core.UsernamePasswordAuth(
                username=getpass("Username: "),
                password=core.SecretValue(getpass("Password: ")),
            ),
        ),
        selection=core.FeatureSelection.features(feature_id),
    )
)

feature = result.features.get(feature_id)
print("Collection:", result.status.value)
for error in (result.error, feature.error if feature is not None else None):
    if error is not None:
        print(f"Error: {error.code.value} / {error.stage.value}")
for diagnostic in result.diagnostics:
    print(f"Diagnostic: {diagnostic.code.value} / {diagnostic.stage.value}")

if result.status is not core.CollectionStatus.SUCCESS or feature is None:
    raise SystemExit(1)
print("Observation:", feature.data)
```

In an interactive terminal, run the script once within the approved scope:

```sh
.venv/bin/python -I ./collect_version.py
```

A clean run prints `Collection: SUCCESS`, no error or diagnostic, and an
observation such as `{'version': '10.4(2b)'}` (synthetic example). To validate
the observation, compare the token exactly with the active system version
known independently, for example from `show version` on the management
console. Use the system or NX-OS version, not the BIOS, kickstart, or a
trailing release annotation.

The result retains one `show_version` Artifact for provenance, with
`content=None`; the CLI output is not exposed. The fingerprint and Feature
share that acquisition. `result.to_dict()` is available for local inspection,
but the full result includes the target and may contain sensitive observations.
Report only the relevant status, error code and stage when seeking help.
Stop on failure rather than repeating the call or weakening trust.

## 4. Change one option at a time

Start from the example above for each change. These options were exercised on
one authorized virtual NX-OS instance; see the
[qualification scope](developer/90-production-ssh.md#qualification).

| To change | Set |
| --- | --- |
| Operation timeout | `operation_timeout=45.0` on `ConnectionTarget` (default: 30 s) |
| Connection timeout | `connect_timeout=15.0` on `ConnectionTarget` (default: 10 s) |
| Raw policy | `raw_artifact_policy=core.RawArtifactPolicy.PROFILE_DEFAULT` on `CollectionRequest`; this Profile still masks the content |
| Selection by mode | `core.FeatureSelection.modes("check")`; the current Profile selects the same Feature |
| Selection of all Features | `core.FeatureSelection.all()`; the current Profile contains only `check.platform.system` |
| Authentication | `core.SSHKeyAuth(username=..., key_file=..., passphrase=...)` instead of `UsernamePasswordAuth` |

For RSA authentication, keep the verified host trust in place. The matching
client public key must already be authorized for the account. Give
`SSHKeyAuth` the absolute path to the **private** RSA key on your machine,
not to the `.pub` file. If the private key is encrypted, pass its passphrase
as a `SecretValue`; otherwise omit `passphrase`. Do not transmit the private
key or store the passphrase in source. There is no fallback to password.
