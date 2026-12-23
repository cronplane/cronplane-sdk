"""The S3 client: where a bucket is, and what it reads and writes there."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cronplane_actions import (
    ActionError,
    Egress,
    HttpClient,
    HttpError,
    HttpRetries,
    S3Bucket,
    S3Client,
    S3Credentials,
    S3Error,
    S3Object,
)
from cronplane_actions._s3_signing import signed_headers

from .conftest import Seen


@dataclass
class Clock:
    """A clock that moves one second at each reading and never waits."""

    seconds: int = 0

    def wait(self, seconds: float) -> None:
        pass

    def now(self) -> datetime:
        self.seconds += 1
        return datetime(2026, 1, 2, tzinfo=UTC) + timedelta(seconds=self.seconds)

    def draw(self, upper: float) -> float:
        return 0.0


Answer = tuple[int, dict[str, str], bytes]
ETAG = {"ETag": '"e"'}
OK: Answer = (200, ETAG, b"")


@dataclass
class FakeS3:
    """Answers each `METHOD /path?query` with its answers in order, the last one again."""

    port: int
    routes: dict[str, list[Answer]] = field(default_factory=dict[str, list[Answer]])
    seen: list[Seen] = field(default_factory=list[Seen])

    @property
    def calls(self) -> list[str]:
        return [f"{s.method} {s.path}" for s in self.seen]

    def client(self, *, part_size: int = 16 << 20, token: str | None = None) -> S3Client:
        return S3Client(
            HttpClient(Egress.ANY),
            S3Bucket.parse("data", "eu-west-3", f"http://127.0.0.1:{self.port}"),
            S3Credentials("AKIDEXAMPLE", "very-secret", token),
            HttpRetries(2, longest_wait=30, clock=Clock()),
            part_size=part_size,
        )


@pytest.fixture
def s3() -> Iterator[FakeS3]:
    class Handler(BaseHTTPRequestHandler):
        def answer(self) -> None:
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            fake.seen.append(Seen(self.command, self.path, dict(self.headers.items()), body))
            answers = fake.routes.get(f"{self.command} {self.path}", [(404, {}, b"")])
            status, headers, content = answers.pop(0) if len(answers) > 1 else answers[0]
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("content-length", str(len(content)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(content)

        do_GET = do_PUT = do_POST = do_DELETE = answer

        def log_message(self, format: str, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake = FakeS3(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield fake
    httpd.shutdown()
    httpd.server_close()
    for request in fake.seen:
        check_signature(fake, request)


def check_signature(fake: FakeS3, request: Seen) -> None:
    """A signed request signs its method, its path, its query and its body."""
    headers = {name.lower(): value for name, value in request.headers.items()}
    if "authorization" not in headers:
        return
    at = datetime.strptime(headers["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    keys = S3Credentials("AKIDEXAMPLE", "very-secret", headers.get("x-amz-security-token"))
    url = f"http://127.0.0.1:{fake.port}{request.path}"
    digest = hashlib.sha256(request.body).hexdigest()
    signed = signed_headers(request.method, url, {}, digest, keys, "eu-west-3", at)
    assert headers["authorization"] == signed["authorization"], f"{request.method} {request.path}"


def error(status: int, code: str, message: str) -> Answer:
    body = f"<Error><Code>{code}</Code><Message>{message}</Message></Error>"
    return status, {}, body.encode()


def listing(*objects: tuple[str, int], then: str | None = None) -> Answer:
    contents = "".join(f"<Contents><Key>{k}</Key><Size>{s}</Size></Contents>" for k, s in objects)
    token = f"<NextContinuationToken>{then}</NextContinuationToken>" if then else ""
    body = (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<IsTruncated>{'true' if then else 'false'}</IsTruncated>{contents}{token}"
        "</ListBucketResult>"
    )
    return 200, {}, body.encode()


@pytest.mark.parametrize(
    ("name", "endpoint", "url", "host"),
    [
        (
            "data",
            None,
            "https://data.s3.eu-west-3.amazonaws.com/a/b.csv",
            "data.s3.eu-west-3.amazonaws.com:443",
        ),
        (
            "my.data",
            None,
            "https://s3.eu-west-3.amazonaws.com/my.data/a/b.csv",
            "s3.eu-west-3.amazonaws.com:443",
        ),
        (
            "data",
            "https://s3.fr-par.scw.cloud/",
            "https://s3.fr-par.scw.cloud/data/a/b.csv",
            "s3.fr-par.scw.cloud:443",
        ),
        ("data", "http://minio:9000", "http://minio:9000/data/a/b.csv", "minio:9000"),
    ],
    ids=["AWS", "AWS with a dot", "an endpoint", "an endpoint with a port"],
)
def test_places_an_object(name: str, endpoint: str | None, url: str, host: str) -> None:
    bucket = S3Bucket.parse(name, "eu-west-3", endpoint)

    assert (bucket.url("a/b.csv"), bucket.host, bucket.region) == (url, host, "eu-west-3")


@pytest.mark.parametrize(
    ("name", "region", "endpoint", "message"),
    [
        ("Data", "eu-west-3", None, "bucket"),
        ("a/b", "eu-west-3", None, "bucket"),
        ("data", "eu-west-3.evil.example", None, "region"),
        ("data", "eu-west-3", "ftp://s3.example", "endpoint"),
        ("data", "eu-west-3", "https://s3.example/?a=1", "endpoint"),
        ("data", "eu-west-3", "https://user:pass@s3.example", "endpoint"),
    ],
)
def test_refuses_a_bucket_it_cannot_place(
    name: str, region: str, endpoint: str | None, message: str
) -> None:
    with pytest.raises(ActionError, match=message):
        S3Bucket.parse(name, region, endpoint)


def test_encodes_the_key() -> None:
    bucket = S3Bucket.parse("data", "eu-west-3", None)

    assert bucket.url("a b+c/é?#%.txt").endswith("/a%20b%2Bc/%C3%A9%3F%23%25.txt")
    assert bucket.url("v~1_a-b.c").endswith("/v~1_a-b.c")


def test_takes_a_key_of_1024_bytes() -> None:
    assert S3Bucket.parse("data", "eu-west-3", None).url("a" * 1024).endswith("a" * 1024)


@pytest.mark.parametrize("key", ["", "a" * 1025, "é" * 513], ids=["empty", "long", "long bytes"])
def test_refuses_a_key_s3_does_not_take(key: str) -> None:
    with pytest.raises(ActionError, match="key"):
        S3Bucket.parse("data", "eu-west-3", None).url(key)


def test_lists_the_objects_of_a_prefix_page_after_page(s3: FakeS3) -> None:
    s3.routes["GET /data/?list-type=2&prefix=in%2F"] = [listing(("in/a", 1), then="p+2=")]
    s3.routes["GET /data/?continuation-token=p%2B2%3D&list-type=2&prefix=in%2F"] = [
        listing(("in/b &amp; c", 22))
    ]

    objects = list(s3.client().objects("in/"))

    assert objects == [S3Object("in/a", 1), S3Object("in/b & c", 22)]


def test_gives_the_code_and_message_of_a_refusal(s3: FakeS3) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [error(403, "AccessDenied", "Access Denied")]

    with pytest.raises(S3Error, match="403 AccessDenied: Access Denied") as refused:
        list(s3.client().objects(""))

    assert (refused.value.status, refused.value.code) == (403, "AccessDenied")


@pytest.mark.parametrize(
    "body",
    [
        b'<!DOCTYPE x [<!ENTITY a "a">]><ListBucketResult/>',
        b"<ListBucketResult>",
        b"<html/>",
        b"<ListBucketResult><Contents><Key>a</Key></Contents></ListBucketResult>",
    ],
    ids=["a document type", "cut", "another document", "an object without size"],
)
def test_refuses_a_listing_it_cannot_read(s3: FakeS3, body: bytes) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [(200, {}, body)]

    with pytest.raises(S3Error, match="list"):
        list(s3.client().objects(""))


def test_downloads_an_object_into_a_file(s3: FakeS3, tmp_path: Path) -> None:
    s3.routes["GET /data/a%20b"] = [(200, ETAG, b"content")]

    saved = s3.client().download("a b", tmp_path / "out", max_size=7)

    assert ((tmp_path / "out").read_bytes(), saved.size) == (b"content", 7)
    assert s3.seen[0].headers["authorization"].startswith("AWS4-HMAC-SHA256 ")


def test_says_why_a_download_is_refused(s3: FakeS3, tmp_path: Path) -> None:
    s3.routes["GET /data/gone"] = [error(404, "NoSuchKey", "The key does not exist.")]

    with pytest.raises(S3Error, match=r"^GET gone: 404 NoSuchKey: The key does not exist\.$"):
        s3.client().download("gone", tmp_path / "out", max_size=7)

    assert not (tmp_path / "out").exists()


def test_uploads_a_small_file_at_once(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"12345678")
    s3.routes["PUT /data/k"] = [OK]

    size = s3.client(part_size=8).upload("k", tmp_path / "f")

    assert (size, s3.calls, s3.seen[0].body) == (8, ["PUT /data/k"], b"12345678")


def test_uploads_an_empty_file(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"")
    s3.routes["PUT /data/k"] = [OK]

    assert s3.client().upload("k", tmp_path / "f") == 0


STARTED: Answer = (
    200,
    {},
    b"<InitiateMultipartUploadResult><UploadId>u/1</UploadId></InitiateMultipartUploadResult>",
)
COMPLETED: Answer = (200, {}, b"<CompleteMultipartUploadResult/>")


def multipart(s3: FakeS3, parts: int) -> None:
    s3.routes["POST /data/k?uploads="] = [STARTED]
    for n in range(1, parts + 1):
        s3.routes[f"PUT /data/k?partNumber={n}&uploadId=u%2F1"] = [(200, {"ETag": f'"e{n}"'}, b"")]
    s3.routes["POST /data/k?uploadId=u%2F1"] = [COMPLETED]
    s3.routes["DELETE /data/k?uploadId=u%2F1"] = [(204, {}, b"")]


def test_uploads_a_large_file_in_parts(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"123456789")
    multipart(s3, 3)

    size = s3.client(part_size=4).upload("k", tmp_path / "f")

    assert size == 9
    assert [s.body for s in s3.seen[1:4]] == [b"1234", b"5678", b"9"]
    assert s3.seen[4].body == (
        b"<CompleteMultipartUpload>"
        b"<Part><PartNumber>1</PartNumber><ETag>&quot;e1&quot;</ETag></Part>"
        b"<Part><PartNumber>2</PartNumber><ETag>&quot;e2&quot;</ETag></Part>"
        b"<Part><PartNumber>3</PartNumber><ETag>&quot;e3&quot;</ETag></Part>"
        b"</CompleteMultipartUpload>"
    )


def test_takes_larger_parts_to_stay_within_10000(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"x" * 20_001)
    multipart(s3, 6667)

    s3.client(part_size=1).upload("k", tmp_path / "f")

    assert {len(s.body) for s in s3.seen[1:-2]} == {3}


def test_cancels_the_upload_when_a_part_is_refused(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"123456789")
    multipart(s3, 3)
    s3.routes["PUT /data/k?partNumber=2&uploadId=u%2F1"] = [error(403, "AccessDenied", "no")]

    with pytest.raises(S3Error, match="AccessDenied"):
        s3.client(part_size=4).upload("k", tmp_path / "f")

    assert s3.calls[-1] == "DELETE /data/k?uploadId=u%2F1"


def test_reads_an_error_in_a_successful_end_of_upload(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"12345")
    multipart(s3, 2)
    s3.routes["POST /data/k?uploadId=u%2F1"] = [error(200, "InternalError", "try again")]

    with pytest.raises(S3Error, match=r"^k: 200 InternalError: try again$"):
        s3.client(part_size=4).upload("k", tmp_path / "f")

    assert s3.calls[-1] == "DELETE /data/k?uploadId=u%2F1"


def test_sends_again_after_500_with_a_new_signature(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"1")
    s3.routes["PUT /data/k"] = [error(500, "InternalError", "again"), OK]

    s3.client().upload("k", tmp_path / "f")

    first, second = (s.headers["x-amz-date"] for s in s3.seen)
    assert first != second


def test_follows_no_redirect_of_a_listing(s3: FakeS3) -> None:
    there = f"http://localhost:{s3.port}/elsewhere"
    s3.routes["GET /data/?list-type=2&prefix="] = [(307, {"location": there}, b"")]

    with pytest.raises(HttpError, match="redirect"):
        list(s3.client(token="TOKEN").objects(""))  # noqa: S106 # a test value

    assert len(s3.seen) == 1


def test_refuses_a_truncated_page_without_the_token_of_the_next(s3: FakeS3) -> None:
    body = b"<ListBucketResult><IsTruncated>true</IsTruncated></ListBucketResult>"
    s3.routes["GET /data/?list-type=2&prefix="] = [(200, {}, body)]

    with pytest.raises(S3Error, match="next one"):
        list(s3.client().objects(""))


def test_uploads_nothing_without_the_identifier_of_the_upload(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"12345")
    s3.routes["POST /data/k?uploads="] = [(200, {}, b"<InitiateMultipartUploadResult/>")]

    with pytest.raises(S3Error, match="identifier"):
        s3.client(part_size=4).upload("k", tmp_path / "f")

    assert s3.calls == ["POST /data/k?uploads="]


def test_says_that_the_file_to_upload_cannot_be_read(s3: FakeS3, tmp_path: Path) -> None:
    with pytest.raises(ActionError, match="cannot be read"):
        s3.client().upload("k", tmp_path / "absent")

    assert s3.calls == []


def test_gives_the_status_of_a_refusal_without_code(s3: FakeS3) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [(403, {}, b"")]

    with pytest.raises(S3Error, match=r": 403$"):
        list(s3.client().objects(""))


def test_names_the_default_port_of_a_bucket_in_clear() -> None:
    assert S3Bucket.parse("data", "eu-west-3", "http://minio").host == "minio:80"


def test_reports_the_refusal_of_a_download_that_passes_when_asked_again(
    s3: FakeS3, tmp_path: Path
) -> None:
    s3.routes["GET /data/k"] = [error(403, "AccessDenied", "no"), (200, ETAG, b"content")]

    with pytest.raises(S3Error, match="403"):
        s3.client().download("k", tmp_path / "out", max_size=7)

    assert not (tmp_path / "out").exists()


def test_shows_the_error_of_the_upload_when_cancelling_it_fails_too(
    s3: FakeS3, tmp_path: Path
) -> None:
    (tmp_path / "f").write_bytes(b"12345")
    multipart(s3, 2)
    s3.routes["PUT /data/k?partNumber=1&uploadId=u%2F1"] = [error(403, "AccessDenied", "part")]
    s3.routes["DELETE /data/k?uploadId=u%2F1"] = [error(403, "AccessDenied", "cancel")]

    with pytest.raises(S3Error, match="part"):
        s3.client(part_size=4).upload("k", tmp_path / "f")


@pytest.mark.parametrize(
    "endpoint",
    ["http://h:99999", "http://h:abc", "http://[bad", "https://h#", "https://h?"],
)
def test_refuses_an_endpoint_that_is_not_a_url(endpoint: str) -> None:
    with pytest.raises(ActionError, match="endpoint"):
        S3Bucket.parse("data", "eu-west-3", endpoint)


def test_refuses_a_key_that_is_not_utf_8() -> None:
    with pytest.raises(ActionError, match="UTF-8"):
        S3Bucket.parse("data", "eu-west-3", None).url("caf\udce9")


@pytest.mark.parametrize("status", [429, 500, 503])
def test_sends_again_the_start_and_the_end_of_an_upload(
    s3: FakeS3, tmp_path: Path, status: int
) -> None:
    (tmp_path / "f").write_bytes(b"12345")
    multipart(s3, 2)
    s3.routes["POST /data/k?uploads="] = [error(status, "SlowDown", "wait"), STARTED]
    s3.routes["POST /data/k?uploadId=u%2F1"] = [error(status, "SlowDown", "wait"), COMPLETED]

    assert s3.client(part_size=4).upload("k", tmp_path / "f") == 5
    assert len(s3.calls) == 6


@pytest.mark.parametrize("code", ["InternalError", "SlowDown", "ServiceUnavailable"])
def test_sends_again_an_end_of_upload_that_fails_inside_a_200(
    s3: FakeS3, tmp_path: Path, code: str
) -> None:
    (tmp_path / "f").write_bytes(b"12345")
    multipart(s3, 2)
    s3.routes["POST /data/k?uploadId=u%2F1"] = [error(200, code, "again"), COMPLETED]

    assert s3.client(part_size=4).upload("k", tmp_path / "f") == 5


def test_refuses_a_document_type_written_in_utf_16(s3: FakeS3) -> None:
    body = (
        '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE x [<!ENTITY a "boom">]>'
        "<ListBucketResult><Contents><Key>&a;</Key><Size>1</Size></Contents></ListBucketResult>"
    ).encode("utf-16")
    s3.routes["GET /data/?list-type=2&prefix="] = [(200, {}, body)]

    with pytest.raises(S3Error, match="list"):
        list(s3.client().objects(""))


@pytest.mark.parametrize(
    "then",
    [(200, {}, b"x" * 200), (503, {}, b"")],
    ids=["an object too large to read", "another refusal"],
)
def test_keeps_the_status_of_a_refused_download(s3: FakeS3, tmp_path: Path, then: Answer) -> None:
    s3.routes["GET /data/k"] = [(403, {}, b""), then]
    client = s3.client()
    client = replace(client, http=replace(client.http, max_body=100))

    with pytest.raises(S3Error, match=r"^GET k: 403"):
        client.download("k", tmp_path / "out", max_size=7)

    assert len(s3.calls) == 2


def test_follows_no_redirect_of_a_download(s3: FakeS3, tmp_path: Path) -> None:
    there = f"http://localhost:{s3.port}/elsewhere"
    s3.routes["GET /data/k"] = [(307, {"location": there}, b"")]

    with pytest.raises(HttpError, match="redirect"):
        s3.client(token="TOKEN").download("k", tmp_path / "out", max_size=7)  # noqa: S106

    assert len(s3.seen) == 1
    assert not (tmp_path / "out").exists()


def test_refuses_the_status_300(s3: FakeS3) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [(300, {}, b"")]

    with pytest.raises(S3Error, match=r": 300$"):
        list(s3.client().objects(""))


def test_adds_its_statuses_to_those_tried_again(s3: FakeS3) -> None:
    client = s3.client()
    retries = HttpRetries(1, longest_wait=30, clock=Clock(), also=frozenset({408}))

    assert S3Client(client.http, client.bucket, client.credentials, retries).retries.also == {
        408,
        500,
    }


def test_names_the_object_and_the_code_of_a_refused_upload(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"1")
    s3.routes["PUT /data/in/k"] = [(403, {}, b"<Error><Code>AccessDenied</Code></Error>")]

    with pytest.raises(S3Error) as refused:
        s3.client().upload("in/k", tmp_path / "f")

    url = f"http://127.0.0.1:{s3.port}/data/in/k"
    assert str(refused.value) == f"PUT {url}: 403 AccessDenied"


@pytest.mark.parametrize(
    "answers",
    [
        [error(503, "SlowDown", "wait")],
        [error(200, "SlowDown", "wait"), error(403, "AccessDenied", "no")],
    ],
    ids=["a refusal that lasts", "a real refusal after one inside a 200"],
)
def test_keeps_the_status_of_a_refused_start_of_upload(
    s3: FakeS3, tmp_path: Path, answers: list[Answer]
) -> None:
    (tmp_path / "f").write_bytes(b"12345")
    s3.routes["POST /data/k?uploads="] = list(answers)

    with pytest.raises(S3Error) as refused:
        s3.client(part_size=4).upload("k", tmp_path / "f")

    assert refused.value.status == answers[-1][0]


def page(token: str) -> Answer:
    body = (
        "<ListBucketResult><IsTruncated>true</IsTruncated>"
        f"<NextContinuationToken>{token}</NextContinuationToken></ListBucketResult>"
    )
    return 200, {}, body.encode()


def test_refuses_a_listing_that_gives_the_same_token_again(s3: FakeS3) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [page("t")]
    s3.routes["GET /data/?continuation-token=t&list-type=2&prefix="] = [page("t")]

    with pytest.raises(S3Error, match="same token"):
        list(s3.client().objects(""))

    assert len(s3.calls) == 2


def test_stops_a_listing_of_too_many_pages(s3: FakeS3, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cronplane_actions._s3._MAX_PAGES", 2)
    s3.routes["GET /data/?list-type=2&prefix="] = [page("a")]
    s3.routes["GET /data/?continuation-token=a&list-type=2&prefix="] = [page("b")]
    s3.routes["GET /data/?continuation-token=b&list-type=2&prefix="] = [listing()]

    with pytest.raises(S3Error, match="over 2 pages"):
        list(s3.client().objects(""))

    assert len(s3.calls) == 2


def test_reads_as_many_pages_as_the_most(s3: FakeS3, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cronplane_actions._s3._MAX_PAGES", 2)
    s3.routes["GET /data/?list-type=2&prefix="] = [page("a")]
    s3.routes["GET /data/?continuation-token=a&list-type=2&prefix="] = [listing(("k", 1))]

    assert list(s3.client().objects("")) == [S3Object("k", 1)]


@pytest.mark.parametrize("size", ["\u00b2", "9" * 5000, "-1", ""])
def test_refuses_a_size_that_is_no_number(s3: FakeS3, size: str) -> None:
    body = (
        f"<ListBucketResult><Contents><Key>a</Key><Size>{size}</Size></Contents></ListBucketResult>"
    )
    s3.routes["GET /data/?list-type=2&prefix="] = [(200, {}, body.encode())]

    with pytest.raises(S3Error, match="size"):
        list(s3.client().objects(""))


def test_cancels_an_upload_whose_part_has_no_etag(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"12345")
    multipart(s3, 2)
    s3.routes["PUT /data/k?partNumber=1&uploadId=u%2F1"] = [(200, {}, b"")]

    with pytest.raises(S3Error, match="k: part 1: the answer has no ETag"):
        s3.client(part_size=4).upload("k", tmp_path / "f")

    assert s3.calls[-1] == "DELETE /data/k?uploadId=u%2F1"


def test_gives_no_code_for_a_refusal_that_is_not_of_s3(s3: FakeS3) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [(403, {}, b"<html>Forbidden</html>")]

    with pytest.raises(S3Error, match=r": 403$") as refused:
        list(s3.client().objects(""))

    assert refused.value.code == ""


def test_cuts_a_long_message_of_the_service(s3: FakeS3) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [error(403, "AccessDenied", "x" * 5000)]

    with pytest.raises(S3Error) as refused:
        list(s3.client().objects(""))

    assert str(refused.value).endswith(": " + "x" * 500)


@pytest.mark.parametrize(
    "answer",
    [(303, {"location": "/other"}, b""), (200, {}, b"<html>sign in</html>")],
    ids=["a redirect", "a page without ETag"],
)
def test_a_small_upload_that_writes_nothing_fails(
    s3: FakeS3, tmp_path: Path, answer: Answer
) -> None:
    (tmp_path / "f").write_bytes(b"1")
    s3.routes["PUT /data/k"] = [answer]
    s3.routes["GET /other"] = [OK]

    with pytest.raises(HttpError):
        s3.client().upload("k", tmp_path / "f")

    assert s3.calls == ["PUT /data/k"]


def test_a_download_without_etag_leaves_no_file(s3: FakeS3, tmp_path: Path) -> None:
    s3.routes["GET /data/k"] = [(200, {}, b"page")]

    with pytest.raises(S3Error, match="GET k: the answer has no ETag"):
        s3.client().download("k", tmp_path / "out", max_size=7)

    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(("digits", "read"), [(20, True), (21, False)])
def test_reads_a_size_of_20_digits_at_most(s3: FakeS3, digits: int, read: bool) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [listing(("a", int("1" * digits)))]

    if read:
        assert next(iter(s3.client().objects(""))).size == int("1" * digits)
    else:
        with pytest.raises(S3Error, match="size"):
            list(s3.client().objects(""))


def test_never_shows_an_object_in_the_error_of_a_refused_download(
    s3: FakeS3, tmp_path: Path
) -> None:
    content = b"<x><Code>c</Code><Message>CUSTOMER DATA</Message></x>"
    s3.routes["GET /data/k"] = [(403, {}, b""), (200, ETAG, content)]

    with pytest.raises(S3Error, match=r"^GET k: 403$") as refused:
        s3.client().download("k", tmp_path / "out", max_size=100)

    assert refused.value.code == ""


def test_shows_no_query_in_the_error_of_a_refused_part(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"12345")
    multipart(s3, 2)
    s3.routes["PUT /data/k?partNumber=1&uploadId=u%2F1"] = [error(403, "AccessDenied", "no")]

    with pytest.raises(S3Error) as refused:
        s3.client(part_size=4).upload("k", tmp_path / "f")

    url = f"http://127.0.0.1:{s3.port}/data/k"
    assert str(refused.value) == f"PUT {url}: 403 AccessDenied: no"


@pytest.mark.parametrize(
    ("size", "route"),
    [(1, "PUT /data/k"), (5, "POST /data/k?uploads=")],
    ids=["a small file", "the start of an upload in parts"],
)
def test_names_the_key_when_the_answer_to_an_upload_is_not_of_s3(
    s3: FakeS3, tmp_path: Path, size: int, route: str
) -> None:
    (tmp_path / "f").write_bytes(b"x" * size)
    s3.routes[route] = [(200, {}, b"<html/>")]

    with pytest.raises(S3Error, match=r"^k: "):
        s3.client(part_size=4).upload("k", tmp_path / "f")


def test_reads_the_end_of_an_upload_sent_after_blanks(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"12345")
    multipart(s3, 2)
    body = b'\n \n<?xml version="1.0" encoding="UTF-8"?><CompleteMultipartUploadResult/>'
    s3.routes["POST /data/k?uploadId=u%2F1"] = [(200, {}, body)]

    assert s3.client(part_size=4).upload("k", tmp_path / "f") == 5


@pytest.mark.parametrize("length", [3, 63])
def test_takes_a_bucket_name_of_3_to_63_characters(length: int) -> None:
    name = "a" * length

    bucket = S3Bucket.parse(name, "eu-west-3", None)

    assert bucket.base == f"https://{name}.s3.eu-west-3.amazonaws.com"


@pytest.mark.parametrize("length", [2, 64])
def test_refuses_a_bucket_name_shorter_than_3_or_longer_than_63(length: int) -> None:
    with pytest.raises(ActionError, match=r"^bucket .*: not the name of a bucket$"):
        S3Bucket.parse("a" * length, "eu-west-3", None)


def test_takes_a_region_of_64_characters() -> None:
    assert S3Bucket.parse("data", "a" * 64, None).region == "a" * 64


@pytest.mark.parametrize("region", ["", "a" * 65], ids=["empty", "65 characters"])
def test_refuses_an_empty_region_or_one_over_64_characters(region: str) -> None:
    with pytest.raises(ActionError, match=r"^region .*: not the name of a region$"):
        S3Bucket.parse("data", region, None)


@pytest.mark.parametrize("endpoint", ["https://host/s3X", "https://host/s3X/"])
def test_keeps_the_path_of_an_endpoint_to_its_last_character(endpoint: str) -> None:
    bucket = S3Bucket.parse("data", "eu-west-3", endpoint)

    assert bucket.base == "https://host/s3X/data"


@pytest.mark.parametrize(
    ("endpoint", "host"),
    [("http://[::1]:9000", "[::1]:9000"), ("https://[2001:db8::1]", "[2001:db8::1]:443")],
    ids=["with a port", "with the default port"],
)
def test_names_an_ipv6_endpoint_with_its_brackets(endpoint: str, host: str) -> None:
    assert S3Bucket.parse("data", "eu-west-3", endpoint).host == host


def test_refuses_an_endpoint_without_showing_its_value() -> None:
    with pytest.raises(ActionError) as refused:
        S3Bucket.parse("data", "eu-west-3", "https://user:pass@s3.example")

    assert str(refused.value) == "endpoint: an http or https URL without query nor user is expected"


@pytest.mark.parametrize(
    ("key", "why"),
    [("a" * 1025, "a key has 1 to 1024 bytes"), ("a" * 100 + "\udce9", "a key is UTF-8 text")],
    ids=["too long", "not UTF-8"],
)
def test_cuts_a_refused_key_to_100_characters_in_the_error(key: str, why: str) -> None:
    with pytest.raises(ActionError) as refused:
        S3Bucket.parse("data", "eu-west-3", None).url(key)

    assert str(refused.value) == f"key '{'a' * 100}': {why}"


def test_sends_a_download_again_after_503(s3: FakeS3, tmp_path: Path) -> None:
    s3.routes["GET /data/k"] = [error(503, "SlowDown", "wait"), (200, ETAG, b"content")]

    saved = s3.client().download("k", tmp_path / "out", max_size=7)

    assert (saved.size, (tmp_path / "out").read_bytes()) == (7, b"content")
    assert s3.calls == ["GET /data/k", "GET /data/k"]


def test_sends_no_body_with_a_listing(s3: FakeS3) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [listing()]

    list(s3.client().objects(""))

    assert "content-length" not in {name.lower() for name in s3.seen[0].headers}


def listed(body: str) -> Answer:
    return 200, {}, body.encode()


@pytest.mark.parametrize(
    ("pages", "why"),
    [
        ([listed("<html/>")], "the answer is not the ListBucketResult expected"),
        (
            [listed("<ListBucketResult><Contents><Key>a</Key></Contents></ListBucketResult>")],
            "an object without key or size",
        ),
        (
            [listed("<ListBucketResult><IsTruncated>true</IsTruncated></ListBucketResult>")],
            "a page without the token of the next one",
        ),
        ([page("t"), page("t")], "two pages give the same token of the next one"),
    ],
    ids=["another document", "an object without size", "no token", "the same token"],
)
def test_says_why_a_listing_cannot_be_read(s3: FakeS3, pages: list[Answer], why: str) -> None:
    routes = ["list-type=2&prefix=", "continuation-token=t&list-type=2&prefix="]
    for route, answer in zip(routes, pages, strict=False):
        s3.routes[f"GET /data/?{route}"] = [answer]

    with pytest.raises(S3Error) as refused:
        list(s3.client().objects(""))

    assert str(refused.value) == f"list: {why}"


def test_gives_no_status_nor_code_for_an_answer_it_cannot_read(s3: FakeS3) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [(200, {}, b"<html/>")]

    with pytest.raises(S3Error) as refused:
        list(s3.client().objects(""))

    assert (refused.value.status, refused.value.code) == (0, "")


def test_names_the_origin_asked_when_it_refuses_a_redirect(s3: FakeS3) -> None:
    there = f"http://localhost:{s3.port}/elsewhere"
    s3.routes["GET /data/?list-type=2&prefix="] = [(307, {"location": there}, b"")]

    with pytest.raises(HttpError) as refused:
        list(s3.client().objects(""))

    origin = f"http://127.0.0.1:{s3.port}"
    assert str(refused.value) == f"{origin}: a redirect, which is not followed"


@pytest.mark.parametrize(
    ("size", "sent"),
    [(16 << 20, [16 << 20]), ((16 << 20) + 1, [16 << 20, 1])],
    ids=["16 MiB", "16 MiB and one byte"],
)
def test_sends_up_to_16_mib_in_one_request(
    s3: FakeS3, tmp_path: Path, size: int, sent: list[int]
) -> None:
    (tmp_path / "f").write_bytes(b"x" * size)
    multipart(s3, 2)
    s3.routes["PUT /data/k"] = [OK]
    given = s3.client()
    client = S3Client(given.http, given.bucket, given.credentials, given.retries)

    client.upload("k", tmp_path / "f")

    assert [len(s.body) for s in s3.seen if s.method == "PUT"] == sent


def test_sends_a_file_in_10000_parts_when_it_needs_them(s3: FakeS3, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"x" * 10_000)
    multipart(s3, 10_000)

    s3.client(part_size=1).upload("k", tmp_path / "f")

    assert [len(s.body) for s in s3.seen[1:-1]] == [1] * 10_000


def test_refuses_a_listing_after_10000_pages(s3: FakeS3) -> None:
    s3.routes["GET /data/?list-type=2&prefix="] = [page("t1")]
    for n in range(1, 10_000):
        route = f"GET /data/?continuation-token=t{n}&list-type=2&prefix="
        s3.routes[route] = [page(f"t{n + 1}")]
    s3.routes["GET /data/?continuation-token=t10000&list-type=2&prefix="] = [listing()]

    with pytest.raises(S3Error) as refused:
        list(s3.client().objects(""))

    assert str(refused.value) == "list: over 10000 pages"
    assert len(s3.calls) == 10_000
