"""A response written to a file as it arrives."""

from __future__ import annotations

import gzip
import http.client
import re
import resource
import socket
import tracemalloc
from contextlib import nullcontext
from pathlib import Path

import pytest

from cronplane_actions import (
    ActionError,
    AllowedHosts,
    Egress,
    EgressError,
    HttpClient,
    HttpConnectionError,
    HttpError,
    SavedFile,
)
from cronplane_actions._network import IpAddress

from .conftest import OK, Server, answering

CSV = b"a,b\n1,2\n"
# FIPS 180-2, appendix C.1.
ABC_SHA512 = (
    "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a"
    "2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f"
)
# FIPS 180-2, appendix B.1.
ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_a_response_is_written_to_the_file_byte_for_byte(server: Server, tmp_path: Path) -> None:
    server.routes["/data.csv"] = (200, {}, CSV)
    HttpClient(Egress.ANY).download(server.url("/data.csv"), tmp_path / "data.csv", max_size=100)
    assert (tmp_path / "data.csv").read_bytes() == CSV


def test_a_download_tells_its_status_headers_url_size_and_sha256(
    server: Server, tmp_path: Path
) -> None:
    server.routes["/start"] = (302, {"location": "/data.csv"}, b"")
    server.routes["/data.csv"] = (200, {"x-id": "7"}, b"abc")
    done = HttpClient(Egress.ANY).download(server.url("/start"), tmp_path / "f", max_size=100)
    assert (done.status, done.headers["x-id"], done.url) == (200, "7", server.url("/data.csv"))
    assert done.saved == SavedFile(size=3, sha256=ABC_SHA256)


def test_a_download_gives_its_sha512_when_asked(server: Server, tmp_path: Path) -> None:
    server.routes["/abc"] = (200, {}, b"abc")
    client = HttpClient(Egress.ANY)
    asked = client.download(server.url("/abc"), tmp_path / "f", max_size=100, sha512=True)
    plain = client.download(server.url("/abc"), tmp_path / "f", max_size=100)
    assert asked.saved == SavedFile(size=3, sha256=ABC_SHA256, sha512=ABC_SHA512)
    assert plain.saved == SavedFile(size=3, sha256=ABC_SHA256)


def test_a_download_over_the_limit_of_a_response_is_not_held_in_memory(tmp_path: Path) -> None:
    size = 12 << 20
    with answering(OK % size + bytes(size)) as url:
        tracemalloc.start()
        try:
            done = HttpClient(Egress.ANY).download(url, tmp_path / "f", max_size=size)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert done.saved is not None
    assert (done.saved.size, (tmp_path / "f").stat().st_size) == (size, size)
    assert peak < 2 << 20, f"{peak} bytes held at once"


def test_a_download_takes_its_maximum_size_and_not_a_byte_more(tmp_path: Path) -> None:
    # No length announced: only the bytes tell the size.
    client = HttpClient(Egress.ANY)
    with answering(b"HTTP/1.1 200 OK\r\n\r\n0123456789") as url:
        client.download(url, tmp_path / "most", max_size=10)
    with (
        answering(b"HTTP/1.1 200 OK\r\n\r\n0123456789A") as url,
        pytest.raises(HttpError, match="the download is over 10 bytes"),
    ):
        client.download(url, tmp_path / "over", max_size=10)
    assert files(tmp_path) == ["most"]
    assert (tmp_path / "most").read_bytes() == b"0123456789"


def files(folder: Path) -> list[str]:
    """Every file of `folder`, temporary ones included."""
    return sorted(p.name for p in folder.iterdir())


def test_a_download_announced_over_its_maximum_size_fails_before_its_body(tmp_path: Path) -> None:
    # The server sends no body and keeps the connection open: reading it would time out.
    client = HttpClient(Egress.ANY, timeout=0.2)
    with (
        answering(OK % 11, silent=True) as url,
        pytest.raises(HttpError, match="the download is over 10 bytes"),
    ):
        client.download(url, tmp_path / "f", max_size=10)
    assert files(tmp_path) == []


