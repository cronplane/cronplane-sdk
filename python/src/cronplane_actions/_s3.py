"""An S3 client, for any service that speaks the S3 API: list, download, upload.

Every request goes through the guarded `HttpClient`, so the step's allowed hosts and the
worker's egress rule apply.
"""

from __future__ import annotations

import hashlib
import html
import math
import re
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree as ET

from ._errors import ActionError, S3Error
from ._http import HttpClient, Response, SavedFile
from ._http_retry import HttpRetries
from ._s3_signing import S3Credentials, signed_headers

_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_REGION = re.compile(r"[a-z0-9-]{1,64}")
_MAX_KEY_BYTES = 1024
#: The most parts of a multipart upload.
_MAX_PARTS = 10_000
#: The most pages of a listing, 10 million objects: a service cannot keep a step listing.
_MAX_PAGES = 10_000
#: The characters of the message of a refusal that an error shows.
_MAX_MESSAGE = 500
#: The digits of the largest size read.
_MAX_DIGITS = 20
_OK = 200
# AWS asks to send a request again after these, beside those every server may give.
_AGAIN = frozenset({500})
#: The codes of a failure that passes, which S3 may give inside a 200 to a POST.
_PASSING = frozenset({"InternalError", "SlowDown", "ServiceUnavailable"})


@dataclass(frozen=True)
class S3Object:
    """An object of a bucket, as a listing gives it."""

    key: str
    size: int


@dataclass(frozen=True)
class S3Bucket:
    """A bucket and the address of its objects."""

    region: str
    #: The URL of the bucket, without the final `/`.
    base: str

    @classmethod
    def parse(cls, name: str, region: str, endpoint: str | None) -> S3Bucket:
        """Without `endpoint`, a bucket of AWS. With one, the bucket is the first part of
        the path, which every S3-compatible service reads."""
        if _NAME.fullmatch(name) is None:
            raise ActionError(f"bucket {name!r}: not the name of a bucket")
        if _REGION.fullmatch(region) is None:
            raise ActionError(f"region {region!r}: not the name of a region")
        if endpoint is None:
            # A name with a dot does not match the certificate of *.s3.<region>.
            if "." in name:
                return cls(region, f"https://s3.{region}.amazonaws.com/{name}")
            return cls(region, f"https://{name}.s3.{region}.amazonaws.com")
        if not _is_endpoint(endpoint):
            # The value is not shown: it may hold a password.
            raise ActionError("endpoint: an http or https URL without query nor user is expected")
        return cls(region, f"{endpoint.rstrip('/')}/{name}")

    @property
    def host(self) -> str:
        """`host:port`, as `network.allow` of a step lists it."""
        parts = urlsplit(self.base)
        name = parts.hostname or ""
        host = f"[{name}]" if ":" in name else name
        return f"{host}:{parts.port or (443 if parts.scheme == 'https' else 80)}"

    def url(self, key: str) -> str:
        try:
            size = len(key.encode())
        except UnicodeEncodeError:
            # A file name of bytes that are no text.
            raise ActionError(f"key {key[:100]!r}: a key is UTF-8 text") from None
        if not 0 < size <= _MAX_KEY_BYTES:
            raise ActionError(f"key {key[:100]!r}: a key has 1 to {_MAX_KEY_BYTES} bytes")
        return f"{self.base}/{quote(key, safe='-_.~/')}"


