"""
manifest.json: everything needed to understand, subtitle or regenerate an output.

Each turn records its text, settings, start/end in the final audio and its words as
[text, start_ms, end_ms] (milliseconds from the start of the audio file). Word timings
come from Murf when it returns them, and are estimated from each clip's duration
otherwise ("word_timing" says which).
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

from murf_mcp import storage
from murf_mcp.model import OutputSettings
from murf_mcp.murf_api import Synthesis
from murf_mcp.planning import ResolvedSpeaker, TurnPlan
from murf_mcp.subtitles import Cue, Word, build_cues, clean_words, estimate_words, finalize, to_srt, to_vtt

SUBTITLE_EXTENSIONS = {"srt": ["srt"], "vtt": ["vtt"], "both": ["srt", "vtt"], "none": []}

ESTIMATED_TIMING_NOTE = (
    "Note: Murf returned no word timestamps for this model, so subtitle timings are "
    "estimated from each clip's length (close, not word-exact). Tell the user."
)


def chunk_words(text: str, synthesis: Synthesis, duration_ms: int) -> Tuple[List[Word], bool]:
    """Word timings for one clip, relative to its start, and whether they came from Murf."""
    words = clean_words(synthesis.words, duration_ms) if synthesis.words else None
    if words:
        return words, True
    return estimate_words(text, duration_ms), False


def build_manifest(
    *,
    plans: Sequence[TurnPlan],
    chunk_texts: Sequence[str],
    chunk_turns: Sequence[int],
    syntheses: Sequence[Synthesis],
    clip_durations_ms: Sequence[int],
    speakers: Sequence[ResolvedSpeaker],
    output: OutputSettings,
    audio_name: str,
    duration_seconds: float,
) -> Dict[str, Any]:
    """The manifest for one generation. Chunks are given in audio order."""
    spans: Dict[int, List[int]] = {}
    words: Dict[int, List[List[Any]]] = {}
    sources = set()
    position_ms = 0
    for text, turn, synthesis, duration in zip(
        chunk_texts, chunk_turns, syntheses, clip_durations_ms
    ):
        span = spans.setdefault(turn, [position_ms, position_ms])
        timings, from_murf = chunk_words(text, synthesis, duration)
        sources.add("murf" if from_murf else "estimated")
        words.setdefault(turn, []).extend(
            [w.text, position_ms + w.start_ms, position_ms + w.end_ms] for w in timings
        )
        position_ms += duration
        span[1] = position_ms

    return {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "audio_file": audio_name,
        "duration_seconds": round(duration_seconds, 2),
        "output": output.model_dump(),
        "models": sorted({s.model for s in syntheses}),
        "word_timing": sources.pop() if len(sources) == 1 else "mixed",
        "speakers": [
            {
                "speaker_index": s.index,
                "name": s.settings.name,
                "voice_id": s.voice_id,
                "query": s.settings.query,
                "locale": s.settings.locale,
                "style": s.settings.style,
                "rate": s.settings.rate,
                "pitch": s.settings.pitch,
                "volume_offset": s.settings.volume_offset,
                "pan": s.pan,
            }
            for s in speakers
        ],
        "turns": [
            {
                "turn": p.position,
                "speaker_index": p.speaker.index,
                "text": p.turn.text,
                "start_ms": spans[p.position][0],
                "end_ms": spans[p.position][1],
                "locale": p.locale,
                "style": p.style,
                "rate": p.rate,
                "pitch": p.pitch,
                "volume_offset": p.volume_offset,
                "variation": p.turn.variation,
                "audio_duration": p.turn.audio_duration or None,
                "pronunciation_dictionary": (
                    {w: d.model_dump() for w, d in p.turn.pronunciation_dictionary.items()}
                    if p.turn.pronunciation_dictionary
                    else None
                ),
                "words": words.get(p.position, []),
            }
            for p in plans
            if p.position in spans
        ],
    }


# ----------------------------------------------------------------------------- subtitles


def _manifest_cues(manifest: Dict[str, Any]) -> Tuple[List[Cue], bool]:
    """Cues for every turn, and whether there are several speakers. Raises ValueError."""
    turns = manifest.get("turns")
    if not isinstance(turns, list) or not turns:
        raise ValueError("manifest.json has no turns.")
    names = {
        s.get("speaker_index"): s.get("name") or f"Speaker {s.get('speaker_index')}"
        for s in manifest.get("speakers") or []
        if isinstance(s, dict)
    }
    cues: List[Cue] = []
    for turn in turns:
        raw = turn.get("words") if isinstance(turn, dict) else None
        if not isinstance(raw, list):
            raise ValueError(
                "manifest.json has no word timings (it was made by an older version of "
                "this server). Generate the audio again with output.subtitles set."
            )
        try:
            words = [Word(str(text), int(start), int(end)) for text, start, end in raw]
        except (TypeError, ValueError) as e:
            raise ValueError("manifest.json has malformed word timings.") from e
        cues.extend(build_cues(words, names.get(turn.get("speaker_index"))))
    return finalize(cues), len(names) > 1


def subtitle_files(manifest: Dict[str, Any], choice: str) -> Dict[str, str]:
    """{extension: file text} for the requested subtitle format(s)."""
    extensions = SUBTITLE_EXTENSIONS[choice]
    if not extensions:
        return {}
    cues, several_speakers = _manifest_cues(manifest)
    renderers = {"srt": lambda: to_srt(cues), "vtt": lambda: to_vtt(cues, several_speakers)}
    return {extension: renderers[extension]() for extension in extensions}


def write_subtitles(manifest_path: Path, choice: str, overwrite: bool) -> str:
    """
    The manage_files 'subtitles' action: build subtitles from an existing manifest.json
    into the same folder, named after its audio file. Raises StorageError.
    """
    if manifest_path.name != "manifest.json" or not manifest_path.is_file():
        raise storage.StorageError(
            f"{manifest_path} is not a manifest.json file. Pass the manifest.json path "
            "of a text_to_speech output."
        )
    try:
        manifest = json.loads(manifest_path.read_text("utf-8", errors="replace"))
        if not isinstance(manifest, dict):
            raise ValueError("manifest.json is not a JSON object.")
        files = subtitle_files(manifest, choice)
    except ValueError as e:  # includes JSONDecodeError
        raise storage.StorageError(f"Cannot build subtitles: {e}") from e

    stem = Path(str(manifest.get("audio_file") or "subtitles")).stem
    targets = {manifest_path.parent / f"{stem}.{ext}": text for ext, text in files.items()}
    for target in targets:  # check every file before writing any
        storage.check_writable(target, overwrite)
    try:
        written = "\n".join(
            storage.write_text(target, text, overwrite) for target, text in targets.items()
        )
    except OSError as e:
        raise storage.StorageError(f"Writing subtitles failed: {e.strerror or e}") from e
    if manifest.get("word_timing") != "murf":
        written += f"\n{ESTIMATED_TIMING_NOTE}"
    return written
