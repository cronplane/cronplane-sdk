"""The S3 client of a step, from the inputs and secrets the S3 actions declare."""

from __future__ import annotations

from dataclasses import replace

from ._action import Action
from ._errors import ActionError, SecretError
from ._http_auth import clean_secret
from ._http_retry import HttpRetries
from ._s3 import S3Bucket, S3Client
from ._s3_signing import S3Credentials


def s3_client(action: Action) -> S3Client:
    """Reads the inputs `bucket`, `region`, `endpoint` (optional), `retries` and `timeout`,
    and the secrets `ACCESS_KEY_ID`, `SECRET_ACCESS_KEY` and `SESSION_TOKEN` (optional)."""
    inputs = action.inputs
    endpoint = inputs.string("endpoint") if inputs.has("endpoint") else None
    bucket = S3Bucket.parse(inputs.string("bucket"), inputs.string("region"), endpoint)
    if action.network.allowed is None:
        raise ActionError(
            "the step gives no allowed hosts; add to the step:\n"
            f'  network: {{allow: ["{bucket.host}"]}}'
        )
    credentials = S3Credentials(
        _key(action, "ACCESS_KEY_ID"), _key(action, "SECRET_ACCESS_KEY"), _session_token(action)
    )
    timeout = float(inputs.integer("timeout"))
    return S3Client(
        replace(action.http, timeout=timeout),
        bucket,
        credentials,
        HttpRetries(inputs.integer("retries"), longest_wait=timeout),
    )


def _key(action: Action, name: str) -> str:
    return clean_secret(name, action.secret(name))


def _session_token(action: Action) -> str | None:
    """`None` only when the step is not given the token: a damaged one is an error."""
    try:
        value = action.secret("SESSION_TOKEN")
    except SecretError as e:
        if e.__cause__ is not None:
            # Given to the step, and not read.
            raise
        return None
    return clean_secret("SESSION_TOKEN", value)
