"""
Everything that talks to Murf: the API client, model selection, the voice catalog
cache, speech synthesis and downloading the generated clips.

Errors: every HTTP error response is raised as httpx.HTTPStatusError by a response
hook on our own httpx client (see _raise_for_status), before the Murf SDK turns it into
an ApiError. That keeps the response headers, so retries can honor Retry-After, which
the SDK's ApiError (status code and body only) would lose.
"""

import asyncio
import base64
import binascii
import importlib.metadata
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Dict, List, Optional, Sequence, Set, Tuple, TypeVar

import httpx
from murf import ApiVoice, AsyncMurf
from murf.core.api_error import ApiError

from murf_mcp import config
from murf_mcp.retry import DEFAULT_POLICY, RetryError, RetryPolicy, retry, retry_after_seconds
from murf_mcp.subtitles import RawWord

T = TypeVar("T")

# Request timings go to stderr, which Claude Desktop saves as mcp-server-<name>.log.
log = logging.getLogger(__name__)

# Voice catalogs are cached in memory per model and refreshed in the background.
VOICE_CACHE_TTL_SECONDS = 60 * 60
MAX_PARALLEL_DOWNLOADS = 8


def _origin() -> str:
    """Value of the `origin` query parameter, so Murf can tell MCP traffic apart."""
    try:
        version = importlib.metadata.version("murf-mcp")
    except importlib.metadata.PackageNotFoundError:
        version = "dev"
    return f"murf_mcp_{version}"


ORIGIN = _origin()
_MODEL_HINT = re.compile(r"modelVersion to (GEN\d+)", re.IGNORECASE)
_MAX_DETAIL_CHARS = 300


class MurfAPIError(Exception):
    """A Murf request failed for good. The message is meant for the model."""


@dataclass(frozen=True)
class Synthesis:
    """One successful Synthesize Speech response."""

    model: str
    audio_url: Optional[str]
    encoded_audio: Optional[str]  # Base64 audio, with zero retention
    words: List[RawWord] = field(default_factory=list)  # Murf's word timings, if any
    remaining_characters: Optional[int] = None
    warning: Optional[str] = None


# ----------------------------------------------------------------------------- errors


def _detail(body: Any) -> str:
    """The useful part of an error body (JSON message or an HTML page's title)."""
    if isinstance(body, dict):
        text = str(
            body.get("error_message")
            or body.get("errorMessage")
            or body.get("message")
            or body.get("error")
            or body
        )
    else:
        text = str(body or "").strip()
        if "<html" in text.lower():  # gateway error pages
            title = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
            text = title.group(1) if title else re.sub(r"<[^>]+>", " ", text)
        text = " ".join(text.split())
    if len(text) > _MAX_DETAIL_CHARS:
        text = text[: _MAX_DETAIL_CHARS - 3] + "..."
    return text or "no details"


def _response_detail(response: httpx.Response) -> str:
    try:
        return _detail(response.json())
    except ValueError:
        return _detail(response.text)


def _status_hint(status: int) -> str:
    if status in (401, 403):
        return (
            " The MURF_API_KEY is invalid or inactive. Check it at "
            "https://murf.ai/api/dashboard and update the MCP server config."
        )
    if status == 402:
        return " The Murf subscription has expired or the character quota is used up."
    if status == 429:
        return (
            " Too many requests at once for this Murf plan, even after the server lowered "
            "its own limit. Another app may be using the same API key; try again shortly."
        )
    if status >= 500:
        return " Murf's service is busy or timed out; try again in a moment."
    return ""


def describe_error(error: BaseException, *, api: bool = True) -> str:
    """
    Plain-text explanation of a failed request, without URLs or credentials.
    `api=False` is for clip downloads, where API-key hints don't apply.
    """
    suffix = ""
    if isinstance(error, RetryError):
        suffix = f" ({error})."
        error = error.last_error
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        source = "Murf API error" if api else "HTTP error"
        message = f"{source} {status}: {_response_detail(error.response).rstrip('.')}."
        if api:
            message += _status_hint(status)
    elif isinstance(error, ApiError):  # e.g. a success status with an unreadable body
        message = f"Murf API error {error.status_code}: {_detail(error.body).rstrip('.')}."
    elif isinstance(error, httpx.TimeoutException):
        message = "The request to Murf timed out."
    elif isinstance(error, httpx.TransportError):
        message = f"Could not reach Murf ({type(error).__name__}). Check the network connection."
    elif isinstance(error, MurfAPIError):
        message = str(error)
    else:
        message = f"Unexpected error ({type(error).__name__})."
    return message + suffix


