"""The attempts of a request: again after a status or a lost connection that may pass."""

from __future__ import annotations

import math
import random
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Generic, Protocol, TypeVar

from ._errors import HttpConnectionError, HttpError

#: The statuses tried again.
AGAIN = frozenset({429, 502, 503, 504})

#: Seconds: the delay before the first attempt again, doubled at each one, up to the most.
FIRST_DELAY = 1
MAX_DELAY = 30

# POST and PATCH are not idempotent (RFC 9110, 9.2.2): sent twice, they may act twice.
_UNSAFE = frozenset({"POST", "PATCH"})


#: The longest wait read in seconds, over 31 years.
_MOST_SECONDS = 999_999_999

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH = rf"(?P<month>{'|'.join(_MONTHS)})"
_TIME = r"(?P<time>[0-9]{2}:[0-9]{2}:[0-9]{2})"
#: IMF-fixdate, also at +0000 and -0000 as mail writes GMT; then RFC 850, then asctime.
_DATES = (
    re.compile(
        rf"[A-Z][a-z]{{2}}, (?P<day>[0-9]{{2}}) {_MONTH} (?P<year>[0-9]{{4}}) {_TIME} "
        r"(?:GMT|[+-]0000)"
    ),
    re.compile(
        rf"[A-Z][a-z]{{5,8}}, (?P<day>[0-9]{{2}})-{_MONTH}-(?P<year>[0-9]{{2}}) {_TIME} GMT"
    ),
    re.compile(rf"[A-Z][a-z]{{2}} {_MONTH} (?P<day>[ 0-9][0-9]) {_TIME} (?P<year>[0-9]{{4}})"),
)
_SHORT_YEAR = 2


class Answered(Protocol):
    """What an attempt gives: a `Response` or a `Download`."""

    @property
    def status(self) -> int: ...

    @property
    def headers(self) -> Mapping[str, str]: ...


_Answer = TypeVar("_Answer", bound=Answered)


class HttpClock(Protocol):
    """The time between two attempts: tests pass one that does not wait."""

    def wait(self, seconds: float) -> None: ...

    def now(self) -> datetime: ...

    def draw(self, upper: float) -> float:
        """A number between 0 and `upper`, at random."""
        ...


class SystemClock:
    def wait(self, seconds: float) -> None:
        time.sleep(seconds)

    def now(self) -> datetime:
        return datetime.now(UTC)

    def draw(self, upper: float) -> float:
        # Jitter, not a secret.
        return random.uniform(0, upper)  # noqa: S311


@dataclass(frozen=True)
class HttpAttempts(Generic[_Answer]):
    """The answer of the last attempt, and how many were made."""

    answer: _Answer
    attempts: int


@dataclass(frozen=True)
class HttpRetries:
    """Sends a request again after 429, 502, 503, 504, a status of `also`, or a lost
    connection."""

    #: The attempts after the first.
    times: int
    #: In seconds: the step fails when `Retry-After` asks for more.
    longest_wait: float
    #: Also sends POST and PATCH again.
    unsafe: bool = False
    clock: HttpClock = field(default_factory=SystemClock, repr=False)
    #: Statuses tried again beside 429, 502, 503 and 504.
    also: frozenset[int] = frozenset()

    def send(self, method: str, attempt: Callable[[], _Answer]) -> HttpAttempts[_Answer]:
        """The last answer of `attempt`, which sends a request of `method` once."""
        outcome = _outcome(attempt)
        times = 0 if method.upper() in _UNSAFE and not self.unsafe else self.times
        attempts = 1
        for again in range(times):
            asked = None
            if not isinstance(outcome, HttpConnectionError):
                if outcome.status not in AGAIN | self.also:
                    break
                asked = _retry_after(outcome, self.clock.now())
            # Equal jitter: half of the doubled delay, plus a draw up to the other half.
            half = min(FIRST_DELAY * 2**again, MAX_DELAY) / 2
            if asked is not None and asked > self.longest_wait:
                raise HttpError(
                    f"the server asks to wait {_seconds(asked)} s, over the timeout of "
                    f"{math.floor(self.longest_wait)} s"
                )
            self.clock.wait(asked if asked is not None else half + self.clock.draw(half))
            outcome = _outcome(attempt)
            attempts += 1
        if isinstance(outcome, HttpConnectionError):
            raise outcome
        return HttpAttempts(outcome, attempts)


def _outcome(attempt: Callable[[], _Answer]) -> _Answer | HttpConnectionError:
    """The answer of one attempt, or the broken connection that may pass."""
    try:
        return attempt()
    except HttpConnectionError as e:
        return e


def _retry_after(answer: Answered, now: datetime) -> float | None:
    """The seconds Retry-After asks for (RFC 9110, 10.2.3); `None` without a valid one."""
    # OWS of RFC 9110, 5.6.3: a space or a tab.
    value = answer.headers.get("retry-after", "").strip(" \t")
    if value.isascii() and value.isdigit():
        # float, not int: int refuses over 4300 digits.
        return float(value)
    at = _http_date(value, now)
    return None if at is None else max((at - now).total_seconds(), 0.0)


def _seconds(wait: float) -> str:
    return str(math.ceil(wait)) if wait <= _MOST_SECONDS else f"over {_MOST_SECONDS}"


def _http_date(text: str, now: datetime) -> datetime | None:
    """An HTTP date in one of its three forms (RFC 9110, 5.6.7), always in GMT."""
    found = next((found for form in _DATES if (found := form.fullmatch(text))), None)
    if found is None:
        return None
    year = int(found["year"])
    if len(found["year"]) == _SHORT_YEAR:
        # Over 50 years ahead, the year is the last one that ends with these digits.
        year += now.year // 100 * 100
        if year > now.year + 50:
            year -= 100
    hour, minute, second = (int(part) for part in found["time"].split(":"))
    month = _MONTHS.index(found["month"]) + 1
    try:
        return datetime(year, month, int(found["day"]), hour, minute, second, tzinfo=UTC)
    except ValueError:
        return None
