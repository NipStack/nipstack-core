"""The version-qualified Netmiko/Paramiko boundary for SSH."""

from collections.abc import Callable
from pathlib import Path
from stat import S_ISREG

from netmiko.cisco.cisco_nxos import CiscoNxosSSH
from paramiko import AuthenticationException, RSAKey, SSHClient, SSHException, Transport
from paramiko.hostkeys import InvalidHostKey

from nipstack_core.contracts.authentication import SSHKeyAuth, UsernamePasswordAuth
from nipstack_core.contracts.connection_target import SSHEndpoint
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage

from .._failures import TransportError, raise_after_cleanup

SSHAuthentication = UsernamePasswordAuth | SSHKeyAuth


def _trusted_client(endpoint: SSHEndpoint) -> SSHClient:
    client = SSHClient()
    if not endpoint.verify_host_key:
        return client
    reference = endpoint.known_hosts_file
    if reference is not None:
        path = Path(reference)
        try:
            if S_ISREG(path.stat().st_mode):
                client.load_host_keys(reference)
                if len(client.get_host_keys()):
                    return client
        except (OSError, InvalidHostKey, SSHException, ValueError):
            pass  # A fixed, path-free error is raised outside the handler.
    raise TransportError(ErrorCode.TARGET_INVALID, ErrorStage.CONNECTION)


def _private_key(auth: SSHKeyAuth) -> RSAKey:
    try:
        if S_ISREG(Path(auth.key_file).stat().st_mode):
            with Path(auth.key_file).open(encoding="ascii") as handle:
                return RSAKey.from_private_key(
                    handle, password=auth.passphrase.reveal() if auth.passphrase else None
                )
    except (OSError, SSHException, ValueError):
        pass  # Never expose the file name, text or passphrase.
    raise AuthenticationException("The designated SSH key could not be loaded.")


class _ExplicitAuth:
    """Paramiko 5.1 calls authenticate after host-key verification."""

    def __init__(self, auth: SSHAuthentication, remaining: Callable[[], float]) -> None:
        self._auth = auth
        self._remaining = remaining

    def authenticate(self, transport: Transport) -> None:
        auth = self._auth
        transport.auth_timeout = self._remaining()
        if isinstance(auth, UsernamePasswordAuth):
            transport.auth_password(auth.username, auth.password.reveal(), fallback=False)
        else:
            key = _private_key(auth)
            transport.auth_timeout = self._remaining()
            transport.auth_publickey(auth.username, key)
        if not transport.is_authenticated():
            raise AuthenticationException("SSH authentication was incomplete.")
        self._remaining()


class NetmikoNXOS(CiscoNxosSSH):
    """Keep the native driver; adapt only trust/auth injection and closure."""

    def __init__(
        self,
        *,
        device_type: str,
        endpoint: SSHEndpoint,
        authentication: SSHAuthentication,
        remaining: Callable[[], float],
        blocking_timeout: float,
    ) -> None:
        self._client: SSHClient | None = _trusted_client(endpoint)
        remaining()
        self._auth: _ExplicitAuth | None = _ExplicitAuth(authentication, remaining)
        self._allow_cli_close = False
        self._cli_close_failure: BaseException | None = None
        self.remote_conn_pre = None
        try:
            super().__init__(
                device_type=device_type,
                host=endpoint.host,
                port=endpoint.port,
                username=authentication.username,
                auto_connect=False,
                ssh_strict=endpoint.verify_host_key,
                system_host_keys=False,
                alt_host_keys=False,  # Only the explicitly preloaded client is used.
                ssh_config_file=None,
                allow_agent=False,
                use_keys=False,
                blocking_timeout=blocking_timeout,
                session_log=None,
            )
        except BaseException as caught:
            failure = caught
        else:
            return
        if hasattr(self, "_secrets_filter"):
            raise_after_cleanup(failure, lambda: self.finish(synchronized=False))
        raise failure

    def _get_ssh_client_instance(self) -> SSHClient:
        client, self._client = self._client, None
        if client is None:
            raise RuntimeError("The SSH client was already taken.")
        return client

    def _connect_params_dict(self) -> dict[str, object]:
        params: dict[str, object] = super()._connect_params_dict()
        for name in (
            "password",
            "pkey",
            "passphrase",
            "key_filename",
            "allow_agent",
            "look_for_keys",
        ):
            del params[name]
        if self._auth is None:
            raise RuntimeError("SSH authentication was already consumed.")
        params["auth_strategy"] = self._auth
        params["channel_timeout"] = self.conn_timeout
        return params

    def connect(self, timeout: float) -> None:
        self.conn_timeout = self.banner_timeout = self.auth_timeout = timeout
        try:
            self.establish_connection()
        finally:
            self._auth = None

    def prepare(self) -> None:
        self.write_channel(self.RETURN)
        self.session_preparation()

    def cleanup(self, command: str = "exit") -> None:
        if self._allow_cli_close:
            try:
                super().cleanup(command)
            except BaseException as caught:
                # Run native channel/client release and filter removal even on a signal.
                self._cli_close_failure = caught

    def finish(self, *, synchronized: bool) -> None:
        self._allow_cli_close = synchronized
        self._auth = None
        self._client = None
        try:
            self.disconnect()
            if self._cli_close_failure is not None:
                raise self._cli_close_failure
        finally:
            self._cli_close_failure = None
