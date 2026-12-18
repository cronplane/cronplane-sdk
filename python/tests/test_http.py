"""The HTTP client and its guard against SSRF on a shared worker."""

from __future__ import annotations

import ipaddress
import re
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from cronplane_actions import (
    ActionError,
    AllowedHosts,
    Egress,
    EgressError,
    HttpClient,
    HttpConnectionError,
    HttpError,
    Response,
    is_public,
)
from cronplane_actions._http import IpAddress, Request, follow_redirect, origin

from .conftest import OK, Server, answering


@pytest.mark.parametrize(
    "address",
    [
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "127.0.0.1",
        "169.254.169.254",  # cloud metadata
        "100.100.100.200",  # CGNAT, a cloud's metadata
        "0.0.0.0",  # noqa: S104 # the address under test, never bound
        "224.0.0.1",
        "::1",
        "fd00:ec2::254",  # cloud metadata over IPv6
        "fe80::1",
        "::ffff:127.0.0.1",  # IPv4-mapped
        "2002:a9fe:a9fe::1",  # 6to4 carrying 169.254.169.254
        "64:ff9b::a9fe:a9fe",  # NAT64 carrying 169.254.169.254
        "ff02::1",
    ],
)
def test_an_address_out_of_the_internet_is_not_public(address: str) -> None:
    assert not is_public(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    "address",
    ["1.1.1.1", "2606:4700:4700::1111", "64:ff9b::101:101", "::ffff:1.1.1.1", "2002:101:101::1"],
)
def test_an_address_of_the_internet_is_public(address: str) -> None:
    assert is_public(ipaddress.ip_address(address))


def resolver(names: dict[str, list[str]]):  # noqa: ANN201 # a function of the HttpClient's type
    def resolve(host: str, _port: int) -> Sequence[IpAddress]:
        return [ipaddress.ip_address(a) for a in names.get(host, [])]

    return resolve


def to_local(server: Server, attempts: list[str]):  # noqa: ANN201
    """Connects every checked address to the local server, recording it."""

    def connect(address: IpAddress, _port: int, timeout: float) -> socket.socket:
        attempts.append(str(address))
        return socket.create_connection(("127.0.0.1", server.port), timeout=timeout)

    return connect


def test_any_address_on_a_worker_of_the_customer(server: Server) -> None:
    server.routes["/item"] = (200, {"content-type": "application/json", "x-id": "7"}, b'{"n": 1}')
    response = HttpClient(Egress.ANY).get(
        server.url("/item"), headers={"accept": "application/json"}
    )
    assert (response.status, response.json(), response.headers["x-id"]) == (200, {"n": 1}, "7")
    assert response.text() == '{"n": 1}'
    assert server.seen[0].headers["accept"] == "application/json"


def test_a_private_address_is_refused_before_connecting(server: Server) -> None:
    with pytest.raises(EgressError, match=re.escape("127.0.0.1, not a public address")):
        HttpClient(Egress.PUBLIC).get(server.url("/item"))
    assert server.seen == []


def test_a_name_resolving_to_one_private_address_among_public_ones_is_refused(
    server: Server,
) -> None:
    attempts: list[str] = []
    client = HttpClient(
        Egress.PUBLIC,
        resolve=resolver({"rebind.test": ["1.1.1.1", "10.0.0.5"]}),
        connect=to_local(server, attempts),
    )
    with pytest.raises(EgressError, match=re.escape("10.0.0.5")):
        client.get("http://rebind.test/")
    assert attempts == []


def test_a_redirect_to_the_metadata_address_is_checked_again(server: Server) -> None:
    server.routes["/start"] = (302, {"location": "http://metadata.test/latest/"}, b"")
    attempts: list[str] = []
    client = HttpClient(
        Egress.PUBLIC,
        plain=AllowedHosts.parse("api.test"),
        resolve=resolver({"api.test": ["1.1.1.1"], "metadata.test": ["169.254.169.254"]}),
        connect=to_local(server, attempts),
    )
    with pytest.raises(EgressError, match=re.escape("169.254.169.254")):
        client.get("http://api.test/start")
    assert attempts == ["1.1.1.1"], "connected to the checked address only"


