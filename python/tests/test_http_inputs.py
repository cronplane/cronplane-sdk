"""The headers and the query of a request, from the inputs of a step."""

from __future__ import annotations

import pytest

from cronplane_actions import InputError, Inputs, JsonValue, http_headers, http_url
from cronplane_actions._http_inputs import SET_ELSEWHERE


def inputs(headers: dict[str, JsonValue], **given: JsonValue) -> Inputs:
    return Inputs({"headers": headers, **given})


def test_the_headers_of_the_step_are_sent_as_they_are() -> None:
    given: dict[str, JsonValue] = {"Accept": "application/octet-stream", "X-Page": 2}
    assert http_headers(inputs(given)) == {"Accept": "application/octet-stream", "X-Page": "2"}


@pytest.mark.parametrize("name", SET_ELSEWHERE)
def test_a_header_set_elsewhere_is_refused_with_what_sets_it(name: str) -> None:
    with pytest.raises(InputError) as refused:
        http_headers(inputs({name.title(): "x"}))
    assert str(refused.value) == f"headers.{name.title()}: {SET_ELSEWHERE[name]}"


def test_the_headers_set_elsewhere_frame_the_request_or_carry_a_credential() -> None:
    assert sorted(SET_ELSEWHERE) == [
        "authorization",
        "connection",
        "content-length",
        "content-type",
        "cookie",
        "expect",
        "host",
        "keep-alive",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    ]


def test_the_header_of_auth_header_is_refused_in_headers() -> None:
    with pytest.raises(InputError, match=r"^headers.x-key: auth_header sends it, with the secret"):
        http_headers(inputs({"x-key": "x"}, auth_header="X-Key"))


def test_an_action_refuses_the_headers_its_own_inputs_set() -> None:
    own = {"X-Signature": "sign_header sends it", "content-type": "use content_type"}
    for name, reason in own.items():
        with pytest.raises(InputError, match=f"^headers.{name}: {reason}$"):
            http_headers(inputs({name: "x"}), set_elsewhere=own)


@pytest.mark.parametrize(
    ("url", "query", "asked"),
    [
        ("https://a.test/f", {}, "https://a.test/f"),
        ("https://a.test/f", {"day": "2026-12-17", "n": 1}, "https://a.test/f?day=2026-12-17&n=1"),
        ("https://a.test/f?v=1", {"day": "x"}, "https://a.test/f?v=1&day=x"),
        ("https://a.test/f", {"q": "a b&c=é"}, "https://a.test/f?q=a%20b%26c%3D%C3%A9"),
        ("https://a.test/f#top", {"q": "x"}, "https://a.test/f?q=x#top"),
    ],
    ids=["none", "two", "added", "encoded", "fragment"],
)
def test_the_query_is_added_to_the_url(url: str, query: dict[str, JsonValue], asked: str) -> None:
    assert http_url(Inputs({"url": url, "query": query})) == asked


def test_a_boolean_is_written_as_in_yaml() -> None:
    assert http_headers(inputs({"X-Dry-Run": True})) == {"X-Dry-Run": "true"}
    asked = http_url(Inputs({"url": "https://a.test/f", "query": {"raw": False}}))
    assert asked == "https://a.test/f?raw=false"
