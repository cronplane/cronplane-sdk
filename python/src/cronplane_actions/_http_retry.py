"""The attempts of a request: again after a status or a lost connection that may pass."""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Generic, Protocol, TypeVar

from ._errors import HttpConnectionError, HttpError

#: The statuses tried again.
AGAIN = frozenset({429, 502, 503, 504})

#: Seconds: the delay before the first attempt again, doubled at each one, up to the most.
FIRST_DELAY = 1
MAX_DELAY = 30

# POST and PATCH are not idempotent (RFC 9110, 9.2.2): sent twice, they may act twice.
_UNSAFE = frozenset({"POST", "PATCH"})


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
    """Sends a request again after 429, 502, 503, 504 or a lost connection."""

    #: The attempts after the first.
    times: int
    #: In seconds: the step fails when `Retry-After` asks for more.
    longest_wait: float
    #: Also sends POST and PATCH again.
    unsafe: bool = False
    clock: HttpClock = field(default_factory=SystemClock, repr=False)

    def send(self, method: str, attempt: Callable[[], _Answer]) -> HttpAttempts[_Answer]:
        """The last answer of `attempt`, which sends a request of `method` once."""
        outcome = _outcome(attempt)
        times = 0 if method.upper() in _UNSAFE and not self.unsafe else self.times
        attempts = 1
        for again in range(times):
            asked = None
            if not isinstance(outcome, HttpConnectionError):
                if outcome.status not in AGAIN:
                    break
                asked = _retry_after(outcome, self.clock.now())
            # Equal jitter: half of the doubled delay, plus a draw up to the other half.
            half = min(FIRST_DELAY * 2**again, MAX_DELAY) / 2
            if asked is not None and asked > self.longest_wait:
                raise HttpError(
                    f"the server asks to wait {asked:g} s, over the timeout of "
                    f"{self.longest_wait:g} s"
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
    value = answer.headers.get("retry-after", "").strip()
    if value.isascii() and value.isdigit():
        # float, not int: int refuses over 4300 digits; a huge value is over the longest wait.
        return float(value)
    try:
        at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if at.tzinfo is None:
        # An HTTP date is always in GMT (RFC 9110, 5.6.7); "-0000" gives no zone.
        at = at.replace(tzinfo=UTC)
    return max((at - now).total_seconds(), 0.0)