def test_credentials_follow_a_redirect_to_the_same_origin_only(server: Server) -> None:
    server.routes["/here"] = (302, {"location": "/end"}, b"")
    server.routes["/away"] = (307, {"location": f"http://b.test:{server.port}/end"}, b"")
    server.routes["/end"] = (200, {}, b"done")
    client = HttpClient(
        Egress.ANY,
        resolve=resolver({"a.test": ["127.0.0.1"], "b.test": ["127.0.0.1"]}),
    )
    secret = {"authorization": "Bearer s3cr3t", "cookie": "id=1", "accept": "*/*"}
    assert client.get(f"http://a.test:{server.port}/here", headers=secret).text() == "done"
    assert server.seen[1].headers["authorization"] == "Bearer s3cr3t"
    client.get(f"http://a.test:{server.port}/away", headers=secret)
    kept = server.seen[3].headers
    assert ("authorization" in kept, "cookie" in kept, kept["accept"]) == (False, False, "*/*")


@pytest.mark.parametrize(
    ("to", "kept"),
    [
        ("http://a.test/end", True),
        ("http://a.test:80/end", True),
        ("http://b.test/end", False),
        ("http://a.test:81/end", False),
        ("https://a.test/end", False),
    ],
    ids=["same origin", "same port, written", "host", "port", "scheme"],
)
def test_a_header_named_as_a_credential_goes_to_the_same_origin_only(to: str, kept: bool) -> None:
    sent = {"PRIVATE-TOKEN": "s3cr3t", "accept": "*/*"}
    request = Request("GET", "http://a.test/start", sent, None, frozenset({"private-token"}))
    followed = follow_redirect(request, to, 302).headers
    assert ("PRIVATE-TOKEN" in followed, followed["accept"]) == (kept, "*/*")


def test_a_post_redirected_by_303_becomes_a_get_without_body(server: Server) -> None:
    server.routes["/form"] = (303, {"location": "/result"}, b"")
    server.routes["/result"] = (200, {}, b"ok")
    response = HttpClient(Egress.ANY).post_json(server.url("/form"), {"a": 1})
    assert response.url == server.url("/result")
    assert [(s.method, s.body) for s in server.seen] == [("POST", b'{"a": 1}'), ("GET", b"")]


@pytest.mark.parametrize(
    ("method", "status", "then", "body"),
    [
        ("POST", 301, "GET", None),
        ("POST", 302, "GET", None),
        ("POST", 303, "GET", None),
        ("POST", 307, "POST", b"{}"),
        ("POST", 308, "POST", b"{}"),
        ("PUT", 302, "PUT", b"{}"),
        ("PUT", 303, "GET", None),
    ],
)
def test_a_redirect_keeps_the_body_or_becomes_a_get(
    method: str, status: int, then: str, body: bytes | None
) -> None:
    sent = {"Content-Type": "application/json", "Content-Length": "2", "accept": "*/*"}
    request = Request(method, "http://a.test/", sent, b"{}")
    followed = follow_redirect(request, "/end", status)
    assert (followed.method, followed.body) == (then, body)
    assert followed.headers == (sent if body else {"accept": "*/*"})


def test_a_repeated_header_holds_its_values_joined() -> None:
    with answering(b"HTTP/1.1 200 OK\r\nVia: a\r\nVia: b\r\nContent-Length: 0\r\n\r\n") as url:
        assert HttpClient(Egress.ANY).get(url).headers["via"] == "a, b"


def test_redirects_are_limited(server: Server) -> None:
    server.routes["/loop"] = (302, {"location": "/loop"}, b"")
    with pytest.raises(HttpError, match="more than 2 redirects"):
        HttpClient(Egress.ANY, max_redirects=2).get(server.url("/loop"))
    assert len(server.seen) == 3


def test_a_response_over_the_limit_is_refused(server: Server) -> None:
    server.routes["/big"] = (200, {}, b"x" * 20)
    with pytest.raises(HttpError, match="over 10 bytes"):
        HttpClient(Egress.ANY, max_body=10).get(server.url("/big"))
    assert HttpClient(Egress.ANY, max_body=20).get(server.url("/big")).body == b"x" * 20


def test_a_response_that_is_not_json_says_so(server: Server) -> None:
    server.routes["/text"] = (200, {}, b"hello")
    with pytest.raises(HttpError, match="the response is not JSON"):
        HttpClient(Egress.ANY).get(server.url("/text")).json()