@dataclass(frozen=True)
class S3Client:
    """The requests of one bucket. Each attempt is signed at its own time."""

    http: HttpClient
    bucket: S3Bucket
    credentials: S3Credentials
    retries: HttpRetries
    #: The bytes of a part of an upload, held in memory; larger for a very large file.
    part_size: int = 16 << 20

    def objects(self, prefix: str) -> Iterator[S3Object]:
        """The objects whose key starts with `prefix`, read page after page."""
        token: str | None = None
        for _ in range(_MAX_PAGES):
            query = {"list-type": "2", "prefix": prefix}
            if token is not None:
                query["continuation-token"] = token
            answer = self._send("GET", f"{self.bucket.base}/", query)
            page = _document(answer, "ListBucketResult", "list")
            for content in page.iterfind("{*}Contents"):
                size = content.findtext("{*}Size", "")
                key = content.findtext("{*}Key")
                if key is None or not (
                    size.isascii() and size.isdigit() and len(size) <= _MAX_DIGITS
                ):
                    raise S3Error("list: an object without key or size")
                yield S3Object(key, int(size))
            if page.findtext("{*}IsTruncated") != "true":
                return
            previous, token = token, page.findtext("{*}NextContinuationToken")
            if not token:
                raise S3Error("list: a page without the token of the next one")
            if token == previous:
                raise S3Error("list: two pages give the same token of the next one")
        raise S3Error(f"list: over {_MAX_PAGES} pages")

    def download(self, key: str, to: Path, *, max_size: int) -> SavedFile:
        """Writes the object to `to` as it arrives; a failure leaves no file."""
        url = self.bucket.url(key)

        answer = self.retries.send(
            "GET",
            lambda: self.http.download(
                url,
                to,
                max_size=max_size,
                headers=self._signed("GET", url, {}, b""),
            ),
        ).answer
        if answer.saved is None:
            raise _refusal(f"GET {key}", answer.status, self._reason(url))
        try:
            _etag(answer.headers, f"GET {key}")
        except S3Error:
            to.unlink(missing_ok=True)
            raise
        return answer.saved

    def _reason(self, url: str) -> bytes:
        """The body that says why a download was refused, which the download leaves unread:
        asked for once. Empty when it is not given, so that the first status is shown."""
        once = replace(self, retries=replace(self.retries, times=0))
        try:
            again = once._request("GET", url, b"")
        except ActionError:
            return b""
        return b"" if again.status == _OK else again.body

    def upload(self, key: str, source: Path) -> int:
        """Writes the file `source` as the object `key`, in parts when it is larger than one,
        and gives its size."""
        url = self.bucket.url(key)
        try:
            size = source.stat().st_size
            part_size = max(self.part_size, math.ceil(size / _MAX_PARTS))
            with source.open("rb") as file:
                first = file.read(part_size)
                if size <= part_size:
                    _etag(self._send("PUT", url, body=first).headers, key)
                    return len(first)
                started = _document(
                    self._send("POST", url, {"uploads": ""}), "InitiateMultipartUploadResult", key
                )
                upload = started.findtext("{*}UploadId")
                if not upload:
                    raise S3Error(f"{key}: the upload has no identifier")
                try:
                    etags: list[str] = []
                    sent = 0
                    block = first
                    while block:
                        etags.append(self._put_part(url, key, upload, len(etags) + 1, block))
                        sent += len(block)
                        block = file.read(part_size)
                    self._complete(url, key, upload, etags)
                except BaseException:
                    # A part left is billed; the error of the upload is the one to show.
                    with suppress(ActionError):
                        self._send("DELETE", url, {"uploadId": upload})
                    raise
                return sent
        except OSError as e:
            raise ActionError(f"{source}: cannot be read: {e}") from e

    def _put_part(self, url: str, key: str, upload: str, number: int, block: bytes) -> str:
        """The `ETag` of the part, which the end of the upload gives back."""
        query = {"partNumber": str(number), "uploadId": upload}
        return _etag(self._send("PUT", url, query, block).headers, f"{key}: part {number}")

    def _complete(self, url: str, key: str, upload: str, etags: list[str]) -> None:
        parts = "".join(
            f"<Part><PartNumber>{number}</PartNumber><ETag>{html.escape(etag)}</ETag></Part>"
            for number, etag in enumerate(etags, start=1)
        )
        body = f"<CompleteMultipartUpload>{parts}</CompleteMultipartUpload>".encode()
        answer = self._send("POST", url, {"uploadId": upload}, body)
        # S3 may answer 200 and give an error in the body.
        _document(answer, "CompleteMultipartUploadResult", key)

    def _send(
        self, method: str, url: str, query: Mapping[str, str] | None = None, body: bytes = b""
    ) -> Response:
        """The answer of a signed request; `S3Error` when it is not a success."""
        if query:
            pairs = (f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in query.items())
            url = f"{url}?{'&'.join(sorted(pairs))}"
        answer = self._request(method, url, body)
        if not _OK <= answer.status < 300:  # noqa: PLR2004 # the successes of HTTP
            object_url = url.partition("?")[0]
            raise _refusal(f"{method} {object_url}", answer.status, answer.body)
        return answer

    def _request(self, method: str, url: str, body: bytes) -> Response:
        """The answer of a signed request, whatever its status."""
        #: The successes that hold a failure that passes, tried again as a 500.
        failed: list[Response] = []

        def attempt() -> Response:
            answer = self.http.request(
                method,
                url,
                headers=self._signed(method, url, {}, body),
                body=body if method in ("PUT", "POST") else None,
            )
            if method != "POST" or answer.status != _OK or _code(answer.body) not in _PASSING:
                return answer
            failed.append(replace(answer, status=500))
            return failed[-1]

        # The two POSTs of an upload can be sent again: the first only starts one more
        # upload, the second writes the same object.
        retries = replace(self.retries, unsafe=True)
        answer = retries.send(method, attempt).answer
        if any(answer is passing for passing in failed):
            return replace(answer, status=_OK)
        return answer

    def _signed(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes
    ) -> dict[str, str]:
        return signed_headers(
            method,
            url,
            headers,
            hashlib.sha256(body).hexdigest(),
            self.credentials,
            self.bucket.region,
            self.retries.clock.now(),
        )

    def __post_init__(self) -> None:
        # A signature holds for one address: a redirect is an error, and its answer would
        # not say whether the object was written.
        object.__setattr__(self, "http", replace(self.http, max_redirects=0))
        also = self.retries.also | _AGAIN
        object.__setattr__(self, "retries", replace(self.retries, also=also))


