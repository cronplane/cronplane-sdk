"""The headers and the query of an HTTP request, from the inputs of a step."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from urllib.parse import quote, urlencode

from ._action import Inputs
from ._errors import InputError

#: The headers a step does not set in `headers`, in lower case, with what sets them.
SET_ELSEWHERE: Mapping[str, str] = MappingProxyType(
    {
        "host": "the url sets it",
        "authorization": "use auth and the secret TOKEN",
        "content-type": "the body sets it",
        "cookie": "a cookie is a credential: use auth: header with the secret TOKEN",
        "proxy-authorization": "the step goes through no proxy",
        **dict.fromkeys(
            [
                "content-length",
                "transfer-encoding",
                "connection",
                "upgrade",
                "te",
                "trailer",
                "expect",
                "keep-alive",
            ],
            "the client frames the request",
        ),
    }
)


def http_headers(inputs: Inputs, set_elsewhere: Mapping[str, str] | None = None) -> dict[str, str]:
    """The headers of the input `headers`; `InputError` for one the request sets elsewhere.

    `set_elsewhere` adds those the action's own inputs set, each with the input to use."""
    headers = _texts(inputs, "headers")
    own = {name.lower(): reason for name, reason in (set_elsewhere or {}).items()}
    refused = {**SET_ELSEWHERE, **own}
    if inputs.has("auth_header"):
        name = inputs.string("auth_header").lower()
        refused[name] = "auth_header sends it, with the secret TOKEN"
    for name in headers:
        reason = refused.get(name.lower())
        if reason is not None:
            raise InputError(f"headers.{name}: {reason}")
    return headers


def http_url(inputs: Inputs) -> str:
    """The input `url`, with the parameters of the input `query` added to its own."""
    url, query = inputs.string("url"), _texts(inputs, "query")
    if not query:
        return url
    # %20 for a space (RFC 3986): some APIs read + as itself.
    added = urlencode(query, quote_via=quote)
    # Cut by hand: the client refuses a text that is not a URL, without showing it.
    target, hash_mark, fragment = url.partition("#")
    path, _, own = target.partition("?")
    separator = "&" if own else ""
    return f"{path}?{own}{separator}{added}{hash_mark}{fragment}"


def _texts(inputs: Inputs, name: str) -> dict[str, str]:
    """A map input as texts; a boolean as YAML writes it, not as Python does."""
    return {
        key: str(value).lower() if isinstance(value, bool) else str(value)
        for key, value in inputs.entries(name).items()
    }