def test_a_header_line_too_long_fails_without_being_tried_again() -> None:
    long_header = b"HTTP/1.1 200 OK\r\nX-Long: " + b"a" * 70_000 + b"\r\n\r\n"
    with answering(long_header) as url, pytest.raises(HttpError) as failed:
        HttpClient(Egress.ANY).get(url)
    assert not isinstance(failed.value, HttpConnectionError)
    assert "header line" in str(failed.value)


def test_a_json_too_deep_to_read_is_not_json() -> None:
    nested = b"[" * 200_000 + b"]" * 200_000
    with pytest.raises(HttpError, match=re.escape("http://api.test: the response is not JSON: ")):
        Response(200, {}, nested, "http://api.test/").json()


def test_a_post_sends_its_body(server: Server) -> None:
    server.routes["/raw"] = (201, {}, b"")
    response = HttpClient(Egress.ANY).post(server.url("/raw"), b"payload", headers={"x-a": "1"})
    assert (response.status, server.seen[0].body, server.seen[0].headers["x-a"]) == (
        201,
        b"payload",
        "1",
    )


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("ftp://example.com/", "an http or https URL is expected"),
        ("http:///path", "the URL has no host"),
        ("https://user:pass@example.com/", "credentials in the URL"),
        ("https://:pass@example.com/", "credentials in the URL"),
        ("https://user@example.com/", "credentials in the URL"),
        ("http://example.com:99999/", "the port is not a number from 0 to 65535"),
    ],
)
def test_an_unusable_url_is_refused_before_resolving(url: str, message: str) -> None:
    resolved: list[str] = []

    def resolve(host: str, _port: int) -> Sequence[IpAddress]:
        resolved.append(host)
        return []

    with pytest.raises(HttpError, match=message):
        HttpClient(Egress.ANY, resolve=resolve).get(url)
    assert resolved == []


@pytest.mark.parametrize("name", ["Host", "host", "HOST"])
def test_a_host_header_is_refused_before_resolving_as_the_url_sets_it(name: str) -> None:
    resolved: list[str] = []

    def resolve(host: str, _port: int) -> Sequence[IpAddress]:
        resolved.append(host)
        return []

    with pytest.raises(HttpError) as failed:
        HttpClient(Egress.ANY, resolve=resolve).get(
            "https://api.test/s?token=secret", headers={name: "other.test"}
        )
    assert str(failed.value) == "https://api.test: the Host header comes from the URL"
    assert resolved == []


def test_a_name_without_address_or_connection_fails_with_its_name(server: Server) -> None:
    with pytest.raises(HttpError, match="resolves to no address"):
        HttpClient(Egress.ANY, resolve=resolver({})).get("http://nowhere.test/")
    with pytest.raises(HttpError, match="the name does not resolve"):
        HttpClient(Egress.ANY).get("http://nowhere.invalid/")

    def refuse(_address: IpAddress, _port: int, _timeout: float) -> socket.socket:
        raise ConnectionRefusedError("refused")

    client = HttpClient(Egress.ANY, resolve=resolver({"down.test": ["127.0.0.1"]}), connect=refuse)
    with pytest.raises(HttpError, match=r"down.test:80: no connection \(127.0.0.1: refused\)"):
        client.get("http://down.test/")


def test_a_refused_connection_is_a_connection_error() -> None:
    client = HttpClient(
        Egress.ANY, resolve=resolver({"down.test": ["127.0.0.1"]}), connect=_refused
    )
    with pytest.raises(HttpConnectionError, match=re.escape("down.test:80: no connection")):
        client.get("http://down.test/")


def test_a_connection_refused_on_each_address_names_every_address() -> None:
    client = HttpClient(
        Egress.ANY,
        resolve=resolver({"down.test": ["127.0.0.1", "127.0.0.2"]}),
        connect=_refused,
    )
    with pytest.raises(HttpConnectionError) as failure:
        client.get("http://down.test/")
    assert str(failure.value) == (
        "down.test:80: no connection (127.0.0.1: refused; 127.0.0.2: refused)"
    )


def test_a_name_that_does_not_resolve_is_a_connection_error() -> None:
    with pytest.raises(
        HttpConnectionError, match=re.escape("nowhere.invalid: the name does not resolve")
    ):
        HttpClient(Egress.ANY).get("http://nowhere.invalid/")


def test_a_name_without_address_is_a_connection_error() -> None:
    with pytest.raises(
        HttpConnectionError, match=re.escape("nowhere.test: the name resolves to no address")
    ):
        HttpClient(Egress.ANY, resolve=resolver({})).get("http://nowhere.test/")


