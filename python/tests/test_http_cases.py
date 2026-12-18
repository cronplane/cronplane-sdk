"""The cases every library for actions passes (`contract/http/cases.json`)."""

from __future__ import annotations

import json
import socket
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from cronplane_actions import (
    SET_ELSEWHERE,
    Download,
    Egress,
    EgressError,
    HttpClient,
    HttpConnectionError,
    HttpError,
    HttpRetries,
    InputError,
    Inputs,
    Response,
    SecretError,
    http_credential,
    http_headers,
    http_url,
)
from cronplane_actions._http_retry import SystemClock
from cronplane_actions._network import IpAddress

from .conftest import Server, answering

CASES: dict[str, Any] = json.loads(
    (Path(__file__).parents[2] / "contract/http/cases.json").read_text(encoding="utf-8")
)
NOW = datetime.fromisoformat(CASES["retry"]["now"])


def named(cases: list[dict[str, Any]]) -> list[Any]:
    return [pytest.param(case, id=case["name"]) for case in cases]


def test_the_cases_are_those_of_the_version_this_library_reads() -> None:
    assert CASES["version"] == 1


@pytest.mark.parametrize("case", named(CASES["url"]))
def test_the_query_is_added_to_the_url(case: dict[str, Any]) -> None:
    assert http_url(Inputs({"url": case["url"], "query": case["query"]})) == case["asked"]


@pytest.mark.parametrize("case", named(CASES["headers"]["sent"]))
def test_the_headers_of_the_step_are_sent(case: dict[str, Any]) -> None:
    assert http_headers(Inputs({"headers": case["headers"]})) == case["sent"]


def test_the_headers_set_elsewhere_are_those_of_the_contract() -> None:
    assert CASES["headers"]["set_elsewhere"] == dict(SET_ELSEWHERE)


@pytest.mark.parametrize("name", SET_ELSEWHERE)
def test_a_header_set_elsewhere_is_refused_with_what_sets_it(name: str) -> None:
    for written in (name, name.upper(), name.title()):
        with pytest.raises(InputError) as refused:
            http_headers(Inputs({"headers": {written: "x"}}))
        assert str(refused.value) == f"headers.{written}: {SET_ELSEWHERE[name]}"


@pytest.mark.parametrize("case", named(CASES["credential"]))
def test_the_credential_is_the_one_auth_asks_for(case: dict[str, Any]) -> None:
    inputs = Inputs(case["inputs"])
    if "error" in case:
        with pytest.raises({"input": InputError, "secret": SecretError}[case["of"]]) as refused:
            http_credential(inputs, case["secrets"])
        assert str(refused.value) == case["error"]
    else:
        given = http_credential(inputs, case["secrets"])
        assert (dict(given.headers), list(given.to_mask)) == (case["headers"], case["to_mask"])


class RecordingClock:
    """Keeps each wait; draws `share` of the upper bound it is given."""

    def __init__(self, share: float = 0.0, now: datetime = NOW) -> None:
        self.share = share
        self.at = now
        self.waits: list[float] = []

    def now(self) -> datetime:
        return self.at

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)

    def draw(self, upper: float) -> float:
        return upper * self.share


class ScriptedServer:
    """Answers each attempt with the next of its answers, or loses the connection."""

    def __init__(self, answers: list[dict[str, Any]]) -> None:
        self.answers = list(answers)
        self.attempts = 0

    def __call__(self) -> Response:
        self.attempts += 1
        answer = self.answers.pop(0)
        if "lost" in answer:
            raise HttpConnectionError(answer["lost"])
        headers = {"retry-after": answer["retry_after"]} if "retry_after" in answer else {}
        return Response(answer["status"], headers, b"", "https://api.example.com/")


