from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from murf_mcp.retry import RetryError, RetryPolicy, is_retryable, retry, retry_after_seconds

REQUEST = httpx.Request("POST", "https://api.murf.test/v1/speech/generate")


def status_error(status: int, headers=None) -> httpx.HTTPStatusError:
    response = httpx.Response(status, headers=headers or {}, request=REQUEST)
    return httpx.HTTPStatusError("error", request=REQUEST, response=response)


class Sleeps(list):
    async def __call__(self, seconds: float) -> None:
        self.append(seconds)


def failing(*errors, result="ok"):
    """An operation that raises each error in turn, then returns `result`."""
    queue = list(errors)
    calls = []

    async def operation():
        calls.append(1)
        if queue:
            raise queue.pop(0)
        return result

    operation.calls = calls
    return operation


def test_what_is_retryable():
    for status in (408, 429, 500, 502, 503, 504):
        assert is_retryable(status_error(status)), status
    for status in (400, 401, 402, 403, 404, 422):
        assert not is_retryable(status_error(status)), status
    assert is_retryable(httpx.ReadTimeout("t", request=REQUEST))
    assert is_retryable(httpx.ConnectError("c", request=REQUEST))
    assert is_retryable(httpx.RemoteProtocolError("r", request=REQUEST))
    assert not is_retryable(httpx.UnsupportedProtocol("u", request=REQUEST))
    assert not is_retryable(ValueError("x"))


def test_retry_after_seconds_and_dates():
    assert retry_after_seconds(status_error(429, {"Retry-After": "3"})) == 3
    assert retry_after_seconds(status_error(429, {"Retry-After": "1.5"})) == 1.5
    assert retry_after_seconds(status_error(429, {"Retry-After": "-4"})) == 0
    now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
    date = format_datetime(now + timedelta(seconds=7), usegmt=True)
    assert retry_after_seconds(status_error(503, {"Retry-After": date}), now=now) == 7
    past = format_datetime(now - timedelta(seconds=30), usegmt=True)
    assert retry_after_seconds(status_error(503, {"Retry-After": past}), now=now) == 0
    assert retry_after_seconds(status_error(503, {"Retry-After": "soon"})) is None
    assert retry_after_seconds(status_error(503)) is None
    assert retry_after_seconds(ValueError()) is None


def test_backoff_grows_and_is_capped():
    policy = RetryPolicy(base_delay=1, max_delay=8)
    lowest = [policy.backoff(n, rng=lambda: 0.0) for n in range(1, 6)]
    highest = [policy.backoff(n, rng=lambda: 1.0) for n in range(1, 6)]
    assert lowest == [0.5, 1, 2, 4, 4] and highest == [1, 2, 4, 8, 8]
    # Even with the worst jitter, every wait is at least as long as the previous one.
    assert all(lo_next >= hi for hi, lo_next in zip(highest[:3], lowest[1:4]))


async def test_succeeds_after_transient_errors():
    sleeps = Sleeps()
    operation = failing(status_error(503), httpx.ReadTimeout("t", request=REQUEST))
    result = await retry(operation, RetryPolicy(max_attempts=3, base_delay=1), sleep=sleeps, rng=lambda: 1.0)
    assert result == "ok" and len(operation.calls) == 3
    assert sleeps == [1, 2]


async def test_gives_up_after_max_attempts():
    sleeps = Sleeps()
    last = status_error(502)
    operation = failing(status_error(500), status_error(504), last)
    with pytest.raises(RetryError) as info:
        await retry(operation, RetryPolicy(max_attempts=3), sleep=sleeps)
    assert info.value.last_error is last and info.value.attempts == 3
    assert info.value.__cause__ is last
    assert len(sleeps) == 2


async def test_non_retryable_errors_pass_through_unchanged():
    sleeps = Sleeps()
    error = status_error(400)
    operation = failing(error)
    with pytest.raises(httpx.HTTPStatusError) as info:
        await retry(operation, sleep=sleeps)
    assert info.value is error and sleeps == [] and len(operation.calls) == 1

    with pytest.raises(KeyError):
        await retry(failing(KeyError("x")), sleep=sleeps)


async def test_honors_retry_after():
    sleeps = Sleeps()
    operation = failing(status_error(429, {"Retry-After": "5"}))
    await retry(operation, RetryPolicy(base_delay=0.5), sleep=sleeps, rng=lambda: 0.5)
    assert sleeps == [5.25]  # requested wait plus a little jitter, not the backoff


async def test_stops_when_retry_after_is_too_long():
    sleeps = Sleeps()
    operation = failing(status_error(429, {"Retry-After": "120"}))
    with pytest.raises(RetryError, match="wait 120s"):
        await retry(operation, RetryPolicy(max_retry_after=30), sleep=sleeps)
    assert sleeps == [] and len(operation.calls) == 1
