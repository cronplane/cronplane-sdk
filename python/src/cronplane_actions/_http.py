"""An HTTP client for actions, on the standard library only.

On a worker that runs the steps of several customers
(`CRONPLANE_EGRESS=public`), it refuses every address that is not public
before it connects: the name is resolved once, every address it resolves to
is checked, and the connection goes to an address checked, so a second
resolution cannot change it (DNS rebinding). Each redirect is checked the
same way. TLS is verified against the name of the URL. An `http` URL goes to this
machine only, or to a host the step names in `network.plain`.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import ipaddress
import json
import re
import socket
import ssl
import tempfile
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TypeAlias, TypeVar
from urllib.parse import SplitResult, quote, urljoin, urlsplit

from ._errors import ActionError, EgressError, HttpConnectionError, HttpError
from ._json import JsonValue, parse
from ._network import AllowedHosts, IpAddress, check_plain

Resolve: TypeAlias = Callable[[str, int], Sequence[IpAddress]]
"""The addresses of a host name, for a port."""

Connect: TypeAlias = Callable[[IpAddress, int, float], socket.socket]
"""A TCP connection to an address and a port, within a timeout in seconds."""

_Body = TypeVar("_Body")

# The only status whose body is the file: 202 is not ready, 206 is a part of it.
_OK = 200

#: Every ASCII character: a URL keeps them as it writes them.
_ASCII = bytes(range(128)).decode()
#: What the URL standard of WHATWG keeps as it is in a path and in a query.
_PATH_SAFE = "".join(c for c in _ASCII[0x21:0x7F] if c not in '"#<>?^`{}')
_QUERY_SAFE = "".join(c for c in _ASCII[0x21:0x7F] if c not in "\"#<>'")
#: A URL with one of them is refused: libraries remove, encode or refuse them, each its way.
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


# What a download holds in memory at once.
_BLOCK = 64 << 10

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# A GET after them: 303 always, 301 and 302 after a POST (as browsers do).
_SEE_OTHER = 303
_MOVED = frozenset({301, 302})

# NAT64 (RFC 6052): the last 32 bits are an IPv4 address the gateway reaches.
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")

# Sent again to the same origin only.
_CREDENTIALS = frozenset({"authorization", "proxy-authorization", "cookie"})


class Egress(StrEnum):
    """The addresses the worker lets its steps reach."""

    ANY = "any"
    PUBLIC = "public"

    @classmethod
    def parse(cls, value: str | None) -> Egress:
        """`CRONPLANE_EGRESS`: unset is any; an unknown value is an error, never any."""
        if value is None:
            return cls.ANY
        try:
            return cls(value)
        except ValueError:
            known = ", ".join(e.value for e in cls)
            raise ActionError(f"CRONPLANE_EGRESS={value!r}: one of {known}, or unset") from None


def is_public(address: IpAddress) -> bool:
    """An address of the Internet: not private, loopback, link-local (cloud
    metadata), shared (CGNAT), multicast, reserved nor unspecified; an IPv6
    address carrying an IPv4 one (mapped, 6to4, NAT64) is judged on it."""
    if isinstance(address, ipaddress.IPv6Address):
        if address in _NAT64:
            return is_public(ipaddress.IPv4Address(int(address) & 0xFFFF_FFFF))
        carried = address.ipv4_mapped or address.sixtofour
        if carried is not None:
            return is_public(carried)
    return address.is_global and not address.is_multicast


def system_resolve(host: str, port: int) -> list[IpAddress]:
    """The addresses of `host`, in the order the system gives them."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise HttpConnectionError(f"{host}: the name does not resolve: {e}") from e
    addresses: list[IpAddress] = []
    for info in infos:
        address = ipaddress.ip_address(str(info[4][0]))
        if address not in addresses:
            addresses.append(address)
    return addresses


def system_connect(address: IpAddress, port: int, timeout: float) -> socket.socket:
    return socket.create_connection((str(address), port), timeout=timeout)