def test_a_connection_closed_without_an_answer_is_a_connection_error() -> None:
    with (
        answering(b"") as url,
        pytest.raises(HttpConnectionError, match=re.escape("GET http://127.0.0.1")),
    ):
        HttpClient(Egress.ANY).get(url)


def test_a_body_cut_before_its_length_is_a_connection_error() -> None:
    cut = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc"
    with (
        answering(cut) as url,
        pytest.raises(HttpConnectionError, match=re.escape("GET http://127.0.0.1")),
    ):
        HttpClient(Egress.ANY).get(url)


def test_a_body_cut_before_its_length_tells_the_bytes_read_and_expected() -> None:
    cut = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc"
    with answering(cut) as url, pytest.raises(HttpConnectionError) as failure:
        HttpClient(Egress.ANY).get(url)
    assert str(failure.value).endswith(": IncompleteRead(3 bytes read, 7 more expected)")


def test_an_unreadable_status_line_is_no_connection_error() -> None:
    with answering(b"HELLO\r\n\r\n") as url, pytest.raises(HttpError) as failure:
        HttpClient(Egress.ANY).get(url)
    assert not isinstance(failure.value, HttpConnectionError)
    assert "GET http://127.0.0.1" in str(failure.value)


def test_no_answer_in_time_is_a_connection_error() -> None:
    with (
        answering(b"", silent=True) as url,
        pytest.raises(HttpConnectionError, match=re.escape("GET http://127.0.0.1")),
    ):
        HttpClient(Egress.ANY, timeout=0.2).get(url)


def test_a_body_cut_at_the_limit_before_its_length_is_a_connection_error() -> None:
    cut = b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\n0123456789"
    with answering(cut) as url, pytest.raises(HttpConnectionError):
        HttpClient(Egress.ANY, max_body=10).get(url)


def test_silence_in_the_middle_of_the_body_is_a_connection_error() -> None:
    start = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc"
    with (
        answering(start, silent=True) as url,
        pytest.raises(HttpConnectionError, match=re.escape("GET http://127.0.0.1")),
    ):
        HttpClient(Egress.ANY, timeout=0.2).get(url)


def test_a_connection_not_made_in_time_is_a_connection_error() -> None:
    def too_slow(_address: IpAddress, _port: int, _timeout: float) -> socket.socket:
        raise TimeoutError("timed out")

    client = HttpClient(
        Egress.ANY, resolve=resolver({"slow.test": ["127.0.0.1"]}), connect=too_slow
    )
    with pytest.raises(
        HttpConnectionError, match=r"slow.test:80: no connection \(127.0.0.1: timed out\)"
    ):
        client.get("http://slow.test/")


def test_tls_is_verified_against_the_name(server: Server) -> None:
    server.routes["/"] = (200, {}, b"plain")
    client = HttpClient(Egress.ANY, resolve=resolver({"api.test": ["127.0.0.1"]}))
    with pytest.raises(HttpError, match=re.escape("api.test: TLS")):
        client.get(f"https://api.test:{server.port}/")


def test_a_tls_failure_is_no_connection_error(server: Server) -> None:
    client = HttpClient(Egress.ANY, resolve=resolver({"api.test": ["127.0.0.1"]}))
    with pytest.raises(HttpError) as failure:
        client.get(f"https://api.test:{server.port}/")
    assert not isinstance(failure.value, HttpConnectionError)


def test_a_redirect_never_goes_from_https_to_http() -> None:
    request = Request("GET", "https://api.test/a", {}, None)
    with pytest.raises(HttpError, match="from https to http"):
        follow_redirect(request, "http://api.test/b", 302)
    assert follow_redirect(request, "/b", 301).url == "https://api.test/b"


@pytest.mark.parametrize(
    ("location", "kept"),
    [("https://api.test:443/b", True), ("https://api.test:80/b", False)],
)
def test_an_https_url_without_port_is_the_origin_of_port_443(location: str, kept: bool) -> None:
    request = Request("GET", "https://api.test/a", {"authorization": "Bearer s3cr3t"}, None)
    assert ("authorization" in follow_redirect(request, location, 302).headers) is kept


def test_a_head_redirected_by_303_stays_a_head() -> None:
    request = Request("HEAD", "http://api.test/a", {"content-type": "text/plain"}, None)
    followed = follow_redirect(request, "/b", 303)
    assert (followed.method, followed.headers) == ("HEAD", {})


