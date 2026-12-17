"""The credential of an HTTP request, from the inputs and the secrets of a step.

An action that uses it declares the inputs `auth` and `auth_header`, and the
secrets `TOKEN`, `USERNAME` and `PASSWORD`, all optional.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from ._action import Inputs
from ._errors import InputError, SecretError
from ._http_inputs import SET_ELSEWHERE

#: The headers of the table that carry a credential, which auth: header may send.
_CREDENTIAL_HEADERS = frozenset({"authorization", "cookie"})


class HttpAuth(StrEnum):
    """The values of the input `auth`."""

    NONE = "none"
    BEARER = "bearer"
    BASIC = "basic"
    HEADER = "header"

    @classmethod
    def parse(cls, value: str) -> HttpAuth:
        try:
            return cls(value)
        except ValueError:
            known = ", ".join(mode.value for mode in cls)
            raise InputError(f"auth: {value}: one of {known}") from None


@dataclass(frozen=True)
class HttpCredential:
    """The headers that carry the credential, and the values to mask in the log."""

    headers: Mapping[str, str] = field(repr=False)
    to_mask: tuple[str, ...] = field(repr=False)


def http_credential(inputs: Inputs, secrets: Mapping[str, str]) -> HttpCredential:
    """The credential `auth` asks for; `secrets` holds the secrets given to the step.

    Pass the names of its headers as the `credentials` of the request, and mask its values."""
    mode = HttpAuth.parse(inputs.string("auth"))
    if mode != HttpAuth.HEADER and inputs.has("auth_header"):
        raise InputError(f"auth_header: used with auth: header only, not auth: {mode}")
    if mode == HttpAuth.BEARER:
        token = _secret(mode, secrets, "TOKEN")
        return HttpCredential(headers={"Authorization": f"Bearer {token}"}, to_mask=())
    if mode == HttpAuth.BASIC:
        user = _secret(mode, secrets, "USERNAME")
        if ":" in user:
            # RFC 7617: the first colon ends the user.
            raise SecretError("secret USERNAME: a user of auth basic has no colon")
        password = _secret(mode, secrets, "PASSWORD")
        # RFC 7617: base64 of user:password in UTF-8.
        pair = base64.b64encode(f"{user}:{password}".encode()).decode()
        # Cronplane masks the secrets, not their base64 form.
        return HttpCredential(headers={"Authorization": f"Basic {pair}"}, to_mask=(pair,))
    if mode == HttpAuth.HEADER:
        if not inputs.has("auth_header"):
            raise InputError(
                "auth: header needs the input auth_header, the header that carries TOKEN"
            )
        name = inputs.string("auth_header")
        if name.lower() in SET_ELSEWHERE and name.lower() not in _CREDENTIAL_HEADERS:
            raise InputError(f"auth_header: {name} is not a header for a credential")
        return HttpCredential(headers={name: _secret(mode, secrets, "TOKEN")}, to_mask=())
    return HttpCredential(headers={}, to_mask=())


def _secret(mode: HttpAuth, secrets: Mapping[str, str], name: str) -> str:
    value = secrets.get(name)
    if value is None:
        raise SecretError(f"auth: {mode} needs the secret {name}")
    return clean_secret(name, value)


def clean_secret(name: str, value: str) -> str:
    """The secret `name` without the line break that ends a file written by echo."""
    if value.endswith("\n"):
        value = value.removesuffix("\n").removesuffix("\r")
    # A line break or NUL inside is a damaged file; a header with it shows the value in an error.
    if any(c in value for c in "\r\n\x00"):
        raise SecretError(f"secret {name}: a line break or NUL is not allowed in it")
    if not value:
        raise SecretError(f"secret {name}: empty")
    return value
