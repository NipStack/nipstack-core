"""Opt-in qualification with the pinned SSH libraries and a synthetic local peer."""

import builtins
import io
import json
import logging
import os
import socket
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from threading import Event, Thread
from time import monotonic

import pytest
from paramiko import (
    AUTH_FAILED,
    AUTH_PARTIALLY_SUCCESSFUL,
    AUTH_SUCCESSFUL,
    OPEN_SUCCEEDED,
    Agent,
    Channel,
    RSAKey,
    ServerInterface,
    SSHClient,
    SSHException,
    Transport,
)

from nipstack_core import (
    CollectionRequest,
    CollectionStatus,
    ConnectionTarget,
    ErrorCode,
    ErrorStage,
    FeatureSelection,
    FeatureStatus,
    RawArtifactPolicy,
    SchemaIdentity,
    SecretValue,
    SSHEndpoint,
    SSHKeyAuth,
    UsernamePasswordAuth,
    collect,
)
from nipstack_core.connectors._contracts import SessionState
from nipstack_core.connectors._failures import TransportError
from nipstack_core.connectors._timeouts import ConnectorTimeoutDefaults, SessionOptions
from nipstack_core.connectors.ssh._connector import SSHConnector
from nipstack_core.execution._feature_pipeline import PreparedFeature
from nipstack_core.profiles.actions import (
    ArtifactDefinition,
    CLIActionDefinition,
    CLIContextDefinition,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("NIPSTACK_SSH_LOOPBACK") != "1",
    reason="Enable actual-library loopback qualification with NIPSTACK_SSH_LOOPBACK=1",
)

USER = "synthetic_user"
PASSWORD = "synthetic_password_sentinel"
PASSPHRASE = "synthetic_passphrase_sentinel"
DEFAULTS = ConnectorTimeoutDefaults(connect_timeout=5, operation_timeout=4)
OPTIONS = SessionOptions(
    connect_timeout=5,
    session_operation_timeout=4,
    exceptional_cleanup_timeout=2,
    max_source_bytes=64,
)


class Peer(ServerInterface):
    def __init__(self, user_key, *, mode="accept", pty=True, version_source=b""):
        self.user_key = user_key
        self.mode = mode
        self.pty = pty
        self.version_source = version_source
        self.methods = []
        self.commands = []
        self.channels = 0
        self.shell = Event()
        self.fragment_read = Event()
        self.prompt = b"fixture#"

    def get_allowed_auths(self, username):
        if self.mode == "password alternate":
            return "keyboard-interactive,publickey"
        return "password,publickey,keyboard-interactive"

    def check_auth_password(self, username, password):
        self.methods.append("password")
        if (username, password) == (USER, PASSWORD) and self.mode in {"accept", "bad preparation"}:
            return AUTH_SUCCESSFUL
        return AUTH_FAILED

    def check_auth_publickey(self, username, key):
        self.methods.append("publickey")
        if username == USER and key.asbytes() == self.user_key.asbytes():
            if self.mode == "accept":
                return AUTH_SUCCESSFUL
            if self.mode == "partial":
                return AUTH_PARTIALLY_SUCCESSFUL
        return AUTH_FAILED

    def check_auth_interactive(self, username, submethods):
        self.methods.append("keyboard-interactive")
        return AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        assert kind == "session"
        self.channels += 1
        return OPEN_SUCCEEDED

    def check_channel_pty_request(
        self, channel, term, width, height, pixelwidth, pixelheight, modes
    ):
        return self.pty

    def check_channel_shell_request(self, channel):
        self.shell.set()
        return True

    def reply(self, channel, line: bytes) -> bool:
        command = line.rstrip(b"\r")
        self.commands.append(command)
        if command == b"exit":
            return False
        if command == b"enter context":
            self.prompt = b"fixture(config)#"
        elif command == b"leave context":
            self.prompt = b"fixture#"
        elif command == b"bad prompt":
            channel.sendall(command + b"\r\nContinue? [y/N]")
            return True
        elif command == b"split text":
            channel.sendall(command + b"\r\nsplit:\xc3")
            assert self.fragment_read.wait(2), "Native client did not read the first fragment."
            channel.sendall(b"\xa9!\r\n" + self.prompt)
            return True
        elif command == b"terminal width 511" and self.mode == "bad preparation":
            channel.sendall(b"no expected technology echo")
            return False
        body = {
            b"show multi": b"first\r\nfixture#\r\nlast",
            b"show large": b"x" * 65,
            b"show null": b"null",
            b"show version": self.version_source,
            b"fixture#": b"echo was not a prompt",
            b"bad command": b"       ^\r\n% Invalid input detected at '^' marker.",
        }.get(command)
        channel.sendall(command + b"\r\n" + (body + b"\r\n" if body else b"") + self.prompt)
        return True