@dataclass(frozen=True)
class Response:
    """A response, read whole."""

    status: int
    #: Names in lower case; a repeated header holds its values joined by ", ".
    headers: Mapping[str, str]
    body: bytes
    #: The URL that answered, after redirects.
    url: str

    def text(self) -> str:
        """The body as UTF-8 text; a byte that is not UTF-8 reads as U+FFFD."""
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> JsonValue:
        try:
            return parse(self.body)
        # json reads a nested value by recursion.
        except (ValueError, RecursionError) as e:
            raise HttpError(f"{origin(urlsplit(self.url))}: the response is not JSON: {e}") from e


@dataclass(frozen=True)
class SavedFile:
    """A response written to a file."""

    size: int
    #: In lower-case hexadecimal.
    sha256: str
    #: Only when the download asks for it.
    sha512: str | None = None


@dataclass(frozen=True)
class Download:
    """The answer to a download."""

    status: int
    #: Names in lower case; a repeated header holds its values joined by ", ".
    headers: Mapping[str, str]
    #: The URL that answered, after redirects.
    url: str
    #: `None` when the status is not 200: the body is left unread.
    saved: SavedFile | None


@dataclass(frozen=True)
class Request:
    method: str
    url: str
    headers: Mapping[str, str]
    body: bytes | None
    #: The headers that carry a credential beside the standard ones, in lower case.
    credentials: frozenset[str] = frozenset()


