"""Private Cisco APIC AAA requests and response acceptance."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from math import isfinite
from typing import Never

from nipstack_core.contracts.authentication import UsernamePasswordAuth
from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.operational_errors import ErrorCode, ErrorStage
from nipstack_core.profiles.actions import HTTPRequestDefinition

from .._failures import TransportError

AAA_MAX_BYTES = 256 * 1024
_MAX_DEPTH = 48
_MAX_TOKEN = 4096
_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+={0,2}")


@dataclass(frozen=True, slots=True)
class ApicAuth:
    username: str = field(repr=False)
    token: str = field(repr=False)

    def cookie(self) -> bytes:
        return b"APIC-cookie=" + self.token.encode("ascii")


def login_request(credential: UsernamePasswordAuth) -> HTTPRequestDefinition:
    try:
        return _aaa_request(
            "/api/aaaLogin.json",
            {"name": credential.username, "pwd": credential.password.reveal()},
        )
    except NipStackCoreUsageError:
        # The fixed request is valid; only the credential can violate the JSON string rules.
        pass
    raise TransportError(ErrorCode.TARGET_INVALID, ErrorStage.CONNECTION)


def logout_request(auth: ApicAuth) -> HTTPRequestDefinition:
    return _aaa_request("/api/aaaLogout.json", {"name": auth.username})


def _aaa_request(path: str, attributes: dict[str, str]) -> HTTPRequestDefinition:
    return HTTPRequestDefinition(
        method="POST",
        path=path,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        body={"aaaUser": {"attributes": attributes}},
    )


def _invalid_aaa() -> TransportError:
    return TransportError(ErrorCode.API_ERROR, ErrorStage.ACTION)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _invalid_aaa()
    return result


def _reject_constant(_: str) -> Never:
    raise _invalid_aaa()


def _finite_float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise _invalid_aaa()
    return number


def _imdata(text: str) -> list[object]:
    try:
        decoded: object = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except (ValueError, RecursionError):
        pass
    else:
        if isinstance(decoded, dict) and "error" not in decoded:
            imdata: object = decoded.get("imdata")
            if isinstance(imdata, list):
                _check_containers(decoded)
                return imdata
    raise _invalid_aaa()


def _check_containers(root: object) -> None:
    pending: list[tuple[object, int]] = [(root, 1)]
    children: Iterable[object]
    while pending:
        value, depth = pending.pop()
        if depth > _MAX_DEPTH:
            raise _invalid_aaa()
        if isinstance(value, dict):
            if isinstance(value.get("error"), dict):
                raise _invalid_aaa()
            children = value.values()
        elif isinstance(value, list):
            children = value
        else:
            continue
        pending.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))


def accept_login(text: str, username: str) -> ApicAuth:
    entries = _imdata(text)
    if len(entries) == 1 and isinstance(entry := entries[0], dict) and entry.keys() == {"aaaLogin"}:
        login: object = entry["aaaLogin"]
        if isinstance(login, dict):
            attributes: object = login.get("attributes")
            if isinstance(attributes, dict):
                token: object = attributes.get("token")
                if (
                    isinstance(token, str)
                    and 1 <= len(token) <= _MAX_TOKEN
                    and _TOKEN.fullmatch(token) is not None
                ):
                    return ApicAuth(username, token)
    raise _invalid_aaa()


def accept_logout(text: str) -> None:
    if _imdata(text):
        raise _invalid_aaa()
