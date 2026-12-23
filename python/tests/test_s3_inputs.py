"""The S3 client a step's inputs and secrets ask for."""

from __future__ import annotations

import pytest

from cronplane_actions import ActionError, JsonValue, S3Credentials, SecretError, s3_client

from .conftest import Step

INPUTS: dict[str, JsonValue] = {
    "bucket": "data",
    "region": "eu-west-3",
    "retries": 3,
    "timeout": 60,
}
HOST = "data.s3.eu-west-3.amazonaws.com:443"


def secrets(step: Step, **values: str) -> Step:
    for name, value in values.items():
        (step.dir / name).write_text(value)
    step.env["CRONPLANE_SECRETS"] = str(step.dir)
    return step


def a_step(step: Step) -> Step:
    step.env["CRONPLANE_NETWORK_ALLOW"] = HOST
    return secrets(step.with_inputs(INPUTS), ACCESS_KEY_ID="AKID\n", SECRET_ACCESS_KEY="s3cr3t\n")  # noqa: S106


def test_takes_the_bucket_the_keys_and_the_attempts_of_the_step(step: Step) -> None:
    client = s3_client(a_step(step).action())

    assert client.bucket.host == HOST
    assert client.credentials == S3Credentials("AKID", "s3cr3t")
    assert (client.retries.times, client.retries.longest_wait, client.http.timeout) == (3, 60, 60)


def test_takes_the_session_token_and_the_endpoint_when_given(step: Step) -> None:
    a_step(step).with_inputs({**INPUTS, "endpoint": "https://s3.example.com"})
    step.env["CRONPLANE_NETWORK_ALLOW"] = "s3.example.com:443"

    client = s3_client(secrets(step, SESSION_TOKEN="token\n").action())  # noqa: S106

    assert client.bucket.base == "https://s3.example.com/data"
    assert client.credentials.session_token == "token"  # noqa: S105


def test_without_allowed_hosts_gives_the_line_to_add(step: Step) -> None:
    del a_step(step).env["CRONPLANE_NETWORK_ALLOW"]

    with pytest.raises(ActionError, match=rf'network: {{allow: \["{HOST}"\]}}'):
        s3_client(step.action())


@pytest.mark.parametrize("missing", ["ACCESS_KEY_ID", "SECRET_ACCESS_KEY"])
def test_needs_both_keys(step: Step, missing: str) -> None:
    (a_step(step).dir / missing).unlink()

    with pytest.raises(SecretError, match=missing):
        s3_client(step.action())


def test_does_not_ignore_a_session_token_it_cannot_read(step: Step) -> None:
    (a_step(step).dir / "SESSION_TOKEN").write_bytes(b"\xff")

    with pytest.raises(SecretError, match="SESSION_TOKEN"):
        s3_client(step.action())


def test_names_the_secret_that_is_empty(step: Step) -> None:
    with pytest.raises(SecretError, match="ACCESS_KEY_ID"):
        s3_client(secrets(a_step(step), ACCESS_KEY_ID="").action())


@pytest.mark.parametrize("token", ["", "tok\nen", "tok\x00en"], ids=["empty", "line break", "NUL"])
def test_does_not_ignore_a_damaged_session_token(step: Step, token: str) -> None:
    with pytest.raises(SecretError, match=r"^secret SESSION_TOKEN:"):
        s3_client(secrets(a_step(step), SESSION_TOKEN=token).action())


def test_says_the_exact_network_line_a_step_lacks(step: Step) -> None:
    del a_step(step).env["CRONPLANE_NETWORK_ALLOW"]

    with pytest.raises(ActionError) as refused:
        s3_client(step.action())

    assert str(refused.value) == (
        "the step gives no allowed hosts; add to the step:\n"
        '  network: {allow: ["data.s3.eu-west-3.amazonaws.com:443"]}'
    )
