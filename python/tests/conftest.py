"""A step's directory as Cronplane prepares it, and a local HTTP server."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cronplane_actions import Action, JsonValue


@dataclass
class Step:
    """The files and variables Cronplane gives a step using an action."""

    dir: Path
    env: dict[str, str] = field(default_factory=dict[str, str])

    def with_inputs(self, values: Mapping[str, JsonValue]) -> Step:
        (self.dir / "with.json").write_text(json.dumps(values))
        return self

    def action(self) -> Action:
        return Action.from_environment(self.env)

    @property
    def output(self) -> JsonValue:
        return json.loads((self.dir / "output.json").read_text())

    @property
    def masked(self) -> list[str]:
        return (self.dir / "mask").read_text().splitlines()


@pytest.fixture
def step(tmp_path: Path) -> Step:
    (tmp_path / "with.json").write_text("{}")
    (tmp_path / "inputs.json").write_text('{"build": {"tag": "v1"}}')
    env = {
        "CRONPLANE_WITH": str(tmp_path / "with.json"),
        "CRONPLANE_OUTPUT": str(tmp_path / "output.json"),
        "CRONPLANE_MASK": str(tmp_path / "mask"),
        "CRONPLANE_INPUTS": str(tmp_path / "inputs.json"),
        "CRONPLANE_VERSION": "0.1.0",
    }
    return Step(tmp_path, env)


@dataclass
class Seen:
    """A request the local server received."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class Server:
    """Answers each path with what `routes` gives: status, headers, body."""

    port: int
    routes: dict[str, tuple[int, dict[str, str], bytes]]
    seen: list[Seen]

    def url(self, path: str, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"


@pytest.fixture
def server() -> Iterator[Server]:
    routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
    seen: list[Seen] = []

    class Handler(BaseHTTPRequestHandler):
        def answer(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length)
            seen.append(Seen(self.command, self.path, dict(self.headers.items()), body))
            status, headers, content = routes.get(self.path, (404, {}, b"not found"))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("content-length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        do_GET = do_POST = do_HEAD = answer

        def log_message(self, format: str, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    # shutdown waits for the next poll: 0.5 s by default, at the end of each test.
    thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield Server(httpd.server_address[1], routes, seen)
    httpd.shutdown()
    httpd.server_close()


#: The head of an answer for `answering`, with the length of its body.
OK = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n"


@contextmanager
def answering(answer: bytes, *, silent: bool = False) -> Generator[str]:
    """A server that reads one request, writes `answer` and closes the connection; `silent`,
    it keeps the connection open, saying nothing more, until the client closes it."""
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(answer)
            if silent:
                connection.recv(1)

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/"
    finally:
        thread.join()
        listener.close()
