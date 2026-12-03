"""
The text_to_speech pipeline. Generation is all-or-nothing:

    validate -> synthesize every chunk -> fetch every clip -> mix, encode, write
    manifest and subtitles in a temporary folder -> move the finished files into a new
    numbered folder of the project

Nothing is written to the output folder until the last step. If any request fails for
good, the other requests are cancelled, the temporary files are removed, and the
error explains what went wrong.
"""

import asyncio
import json
import logging
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, TypeVar

import httpx
from murf.core.api_error import ApiError

from murf_mcp import config, storage
from murf_mcp.audio import AudioError, Clip, export, mix
from murf_mcp.manifest import ESTIMATED_TIMING_NOTE, build_manifest, subtitle_files
from murf_mcp.model import OutputSettings, Speaker, Turn
from murf_mcp.murf_api import MurfAPIError, MurfService, Synthesis, describe_error, gather_or_cancel
from murf_mcp.planning import ResolvedSpeaker, TurnPlan, check_length, plan_request
from murf_mcp.retry import RetryError
from murf_mcp.text_split import PAUSE_TAG, has_speech, split_text

# Murf's volumeOffset scale (-50..50) is applied locally, mapped linearly to +/-12 dB:
# Murf doesn't document a dB curve for it.
#
# Why not pass it to Murf: /v1/speech/generate (and the SDK's generate()) has no
# volume_offset parameter, so passing one would make generate() raise TypeError.
# Only Falcon accepts volumeOffset, on the streaming endpoint (/v1/speech/stream). When
# Falcon is integrated, route its requests to that endpoint, pass volume_offset there
# and skip the local gain for those clips.
DB_PER_VOLUME_STEP = 12 / 50

log = logging.getLogger(__name__)
T = TypeVar("T")

_REQUEST_ERRORS = (httpx.HTTPError, RetryError, ApiError, MurfAPIError)


class GenerationError(Exception):
    """Generation failed and nothing was saved. The message is meant for the model."""


@dataclass
class Chunk:
    """One Murf request: a piece of a turn's text plus the turn's settings."""

    plan: TurnPlan
    text: str


@dataclass
class Progress:
    """How far a running generation has got, for "still generating" replies."""

    stage: str = "checking the request"
    parts_done: int = 0
    parts_total: int = 0

    def describe(self) -> str:
        if self.stage == "synthesizing":
            return f"{self.parts_done} of {self.parts_total} parts synthesized"
        return self.stage


@dataclass
class GenerationResult:
    project: Path
    folder: Path
    audio_path: Path
    manifest_path: Path
    subtitle_paths: List[Path]
    duration_seconds: float
    output: OutputSettings
    models: List[str]
    speakers: List[ResolvedSpeaker]
    turn_count: int
    chunk_count: int
    remaining_characters: Optional[int]
    notes: List[str] = field(default_factory=list)


def split_turn(plan: TurnPlan, max_chars: int = config.MAX_CHARS_PER_CHUNK) -> List[Chunk]:
    """
    Split a turn into request-sized chunks.

    Pause-only pieces are merged into a neighbour, since Murf needs text to speak.
    Turns with a target audio_duration are not split (the duration applies per request).
    """
    if plan.turn.audio_duration:
        return [Chunk(plan, plan.turn.text)]
    pieces: List[str] = []
    for piece in split_text(plan.turn.text, max_chars):
        if pieces and (not has_speech(pieces[-1]) or not has_speech(piece)):
            pieces[-1] = f"{pieces[-1]} {piece}"
        else:
            pieces.append(piece)
    return [Chunk(plan, piece) for piece in pieces if has_speech(piece)]


