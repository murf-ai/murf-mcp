"""Test doubles: fake voices, WAV clips and an offline Murf API (httpx.MockTransport)."""

import asyncio
import base64
import io
import json
from typing import Any, Callable, Dict, List, Optional

import httpx
from murf import ApiVoice
from murf.types import StyleDetails
import numpy as np
import soundfile as sf

CDN = "https://cdn.murf.test"


def make_voice(
    voice_id: str,
    gender: str = "Female",
    locales: Optional[Dict[str, List[str]]] = None,
    name: Optional[str] = None,
) -> ApiVoice:
    """An ApiVoice; `locales` maps locale -> available styles."""
    locales = locales if locales is not None else {"en-US": ["Conversational", "Promo"]}
    primary = next(iter(locales), None)
    return ApiVoice(
        voice_id=voice_id,
        display_name=name or voice_id.split("-")[-1].title(),
        gender=gender,
        locale=primary,
        accent="US & Canada",
        description="test voice",
        available_styles=locales.get(primary, []) if primary else [],
        supported_locales={
            loc: StyleDetails(detail=loc, available_styles=styles) for loc, styles in locales.items()
        },
    )


def default_voices() -> List[ApiVoice]:
    return [
        make_voice("en-US-natalie", "Female", {"en-US": ["Conversational", "Promo"], "hi-IN": ["Conversational"]}),
        make_voice("en-US-ken", "Male", {"en-US": ["Conversational", "Narration"]}),
        make_voice("en-UK-hazel", "Female", {"en-UK": ["Conversational"]}),
        make_voice("hi-IN-kabir", "Male", {"hi-IN": ["General"], "en-IN": ["General"]}),
    ]


def wav_bytes(duration_ms: int = 400, sample_rate: int = 44100, volume_db: float = -12.0) -> bytes:
    """A mono 16-bit WAV sine tone whose peak is `volume_db` dBFS."""
    frames = int(round(sample_rate * duration_ms / 1000))
    t = np.arange(frames) / sample_rate
    tone = 10 ** (volume_db / 20) * np.sin(2 * np.pi * 440 * t)
    buffer = io.BytesIO()
    sf.write(buffer, tone, sample_rate, format="WAV", subtype="PCM_16")
    return buffer.getvalue()


def _voice_json(voice: ApiVoice) -> Dict[str, Any]:
    return {
        "voiceId": voice.voice_id,
        "displayName": voice.display_name,
        "gender": voice.gender,
        "locale": voice.locale,
        "accent": voice.accent,
        "description": voice.description,
        "availableStyles": voice.available_styles,
        "supportedLocales": {
            loc: {"detail": d.detail, "availableStyles": d.available_styles}
            for loc, d in (voice.supported_locales or {}).items()
        },
    }


Hook = Callable[[Dict[str, Any], int], Any]


class FakeMurf:
    """
    Offline Murf API. Every generate() call is recorded in `requests` (the JSON body).

    - gen2_available=False answers GEN2 requests with Murf's "use GEN3" 400.
    - on_generate(body, call_number) may return an httpx.Response (or raise) to override
      a response; it may be async (to simulate slow requests).
    - download_failures: status codes returned, in order, before a clip downloads.
    - word_durations: whether responses include word timings.
    """

    def __init__(
        self,
        voices: Optional[List[ApiVoice]] = None,
        *,
        gen2_available: bool = True,
        clip_ms: int = 400,
        word_durations: bool = False,
    ):
        self.voices = voices if voices is not None else default_voices()
        self.voices_by_model: Dict[str, List[ApiVoice]] = {}  # e.g. {"gen2": [...]}; else voices
        self.gen2_available = gen2_available
        self.clip_ms = clip_ms
        self.word_durations = word_durations
        self.on_generate: Optional[Hook] = None
        self.download_failures: List[int] = []
        self.requests: List[Dict[str, Any]] = []
        self.voice_requests: List[str] = []
        self.downloads: List[str] = []
        self.clip_rates: Dict[str, int] = {}  # clip URL -> sample rate it was requested at
        self.completed: List[str] = []  # texts whose generate() returned
        self.transport = httpx.MockTransport(self.handle)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/speech/voices":
            model = request.url.params.get("model", "")
            self.voice_requests.append(model)
            voices = self.voices_by_model.get(model, self.voices)
            return httpx.Response(200, json=[_voice_json(v) for v in voices])
        if request.url.path == "/v1/speech/generate":
            return await self._generate(json.loads(request.content))
        if str(request.url).startswith(CDN):
            return self._download(request)
        return httpx.Response(404, text="not found")

    async def _generate(self, body: Dict[str, Any]) -> httpx.Response:
        self.requests.append(body)
        if self.on_generate is not None:
            override = self.on_generate(body, len(self.requests))
            if asyncio.iscoroutine(override):
                override = await override
            if override is not None:
                return override
        if body.get("modelVersion") == "GEN2" and not self.gen2_available:
            return httpx.Response(
                400,
                json={
                    "errorMessage": "Gen2 is not available for your account. "
                    "Please set modelVersion to GEN3.",
                    "errorCode": 400,
                },
            )
        self.completed.append(body["text"])
        number = len(self.requests)
        clip_url = f"{CDN}/clip-{number}.wav"
        self.clip_rates[clip_url] = int(body.get("sampleRate") or 44100)
        response: Dict[str, Any] = {
            "audioFile": clip_url,
            "audioLengthInSeconds": self.clip_ms / 1000,
            "remainingCharacterCount": 100000 - number,
            "wordDurations": None,
            "warning": None,
        }
        if self.word_durations:
            words = body["text"].split()
            step = self.clip_ms // max(1, len(words))
            response["wordDurations"] = [
                {"word": w, "startMs": i * step, "endMs": (i + 1) * step} for i, w in enumerate(words)
            ]
        if body.get("encodeAsBase64"):
            response["audioFile"] = None
            response["encodedAudio"] = base64.b64encode(
                wav_bytes(self.clip_ms, int(body["sampleRate"]))
            ).decode()
        return httpx.Response(200, json=response)

    def _download(self, request: httpx.Request) -> httpx.Response:
        self.downloads.append(str(request.url))
        if self.download_failures:
            return httpx.Response(self.download_failures.pop(0), text="<html><title>Busy</title></html>")
        rate = self.clip_rates.get(str(request.url), 44100)  # like Murf: the requested rate
        return httpx.Response(200, content=wav_bytes(self.clip_ms, rate))