@contextmanager
def serving(host_key, peer):
    with socket.socket(socket.AF_INET) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)
        errors = []
        done = Event()

        def serve():
            try:
                stream, _ = listener.accept()
                with stream, Transport(stream) as transport:
                    transport.add_server_key(host_key)
                    started = Event()
                    transport.start_server(event=started, server=peer)
                    assert started.wait(3), "SSH negotiation did not terminate."
                    channel = transport.accept(3)
                    if channel is None or not peer.shell.wait(1):
                        return
                    try:
                        channel.settimeout(5)
                        data = b""
                        while part := channel.recv(1024):
                            data += part
                            while b"\n" in data:
                                line, data = data.split(b"\n", 1)
                                if not peer.reply(channel, line):
                                    return
                    finally:
                        try:
                            channel.close()
                        except EOFError:
                            pass  # The client can close TCP while the peer sends channel close.
            except (EOFError, OSError, SSHException) as exc:
                if not done.is_set():
                    errors.append(exc)
            except BaseException as exc:
                errors.append(exc)

        thread = Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield listener.getsockname()[1]
        finally:
            done.set()
            thread.join(8)
            assert not thread.is_alive(), "Synthetic SSH peer did not stop."
            if errors:
                raise errors[0]


@pytest.fixture(scope="module")
def keys():
    return tuple(RSAKey.generate(2048) for _ in range(3))


@pytest.fixture
def observe(monkeypatch, tmp_path):
    logger = logging.getLogger("netmiko")
    filters = tuple(logger.filters)
    transports = []
    trust_reads = []
    real_connect = SSHClient.connect

    def record_transport(client, *args, **kwargs):
        strategy = kwargs["auth_strategy"]
        assert strategy is not None
        assert {
            "password",
            "pkey",
            "passphrase",
            "key_filename",
            "allow_agent",
            "look_for_keys",
        }.isdisjoint(kwargs)
        try:
            return real_connect(client, *args, **kwargs)
        finally:
            transports.append(client.get_transport())

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected user prompt or implicit trust/credential lookup.")

    def observe_open(original):
        def checked(file, *args, **kwargs):
            if not isinstance(file, int):
                path = Path(os.fsdecode(file))
                mode = args[0] if args else kwargs.get("mode", "r")
                assert ".ssh" not in path.parts
                if "r" in mode and path.name.endswith("-cert.pub"):
                    pytest.fail("Attempted automatic certificate loading.")
                if "r" in mode and path == tmp_path / "known":
                    trust_reads.append(path)
            return original(file, *args, **kwargs)

        return checked

    def guarded_connect(original):
        def guarded(sock, address):
            assert sock.family == socket.AF_INET and address[0] == "127.0.0.1"
            return original(sock, address)

        return guarded

    getaddrinfo = socket.getaddrinfo

    def guarded_getaddrinfo(host, *args, **kwargs):
        assert host == "127.0.0.1"
        return getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(SSHClient, "connect", record_transport)
    monkeypatch.setattr(SSHClient, "load_system_host_keys", forbidden)
    monkeypatch.setattr(Agent, "__init__", forbidden)
    monkeypatch.setattr(builtins, "input", forbidden)
    monkeypatch.setattr(builtins, "open", observe_open(builtins.open))
    monkeypatch.setattr(io, "open", observe_open(io.open))
    monkeypatch.setattr(socket.socket, "connect", guarded_connect(socket.socket.connect))
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    yield trust_reads
    assert tuple(logger.filters) == filters
    assert len(transports) == 1 and transports[0] is not None
    assert not transports[0].is_active() and transports[0].sock.fileno() == -1