def generate_params(chunk: Chunk, sample_rate: int) -> Dict[str, Any]:
    """Arguments for Murf's generate(), except the model (chosen by MurfService)."""
    plan, turn = chunk.plan, chunk.plan.turn
    params: Dict[str, Any] = {
        "text": chunk.text,
        "voice_id": plan.speaker.voice_id,
        # Always fetch lossless mono; volume, panning and encoding happen locally.
        "format": "WAV",
        "channel_type": "MONO",
        "sample_rate": float(sample_rate),
        "rate": plan.rate,
        "pitch": plan.pitch,
        "variation": turn.variation,
    }
    if plan.locale:
        params["locale"] = plan.locale
    if plan.style:
        params["style"] = plan.style
    if turn.audio_duration:
        params["audio_duration"] = turn.audio_duration
    if turn.pronunciation_dictionary:
        params["pronunciation_dictionary"] = {
            word: detail.model_dump() for word, detail in turn.pronunciation_dictionary.items()
        }
    return params


def local_gain_db(plan: TurnPlan) -> float:
    """Gain applied on this machine for the turn's volume_offset (0 if unset)."""
    return (plan.volume_offset or 0) * DB_PER_VOLUME_STEP


def _first_text(content: Sequence[Turn]) -> str:
    return PAUSE_TAG.sub(" ", content[0].text) if content else ""


def _rejected_request(error: BaseException) -> bool:
    """True for a 4xx refusal (other than rate limiting) rather than an outage."""
    if not isinstance(error, httpx.HTTPStatusError):
        return False
    return 400 <= error.response.status_code < 500 and error.response.status_code != 429


async def synthesize_all(
    service: MurfService,
    chunks: Sequence[Chunk],
    output: OutputSettings,
    notes: Set[str],
    progress: Optional[Progress] = None,
) -> List[Synthesis]:
    """Synthesize every chunk concurrently; the first lasting failure cancels the rest."""
    progress = progress or Progress()

    async def counted(request: Awaitable[Synthesis]) -> Synthesis:
        synthesis = await request
        progress.parts_done += 1
        return synthesis

    try:
        return await gather_or_cancel(
            [
                counted(
                    service.synthesize(
                        generate_params(chunk, output.sample_rate),
                        preferred_model=chunk.plan.turn.model_version,
                        zero_retention=output.zero_retention,
                        notes=notes,
                        label=_chunk_label(chunk, index, len(chunks)),
                    )
                )
                for index, chunk in enumerate(chunks)
            ]
        )
    except _REQUEST_ERRORS as e:
        message = describe_error(e)
        if output.zero_retention and _rejected_request(e):
            message += (
                " This request used zero_retention, which Murf lists as an Enterprise plan "
                "feature; if the plan doesn't include it, tell the user and ask before "
                "generating without it."
            )
        raise GenerationError(f"Generation failed; nothing was saved. {message}") from e


def _chunk_label(chunk: Chunk, index: int, total: int) -> str:
    """Which request this is, for the logs (character count only, not the text)."""
    return f"chunk {index + 1}/{total} (turn {chunk.plan.position + 1}, {len(chunk.text)} chars)"


async def fetch_all(service: MurfService, syntheses: Sequence[Synthesis]) -> List[bytes]:
    try:
        return await service.fetch_audio(syntheses)
    except _REQUEST_ERRORS as e:
        raise GenerationError(
            "Murf generated the audio but downloading it failed; nothing was saved. "
            + describe_error(e, api=False)
        ) from e


@dataclass
class Staged:
    """Finished files in the temporary folder, ready to be moved into the project."""

    audio_path: Path
    manifest_path: Path
    subtitle_paths: List[Path]
    manifest: Dict[str, Any]
    notes: List[str]

    @property
    def files(self) -> List[Path]:
        return [self.audio_path, self.manifest_path, *self.subtitle_paths]


