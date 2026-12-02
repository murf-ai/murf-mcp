"""
Retry transient HTTP failures with exponential backoff (growing waits, with jitter).

Retried: HTTP 408, 429, 500, 502, 503 and 504 (as httpx.HTTPStatusError), timeouts and
network errors. Everything else is raised immediately and unchanged. A Retry-After
header (seconds or an HTTP date) replaces the computed backoff when the server sends
one; Murf documents it only for some endpoints, so the backoff is what usually applies.
If the server asks for a longer wait than the policy allows, retrying stops early.
"""

import asyncio
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Awaitable, Callable, Optional, TypeVar

import httpx

T = TypeVar("T")

RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4
    base_delay: float = 1.0  # seconds; backoff ceiling for the first retry
    max_delay: float = 8.0  # cap on the computed backoff
    max_retry_after: float = 30.0  # longest server-requested wait we accept

    def backoff(self, attempt: int, rng: Callable[[], float] = random.random) -> float:
        """
        "Equal jitter": half of the exponential step is fixed, half random, so each wait
        is longer than the one before (1s, 2s, 4s... steps, capped at max_delay) while
        parallel requests still spread out.
        """
        step = min(self.max_delay, self.base_delay * 2 ** (attempt - 1))
        return step / 2 + rng() * step / 2


DEFAULT_POLICY = RetryPolicy()


class RetryError(Exception):
    """A retryable failure that did not go away. The last error is `last_error`."""

    def __init__(self, last_error: BaseException, attempts: int, reason: str):
        super().__init__(f"{reason} after {attempts} attempt(s)")
        self.last_error = last_error
        self.attempts = attempts
        self.reason = reason


def is_retryable(error: BaseException) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in RETRYABLE_STATUS_CODES
    if isinstance(error, (httpx.UnsupportedProtocol, httpx.LocalProtocolError)):
        return False  # our own mistake, retrying cannot help
    return isinstance(error, httpx.TransportError)  # timeouts, network, remote protocol


def retry_after_seconds(
    error: BaseException, now: Optional[datetime] = None
) -> Optional[float]:
    """Seconds requested by the response's Retry-After header, if any."""
    if not isinstance(error, httpx.HTTPStatusError):
        return None
    value = error.response.headers.get("retry-after", "").strip()
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - (now or datetime.now(timezone.utc))).total_seconds())


async def retry(
    operation: Callable[[], Awaitable[T]],
    policy: RetryPolicy = DEFAULT_POLICY,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rng: Callable[[], float] = random.random,
) -> T:
    """
    Await `operation()` until it succeeds or fails for good.

    Non-retryable errors propagate unchanged. Retryable ones that persist are raised as
    RetryError (chained to the last error).
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return await operation()
        except Exception as error:
            if not is_retryable(error):
                raise
            if attempt >= policy.max_attempts:
                raise RetryError(error, attempt, "Gave up") from error
            requested = retry_after_seconds(error)
            if requested is not None and requested > policy.max_retry_after:
                raise RetryError(
                    error, attempt, f"Murf asked to wait {requested:.0f}s before retrying; stopped"
                ) from error
            if requested is not None:
                # Small jitter so parallel requests don't all return at the same instant.
                delay = requested + rng() * policy.base_delay
            else:
                delay = policy.backoff(attempt, rng)
            await sleep(delay)