def test_a_download_cut_before_its_length_is_a_connection_error_without_a_file(
    tmp_path: Path,
) -> None:
    with (
        answering(OK % 10 + b"abc") as url,
        pytest.raises(HttpConnectionError, match="cut after 3 bytes, 7 more expected"),
    ):
        HttpClient(Egress.ANY).download(url, tmp_path / "f", max_size=10)
    assert files(tmp_path) == []


@pytest.mark.parametrize(
    "start",
    [OK % 10 + b"abc", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n"],
    ids=["length", "chunked"],
)
def test_silence_in_the_middle_of_a_download_is_a_connection_error_without_a_file(
    start: bytes, tmp_path: Path
) -> None:
    with (
        answering(start, silent=True) as url,
        pytest.raises(HttpConnectionError, match=re.escape("GET http://127.0.0.1")),
    ):
        HttpClient(Egress.ANY, timeout=0.2).download(url, tmp_path / "f", max_size=10)
    assert files(tmp_path) == []


def test_a_file_already_there_is_replaced_by_a_whole_download_only(
    server: Server, tmp_path: Path
) -> None:
    (tmp_path / "f").write_text("before")
    client = HttpClient(Egress.ANY)
    with answering(OK % 10 + b"abc") as url, pytest.raises(HttpConnectionError):
        client.download(url, tmp_path / "f", max_size=10)
    assert (tmp_path / "f").read_text() == "before"
    server.routes["/abc"] = (200, {}, b"abc")
    client.download(server.url("/abc"), tmp_path / "f", max_size=10)
    assert ((tmp_path / "f").read_bytes(), files(tmp_path)) == (b"abc", ["f"])
    # The next steps read it, whatever their user.
    assert (tmp_path / "f").stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("status", [202, 206, 404])
def test_an_answer_other_than_200_gives_its_status_and_headers_without_a_file(
    status: int, server: Server, tmp_path: Path
) -> None:
    server.routes["/f"] = (status, {"retry-after": "3"}, b"not the file")
    done = HttpClient(Egress.ANY).download(server.url("/f"), tmp_path / "f", max_size=100)
    assert (done.status, done.headers["retry-after"], done.saved) == (status, "3", None)
    assert files(tmp_path) == []


def test_a_download_the_disk_refuses_is_no_failure_of_the_connection(
    server: Server, tmp_path: Path
) -> None:
    server.routes["/f"] = (200, {}, bytes(300_000))
    client = HttpClient(Egress.ANY)
    with pytest.raises(ActionError, match="none/f: cannot be written: ") as absent:
        client.download(server.url("/f"), tmp_path / "none" / "f", max_size=300_000)
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    # A file over the limit of the process fails as one on a full disk.
    resource.setrlimit(resource.RLIMIT_FSIZE, (100_000, hard))
    try:
        with pytest.raises(ActionError, match="/f: cannot be written: ") as full:
            client.download(server.url("/f"), tmp_path / "f", max_size=300_000)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    assert not isinstance(absent.value, HttpError)
    assert not isinstance(full.value, HttpError)
    assert files(tmp_path) == []


def test_an_empty_body_is_an_empty_file(server: Server, tmp_path: Path) -> None:
    server.routes["/empty"] = (200, {}, b"")
    done = HttpClient(Egress.ANY).download(server.url("/empty"), tmp_path / "f", max_size=100)
    assert (done.saved is not None and done.saved.size, (tmp_path / "f").read_bytes()) == (0, b"")


def test_a_compressed_body_is_written_as_received(server: Server, tmp_path: Path) -> None:
    # Servers announce gzip for a .tar.gz: decompressed, it would not match its checksum.
    packed = gzip.compress(b"abc")
    server.routes["/f.tar.gz"] = (200, {"content-encoding": "gzip"}, packed)
    HttpClient(Egress.ANY).download(server.url("/f.tar.gz"), tmp_path / "f", max_size=100)
    assert (tmp_path / "f").read_bytes() == packed


def test_a_download_redirected_out_of_the_allowed_hosts_is_refused(
    server: Server, tmp_path: Path
) -> None:
    server.routes["/start"] = (302, {"location": f"http://localhost:{server.port}/f"}, b"")
    client = HttpClient(Egress.ANY, AllowedHosts.parse("127.0.0.1"))
    with pytest.raises(EgressError, match="localhost"):
        client.download(server.url("/start"), tmp_path / "f", max_size=100)
    assert [seen.path for seen in server.seen] == ["/start"]


def test_the_maximum_size_counts_every_block_read(tmp_path: Path) -> None:
    with (
        answering(b"HTTP/1.1 200 OK\r\n\r\n" + bytes(200_000)) as url,
        pytest.raises(HttpError, match="the download is over 150000 bytes"),
    ):
        HttpClient(Egress.ANY).download(url, tmp_path / "f", max_size=150_000)


@pytest.mark.parametrize(
    ("head", "failure"),
    [
        (b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 11\r\n\r\n", HttpError),
        (b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n0123456789A", HttpError),
        (b"HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 3\r\n\r\nabc", None),
    ],
    ids=["announced over", "over", "unread"],
)
def test_a_download_closes_its_connection(
    head: bytes, failure: type[HttpError] | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[socket.socket] = []
    answers: list[http.client.HTTPResponse] = []

    def connect(address: IpAddress, port: int, timeout: float) -> socket.socket:
        opened.append(socket.create_connection((str(address), port), timeout))
        return opened[-1]

    given = http.client.HTTPConnection.getresponse

    def kept(connection: http.client.HTTPConnection) -> http.client.HTTPResponse:
        # A response still held, as an error holds it, is not closed by its end of life.
        answers.append(given(connection))
        return answers[-1]

    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", kept)
    client = HttpClient(Egress.ANY, connect=connect)
    with answering(head) as url, pytest.raises(failure) if failure else nullcontext():
        client.download(url, tmp_path / "f", max_size=10)
    assert [sock.fileno() for sock in opened] == [-1]


@pytest.mark.parametrize(
    "head",
    [
        b"HTTP/1.1 200 OK\r\n",
        b"HTTP/1.1 200 OK\r\nDate: x\r\nConte",
        b"HTTP/1.1 200 OK\r\nA: b\r\n",
    ],
)
def test_an_answer_cut_in_its_headers_is_no_empty_file(head: bytes, tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"before")
    client = HttpClient(Egress.ANY)
    with answering(head) as url, pytest.raises(HttpConnectionError, match="cut in its headers"):
        client.download(url, tmp_path / "f", max_size=10)
    with answering(head) as url, pytest.raises(HttpConnectionError, match="cut in its headers"):
        client.get(url)
    assert (files(tmp_path), (tmp_path / "f").read_bytes()) == (["f"], b"before")


def test_a_temporary_file_that_stays_does_not_hide_the_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(path: Path, *, missing_ok: bool = False) -> None:
        raise PermissionError(path)

    monkeypatch.setattr(Path, "unlink", refused)
    with answering(OK % 10 + b"abc") as url, pytest.raises(HttpConnectionError, match="cut after"):
        HttpClient(Egress.ANY).download(url, tmp_path / "f", max_size=10)


def test_a_head_ends_after_its_headers_whatever_length_it_gives() -> None:
    with answering(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n") as url:
        response = HttpClient(Egress.ANY, timeout=2).request("HEAD", url)
    assert (response.status, response.body) == (200, b"")


def test_a_head_of_bare_line_feeds_is_whole() -> None:
    with answering(b"HTTP/1.1 200 OK\nContent-Length: 2\n\nok") as url:
        assert HttpClient(Egress.ANY).get(url).body == b"ok"