def test_a_server_closing_without_answer_fails_with_the_method_and_the_origin_only() -> None:
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def hang_up(_address: IpAddress, _port: int, timeout: float) -> socket.socket:
        client = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        accepted, _ = listener.accept()
        accepted.close()
        return client

    client = HttpClient(Egress.ANY, resolve=resolver({"api.test": ["127.0.0.1"]}), connect=hang_up)
    with pytest.raises(HttpError) as failed:
        client.get("http://api.test/hooks/s3cr3t?sig=s3cr3t")
    listener.close()
    assert str(failed.value).startswith("GET http://api.test: ")
    assert "s3cr3t" not in str(failed.value)


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("http://api.test:8080/hooks/s3cr3t", "http://api.test:8080"),
        ("https://api.test:443/hooks/s3cr3t", "https://api.test"),
        ("http://api.test:80/hooks/s3cr3t", "http://api.test"),
        ("https://api.test:80/hooks/s3cr3t", "https://api.test:80"),
    ],
)
def test_the_origin_shows_a_port_only_when_it_is_not_the_default(url: str, shown: str) -> None:
    assert origin(urlsplit(url)) == shown


def test_the_origin_keeps_the_brackets_of_an_ipv6_address() -> None:
    assert origin(urlsplit("http://[2001:db8::1]:8080/hooks/s3cr3t")) == "http://[2001:db8::1]:8080"


#: A path and a query that carry a secret, as the URL of a webhook does.
SECRET_PATH = "/hooks/s3cr3t?sig=s3cr3t"  # noqa: S105 # a fake secret, under test


def failure(request: Callable[[], object]) -> str:
    """The message of the `HttpError` that `request` fails with."""
    with pytest.raises(HttpError) as failed:
        request()
    return str(failed.value)


def test_a_response_over_the_limit_fails_with_the_origin_only(server: Server) -> None:
    server.routes[SECRET_PATH] = (200, {}, b"x" * 20)
    client = HttpClient(Egress.ANY, max_body=10)
    error = failure(lambda: client.get(server.url(SECRET_PATH)))
    assert error == f"http://127.0.0.1:{server.port}: the response is over 10 bytes"


def test_a_response_that_is_not_json_fails_with_the_origin_only(server: Server) -> None:
    server.routes[SECRET_PATH] = (200, {}, b"hello")
    response = HttpClient(Egress.ANY).get(server.url(SECRET_PATH))
    error = failure(response.json)
    assert error.startswith(f"http://127.0.0.1:{server.port}: the response is not JSON: ")
    assert "s3cr3t" not in error


def test_too_many_redirects_fail_with_the_origin_only(server: Server) -> None:
    server.routes[SECRET_PATH] = (302, {"location": SECRET_PATH}, b"")
    client = HttpClient(Egress.ANY, max_redirects=2)
    error = failure(lambda: client.get(server.url(SECRET_PATH)))
    assert error == f"http://127.0.0.1:{server.port}: more than 2 redirects"


def test_a_redirect_from_https_to_http_fails_with_both_origins_only() -> None:
    request = Request("GET", f"https://api.test{SECRET_PATH}", {}, None)
    error = failure(lambda: follow_redirect(request, f"http://other.test{SECRET_PATH}", 302))
    assert error == "https://api.test: redirected to http://other.test, from https to http"


def test_a_url_with_a_control_character_fails_with_the_origin_only_and_no_cause(
    server: Server,
) -> None:
    with pytest.raises(HttpError) as failed:
        HttpClient(Egress.ANY).get(server.url(f"{SECRET_PATH}\x01more"))
    assert str(failed.value) == (
        f"GET http://127.0.0.1:{server.port}: the URL holds a control character"
    )
    assert failed.value.__cause__ is None


def test_a_port_out_of_range_fails_with_the_host_only() -> None:
    error = failure(lambda: HttpClient(Egress.ANY).get(f"http://api.test:99999{SECRET_PATH}"))
    assert error.startswith("api.test: ")
    assert "s3cr3t" not in error


def test_a_scheme_other_than_http_fails_with_the_scheme_only() -> None:
    error = failure(lambda: HttpClient(Egress.ANY).get(f"ftp://api.test{SECRET_PATH}"))
    assert error == "ftp: an http or https URL is expected"


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (f"http://{SECRET_PATH}", "the URL has no host"),
        (f"http://[s3cr3t{SECRET_PATH}", "not a URL"),
    ],
)
def test_a_url_without_a_host_or_not_a_url_fails_without_any_of_it(url: str, message: str) -> None:
    assert failure(lambda: HttpClient(Egress.ANY).get(url)) == message