@pytest.mark.parametrize("case", named(CASES["retry"]["cases"]))
def test_a_request_is_sent_again_after_a_failure_that_may_pass(case: dict[str, Any]) -> None:
    server, clock = ScriptedServer(case["answers"]), RecordingClock(case["share"])
    retries = HttpRetries(
        case["times"], CASES["retry"]["longest_wait"], unsafe=case["unsafe"], clock=clock
    )
    if "error" in case:
        with pytest.raises(HttpError) as failed:
            retries.send(case["method"], server)
        assert str(failed.value) == case["error"]
    else:
        last = retries.send(case["method"], server)
        assert (last.answer.status, last.attempts) == (case["status"], case["attempts"])
    assert server.attempts == case["attempts"]
    assert clock.waits == case.get("waits", clock.waits)


@pytest.mark.parametrize(
    "refusal",
    [EgressError("10.0.0.5, not a public address"), HttpError("TLS: certificate verify failed")],
)
def test_another_failure_is_never_tried_again(refusal: Exception) -> None:
    attempts: list[int] = []

    def refused() -> Response:
        attempts.append(1)
        raise refusal

    with pytest.raises(type(refusal)):
        HttpRetries(2, 30, clock=RecordingClock()).send("GET", refused)
    assert len(attempts) == 1


def test_a_download_is_tried_again_as_a_response_is() -> None:
    url = "https://api.example.com/"
    left = [Download(503, {"retry-after": "2"}, url, None), Download(200, {}, url, None)]
    clock = RecordingClock()
    last = HttpRetries(1, 30, clock=clock).send("GET", lambda: left.pop(0))
    assert (last.answer, last.attempts, clock.waits) == (Download(200, {}, url, None), 2, [2])


def test_the_clock_of_the_system_waits_and_draws_within_its_bounds() -> None:
    clock = SystemClock()
    before = clock.now()
    clock.wait(0.01)
    assert (clock.now() - before).total_seconds() >= 0.01
    assert before.utcoffset() is not None
    assert all(0 <= clock.draw(0.001) <= 0.001 for _ in range(100))


def test_the_header_of_auth_header_is_refused_in_headers() -> None:
    with pytest.raises(InputError) as refused:
        http_headers(Inputs({"headers": {"x-key": "x"}, "auth_header": "X-Key"}))
    assert str(refused.value) == "headers.x-key: auth_header sends it, with the secret TOKEN"


def test_an_action_refuses_the_headers_its_own_inputs_set() -> None:
    own = {"X-Signature": "sign_header sends it", "content-type": "use content_type"}
    for name, reason in own.items():
        with pytest.raises(InputError) as refused:
            http_headers(Inputs({"headers": {name.lower(): "x"}}), set_elsewhere=own)
        assert str(refused.value) == f"headers.{name.lower()}: {reason}"


def test_a_wait_over_the_longest_by_less_than_a_second_is_written_over_it() -> None:
    clock = RecordingClock(now=NOW + timedelta(milliseconds=500))
    late = {"status": 503, "retry_after": "Wed, 09 Dec 2026 10:00:31 GMT"}
    with pytest.raises(
        HttpError, match=r"^the server asks to wait 31 s, over the timeout of 30 s$"
    ):
        HttpRetries(1, 30, clock=clock).send("GET", ScriptedServer([late]))


CLIENT = CASES["client"]


def unresolved(host: str, port: int) -> list[IpAddress]:
    raise AssertionError(f"{host}:{port} is resolved")


@pytest.mark.parametrize("name", CLIENT["names_refused"])
def test_a_name_that_is_not_one_of_a_header_is_refused_before_the_send(name: str) -> None:
    client = HttpClient(Egress.ANY, resolve=unresolved)
    with pytest.raises(HttpError) as refused:
        client.get("https://a.test/s3cr3t", headers={name: "x"})
    shown = json.dumps(name, ensure_ascii=False)
    assert str(refused.value) == f"https://a.test: {shown} is not the name of a header"


@pytest.mark.parametrize("value", CLIENT["values_refused"])
def test_a_value_out_of_printable_ascii_is_refused_without_being_shown(value: str) -> None:
    client = HttpClient(Egress.ANY, resolve=unresolved)
    with pytest.raises(HttpError) as refused:
        client.get("https://a.test/s3cr3t", headers={"X-Key": value})
    assert str(refused.value) == (
        "https://a.test: the header X-Key: a value holds printable ASCII characters only"
    )
    assert refused.value.__cause__ is None


