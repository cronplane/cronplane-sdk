"""The credential of a request, from the inputs and the secrets of a step."""

from __future__ import annotations

import pytest

from cronplane_actions import (
    ActionError,
    HttpCredential,
    InputError,
    Inputs,
    JsonValue,
    SecretError,
    http_credential,
)


def inputs(**given: JsonValue) -> Inputs:
    """The inputs a step gets: no credential, but for `given`."""
    return Inputs({"auth": "none", **given})


def refused(error: type[ActionError], message: str) -> pytest.RaisesExc[ActionError]:
    """The step stops with an `error` that says `message`, all of it."""
    return pytest.raises(error, match=f"^{message}$")


def test_auth_none_adds_no_header() -> None:
    assert http_credential(inputs(), {"TOKEN": "t0k3n"}) == HttpCredential(headers={}, to_mask=())


def test_auth_bearer_sends_the_token_as_a_bearer() -> None:
    sent = http_credential(inputs(auth="bearer"), {"TOKEN": "t0k3n"})
    assert sent.headers == {"Authorization": "Bearer t0k3n"}


def test_auth_bearer_without_the_secret_token_is_refused_by_its_name() -> None:
    with refused(SecretError, "auth: bearer needs the secret TOKEN"):
        http_credential(inputs(auth="bearer"), {})


def test_auth_basic_sends_the_user_and_password_of_rfc_7617() -> None:
    secrets = {"USERNAME": "Aladdin", "PASSWORD": "open sesame"}
    sent = http_credential(inputs(auth="basic"), secrets)
    assert sent.headers == {"Authorization": "Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ=="}


def test_auth_basic_masks_its_base64_form() -> None:
    secrets = {"USERNAME": "Aladdin", "PASSWORD": "open sesame"}
    sent = http_credential(inputs(auth="basic"), secrets)
    assert sent.to_mask == ("QWxhZGRpbjpvcGVuIHNlc2FtZQ==",)


@pytest.mark.parametrize(
    ("secrets", "missing"), [({"PASSWORD": "p4ss"}, "USERNAME"), ({"USERNAME": "u"}, "PASSWORD")]
)
def test_auth_basic_without_a_secret_is_refused_by_its_name(
    secrets: dict[str, str], missing: str
) -> None:
    with refused(SecretError, f"auth: basic needs the secret {missing}"):
        http_credential(inputs(auth="basic"), secrets)


def test_a_username_with_a_colon_is_refused() -> None:
    with refused(SecretError, "secret USERNAME: a user of auth basic has no colon"):
        http_credential(inputs(auth="basic"), {"USERNAME": "a:b", "PASSWORD": "p4ss"})


def test_auth_header_sends_the_token_in_the_header_it_names() -> None:
    sent = http_credential(inputs(auth="header", auth_header="X-Api-Key"), {"TOKEN": "t0k3n"})
    assert sent.headers == {"X-Api-Key": "t0k3n"}


def test_auth_header_without_auth_header_is_refused() -> None:
    with refused(
        InputError, "auth: header needs the input auth_header, the header that carries TOKEN"
    ):
        http_credential(inputs(auth="header"), {"TOKEN": "t0k3n"})


@pytest.mark.parametrize("mode", ["none", "bearer", "basic"])
def test_auth_header_without_auth_header_mode_is_refused(mode: str) -> None:
    secrets = {"TOKEN": "t0k3n", "USERNAME": "u", "PASSWORD": "p4ss"}
    with refused(InputError, f"auth_header: used with auth: header only, not auth: {mode}"):
        http_credential(inputs(auth=mode, auth_header="X-Api-Key"), secrets)


@pytest.mark.parametrize(
    "name", ["Host", "content-type", "Proxy-Authorization", "Content-Length", "TE"]
)
def test_auth_header_does_not_name_a_header_set_elsewhere(name: str) -> None:
    with refused(InputError, f"auth_header: {name} is not a header for a credential"):
        http_credential(inputs(auth="header", auth_header=name), {"TOKEN": "t0k3n"})


@pytest.mark.parametrize("name", ["Authorization", "Cookie"])
def test_auth_header_may_name_a_header_of_credentials(name: str) -> None:
    sent = http_credential(inputs(auth="header", auth_header=name), {"TOKEN": "t0k3n"})
    assert sent.headers == {name: "t0k3n"}


def test_auth_header_without_the_secret_token_is_refused_by_its_name() -> None:
    with refused(SecretError, "auth: header needs the secret TOKEN"):
        http_credential(inputs(auth="header", auth_header="X-Api-Key"), {})


def test_auth_header_masks_nothing_more() -> None:
    sent = http_credential(inputs(auth="header", auth_header="X-Api-Key"), {"TOKEN": "t0k3n"})
    assert sent == HttpCredential(headers={"X-Api-Key": "t0k3n"}, to_mask=())


@pytest.mark.parametrize("end", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_a_line_break_at_the_end_of_a_secret_is_not_sent(end: str) -> None:
    sent = http_credential(inputs(auth="bearer"), {"TOKEN": f"t0k3n{end}"})
    assert sent.headers == {"Authorization": "Bearer t0k3n"}


@pytest.mark.parametrize("name", ["USERNAME", "PASSWORD"])
def test_a_line_break_at_the_end_of_a_basic_secret_is_not_sent(name: str) -> None:
    secrets = {"USERNAME": "Aladdin", "PASSWORD": "open sesame"}
    secrets[name] += "\r\n"
    sent = http_credential(inputs(auth="basic"), secrets)
    assert sent.headers == {"Authorization": "Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ=="}


@pytest.mark.parametrize(
    ("auth", "name"), [("bearer", "TOKEN"), ("basic", "USERNAME"), ("basic", "PASSWORD")]
)
@pytest.mark.parametrize("inside", ["\n", "\r", "\x00"], ids=["lf", "cr", "nul"])
def test_a_line_break_or_nul_inside_a_secret_is_refused_by_its_name(
    auth: str, name: str, inside: str
) -> None:
    secrets = {"TOKEN": "t0k3n", "USERNAME": "Aladdin", "PASSWORD": "open sesame"}
    secrets[name] = f"s3c{inside}r3t"
    with refused(SecretError, f"secret {name}: a line break or NUL is not allowed in it"):
        http_credential(inputs(auth=auth), secrets)


def test_a_carriage_return_alone_at_the_end_of_a_secret_is_refused() -> None:
    with refused(SecretError, "secret TOKEN: a line break or NUL is not allowed in it"):
        http_credential(inputs(auth="bearer"), {"TOKEN": "t0k3n\r"})


def test_a_secret_keeps_every_printable_character() -> None:
    printable = "".join(chr(c) for c in range(0x20, 0x7F))
    sent = http_credential(inputs(auth="bearer"), {"TOKEN": printable})
    assert sent.headers == {"Authorization": f"Bearer {printable}"}


@pytest.mark.parametrize(
    ("auth", "name"), [("bearer", "TOKEN"), ("basic", "USERNAME"), ("basic", "PASSWORD")]
)
@pytest.mark.parametrize("value", ["", "\n", "\r\n"], ids=["empty", "lf", "crlf"])
def test_an_empty_secret_is_refused_by_its_name(auth: str, name: str, value: str) -> None:
    secrets = {"TOKEN": "t0k3n", "USERNAME": "Aladdin", "PASSWORD": "open sesame"}
    secrets[name] = value
    with refused(SecretError, f"secret {name}: empty"):
        http_credential(inputs(auth=auth), secrets)