def _refused(_address: IpAddress, _port: int, _timeout: float) -> socket.socket:
    raise ConnectionRefusedError("refused")


def _to_tls(server: Server) -> Callable[[], object]:
    server.routes[SECRET_PATH] = (200, {}, b"plain")
    client = HttpClient(Egress.ANY, resolve=resolver({"api.test": ["127.0.0.1"]}))
    return lambda: client.get(f"https://api.test:{server.port}{SECRET_PATH}")


def _tls_without_answer(_server: Server) -> Callable[[], object]:
    def request() -> object:
        with answering(b"", silent=True) as url:
            client = HttpClient(
                Egress.ANY, timeout=0.2, resolve=resolver({"api.test": ["127.0.0.1"]})
            )
            return client.get(f"https://api.test:{urlsplit(url).port}{SECRET_PATH}")

    return request


def _tls_cut(_server: Server) -> Callable[[], object]:
    return _tls_ended(reset=True)


def _tls_closed(_server: Server) -> Callable[[], object]:
    return _tls_ended(reset=False)


def _tls_close_notify(_server: Server) -> Callable[[], object]:
    return _tls_ended(reset=False, says=CLOSE_NOTIFY)


#: The TLS alert close_notify, at the warning level, in a TLS 1.2 record.
CLOSE_NOTIFY = b"\x15\x03\x03\x00\x02\x01\x00"


def _tls_ended(*, reset: bool, says: bytes = b"") -> Callable[[], object]:
    """A request to a server that reads the TLS hello, sends `says`, then closes: by a reset
    or cleanly."""

    def request() -> object:
        listener = socket.create_server(("127.0.0.1", 0))

        def cut() -> None:
            connection, _ = listener.accept()
            connection.recv(65536)
            connection.sendall(says)
            if reset:
                # No lingering: closing sends a reset.
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            connection.close()

        thread = threading.Thread(target=cut)
        thread.start()
        try:
            client = HttpClient(Egress.ANY, resolve=resolver({"api.test": ["127.0.0.1"]}))
            return client.get(f"https://api.test:{listener.getsockname()[1]}{SECRET_PATH}")
        finally:
            thread.join()
            listener.close()

    return request


def _over_limit(server: Server) -> Callable[[], object]:
    server.routes[SECRET_PATH] = (200, {}, b"x" * 20)
    return lambda: HttpClient(Egress.ANY, max_body=10).get(server.url(SECRET_PATH))


def _not_json(server: Server) -> Callable[[], object]:
    server.routes[SECRET_PATH] = (200, {}, b"hello")
    return lambda: HttpClient(Egress.ANY).get(server.url(SECRET_PATH)).json()


def _redirect_loop(server: Server) -> Callable[[], object]:
    server.routes[SECRET_PATH] = (302, {"location": SECRET_PATH}, b"")
    return lambda: HttpClient(Egress.ANY, max_redirects=1).get(server.url(SECRET_PATH))


def _to_http(server: Server) -> Callable[[], object]:
    request = Request("GET", f"https://api.test{SECRET_PATH}", {}, None)
    return lambda: follow_redirect(request, server.url(SECRET_PATH), 302)


def _answer(answer: bytes) -> Callable[[Server], Callable[[], object]]:
    """A request to a server that gives `answer`."""

    def request() -> object:
        with answering(answer) as url:
            return HttpClient(Egress.ANY).get(f"{url}{SECRET_PATH.removeprefix('/')}")

    return lambda _server: request


def _redirect_to(location: str) -> Callable[[Server], Callable[[], object]]:
    request = Request("GET", f"https://api.test{SECRET_PATH}", {}, None)
    return lambda _server: lambda: follow_redirect(request, location, 302)


def _get(client: HttpClient, url: str) -> Callable[[Server], Callable[[], object]]:
    return lambda _server: lambda: client.get(url)


def _download(answer: bytes) -> Callable[[Server], Callable[[], object]]:
    """A download of 10 bytes at most from a server that gives `answer`."""

    def request() -> object:
        with answering(answer) as url, tempfile.TemporaryDirectory() as folder:
            return HttpClient(Egress.ANY).download(
                f"{url}{SECRET_PATH.removeprefix('/')}", Path(folder) / "f", max_size=10
            )

    return lambda _server: request


