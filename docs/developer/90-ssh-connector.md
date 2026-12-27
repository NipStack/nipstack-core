# Internal SSH connector (90B)

[`SSHConnector`](../../src/nipstack_core/connectors/ssh/_connector.py) is an
internal implementation of the [transport contracts](70-transport-contracts.md).
It can be injected into the existing Runtime with an admitted test Profile.
It remains private and is also used by the
[90D production composition](90-production-ssh.md). The adapter alone is not
a real-device qualification. The only driver selector is `cisco_nxos`, with no
default, alternate driver or automatic discovery. The connector uses Netmiko
4.8.0 and Paramiko 5.1.0. Both are direct pinned dependencies; the lock records
the full graph. Netmiko requires TextFSM and `ntc-templates` transitively.
TextFSM, TTP and Genie parsing are disabled on every declared CLI call. Feature
processing still uses the Parser Registry and Schema after acquisition.

## Trust and authentication

- Strict mode requires a dedicated, consumer-managed `known_hosts_file`. Core
  preflights an accessible regular file with at least one loaded key, then uses
  Paramiko's native loading and RejectPolicy. Provide a match for the exact
  requested host at port 22 or `[host]:port` otherwise, including bracketed
  IPv6. The tests exercise a nondefault port on IPv4, not IPv6 or DNS aliases.
  No fallback to system or home known hosts, SSH config, proxy or jump host.
- This is not an OpenSSH policy interpreter. Use the qualified native public
  key format. Entries the loader ignores cannot authorize an unmatched key.
  Core does not validate every line or implement CA/revocation policy.
  Consumers own the file's contents, provenance and permissions. Missing,
  unreadable, nonregular or unusable trust fails before connecting where
  detectable. Unknown and changed host keys fail before authentication.
- `verify_host_key=False` is an explicit opt-out, with no trust file read or
  write or reused trust. Acquisition emits `INSECURE_TRANSPORT` once when
  opening such a target. Opt-out is not evidence of secure verification.
- After verification, password uses exactly the designated credentials with
  keyboard-interactive fallback off. Key auth loads only the designated RSA
  private key file, with the supplied passphrase if needed. Encrypted
  Paramiko-written RSA PEM is covered by the qualification. No automatic
  certificate, personal key or agent lookup, interactive prompt, second method
  or privilege escalation. Partial authentication cannot open a channel.
  Other key types/formats and interactive MFA are not qualified. Protect
  private key files and passphrases; Core does not enforce a Unix mode or
  guarantee zeroization.

[`_netmiko.py`](../../src/nipstack_core/connectors/ssh/_netmiko.py) keeps the
native NX-OS driver with `auto_connect=False`. It injects a preloaded SSH client
and Paramiko auth strategy via `_get_ssh_client_instance()` and
`_connect_params_dict()`, without legacy credential kwargs. The auth strategy
is discarded when opening returns or fails. These extension points, native
prompt and timeout behavior, and filter/cleanup ownership must be requalified
on a library upgrade. Core enables no session log or debug output. Expected
failures use predefined codes and do not attach raw exceptions; arbitrary
consumer-enabled third-party debug logs or tracebacks are outside that
guarantee.

## Ordered CLI and ownership

Native preparation handles the initial return, terminal width, paging and
prompt discovery, without implicit `enable()`. Those are not Actions and
produce no Artifacts. The Connector owns all applicable partial-open cleanup;
once OPEN is returned, acquisition owns the Session. Setup is run once,
including empty setup (no extra I/O). Nonempty setup uses declared order and
must finish at the baseline prompt.

`send_command()` is used once for each declared enter, main or exit step.
The qualified baseline is a simple hostname followed by `#` or `>`; during
declared context and setup, one parenthesized mode is accepted with the same
hostname and terminator. A command's lone echo cannot match the prompt; the
expected prompt is a later line at the end of the current buffer. This does
not distinguish arbitrary prompt-like data arriving at a read boundary from
a real prompt. Interactive replies, changed hostname/terminator and other
prompt grammars are not supported. No timing fallback or recovery command.

The driver checks the baseline after a declared context. A narrow, full-body
match for `% Incomplete command` or `% Invalid input detected at '^' marker.`
(with an optional caret line) is an expected command error, not a general
NX-OS CLI error detector. On a framed diagnostic in a context, inspect the
prompt before attempting a declared exceptional exit: it must still be
synchronized, not already at baseline, and no exit may have been attempted.
The exit, when necessary and eligible, runs once. Restoring a prompt does not
roll back device effects. An uncertain channel, failed exit or unconfirmed
baseline taints the Session and stops subsequent acquisition. An isolated
failure with confirmed baseline may leave the Session READY.

On normal synchronized close, native Netmiko may probe mode and perform the
driver's technical `end`/`exit` cleanup. On partial open or TAINTED close, the
adapter suppresses that CLI preamble without replacing native channel/client
release and filter removal. Declared exit is never replayed. CLOSED consumes
the local close attempt; it does not promise logout. Only observed failures
and logical expiry are reported. Native cleanup can mask some errors. No
retries, reconnects, pooling or library fallback.

## Timeouts and source acceptance

- Composition supplies explicit finite defaults. The
  [90D production policy](90-production-ssh.md#timeouts-and-limits) uses 10 s
  connect, 30 s operation, ceilings of 30/120 s, 3 s exceptional cleanup and
  8 MiB accepted source. These are not defaults on public value constructors.
- Opening, setup and each Action have a monotonic logical budget. An Action
  shares its budget between enter, main and normal exit. Pass the remaining
  duration to `send_command()` and check expiry again after native operations;
  equality is expired. Late successful text is not an Artifact. No
  `read_timeout_override` is used. Exceptional cleanup and final close use
  their own finite logical windows.
- Opening supplies the remaining time to native TCP, banner, authentication
  and channel-open options; authentication recalculates its remaining time.
  These are phase limits, not a combined interruptible timer. The options do
  not cover every part of DNS, file access, multiple TCP address attempts,
  PTY/shell waits, native prompt discovery/preparation, the separate command
  echo read or cleanup waits. The channel's blocking timeout is fixed when it
  is opened. Native calls may overrun or fail to return; cancellation is
  cooperative between operations. There is no hard time bound.
- The source is Netmiko's **final string**: native framing strips command
  echo and prompt, and native processing can normalize newlines and ANSI.
  Netmiko can drop invalid bytes and even valid non-ASCII characters split
  across reads, anywhere in the response. This loss cannot reliably be
  detected by Core. The adapter returns text unchanged through `AcquiredText`
  (including empty and `null`), checking Unicode validity and UTF-8 size after
  reception. Oversize is rejected, not truncated, never parsed and never
  retained as an Artifact. This is not a limit on bytes read or buffered RAM.
  HTTP behavior is unchanged.

Use trusted managed targets and controlled observation commands with measured
representative output. Consumers needing hard time or memory limits need
external process isolation.

## Qualification layers

Deterministic transport and internal Runtime tests run in ordinary offline
pytest. Use the actual pinned libraries with a synthetic IPv4-only peer via:

```sh
NIPSTACK_SSH_LOOPBACK=1 uv run --no-sync pytest -q tests/test_ssh_loopback.py
```

The opt-in loopback tests generate temporary keys and confirm observed auth
methods, commands and closure; they do not validate actual NX-OS firmware.
The existing Python/RE2 matrix and wheel/sdist checks still apply. Real SSH
device testing and G3-SSH require separate scoped authorization.
