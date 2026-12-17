"""The cases every library for actions passes (`contract/http/cases.json`)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from cronplane_actions import (
    Download,
    EgressError,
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
from cronplane_actions._http_inputs import SET_ELSEWHERE
from cronplane_actions._http_retry import SystemClock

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
    assert CASES["headers"]["set_elsewhere"] == SET_ELSEWHERE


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

    def __init__(self, share: float = 0.0) -> None:
        self.share = share
        self.waits: list[float] = []

    def now(self) -> datetime:
        return NOW

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)

    def draw(self, upper: float) -> float:
        return upper * self.share


class Server:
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
    server, clock = Server(case["answers"]), RecordingClock(case["share"])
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