#: Every way the client fails, each with a secret in the path and the query.
FAILURES: dict[str, Callable[[Server], Callable[[], object]]] = {
    "no address": _get(
        HttpClient(Egress.ANY, resolve=resolver({})), f"http://api.test{SECRET_PATH}"
    ),
    "no connection": _get(
        HttpClient(Egress.ANY, resolve=resolver({"api.test": ["127.0.0.1"]}), connect=_refused),
        f"http://api.test{SECRET_PATH}",
    ),
    "TLS": _to_tls,
    "TLS without answer": _tls_without_answer,
    "TLS cut": _tls_cut,
    "TLS closed": _tls_closed,
    "TLS close_notify": _tls_close_notify,
    "over the limit": _over_limit,
    "download over the limit": _download(b"HTTP/1.1 200 OK\r\n\r\n0123456789A"),
    "download announced over the limit": _download(OK % 11),
    "download cut": _download(OK % 10 + b"abc"),
    "not JSON": _not_json,
    "too many redirects": _redirect_loop,
    "https to http": _to_http,
    "redirect to a port out of range": _redirect_to(f"http://other.test:99999{SECRET_PATH}"),
    "redirect to a port not a number": _redirect_to(f"http://other.test:abc{SECRET_PATH}"),
    "redirect to a port that is a secret": _redirect_to("http://other.test:s3cr3t/"),
    "port that is a secret": _get(HttpClient(Egress.ANY), "http://api.test:s3cr3t/"),
    "not HTTP": _answer(b"GET /s3cr3t is not for me\r\n\r\n"),
    "port out of range": _get(HttpClient(Egress.ANY), f"http://api.test:99999{SECRET_PATH}"),
    "not http": _get(HttpClient(Egress.ANY), f"ftp://api.test{SECRET_PATH}"),
    "no host": _get(HttpClient(Egress.ANY), f"http://{SECRET_PATH}"),
    "not a URL": _get(HttpClient(Egress.ANY), f"http://[s3cr3t{SECRET_PATH}"),
    "credentials": _get(HttpClient(Egress.ANY), f"http://user:pass@api.test{SECRET_PATH}"),
    "not an allowed host": _get(
        HttpClient(Egress.ANY, AllowedHosts.parse("other.test")), f"http://api.test{SECRET_PATH}"
    ),
    "not a public address": _get(
        HttpClient(Egress.PUBLIC, resolve=resolver({"api.test": ["10.0.0.5"]})),
        f"http://api.test{SECRET_PATH}",
    ),
}


@pytest.mark.parametrize("name", FAILURES)
def test_no_failure_of_the_client_shows_the_path_or_the_query(name: str, server: Server) -> None:
    request = FAILURES[name](server)
    with pytest.raises(ActionError) as failed:
        request()
    assert "s3cr3t" not in str(failed.value)


#: The failures an action can try again: the connection, never the request or the answer.
CONNECTION_FAILURES = {
    "no address",
    "no connection",
    "TLS without answer",
    "TLS cut",
    "TLS closed",
    "TLS close_notify",
    "download cut",
}


@pytest.mark.parametrize("name", FAILURES)
def test_only_a_failure_of_the_connection_is_a_connection_error(name: str, server: Server) -> None:
    with pytest.raises(ActionError) as failed:
        FAILURES[name](server)()
    assert isinstance(failed.value, HttpConnectionError) == (name in CONNECTION_FAILURES)


