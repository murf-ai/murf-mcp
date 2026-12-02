import asyncio

import httpx
import pytest
from murf.core.api_error import ApiError

from murf_mcp.murf_api import (
    ORIGIN,
    MurfAPIError,
    MurfService,
    describe_error,
    gather_or_cancel,
    suggested_model,
)
from murf_mcp.retry import RetryError, RetryPolicy
from conftest import FAST_RETRIES

URL = f"https://api.murf.ai/v1/speech/generate?origin={ORIGIN}"
REQUEST = httpx.Request("POST", URL)
PARAMS = {"text": "Hello.", "voice_id": "en-US-natalie", "format": "WAV"}


def status_error(status, **kwargs) -> httpx.HTTPStatusError:
    response = httpx.Response(status, request=REQUEST, **kwargs)
    return httpx.HTTPStatusError(f"Error for url '{URL}'", request=REQUEST, response=response)


# ----------------------------------------------------------------------------- errors


def test_html_gateway_page_is_reduced_to_its_title():
    page = "<html><head><title>504 Gateway Time-out</title></head><body><h1>504</h1>" + "x" * 5000
    message = describe_error(status_error(504, text=page))
    assert message.startswith("Murf API error 504: 504 Gateway Time-out.")
    assert "busy or timed out" in message and "<" not in message and len(message) < 300


@pytest.mark.parametrize(
    "status, hint",
    [(401, "MURF_API_KEY is invalid"), (403, "MURF_API_KEY is invalid"), (402, "character quota"),
     (429, "MURF_MAX_CONCURRENCY"), (500, "busy")],
)
def test_status_hints(status, hint):
    message = describe_error(status_error(status, json={"errorMessage": "Nope."}))
    assert message.startswith(f"Murf API error {status}: Nope.") and hint in message
    assert ".." not in message


def test_json_error_fields():
    body = {"error_message": "Concurrency limit reached", "error": "concurrency_limit_exceeded"}
    assert "Concurrency limit reached" in describe_error(status_error(429, json=body))
    assert "concurrency_limit_exceeded" in describe_error(status_error(429, json={"error": "concurrency_limit_exceeded"}))


def test_messages_never_include_urls():
    for error in (
        status_error(404, text="missing"),
        RetryError(status_error(503, text="busy"), 3, "Gave up"),
        httpx.ConnectError(f"cannot connect to {URL}", request=REQUEST),
        httpx.ReadTimeout(f"timeout {URL}", request=REQUEST),
    ):
        assert "http" not in describe_error(error) and "http" not in describe_error(error, api=False)


def test_download_errors_have_no_api_key_hint():
    message = describe_error(status_error(403, text="AccessDenied"), api=False)
    assert message.startswith("HTTP error 403") and "MURF_API_KEY" not in message


def test_retry_error_mentions_attempts_and_other_kinds():
    message = describe_error(RetryError(status_error(503, text="Service Unavailable"), 3, "Gave up"))
    assert "503" in message and "Gave up after 3 attempt(s)" in message
    assert describe_error(httpx.ReadTimeout("x", request=REQUEST)) == "The request to Murf timed out."
    assert "ConnectError" in describe_error(httpx.ConnectError("x", request=REQUEST))
    assert describe_error(ApiError(status_code=200, body="garbage")) == "Murf API error 200: garbage."
    assert describe_error(MurfAPIError("custom")) == "custom"
    assert describe_error(KeyError("secret text")) == "Unexpected error (KeyError)."


def test_suggested_model():
    body = {"errorMessage": "Gen2 is not available for your account. Please set modelVersion to GEN3."}
    assert suggested_model(status_error(400, json=body)) == "GEN3"
    assert suggested_model(status_error(400, json={"errorMessage": "bad style"})) is None
    assert suggested_model(status_error(403, json=body)) is None
    assert suggested_model(ValueError()) is None


async def test_gather_or_cancel_cancels_siblings_and_raises_first_error():
    cancelled = []

    async def slow():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def boom():
        raise ValueError("first")

    with pytest.raises(ValueError, match="first"):
        await gather_or_cancel([slow(), boom(), slow()])
    assert cancelled == [True, True]

    async def value(n):
        return n

    assert await gather_or_cancel([value(1), value(2)]) == [1, 2]


# ----------------------------------------------------------------------------- client


async def test_missing_api_key():
    service = MurfService()
    with pytest.raises(MurfAPIError, match="MURF_API_KEY is not set"):
        await service.synthesize(PARAMS)
    assert not service.has_api_key


async def test_error_responses_keep_headers_through_the_sdk(fake_murf):
    """The response hook exposes Retry-After, which the SDK's ApiError would drop."""
    fake_murf.on_generate = lambda body, n: httpx.Response(429, headers={"Retry-After": "5"}, json={"error": "concurrency_limit_exceeded"})
    service = MurfService("k", transport=fake_murf.transport, policy=RetryPolicy(max_retry_after=1))
    with pytest.raises(RetryError, match="wait 5s") as info:
        await service.synthesize(PARAMS)
    assert info.value.last_error.response.headers["retry-after"] == "5"
    await service.aclose()


async def test_retry_after_then_success(fake_murf, service):
    fake_murf.on_generate = lambda body, n: (
        httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "x"}) if n == 1 else None
    )
    result = await service.synthesize(PARAMS)
    assert result.audio_url and len(fake_murf.requests) == 2