def render(
    plans: Sequence[TurnPlan],
    chunks: Sequence[Chunk],
    syntheses: Sequence[Synthesis],
    payloads: Sequence[bytes],
    speakers: Sequence[ResolvedSpeaker],
    output: OutputSettings,
    name: str,
    staging: Path,
) -> Staged:
    """Mix and encode the audio, and write the manifest and subtitles, into `staging`."""
    stereo = output.channels == "stereo"
    clips = [
        Clip(gain_db=local_gain_db(c.plan), pan=c.plan.speaker.pan if stereo else 0.0)
        for c in chunks
    ]
    audio = mix(clips, payloads, output)
    notes = list(audio.notes)
    # The rate the file was actually written at (Murf's, if it differed from the request).
    output = output.model_copy(update={"sample_rate": audio.sample_rate})
    audio_path = staging / f"{storage.slugify(name)}.{output.format.lower()}"
    export(audio, output, audio_path)

    manifest = build_manifest(
        plans=plans,
        chunk_texts=[c.text for c in chunks],
        chunk_turns=[c.plan.position for c in chunks],
        syntheses=syntheses,
        clip_durations_ms=audio.clip_durations_ms,
        speakers=speakers,
        output=output,
        audio_name=audio_path.name,
        duration_seconds=audio.duration_seconds,
    )
    manifest_path = staging / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8")

    subtitle_paths = []
    for extension, text in subtitle_files(manifest, output.subtitles).items():
        path = audio_path.with_suffix(f".{extension}")
        path.write_text(text, "utf-8")
        subtitle_paths.append(path)
    if subtitle_paths and manifest["word_timing"] != "murf":
        notes.append(ESTIMATED_TIMING_NOTE)
    return Staged(audio_path, manifest_path, subtitle_paths, manifest, notes)


async def generate(
    service: MurfService,
    speakers: Sequence[Speaker],
    content: Sequence[Turn],
    project: Optional[str],
    output: OutputSettings,
    progress: Optional[Progress] = None,
) -> GenerationResult:
    """
    Run the whole pipeline, updating `progress` as it goes. Raises StorageError, RequestError, MurfAPIError or
    GenerationError (all with messages meant for the model); nothing is saved then.
    """
    # 1. Validate everything before spending any Murf characters.
    check_length(content)
    project_folder = storage.validate_project(project)
    default_model = service.model_for(None)
    turn_models = [service.model_for(t.model_version, output.zero_retention) for t in content]
    models = sorted(set(turn_models) | {default_model})
    voice_lists = await asyncio.gather(*(service.get_voices(model) for model in models))
    catalogs = dict(zip(models, voice_lists))
    resolved, plans = plan_request(
        speakers, content, catalogs[default_model], output.zero_retention, turn_models, catalogs
    )
    used = [resolved[i] for i in sorted(resolved) if any(p.speaker is resolved[i] for p in plans)]
    chunks = [chunk for plan in plans for chunk in split_turn(plan)]
    progress = progress or Progress()
    progress.stage, progress.parts_total = "synthesizing", len(chunks)

    # 2-3. Synthesize and fetch every clip.
    log.info(
        "text_to_speech: %d turn(s), %d chunk(s), %d chars, up to %d requests at once",
        len(plans), len(chunks), sum(len(c.text) for c in chunks), service.limit.limit,
    )
    notes: Set[str] = set()
    started = time.monotonic()
    try:
        syntheses = await synthesize_all(service, chunks, output, notes, progress)
    except GenerationError:
        log.info("text_to_speech: synthesis failed after %.1fs", time.monotonic() - started)
        raise
    synthesized = time.monotonic()
    progress.stage = "downloading the audio"
    payloads = await fetch_all(service, syntheses)
    log.info(
        "text_to_speech: synthesis %.1fs, download %.1fs",
        synthesized - started, time.monotonic() - synthesized,
    )

    # 4-5. Build the files outside the output folder, then move them in at once.
    progress.stage = "mixing and saving the audio"
    name = _first_text(content)
    with tempfile.TemporaryDirectory(prefix="murf-mcp-") as staging_dir:
        try:
            staged = await _in_thread_to_completion(
                render, plans, chunks, syntheses, payloads, used, output, name, Path(staging_dir)
            )
        except Exception as e:
            reason = str(e) if isinstance(e, AudioError) else type(e).__name__
            raise GenerationError(
                f"Generated the audio but could not mix or encode it; nothing was saved. {reason}"
            ) from e
        try:
            project_folder, folder = await _in_thread_to_completion(
                storage.commit_generation, project_folder, name, staged.files
            )
        except OSError as e:
            raise GenerationError(
                f"Could not save the files to the output folder; nothing was saved. "
                f"{e.strerror or type(e).__name__}"
            ) from e

    remaining = [s.remaining_characters for s in syntheses if s.remaining_characters is not None]
    return GenerationResult(
        project=project_folder,
        folder=folder,
        audio_path=folder / staged.audio_path.name,
        manifest_path=folder / staged.manifest_path.name,
        subtitle_paths=[folder / p.name for p in staged.subtitle_paths],
        duration_seconds=staged.manifest["duration_seconds"],
        output=output.model_copy(update={"sample_rate": staged.manifest["output"]["sample_rate"]}),
        models=staged.manifest["models"],
        speakers=used,
        turn_count=len(plans),
        chunk_count=len(chunks),
        remaining_characters=min(remaining) if remaining else None,
        notes=sorted(notes | set(staged.notes) | {s.warning for s in syntheses if s.warning}),
    )