def test_the_other_names_and_values_are_sent_as_they_are(server: Server) -> None:
    client = HttpClient(Egress.ANY)
    for name in CLIENT["names_sent"]:
        for value in CLIENT["values_sent"]:
            client.get(server.url("/"), headers={name: value})
            assert server.seen[-1].headers[name] == value


@pytest.mark.parametrize("case", named(CLIENT["targets"]))
def test_a_url_out_of_ascii_is_encoded(case: dict[str, Any], server: Server) -> None:
    HttpClient(Egress.ANY).get(server.url(case["path"]))
    assert server.seen[-1].path == case["asked"]


@pytest.mark.parametrize("path", CLIENT["paths_refused"])
def test_a_url_with_a_control_character_is_refused_without_it(path: str, server: Server) -> None:
    with pytest.raises(HttpError) as refused:
        HttpClient(Egress.ANY).get(server.url(path))
    assert str(refused.value) == (
        f"GET http://127.0.0.1:{server.port}: the URL holds a control character"
    )
    assert server.seen == []


@pytest.mark.parametrize("locations", CLIENT["locations_refused"])
def test_a_redirect_that_gives_no_single_url_is_refused(locations: str) -> None:
    head = f"HTTP/1.1 302 Found\r\n{locations}\r\nContent-Length: 0\r\n\r\n".encode("latin-1")
    with answering(head) as url, pytest.raises(HttpError) as refused:
        HttpClient(Egress.ANY).get(url)
    assert str(refused.value) == f"{url.rstrip('/')}: the redirect gives no single URL"


def test_the_headers_set_elsewhere_cannot_be_changed() -> None:
    with pytest.raises(TypeError):
        SET_ELSEWHERE["authorization"] = "x"  # type: ignore[index] # the change under test


def test_a_tab_in_a_redirect_is_left_out_as_the_url_standard_does(server: Server) -> None:
    server.routes["/ab"] = (200, {}, b"there")
    head = f"HTTP/1.1 302 Found\r\nLocation: {server.url('/a')}\tb\r\nContent-Length: 0\r\n\r\n"
    with answering(head.encode()) as url:
        assert HttpClient(Egress.ANY).get(url).body == b"there"


@pytest.mark.parametrize("case", named(CLIENT["redirects"]))
def test_a_redirect_goes_where_the_url_standard_says(case: dict[str, Any], server: Server) -> None:
    location = case["location"].replace("{address}", f"127.0.0.1:{server.port}")
    server.routes["/start"] = (302, {"location": location}, b"")
    HttpClient(Egress.ANY).get(server.url("/start"))
    assert server.seen[-1].path == case["asked"]


def test_a_url_with_a_control_character_is_refused_before_a_connection() -> None:
    def unconnected(address: IpAddress, port: int, timeout: float) -> socket.socket:
        raise AssertionError(f"{address}:{port} is reached")

    client = HttpClient(Egress.ANY, resolve=unresolved, connect=unconnected)
    with pytest.raises(HttpError, match="the URL holds a control character"):
        client.get("http://a.test/k\x01ey")


def test_an_empty_location_beside_another_is_left_out(server: Server) -> None:
    server.routes["/ab"] = (200, {}, b"there")
    head = f"HTTP/1.1 302 Found\r\nLocation: {server.url('/ab')}\r\nLocation: \r\n"
    with answering(f"{head}Content-Length: 0\r\n\r\n".encode()) as url:
        assert HttpClient(Egress.ANY).get(url).body == b"there"


def test_a_redirect_with_an_empty_location_alone_is_the_answer() -> None:
    with answering(b"HTTP/1.1 302 Found\r\nLocation: \r\nContent-Length: 0\r\n\r\n") as url:
        assert HttpClient(Egress.ANY).get(url).status == 302