def _etag(headers: Mapping[str, str], subject: str) -> str:
    """The `ETag` S3 gives for each object written or read: a success without it comes
    from something that is not S3, such as a sign-in page."""
    etag = headers.get("etag")
    if not etag:
        raise S3Error(f"{subject}: the answer has no ETag: is the endpoint an S3 service?")
    return etag


def _is_endpoint(text: str) -> bool:
    if "?" in text or "#" in text:
        return False
    try:
        parts = urlsplit(text)
        # Read here: a port that is no number would fail where no one expects it.
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and parts.username is None


class _NoDocumentType(ET.TreeBuilder):
    """Refuses a document type, whose entities could fill the memory, in any encoding."""

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ET.ParseError("a document type")


def _parsed(body: bytes) -> ET.Element | None:
    """The XML of an answer; `None` when it is none, or declares a document type."""
    parser = ET.XMLParser(target=_NoDocumentType())  # noqa: S314 # no document type: no entity
    try:
        # S3 may send blanks to keep the connection while it completes an upload.
        parser.feed(body.lstrip())
        return parser.close()
    except (ET.ParseError, LookupError, ValueError):
        return None


def _code(body: bytes) -> str:
    """The S3 error code of a body; empty when it gives none."""
    found = _parsed(body)
    return found.findtext("Code", "") if found is not None else ""


def _document(answer: Response, root: str, subject: str) -> ET.Element:
    """The document `root` of a successful answer."""
    found = _parsed(answer.body)
    if found is not None and found.tag.rpartition("}")[2] == root:
        return found
    if found is not None and found.tag == "Error":
        raise _refusal(subject, answer.status, answer.body)
    raise S3Error(f"{subject}: the answer is not the {root} expected")


def _refusal(subject: str, status: int, body: bytes) -> S3Error:
    """The error of an S3 answer, with its code and message when its body gives them."""
    found = _parsed(body)
    code = _code(body)
    message = found.findtext("Message", "")[:_MAX_MESSAGE] if found is not None else ""
    said = " ".join(part for part in (str(status), code) if part)
    if message:
        said = f"{said}: {message}"
    return S3Error(f"{subject}: {said}", status, code)