async def _in_thread_to_completion(function: Callable[..., T], *args: Any) -> T:
    """
    Run `function` in a worker thread. If this task is cancelled meanwhile (server
    shutdown), wait for the thread to finish before re-raising: a thread can't be
    stopped, and it must not be left writing files while the staging folder is removed
    (commit_generation would then leave a half-filled folder in the project).
    """
    work = asyncio.ensure_future(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            try:
                await asyncio.wait({work})
            except asyncio.CancelledError:
                pass
        raise


# ----------------------------------------------------------------------------- summary


def _format_duration(seconds: float) -> str:
    minutes, secs = divmod(round(seconds), 60)
    return f"{minutes}:{secs:02d}"


def _describe_speaker(speaker: ResolvedSpeaker, stereo: bool) -> str:
    parts = [speaker.voice_id]
    if stereo:
        side = "center" if not speaker.pan else ("left" if speaker.pan < 0 else "right")
        parts.append(f"pan {speaker.pan:+.2f} ({side})")
    if speaker.settings.volume_offset is not None:
        parts.append(f"volume offset {speaker.settings.volume_offset:+d}")
    return f"- {speaker.label}: " + ", ".join(parts)


def summarize(result: GenerationResult) -> str:
    """The tool result shown to the model."""
    output = result.output
    stereo = output.channels == "stereo"
    lines = [
        f"Audio file saved to: {result.audio_path}",
        f"Manifest: {result.manifest_path}",
        *[f"Subtitles: {path}" for path in result.subtitle_paths],
        f"Project: {result.project}  (pass this as `project` for later generations of this work)",
        f"Duration {_format_duration(result.duration_seconds)}, {output.format}, "
        f"{output.channels}, {output.sample_rate} Hz, model {', '.join(result.models)}"
        + (", zero retention" if output.zero_retention else ""),
        "Speakers:",
        *[_describe_speaker(speaker, stereo) for speaker in result.speakers],
    ]
    if result.chunk_count > result.turn_count:
        lines.append(
            f"Long text was split into {result.chunk_count} requests "
            f"(up to {config.MAX_CHARS_PER_CHUNK} characters each) and joined in order."
        )
    if result.remaining_characters is not None:
        lines.append(f"Remaining Murf characters this billing cycle: {result.remaining_characters}")
    if result.notes:
        lines.append("Notes: " + " ".join(result.notes))
    lines.append(
        "Next: tell the user the audio file path above, then ask if they want to listen to it."
    )
    return "\n".join(lines)