def target(port, trust, key=None, *, verify=True, passphrase=PASSPHRASE):
    return ConnectionTarget(
        endpoint=SSHEndpoint(
            host="127.0.0.1",
            port=port,
            known_hosts_file=str(trust) if verify else None,
            verify_host_key=verify,
        ),
        authentication=(
            UsernamePasswordAuth(username=USER, password=SecretValue(PASSWORD))
            if key is None
            else SSHKeyAuth(username=USER, key_file=str(key), passphrase=SecretValue(passphrase))
        ),
    )


def known(path, port, key, *, host="127.0.0.1"):
    text = f"[{host}]:{port} {key.get_name()} {key.get_base64()}\n"
    path.write_text(text, encoding="ascii")
    return text


def open_session(connection):
    return SSHConnector(timeouts=DEFAULTS).open(
        target=connection, selector="cisco_nxos", options=OPTIONS
    )


@pytest.mark.parametrize(
    ("case", "expected", "methods", "channels"),
    [
        ("password", None, ["password"], 1),
        ("encrypted-key", None, ["publickey"], 1),
        ("changed-host", ErrorCode.CONNECTION_ERROR, [], 0),
        ("unknown-host", ErrorCode.CONNECTION_ERROR, [], 0),
        ("opt-out", None, ["password"], 1),
        ("alternate-offered", ErrorCode.AUTHENTICATION_ERROR, ["password"], 0),
        ("partial-key", ErrorCode.AUTHENTICATION_ERROR, ["publickey"], 0),
        ("refused-key", ErrorCode.AUTHENTICATION_ERROR, ["publickey"], 0),
        ("wrong-passphrase", ErrorCode.AUTHENTICATION_ERROR, [], 0),
        ("missing-key", ErrorCode.AUTHENTICATION_ERROR, [], 0),
        ("pty-refused", ErrorCode.CONNECTION_ERROR, ["password"], 1),
        ("prepare-failed", ErrorCode.CONNECTION_TIMEOUT, ["password"], 1),
    ],
)
def test_real_trust_authentication_and_resource_ownership(
    keys, observe, tmp_path, capsys, caplog, case, expected, methods, channels
):
    assert (version("netmiko"), version("paramiko")) == ("4.8.0", "5.1.0")
    host_key, other_key, user_key = keys
    key = tmp_path / "private"
    user_key.write_private_key_file(str(key), password=PASSPHRASE)
    key.with_name("private-cert.pub").write_text("not a certificate", encoding="ascii")
    trust = tmp_path / "known"
    peer = Peer(
        user_key,
        mode={
            "alternate-offered": "password alternate",
            "refused-key": "reject",
            "partial-key": "partial",
            "prepare-failed": "bad preparation",
        }.get(case, "accept"),
        pty=case != "pty-refused",
    )
    with serving(host_key, peer) as port:
        content = known(
            trust,
            port,
            other_key if case == "changed-host" else host_key,
            host="127.0.0.2" if case == "unknown-host" else "127.0.0.1",
        )
        connection = target(
            port,
            trust,
            (
                key.with_name("missing")
                if case == "missing-key"
                else key
                if case in {"encrypted-key", "partial-key", "refused-key", "wrong-passphrase"}
                else None
            ),
            verify=case != "opt-out",
            passphrase="wrong_synthetic_passphrase" if case == "wrong-passphrase" else PASSPHRASE,
        )
        if expected is None:
            session = open_session(connection)
            try:
                assert session.state is SessionState.OPEN
                session.setup(())
                assert session.execute(action("show null"), timeout=2).source == "null"
            finally:
                session.close()
            session.close()
        else:
            with pytest.raises(TransportError) as rejected:
                open_session(connection)
            failure = rejected.value
            assert failure.code is expected and failure.stage is ErrorStage.CONNECTION
            assert failure.__context__ is None and failure.__cause__ is None
            assert str(tmp_path) not in str(failure)
        assert len(observe) == (0 if case == "opt-out" else 1)
        assert trust.read_text(encoding="ascii") == content
    assert (peer.methods, peer.channels) == (methods, channels)
    exchanges = [command for command in peer.commands if command]
    if expected is None:
        assert exchanges == [b"terminal width 511", b"terminal length 0", b"show null", b"exit"]
    elif case == "prepare-failed":
        assert exchanges == [b"terminal width 511"] and peer.commands[-1] == b"terminal width 511"
    else:
        assert peer.commands == []
    assert capsys.readouterr() == ("", "")
    assert PASSWORD not in caplog.text and PASSPHRASE not in caplog.text