@dataclass(frozen=True)
class HttpClient:
    """HTTP/1.1 requests within the worker's egress rule and the hosts the
    step may reach, redirects included. Each request has a
    timeout (per connection and read), a response size limit and a limit of
    redirects; no proxy is used."""

    egress: Egress
    #: The only hosts the step reaches; `None`: any host.
    allowed: AllowedHosts | None = None
    #: The hosts the step reaches in clear, beside this machine.
    plain: AllowedHosts | None = None
    timeout: float = 30.0
    max_body: int = 10 << 20
    max_redirects: int = 5
    #: CA certificates to trust instead of the system's (a server with its own CA).
    ca_file: str | None = None
    resolve: Resolve = field(default=system_resolve, repr=False)
    connect: Connect = field(default=system_connect, repr=False)

    def get(self, url: str, *, headers: Mapping[str, str] | None = None) -> Response:
        return self.request("GET", url, headers=headers)

    def post(self, url: str, body: bytes, *, headers: Mapping[str, str] | None = None) -> Response:
        return self.request("POST", url, headers=headers, body=body)

    def post_json(
        self, url: str, value: JsonValue, *, headers: Mapping[str, str] | None = None
    ) -> Response:
        body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        sent = {"content-type": "application/json", **(headers or {})}
        return self.request("POST", url, headers=sent, body=body)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        credentials: Collection[str] = (),
    ) -> Response:
        """`credentials` names the headers that carry one: a redirect to another origin
        drops them, as it drops `Authorization` and `Cookie`."""
        first = Request(method.upper(), url, dict(headers or {}), body, _lower(credentials))
        answer, received, at = self._follow(first, self._read)
        return Response(answer.status, _headers_of(answer), received, at)

    def download(  # noqa: PLR0913 # options, given by name
        self,
        url: str,
        to: Path,
        *,
        max_size: int,
        headers: Mapping[str, str] | None = None,
        sha512: bool = False,
        credentials: Collection[str] = (),
    ) -> Download:
        """Writes the response to `to` as it arrives."""

        def save(answer: http.client.HTTPResponse, parts: SplitResult) -> SavedFile | None:
            if answer.status != _OK:
                return None
            over = HttpError(f"{origin(parts)}: the download is over {max_size} bytes")
            if answer.length is not None and answer.length > max_size:
                raise over
            size = 0
            short, long = hashlib.sha256(), hashlib.sha512() if sha512 else None
            with _whole_file(to) as write:
                while block := answer.read(_BLOCK):
                    size += len(block)
                    if size > max_size:
                        raise over
                    short.update(block)
                    if long is not None:
                        long.update(block)
                    write(block)
                # read(n) gives a body cut before its Content-Length without an error.
                if answer.length:
                    raise HttpConnectionError(
                        f"GET {origin(parts)}: cut after {size} bytes, "
                        f"{answer.length} more expected"
                    )
            return SavedFile(size, short.hexdigest(), long.hexdigest() if long else None)

        first = Request("GET", url, dict(headers or {}), None, _lower(credentials))
        answer, saved, at = self._follow(first, save)
        return Download(answer.status, _headers_of(answer), at, saved)

    def _follow(
        self, first: Request, receive: Callable[[http.client.HTTPResponse, SplitResult], _Body]
    ) -> tuple[http.client.HTTPResponse, _Body, str]:
        """The answer after redirects, what `receive` made of its body, and the URL that gave it."""
        current = first
        # Same rule as the TypeScript library: the URL alone names the server and its certificate.
        if any(name.lower() == "host" for name in current.headers):
            raise HttpError(f"{origin(_target(first.url))}: the Host header comes from the URL")
        _check_headers(_target(first.url), current.headers)
        for _ in range(self.max_redirects + 1):
            answer, received = self._send(current, receive)
            # An empty one is left out, as Bun 1.2 and 1.3 do (http.client strips blanks first).
            locations = [v for v in answer.msg.get_all("location") or [] if v]
            if answer.status not in _REDIRECTS or not locations:
                return answer, received, current.url
            # OWS of RFC 9110, 5.5: around the value, not in it.
            location = locations[0].strip(" \t")
            # Some libraries join two Location with ", ": no place is sure. A URI has no space.
            if len(locations) > 1 or " " in location:
                raise HttpError(
                    f"{origin(urlsplit(current.url))}: the redirect gives no single URL"
                )
            # http.client reads each byte of a header as a character.
            current = follow_redirect(current, _encoded(location.encode("latin-1")), answer.status)
        if not self.max_redirects:
            raise HttpError(f"{origin(urlsplit(first.url))}: a redirect, which is not followed")
        raise HttpError(f"{origin(urlsplit(first.url))}: more than {self.max_redirects} redirects")

    def _read(self, answer: http.client.HTTPResponse, parts: SplitResult) -> bytes:
        body = answer.read(self.max_body + 1)
        # read(n) gives a body cut before its Content-Length without an error.
        if answer.length and len(body) <= self.max_body:
            raise http.client.IncompleteRead(body, answer.length)
        if len(body) > self.max_body:
            raise HttpError(f"{origin(parts)}: the response is over {self.max_body} bytes")
        return body

    def _send(
        self, request: Request, receive: Callable[[http.client.HTTPResponse, SplitResult], _Body]
    ) -> tuple[http.client.HTTPResponse, _Body]:
        parts = _target(request.url)
        if _CONTROL.search(request.url):
            # Its message would hold the path and the query.
            raise HttpError(f"{request.method} {origin(parts)}: the URL holds a control character")
        host = parts.hostname or ""
        port = _port(parts)
        if self.allowed is not None:
            self.allowed.check(host, port)
        addresses = self.resolve(host, port)
        if not addresses:
            raise HttpConnectionError(f"{host}: the name resolves to no address")
        if self.egress is Egress.PUBLIC:
            for address in addresses:
                if not is_public(address):
                    raise EgressError(
                        f"{host} resolves to {address}, not a public address: this worker "
                        "lets its steps reach public addresses only"
                    )
        if parts.scheme != "https":
            check_plain(host, port, addresses, self.plain)
        sock = self._open(addresses, host, port, parts.scheme)
        connection = (
            http.client.HTTPSConnection(host, port, timeout=self.timeout)
            if parts.scheme == "https"
            else http.client.HTTPConnection(host, port, timeout=self.timeout)
        )
        # The socket already goes to the address checked: no second resolution.
        connection.sock = sock
        connection.response_class = _WholeHead
        path = _request_target(parts)
        try:
            connection.request(request.method, path, body=request.body, headers=request.headers)
            # The connection leaves open an answer after which the server closes.
            with connection.getresponse() as answer:
                return answer, receive(answer, parts)
        except (OSError, http.client.HTTPException) as e:
            broken = (ConnectionError, TimeoutError, http.client.IncompleteRead)
            if isinstance(e, broken):
                raise HttpConnectionError(f"{request.method} {origin(parts)}: {e}") from e
            if isinstance(e, http.client.BadStatusLine | http.client.UnknownProtocol):
                # Their message quotes what the server sent, which may repeat the path.
                raise HttpError(
                    f"{request.method} {origin(parts)}: the answer is not HTTP"
                ) from None
            raise HttpError(f"{request.method} {origin(parts)}: {e}") from e
        finally:
            connection.close()

    def _open(
        self, addresses: Sequence[IpAddress], host: str, port: int, scheme: str
    ) -> socket.socket:
        failures: list[str] = []
        for address in addresses:
            try:
                sock = self.connect(address, port, self.timeout)
            except OSError as e:
                failures.append(f"{address}: {e}")
                continue
            if scheme != "https":
                return sock
            context = ssl.create_default_context(cafile=self.ca_file)
            try:
                return context.wrap_socket(sock, server_hostname=host)
            except OSError as e:
                sock.close()
                # A handshake cut, closed (close_notify included) or without answer is the
                # connection; a refused one is not.
                broken = isinstance(
                    e, ConnectionError | TimeoutError | ssl.SSLEOFError | ssl.SSLZeroReturnError
                )
                failed = HttpConnectionError if broken else HttpError
                raise failed(f"{host}: TLS: {e}") from e
        raise HttpConnectionError(f"{host}:{port}: no connection ({'; '.join(failures)})")