def suggested_model(error: BaseException) -> Optional[str]:
    """The model a 400 'not available for your account' error asks for, if any."""
    if not isinstance(error, httpx.HTTPStatusError) or error.response.status_code != 400:
        return None
    match = _MODEL_HINT.search(error.response.text)
    return match.group(1).upper() if match else None


async def gather_or_cancel(awaitables: Sequence[Awaitable[T]]) -> List[T]:
    """
    Run awaitables concurrently and return their results in order. On the first failure
    the others are cancelled (no more Murf characters spent) and that error is raised.
    """
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(_as_coroutine(a)) for a in awaitables]
    except BaseExceptionGroup as errors:
        raise _first_leaf(errors)
    return [task.result() for task in tasks]


async def _as_coroutine(awaitable: Awaitable[T]) -> T:
    return await awaitable


def _first_leaf(group: BaseExceptionGroup) -> BaseException:
    first = group.exceptions[0]
    return _first_leaf(first) if isinstance(first, BaseExceptionGroup) else first


def _error_status(error: BaseException) -> str:
    """Short reason for the logs: the HTTP status, or the exception type."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


async def _raise_for_status(response: httpx.Response) -> None:
    """httpx response hook: raise HTTPStatusError (with headers) for 3xx, 4xx and 5xx.

    Redirects are refused, not followed: the SDK sends the key in an "api-key" header,
    which httpx (unlike Authorization) keeps on a redirect to another host or to http.
    """
    if response.is_error or response.is_redirect:
        await response.aread()
        response.raise_for_status()


# ----------------------------------------------------------------------------- limits


class AdaptiveLimit:
    """
    Concurrency limit that adapts to the Murf plan. Starts at `maximum`; a 429 (too
    many requests) lowers it to just below what was in flight, so it settles at what the
    account allows; after GROW_AFTER successes in a row it rises by one again, up to
    `maximum`.

    A burst of 429s (every in-flight request refused at once) lowers it only once: a
    429 for a request that took its slot before the last decrease says nothing new.
    acquire() returns that request's epoch for throttled() to tell the two apart.
    """

    GROW_AFTER = 20

    def __init__(self, maximum: int):
        self.maximum = max(1, maximum)
        self.limit = self.maximum
        self.active = 0
        self._waiters: List["asyncio.Future[None]"] = []
        self._successes = 0
        self._epoch = 0  # bumped on every decrease

    async def acquire(self) -> int:
        while self.active >= self.limit:
            waiter: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
            try:
                await waiter
            finally:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
        self.active += 1
        return self._epoch

    def release(self) -> None:
        self.active -= 1
        self._wake()

    def throttled(self, epoch: Optional[int] = None) -> bool:
        """
        A request holding a slot (taken at `epoch`) got a 429. Lower the limit below
        what was in flight, unless it was already lowered since that request started.
        True if the request should be retried without counting an attempt; False when
        the limit is already 1 (nothing left to learn, so the 429 is a real failure).
        """
        self._successes = 0
        if epoch is not None and epoch < self._epoch:
            return True  # part of a burst that already lowered the limit
        lowered = max(1, min(self.limit, self.active) - 1)
        if lowered >= self.limit:
            return False
        self.limit = lowered
        self._epoch += 1
        return True

    def succeeded(self) -> None:
        self._successes += 1
        if self.limit < self.maximum and self._successes >= self.GROW_AFTER:
            self.limit += 1
            self._successes = 0
            self._wake()

    def _wake(self) -> None:
        # Wake every waiter; each re-checks the limit, so order doesn't matter.
        waiters, self._waiters = self._waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)


class _Throttled(Exception):
    """A 429 that lowered the concurrency limit: retried without using up an attempt."""

    def __init__(self, error: httpx.HTTPStatusError):
        super().__init__(str(error))
        self.error = error


# ----------------------------------------------------------------------------- service


class MurfService:
    """
    Murf API access for the server's lifetime: one client, one concurrency limit, the
    model learned for this account and the voice catalogs.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        policy: RetryPolicy = DEFAULT_POLICY,
        max_concurrency: int = config.MAX_CONCURRENT_REQUESTS,
    ):
        """`api_key` defaults to MURF_API_KEY; `transport` lets tests fake the network."""
        self._api_key = api_key
        self._transport = transport
        self.policy = policy
        self._http: Optional[httpx.AsyncClient] = None
        self._client: Optional[AsyncMurf] = None
        self.limit = AdaptiveLimit(max_concurrency)
        self.learned_model: Optional[str] = None
        self._voice_cache: Dict[str, Tuple[float, List[ApiVoice]]] = {}
        self._voice_fetches: Dict[str, "asyncio.Task[List[ApiVoice]]"] = {}

    @property
    def has_api_key(self) -> bool:
        return bool(self._api_key or config.api_key())

    @property
    def client(self) -> AsyncMurf:
        if self._client is None:
            key = self._api_key or config.api_key()
            if not key:
                raise MurfAPIError(
                    "MURF_API_KEY is not set. Add it to the 'env' block of the Murf MCP "
                    "server config. Get a key at https://murf.ai/api/dashboard"
                )
            self._http = httpx.AsyncClient(
                params={"origin": ORIGIN},  # the SDK sends python_sdk_<version>; we identify as MCP
                timeout=config.REQUEST_TIMEOUT_SECONDS,
                follow_redirects=False,  # never send the api-key header elsewhere
                event_hooks={"response": [_raise_for_status]},
                transport=self._transport,
            )
            self._client = AsyncMurf(
                api_key=key, timeout=config.REQUEST_TIMEOUT_SECONDS, httpx_client=self._http
            )
        return self._client

    async def aclose(self) -> None:
        for task in self._voice_fetches.values():
            task.cancel()
        if self._http is not None:
            await self._http.aclose()
        self._http = self._client = None

    def current_model(self) -> str:
        """Model to use when a request doesn't name one."""
        return config.configured_model() or self.learned_model or config.DEFAULT_MODEL

    # ------------------------------------------------------------------------- voices

    async def _fetch_voices(self, key: str) -> List[ApiVoice]:
        try:
            voices = await retry(
                lambda: self.client.text_to_speech.get_voices(model=key), self.policy
            )
        except (httpx.HTTPError, RetryError, ApiError) as e:
            raise MurfAPIError(f"Could not load Murf voices. {describe_error(e)}") from e
        self._voice_cache[key] = (time.monotonic(), voices)
        return voices

    def _start_voice_fetch(self, key: str) -> "asyncio.Task[List[ApiVoice]]":
        """Start fetching a catalog, or join the fetch already running for it."""
        task = self._voice_fetches.get(key)
        if task is None or task.done():
            task = asyncio.create_task(self._fetch_voices(key))
            # Mark background failures as handled; callers that await still see them.
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            self._voice_fetches[key] = task
        return task

    def prefetch_voices(self) -> None:
        """Start loading every model's catalog in the background (at server start)."""
        if self.has_api_key:
            for model in config.SUPPORTED_MODELS:
                self._start_voice_fetch(model.lower())

    async def get_voices(self, model: Optional[str] = None) -> List[ApiVoice]:
        """
        Voice catalog for a model (List Voices takes it lowercase, e.g. gen3).

        Served from memory: a stale catalog is returned immediately while a fresh one
        loads in the background, and concurrent callers share a single request.
        """
        key = (model or self.current_model()).lower()
        cached = self._voice_cache.get(key)
        if cached:
            fetched_at, voices = cached
            if time.monotonic() - fetched_at > VOICE_CACHE_TTL_SECONDS:
                self._start_voice_fetch(key)
            return voices
        # shield: a cancelled tool call must not cancel the fetch other callers share.
        return await asyncio.shield(self._start_voice_fetch(key))

    # ------------------------------------------------------------------------- speech

    def model_for(self, preferred: Optional[str], zero_retention: bool = False) -> str:
        """The model a request will be synthesized with (before any switch Murf asks for)."""
        return self._choose_model(preferred, None, zero_retention)

    def _choose_model(
        self, preferred: Optional[str], switched_to: Optional[str], zero_retention: bool
    ) -> str:
        if zero_retention:
            return config.ZERO_RETENTION_MODEL
        return switched_to or preferred or self.current_model()

    async def synthesize(
        self,
        params: Dict[str, Any],
        *,
        preferred_model: Optional[str] = None,
        zero_retention: bool = False,
        notes: Optional[Set[str]] = None,
        label: str = "request",
    ) -> Synthesis:
        """
        Synthesize one request (`params` are generate() arguments except the model).

        Runs under the shared concurrency limit and retries transient failures. If the
        account can't use the chosen model, switches once to the model Murf asks for
        (not counted as a failed attempt) and remembers it for the session. A 429 that
        lowers the concurrency limit is retried without counting as an attempt either.
        """
        switched_to: Optional[str] = None
        attempted: List[str] = []

        async def attempt() -> Synthesis:
            queued = time.monotonic()
            epoch = await self.limit.acquire()
            try:
                # Chosen once a slot is free, so a request that waited in the queue picks
                # up a model learned by earlier requests.
                model = self._choose_model(preferred_model, switched_to, zero_retention)
                attempted.append(model)
                started = time.monotonic()
                where = f"Murf {label}: {model} try {len(attempted)}"
                waited = f", waited {started - queued:.1f}s for a slot" if started - queued >= 0.1 else ""
                try:
                    response = await self.client.text_to_speech.generate(
                        **params,
                        # The SDK types this as GEN2 only; the API also accepts GEN3.
                        model_version=model,  # type: ignore[arg-type]
                        encode_as_base_64=zero_retention,
                    )
                except asyncio.CancelledError:
                    log.info("%s cancelled after %.1fs%s", where, time.monotonic() - started, waited)
                    raise
                except Exception as error:
                    log.info(
                        "%s failed after %.1fs%s: %s",
                        where, time.monotonic() - started, waited, _error_status(error),
                    )
                    if (
                        isinstance(error, httpx.HTTPStatusError)
                        and error.response.status_code == 429
                        and self.limit.throttled(epoch)
                    ):
                        log.info("Murf: too many requests at once; limit is %d", self.limit.limit)
                        raise _Throttled(error) from error
                    raise
                self.limit.succeeded()
                log.info("%s ok in %.1fs%s", where, time.monotonic() - started, waited)
            finally:
                self.limit.release()
            return _to_synthesis(response, model, zero_retention)

        while True:
            try:
                return await retry(attempt, self.policy)
            except _Throttled as throttled:
                requested = retry_after_seconds(throttled.error)
                if requested is not None and requested > self.policy.max_retry_after:
                    raise RetryError(
                        throttled.error, len(attempted),
                        f"Murf asked to wait {requested:.0f}s before retrying; stopped",
                    ) from throttled.error
                await asyncio.sleep(requested if requested is not None else self.policy.backoff(1))
                continue
            except httpx.HTTPStatusError as error:
                suggested = suggested_model(error)
                if switched_to or not suggested or suggested == attempted[-1]:
                    raise
                switched_to = suggested
                if config.configured_model() is None:
                    self.learned_model = suggested
                if notes is not None:
                    notes.add(
                        f"{attempted[-1]} is not available for this Murf account, "
                        f"so {suggested} was used."
                    )

    async def fetch_audio(self, syntheses: Sequence[Synthesis]) -> List[bytes]:
        """Each clip's audio bytes: decoded inline audio, or downloaded (with retries)."""
        payloads: List[Optional[bytes]] = []
        for synthesis in syntheses:
            if synthesis.encoded_audio:
                try:
                    payloads.append(base64.b64decode(synthesis.encoded_audio, validate=True))
                except (binascii.Error, ValueError) as e:
                    raise MurfAPIError("Murf returned inline audio that could not be decoded.") from e
            else:
                payloads.append(None)

        pending: List[Tuple[int, str]] = []
        for index, synthesis in enumerate(syntheses):
            if payloads[index] is None:
                if not synthesis.audio_url:
                    raise MurfAPIError("Murf did not return an audio file.")
                pending.append((index, synthesis.audio_url))
        if pending:
            slots = asyncio.Semaphore(MAX_PARALLEL_DOWNLOADS)
            async with httpx.AsyncClient(
                timeout=config.REQUEST_TIMEOUT_SECONDS,
                follow_redirects=True,
                transport=self._transport,
            ) as http:

                async def download(url: str) -> bytes:
                    async with slots:
                        response = await http.get(url)
                        response.raise_for_status()
                        return response.content

                downloaded = await gather_or_cancel(
                    [retry(lambda url=url: download(url), self.policy) for _, url in pending]
                )
            for (index, _), data in zip(pending, downloaded):
                payloads[index] = data
        return [p or b"" for p in payloads]


def _to_synthesis(response: Any, model: str, zero_retention: bool) -> Synthesis:
    """Check a generate() response and keep what the pipeline needs."""
    if zero_retention:
        # Never fall back to the URL: that copy is exactly what zero retention avoids.
        if not response.encoded_audio:
            raise MurfAPIError(
                "Murf did not return inline (zero-retention) audio. Murf lists zero "
                "retention as an Enterprise plan feature; this account may not include it."
            )
    elif not response.audio_file:
        raise MurfAPIError("Murf did not return an audio file.")
    return Synthesis(
        model=model,
        audio_url=None if zero_retention else response.audio_file,
        encoded_audio=response.encoded_audio if zero_retention else None,
        words=[(w.word, w.start_ms, w.end_ms) for w in (response.word_durations or [])],
        remaining_characters=response.remaining_character_count,
        warning=response.warning,
    )