def action(command, *, context=None):
    return CLIActionDefinition(
        action_id="observation",
        command=command,
        artifact=ArtifactDefinition(kind="test"),
        context=context,
    )


def test_native_cli_framing_context_bounds_and_uncertain_close(
    keys, observe, tmp_path, monkeypatch, record_property
):
    host_key, _, user_key = keys
    peer = Peer(user_key)
    trust = tmp_path / "known"
    native_recv = Channel.recv

    def observe_fragment(channel, nbytes):
        data = native_recv(channel, nbytes)
        if data.endswith(b"\xc3"):
            peer.fragment_read.set()
        return data

    monkeypatch.setattr(Channel, "recv", observe_fragment)
    with serving(host_key, peer) as port:
        known(trust, port, host_key)
        session = open_session(target(port, trust))
        try:
            session.setup(("set setup",))
            context = CLIContextDefinition(enter=("enter context",), exit=("leave context",))
            assert session.execute(action("show multi", context=context), timeout=3).source == (
                "first\nfixture#\nlast"
            )
            assert session.execute(action("show empty"), timeout=2).source == ""
            assert session.execute(action("fixture#"), timeout=2).source == "echo was not a prompt"
            assert session.execute(action("split text"), timeout=2).source == "split:!"
            with pytest.raises(TransportError) as diagnostic:
                session.execute(action("bad command", context=context), timeout=2)
            assert diagnostic.value.code is ErrorCode.COMMAND_ERROR
            assert session.state is SessionState.READY
            with pytest.raises(TransportError) as oversize:
                session.execute(action("show large"), timeout=2)
            assert oversize.value.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED
            assert session.state is SessionState.READY
            started = monotonic()
            with pytest.raises(TransportError) as timeout:
                session.execute(action("bad prompt", context=context), timeout=0.5)
            elapsed = monotonic() - started
            record_property("interactive_prompt_elapsed_seconds", elapsed)
            assert elapsed >= 0.5 and timeout.value.code is ErrorCode.OPERATION_TIMEOUT
            assert session.state is SessionState.TAINTED
        finally:
            session.close()
        assert session.state is SessionState.CLOSED
    assert peer.commands[-1] == b"bad prompt"
    assert [command for command in peer.commands if command] == [
        b"terminal width 511",
        b"terminal length 0",
        b"set setup",
        b"enter context",
        b"show multi",
        b"leave context",
        b"show empty",
        b"fixture#",
        b"split text",
        b"enter context",
        b"bad command",
        b"leave context",
        b"show large",
        b"enter context",
        b"bad prompt",
    ]