@contextmanager
def _whole_file(to: Path) -> Generator[Callable[[bytes], None]]:
    """What writes a file that takes the place of `to` once whole, or leaves nothing."""
    with _on_disk(to):
        # Unbuffered: each write meets the error of the disk, and none is left to the close.
        file = tempfile.NamedTemporaryFile(  # noqa: SIM115 # closed below, errors told apart
            dir=to.parent, prefix=".download-", delete=False, buffering=0
        )
    part = Path(file.name)

    def write(block: bytes) -> None:
        with _on_disk(to):
            left = memoryview(block)
            while left:
                left = left[file.write(left) :]

    try:
        with file:
            yield write
        with _on_disk(to):
            # A temporary file is for its user alone; the next steps read this one.
            part.chmod(0o644)
            part.replace(to)
    except BaseException:
        # A temporary file that stays does not hide the error.
        with suppress(OSError):
            part.unlink(missing_ok=True)
        raise


@contextmanager
def _on_disk(to: Path) -> Generator[None]:
    """An error of the disk is not one of the connection, which an action tries again."""
    try:
        yield
    except OSError as e:
        raise ActionError(f"{to}: cannot be written: {e}") from e


def _headers_of(answer: http.client.HTTPResponse) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name, value in answer.getheaders():
        key = name.lower()
        headers[key] = f"{headers[key]}, {value}" if key in headers else value
    return headers


class _HeadLines(io.BufferedReader):
    """The bytes of an answer, with the last line read of its head."""

    last = b""

    def readline(self, size: int | None = -1, /) -> bytes:
        self.last = super().readline(size)
        return self.last