async def test_non_retryable_error_is_not_retried(fake_murf, service):
    fake_murf.on_generate = lambda body, n: httpx.Response(402, json={"errorMessage": "Quota"})
    with pytest.raises(httpx.HTTPStatusError):
        await service.synthesize(PARAMS)
    assert len(fake_murf.requests) == 1


async def test_server_errors_are_retried_then_reported(fake_murf, service):
    fake_murf.on_generate = lambda body, n: httpx.Response(504, text="<html><title>Gateway Time-out</title></html>")
    with pytest.raises(RetryError) as info:
        await service.synthesize(PARAMS)
    assert len(fake_murf.requests) == FAST_RETRIES.max_attempts
    assert "Gateway Time-out" in describe_error(info.value)


async def test_model_switch_is_learned_and_not_counted_as_attempt(fake_murf, service):
    fake_murf.gen2_available = False
    notes = set()
    result = await service.synthesize(PARAMS, notes=notes)
    assert result.model == "GEN3"
    assert [r["modelVersion"] for r in fake_murf.requests] == ["GEN2", "GEN3"]
    assert service.learned_model == "GEN3" and service.current_model() == "GEN3"
    assert notes == {"GEN2 is not available for this Murf account, so GEN3 was used."}
    await service.synthesize(PARAMS)
    assert fake_murf.requests[-1]["modelVersion"] == "GEN3"


async def test_model_switch_happens_once(fake_murf, service):
    fake_murf.on_generate = lambda body, n: httpx.Response(
        400, json={"errorMessage": "Please set modelVersion to GEN9."}
    ) if body["modelVersion"] == "GEN2" else httpx.Response(
        400, json={"errorMessage": "Please set modelVersion to GEN2."}
    )
    with pytest.raises(httpx.HTTPStatusError):
        await service.synthesize(PARAMS)
    assert [r["modelVersion"] for r in fake_murf.requests] == ["GEN2", "GEN9"]


async def test_configured_model_is_used_and_not_overwritten(fake_murf, service, monkeypatch):
    monkeypatch.setenv("MURF_MODEL_VERSION", "GEN3")
    await service.synthesize(PARAMS)
    assert fake_murf.requests[0]["modelVersion"] == "GEN3"

    monkeypatch.setenv("MURF_MODEL_VERSION", "GEN2")
    fake_murf.gen2_available = False
    result = await service.synthesize(PARAMS)
    assert result.model == "GEN3" and service.learned_model is None


async def test_turn_model_preference(fake_murf, service):
    await service.synthesize(PARAMS, preferred_model="GEN3")
    assert fake_murf.requests[0]["modelVersion"] == "GEN3"


async def test_zero_retention_request_and_missing_inline_audio(fake_murf, service):
    result = await service.synthesize(PARAMS | {"sample_rate": 24000.0}, zero_retention=True)
    body = fake_murf.requests[0]
    assert body["encodeAsBase64"] is True and body["modelVersion"] == "GEN3"
    assert result.encoded_audio and result.audio_url is None

    fake_murf.on_generate = lambda body, n: httpx.Response(
        200, json={"audioFile": "https://cdn.murf.test/x.wav", "audioLengthInSeconds": 1, "remainingCharacterCount": 1}
    )
    with pytest.raises(MurfAPIError, match="Enterprise"):
        await service.synthesize(PARAMS, zero_retention=True)


async def test_concurrency_limit(fake_murf):
    active, peak = 0, 0

    async def track(body, n):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1

    fake_murf.on_generate = track
    service = MurfService("k", transport=fake_murf.transport, max_concurrency=2)
    await asyncio.gather(*[service.synthesize(PARAMS) for _ in range(6)])
    assert peak == 2
    await service.aclose()


async def test_voice_catalog_is_cached_and_shared(fake_murf, service):
    first, second = await asyncio.gather(service.get_voices(), service.get_voices())
    assert first is second and fake_murf.voice_requests == ["gen2"]
    await service.get_voices()
    assert fake_murf.voice_requests == ["gen2"]
    await service.get_voices("GEN3")
    assert fake_murf.voice_requests == ["gen2", "gen3"]


async def test_prefetch_loads_every_model(fake_murf, service):
    service.prefetch_voices()
    await asyncio.gather(*service._voice_fetches.values())
    assert sorted(fake_murf.voice_requests) == ["gen2", "gen3"]


async def test_voice_errors_become_murf_api_errors(fake_murf):
    fake_murf.voices = []

    async def unauthorized(request):
        return httpx.Response(401, json={"errorMessage": "Invalid api key"})

    service = MurfService("bad", transport=httpx.MockTransport(unauthorized), policy=FAST_RETRIES)
    with pytest.raises(MurfAPIError, match="Could not load Murf voices. Murf API error 401"):
        await service.get_voices()
    await service.aclose()


async def test_fetch_audio_retries_downloads(fake_murf, service):
    fake_murf.download_failures = [503]
    first = await service.synthesize(PARAMS)
    second = await service.synthesize(PARAMS | {"sample_rate": 24000.0}, zero_retention=True)
    payloads = await service.fetch_audio([first, second])
    assert all(p.startswith(b"RIFF") for p in payloads)
    assert len(fake_murf.downloads) == 2  # one failure + one success; inline audio not downloaded


async def test_fetch_audio_rejects_bad_base64(service):
    from murf_mcp.murf_api import Synthesis

    with pytest.raises(MurfAPIError, match="could not be decoded"):
        await service.fetch_audio([Synthesis("GEN3", None, "not base64!!")])
