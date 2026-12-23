"""The AWS Signature Version 4 of an S3 request."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest

from cronplane_actions import S3Credentials
from cronplane_actions._s3_signing import signed_headers

# The example keys of the AWS documentation. The signatures come from botocore 1.45.7
# (`S3SigV4Auth`), an implementation other than this one.
KEYS = S3Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
BUCKET = "https://examplebucket.s3.eu-west-3.amazonaws.com"
EMPTY = hashlib.sha256(b"").hexdigest()
PLAIN = "host;x-amz-content-sha256;x-amz-date"


def authorization(signed: str, signature: str) -> str:
    return (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20260102/eu-west-3/s3/aws4_request, "
        f"SignedHeaders={signed}, Signature={signature}"
    )


@pytest.mark.parametrize(
    ("method", "url", "signature"),
    [
        (
            "GET",
            f"{BUCKET}/test.txt",
            "73b3b21c58979e5a50ac1179722695243915a1ab42d7989662d73dd67edeb7da",
        ),
        (
            "GET",
            f"{BUCKET}/?prefix=a%2F&list-type=2",
            "8da394eab494154dcb2790c6e64cb55e2438f72a4743205c13175c43623ba037",
        ),
        (
            "POST",
            f"{BUCKET}/k?uploads",
            "17df806cfc6910adf17e5d2f222e94ef1b88406129e49d6b6e0a77f9cd6c6230",
        ),
        (
            "GET",
            "http://127.0.0.1:9000/b/test.txt",
            "a6eda55124a918e0750e353fbebc9babed24d949603920def6af8f9a32283f05",
        ),
        (
            "GET",
            "http://[::1]:9000/b/test.txt",
            "ea61874dd1ede400fb15bc7e17b6b153631c58853a9b70d01ad79902fb94891c",
        ),
        (
            "GET",
            "https://examplebucket.s3.eu-west-3.amazonaws.com:443/test.txt",
            "73b3b21c58979e5a50ac1179722695243915a1ab42d7989662d73dd67edeb7da",
        ),
        (
            "GET",
            "http://minio:80/data/k",
            "aeb36e26dc3468da4e494082db75dfc119c9fc64db02afdcabc503337c3194a3",
        ),
    ],
    ids=[
        "an object",
        "sorted parameters",
        "a parameter without value",
        "a port in the host",
        "an IPv6 address",
        "the default port written",
        "the default port of http written",
    ],
)
def test_signs_a_request_without_body(method: str, url: str, signature: str) -> None:
    headers = signed_headers(method, url, {}, EMPTY, KEYS, "eu-west-3", AT)

    assert headers == {
        "x-amz-content-sha256": EMPTY,
        "x-amz-date": "20260102T030405Z",
        "authorization": authorization(PLAIN, signature),
    }


def test_signs_the_digest_of_the_body_and_the_headers_given() -> None:
    digest = hashlib.sha256(b"hello").hexdigest()

    headers = signed_headers(
        "PUT",
        f"{BUCKET}/reports/a%20b%2Bc.csv",
        {"Content-Type": "text/csv"},
        digest,
        KEYS,
        "eu-west-3",
        AT,
    )

    assert headers["authorization"] == authorization(
        f"content-type;{PLAIN}", "16ce0a73b2f893fafe721797c90682954d64a5387ecb2fcdc70957e1136bd0fa"
    )
    assert headers["Content-Type"] == "text/csv"


def test_signs_the_session_token() -> None:
    keys = S3Credentials(KEYS.access_key_id, KEYS.secret_access_key, "TOKEN/+=")

    headers = signed_headers("GET", f"{BUCKET}/test.txt", {}, EMPTY, keys, "eu-west-3", AT)

    assert headers["x-amz-security-token"] == "TOKEN/+="
    assert headers["authorization"] == authorization(
        f"{PLAIN};x-amz-security-token",
        "f9dc8f803e525e8b6b66148a38eca0b9a04f6cb2515618ceb9bce02610c8f661",
    )


def test_keeps_the_secret_keys_out_of_its_representation() -> None:
    keys = S3Credentials("AKIDEXAMPLE", "very-secret", "session-secret")

    assert "secret" not in repr(keys)