class _WholeHead(http.client.HTTPResponse):
    """An answer cut in its headers is a lost connection: `http.client` takes the cut for
    the end of the headers, and the answer for one without a body."""

    def __init__(
        self,
        sock: socket.socket,
        debuglevel: int = 0,
        method: str | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(sock, debuglevel, method, url)
        self.fp.close()
        self._lines = _HeadLines(sock.makefile("rb", buffering=0))
        self.fp = self._lines

    def begin(self) -> None:
        super().begin()
        if self._lines.last not in (b"\r\n", b"\n"):
            self.close()
            raise ConnectionError("the answer is cut in its headers")


#: A field name is a token (RFC 9110, 5.1 and 5.6.2).
_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
#: Out of it, servers and libraries read a value each their way (RFC 9110, 5.5).
_VALUE = re.compile(r"[\t\x20-\x7e]*")


def _check_headers(target: SplitResult, headers: Mapping[str, str]) -> None:
    """`HttpError` for a header no library sends; never with its value, which may be a secret."""
    for name, value in headers.items():
        if _NAME.fullmatch(name) is None:
            shown = json.dumps(name, ensure_ascii=False)
            raise HttpError(f"{origin(target)}: {shown} is not the name of a header")
        if _VALUE.fullmatch(value) is None:
            raise HttpError(
                f"{origin(target)}: the header {name}: "
                "a value holds printable ASCII characters only"
            )


def _request_target(parts: SplitResult) -> str:
    """The path and the query, encoded as the URL standard of WHATWG encodes them."""
    # A backslash in the path is a slash for an http(s) URL.
    path = quote((parts.path or "/").replace("\\", "/"), safe=_PATH_SAFE)
    query = quote(parts.query, safe=_QUERY_SAFE)
    return f"{path}?{query}" if parts.query else path


def _encoded(target: str | bytes) -> str:
    """`target` with what is out of ASCII in percent-encoded UTF-8, or in its own bytes."""
    return quote(target, safe=_ASCII)


def _lower(names: Collection[str]) -> frozenset[str]:
    return frozenset(name.lower() for name in names)


def _target(url: str) -> SplitResult:
    """`url` split, when it is an absolute http(s) URL without credentials, of a valid port."""
    try:
        parts = urlsplit(url)
    except ValueError as e:
        raise HttpError("not a URL") from e
    if parts.scheme not in ("http", "https"):
        raise HttpError(f"{parts.scheme}: an http or https URL is expected")
    if not parts.hostname:
        raise HttpError("the URL has no host")
    if parts.username is not None or parts.password is not None:
        raise HttpError(f"{parts.hostname}: credentials in the URL: pass them in a header")
    _port(parts)
    return parts


def origin(parts: SplitResult) -> str:
    """The origin of a URL, for an error: its path and its query may carry a secret."""
    name = parts.hostname or ""
    host = f"{parts.scheme}://[{name}]" if ":" in name else f"{parts.scheme}://{name}"
    port = parts.port
    return host if port in (None, _default_port(parts.scheme)) else f"{host}:{port}"


def _port(parts: SplitResult) -> int:
    try:
        port = parts.port
    except ValueError:
        # Its message quotes the port, which may be a secret typed in the wrong place.
        raise HttpError(f"{parts.hostname}: the port is not a number from 0 to 65535") from None
    return _default_port(parts.scheme) if port is None else port


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def follow_redirect(current: Request, location: str, status: int) -> Request:
    """The request a redirect asks for. It never goes from https to http;
    credentials go to the same origin only; 303, and 301 or 302 after a
    POST, become a GET without a body."""
    old = urlsplit(current.url)
    # A backslash before the query is a slash in an http(s) URL (WHATWG), host part included.
    end = min((i for i in (location.find("?"), location.find("#")) if i != -1), default=None)
    location = location[:end].replace("\\", "/") + (location[end:] if end is not None else "")
    try:
        target = urljoin(current.url, location)
    except ValueError:
        # Its message may hold the URL.
        raise HttpError(f"{origin(old)}: redirected to what is not a URL") from None
    new = _target(target)
    if old.scheme == "https" and new.scheme != "https":
        raise HttpError(f"{origin(old)}: redirected to {origin(new)}, from https to http")
    method, body = current.method, current.body
    headers = dict(current.headers)
    if status == _SEE_OTHER or (status in _MOVED and method == "POST"):
        method = "HEAD" if method == "HEAD" else "GET"
        body = None
        headers = {
            k: v for k, v in headers.items() if k.lower() not in ("content-type", "content-length")
        }
    if (old.scheme, old.hostname, _port(old)) != (new.scheme, new.hostname, _port(new)):
        secret = _CREDENTIALS | current.credentials
        headers = {k: v for k, v in headers.items() if k.lower() not in secret}
    return Request(method, target, headers, body, current.credentials)