@contextmanager
def tls_server(folder: Path, san: str) -> Generator[tuple[int, str]]:
    """A TLS server on 127.0.0.1, whose certificate is for `san`, that answers one request:
    its port and the file a client trusts it through."""
    key, cert = folder / "key.pem", folder / "cert.pem"
    subprocess.run(  # noqa: S603 - a fixed command
        [
            *("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"),
            *("-subj", "/CN=server", "-addext", f"subjectAltName={san}"),
            *("-keyout", str(key), "-out", str(cert)),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    listener = socket.create_server(("127.0.0.1", 0))
    # A client that fails before it connects leaves no request to wait for.
    listener.settimeout(5)

    def serve() -> None:
        try:
            connection, _ = listener.accept()
            with context.wrap_socket(connection, server_side=True) as tls:
                tls.recv(65536)
                tls.sendall(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok")
        except OSError:
            return  # a refused handshake or no client: the test reads the client side

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        yield listener.getsockname()[1], str(cert)
    finally:
        thread.join()
        listener.close()


def _client(ca_file: str) -> HttpClient:
    names = {"api.test": ["127.0.0.1"], "127.0.0.1": ["127.0.0.1"]}
    return HttpClient(Egress.ANY, ca_file=ca_file, resolve=resolver(names))


def test_https_reaches_a_server_whose_certificate_names_the_address(tmp_path: Path) -> None:
    with tls_server(tmp_path, "IP:127.0.0.1") as (port, ca_file):
        assert _client(ca_file).get(f"https://127.0.0.1:{port}/").status == 200


@pytest.mark.parametrize(
    ("san", "host"), [("DNS:other.test", "api.test"), ("IP:127.0.0.2", "127.0.0.1")]
)
def test_https_refuses_a_certificate_for_another_name_or_address(
    tmp_path: Path, san: str, host: str
) -> None:
    with tls_server(tmp_path, san) as (port, ca_file), pytest.raises(HttpError) as failed:
        _client(ca_file).get(f"https://{host}:{port}/")
    assert not isinstance(failed.value, HttpConnectionError)


@pytest.mark.parametrize("download", [False, True], ids=["request", "download"])
def test_a_credential_dropped_by_a_redirect_does_not_come_back(
    download: bool, server: Server, tmp_path: Path
) -> None:
    server.routes["/1"] = (302, {"location": "/2"}, b"")
    server.routes["/2"] = (302, {"location": f"http://b.test:{server.port}/3"}, b"")
    server.routes["/3"] = (302, {"location": f"http://a.test:{server.port}/4"}, b"")
    server.routes["/4"] = (200, {}, b"done")
    client = HttpClient(
        Egress.ANY, resolve=resolver({"a.test": ["127.0.0.1"], "b.test": ["127.0.0.1"]})
    )
    url, sent, named = f"http://a.test:{server.port}/1", {"X-Key": "s3cr3t"}, ["X-Key"]
    if download:
        client.download(url, tmp_path / "f", max_size=10, headers=sent, credentials=named)
    else:
        client.request("GET", url, headers=sent, credentials=named)
    assert ["X-Key" in seen.headers for seen in server.seen] == [True, True, False, False]


def test_a_json_body_is_sent_in_utf_8_with_its_type(server: Server) -> None:
    server.routes["/"] = (200, {}, b"")
    client = HttpClient(Egress.ANY)
    client.post_json(server.url(""), {"name": "café"}, headers={"x-id": "7"})
    seen = server.seen[0]
    assert (seen.method, seen.path, seen.body) == ("POST", "/", '{"name": "café"}'.encode())
    assert (seen.headers["content-type"], seen.headers["x-id"]) == ("application/json", "7")
    with pytest.raises(ValueError, match="not JSON compliant"):
        client.post_json(server.url("/"), float("nan"))


def test_a_location_without_a_redirect_is_not_followed(server: Server) -> None:
    server.routes["/made"] = (201, {"location": "/item"}, b"made")
    assert HttpClient(Egress.ANY).get(server.url("/made")).text() == "made"
    assert len(server.seen) == 1


def test_a_redirect_to_what_is_no_url_is_an_error_without_it(server: Server) -> None:
    server.routes["/start"] = (302, {"location": "http://[s3cr3t"}, b"")
    with pytest.raises(HttpError) as failed:
        HttpClient(Egress.ANY).get(server.url("/start"))
    assert str(failed.value) == f"http://127.0.0.1:{server.port}: redirected to what is not a URL"
    assert failed.value.__cause__ is None


def test_a_redirect_out_of_ascii_goes_to_the_bytes_the_server_gave() -> None:
    seen: list[bytes] = []
    head = "HTTP/1.1 302 Found\r\nContent-Length: 0\r\nLocation: /é\r\n\r\n".encode()
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        for answer in (head, b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"):
            connection, _ = listener.accept()
            with connection:
                seen.append(connection.recv(65536).split(b" ")[1])
                connection.sendall(answer)

    thread = threading.Thread(target=serve)
    thread.start()
    HttpClient(Egress.ANY).get(f"http://127.0.0.1:{listener.getsockname()[1]}/")
    thread.join()
    listener.close()
    assert seen == [b"/", b"/%C3%A9"]