@pytest.mark.parametrize(
    ("case", "fixture", "matches"),
    [
        ("S02", "s02-n7k.txt", True),
        ("S04", "s04-aci.txt", False),
    ],
)
def test_public_collect_with_real_nxos_framing(
    keys, observe, tmp_path, monkeypatch, capsys, caplog, case, fixture, matches
):
    assert (version("netmiko"), version("paramiko")) == ("4.8.0", "5.1.0")
    corpus = Path(__file__).with_name("profiles") / "cisco/nxos/cli/system"
    source = (corpus / fixture).read_bytes().removesuffix(b"\n")
    host_key, _, user_key = keys
    peer = Peer(user_key, version_source=source.replace(b"\n", b"\r\n"))
    trust = tmp_path / "known"
    events = []
    processed = []
    feature_id = "check.platform.system"
    action_id = "show_version"
    process = PreparedFeature.process

    class Control:
        def should_cancel(self):
            return False

        def on_event(self, event):
            events.append(event)

    def process_after_close(prepared, artifacts):
        assert [event.kind.value for event in events[-2:]] == ["SESSION_CLOSED", "FEATURE_STARTED"]
        assert tuple(artifacts) == (action_id,)
        processed.append(prepared.feature_id)
        return process(prepared, artifacts)

    monkeypatch.setattr(PreparedFeature, "process", process_after_close)
    with serving(host_key, peer) as port:
        known(trust, port, host_key)
        result = collect(
            CollectionRequest(
                profile_id="cisco.nxos.cli",
                target=target(port, trust),
                selection=FeatureSelection.features(feature_id),
                raw_artifact_policy=RawArtifactPolicy.NONE
                if matches
                else RawArtifactPolicy.PROFILE_DEFAULT,
                execution_control=Control(),
            )
        )
        assert observe == [trust]
    assert (peer.methods, peer.channels) == (["password"], 1)
    assert [cmd for cmd in peer.commands if cmd] == [
        b"terminal width 511",
        b"terminal length 0",
        b"show version",
        b"exit",
    ]
    assert not result.diagnostics and result.profile.version == "1.0.0"
    assert tuple(result.features) == (feature_id,) and tuple(result.artifacts) == (action_id,)
    feature, artifact = result.features[feature_id], result.artifacts[action_id]
    assert (artifact.artifact_id, artifact.action_id, artifact.content) == (
        action_id,
        action_id,
        None,
    )
    assert feature.source_artifact_refs == (action_id,)
    assert feature.schema_identity == SchemaIdentity(
        digest="sha256:149e656799d46e53af0530440c0d64b3a4cdae37c13eb132e18e45c0cf3c051b"
    )
    assert [event.kind.value for event in events] == [
        "COLLECTION_STARTED",
        "PLAN_READY",
        "SESSION_OPENED",
        "ACTION_STARTED",
        "ACTION_FINISHED",
        "FINGERPRINT_FINISHED",
        "SESSION_CLOSED",
        *(["FEATURE_STARTED"] if matches else []),
        "FEATURE_FINISHED",
        "COLLECTION_FINISHED",
    ]
    assert [event.action_id for event in events[3:6]] == [action_id] * 3
    if matches:
        assert processed == [feature_id] and all(e.error_code is None for e in events)
        assert result.status is CollectionStatus.SUCCESS and result.error is None
        assert feature.status is FeatureStatus.SUCCESS and feature.error is None
        assert (
            feature.data == json.loads((corpus / "expected.json").read_text(encoding="ascii"))[case]
        )
    else:
        assert not processed and result.status is CollectionStatus.FAILED
        assert result.error is not None and feature.error == result.error
        assert (result.error.code, result.error.stage) == (
            ErrorCode.FINGERPRINT_MISMATCH,
            ErrorStage.FINGERPRINT,
        )
        assert feature.status is FeatureStatus.SKIPPED and feature.data is None
        assert events[5].error_code is ErrorCode.FINGERPRINT_MISMATCH
    assert capsys.readouterr() == ("", "")
    assert PASSWORD not in caplog.text and source.decode("ascii") not in caplog.text
