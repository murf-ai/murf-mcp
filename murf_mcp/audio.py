"""
Mix Murf clips into one file, with no external programs.

Murf returns each clip as lossless mono WAV. Clips are decoded with soundfile, given
their volume and stereo position with numpy, joined in script order and encoded once in
the requested format. Clips are used at the sample rate Murf returns: normally the
requested one; if Murf sends another rate the file is built at that rate, or clips are
converted to one rate when they differ, so generation never fails over it. soundfile's wheels bundle libsndfile (with MP3, OGG/Vorbis and
FLAC support) for macOS, Windows and Linux, so users install nothing besides the
package itself; FFmpeg is not needed.

Memory: only the decoded mono clips are held at once (about 10 MB per minute at
44.1 kHz). The stereo mix is never built in full: export() writes it clip by clip.
"""

import io
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

import numpy as np

from murf_mcp.model import OutputSettings

try:
    import soundfile as sf
except OSError as e:  # no libsndfile: a platform without a bundled copy (e.g. Alpine)
    sf = None
    _IMPORT_ERROR: Optional[OSError] = e
else:
    _IMPORT_ERROR = None

# Highest peak allowed after gain, in dBFS. Lossy encoders can overshoot 0 dBFS slightly.
_PEAK_CEILING_DB = -1.0
# Overshoots below this are routine headroom and are corrected without a note.
_NOTE_THRESHOLD_DB = 1.0
# Rates the MP3 encoder (MPEG-1/2/2.5 Layer III) accepts; other formats take any rate
# in the range below.
_MP3_SAMPLE_RATES = frozenset({8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000})
_MIN_SAMPLE_RATE = 8000
_MAX_SAMPLE_RATE = 192000


@dataclass(frozen=True)
class _Encoding:
    format: str
    subtype: str
    compression_level: Optional[float] = None  # 0 (best quality) to 1 (smallest)
    bitrate_mode: Optional[str] = None


# MP3: constant bitrate, level 0.4 = 192 kbps at 44.1/48 kHz (scaled down for lower
# sample rates). OGG: Vorbis VBR at a similar quality. FLAC and WAV: 16-bit.
_ENCODINGS: Dict[str, _Encoding] = {
    "MP3": _Encoding("MP3", "MPEG_LAYER_III", 0.4, "CONSTANT"),
    "OGG": _Encoding("OGG", "VORBIS", 0.5),
    "FLAC": _Encoding("FLAC", "PCM_16"),
    "WAV": _Encoding("WAV", "PCM_16"),
}


class AudioError(RuntimeError):
    """Decoding, mixing or encoding failed. The message is meant for the model."""


@dataclass
class Clip:
    """How one clip is placed in the mix."""

    gain_db: float = 0.0
    pan: float = 0.0


@dataclass
class Mix:
    """
    The finished mix, ready to be written: each clip's mono samples with its final
    per-channel gains (gain, pan and clipping guard combined).
    """

    sample_rate: int
    channels: int
    tracks: List[Tuple[np.ndarray, Tuple[float, ...]]]
    clip_durations_ms: List[int]
    notes: List[str] = field(default_factory=list)

    @property
    def frames(self) -> int:
        return sum(len(samples) for samples, _ in self.tracks)

    @property
    def duration_seconds(self) -> float:
        return self.frames / self.sample_rate

    def blocks(self) -> Iterator[np.ndarray]:
        """Each clip as a (frames, channels) float32 array, in order."""
        for samples, gains in self.tracks:
            block = np.empty((len(samples), self.channels), dtype=np.float32)
            for channel, gain in enumerate(gains):
                np.multiply(samples, gain, out=block[:, channel])
            np.clip(block, -1.0, 1.0, out=block)
            yield block


def _soundfile():
    if sf is None:
        raise AudioError(
            "The audio library (libsndfile) could not be loaded on this system "
            f"({_IMPORT_ERROR}). Install libsndfile with the system package manager "
            "(for example 'apt install libsndfile1' or 'apk add libsndfile') and restart "
            "the MCP server."
        )
    return sf


def db_to_gain(db: float) -> float:
    return 10.0 ** (db / 20.0)


def pan_gains(pan: float) -> Tuple[float, float]:
    """
    Left/right gains for a pan position (-1 left .. 1 right), constant-power law scaled
    so the center leaves the level unchanged and a hard pan is +3 dB on one side.
    """
    angle = (max(-1.0, min(1.0, pan)) + 1.0) * math.pi / 4.0
    return math.sqrt(2.0) * math.cos(angle), math.sqrt(2.0) * math.sin(angle)


def decode(data: bytes) -> Tuple[np.ndarray, int]:
    """One Murf clip as mono float32 samples, with the sample rate it came at."""
    lib = _soundfile()
    if not data:
        raise AudioError("Murf returned an empty audio clip.")
    try:
        samples, rate = lib.read(io.BytesIO(data), dtype="float32", always_2d=True)
    except (lib.LibsndfileError, RuntimeError, ValueError, TypeError) as e:
        raise AudioError(f"Murf returned audio that could not be decoded ({e}).") from e
    mono = samples.mean(axis=1, dtype=np.float32) if samples.shape[1] > 1 else samples[:, 0]
    return np.ascontiguousarray(mono, dtype=np.float32), int(rate)


def can_encode(audio_format: str, sample_rate: int) -> bool:
    """Whether libsndfile can write this format at this sample rate."""
    if audio_format == "MP3":
        return sample_rate in _MP3_SAMPLE_RATES
    return _MIN_SAMPLE_RATE <= sample_rate <= _MAX_SAMPLE_RATE


def convert_rate(samples: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    """
    Change a clip's sample rate by linear interpolation, keeping its duration exact.
    Only used when Murf returns clips at different rates, which then must be brought to
    one rate to be joined.
    """
    if source_rate == target_rate:
        return samples
    frames = int(round(len(samples) * target_rate / source_rate))
    if frames == 0 or len(samples) == 0:
        return np.zeros(frames, dtype=np.float32)
    positions = np.arange(frames, dtype=np.float64) * (source_rate / target_rate)
    return np.interp(positions, np.arange(len(samples)), samples).astype(np.float32)


def _mix_rate(rates: Sequence[int], output: OutputSettings) -> Tuple[int, List[str]]:
    """
    The sample rate to build the file at. Murf's audio is used as it came whenever
    possible; generation never fails because of a rate Murf chose.
    """
    requested = output.sample_rate
    distinct = sorted(set(rates))
    if distinct == [requested] or not distinct:
        return requested, []
    if len(distinct) == 1 and can_encode(output.format, distinct[0]):
        return distinct[0], [
            f"Murf returned {distinct[0]} Hz audio instead of the requested {requested} Hz, "
            f"so the file was saved at {distinct[0]} Hz."
        ]
    return requested, [
        f"Murf returned audio at {', '.join(f'{r} Hz' for r in distinct)}; it was converted "
        f"to {requested} Hz to build one file."
    ]


def _peak_db(samples: np.ndarray) -> float:
    peak = float(np.max(np.abs(samples))) if len(samples) else 0.0
    return 20.0 * math.log10(peak) if peak > 0 else float("-inf")


def mix(clips: Sequence[Clip], payloads: Sequence[bytes], output: OutputSettings) -> Mix:
    """
    Decode every clip and work out its final gains. Nothing is written yet.

    If the requested gains would clip, the whole mix is lowered by the same amount, so
    the relative volumes between speakers stay as requested.
    """
    if len(clips) != len(payloads):
        raise ValueError("clips and payloads must have the same length")
    stereo = output.channels == "stereo"
    clips_with_rates = [decode(data) for data in payloads]
    rate, notes = _mix_rate([r for _, r in clips_with_rates], output)
    decoded = [convert_rate(samples, clip_rate, rate) for samples, clip_rate in clips_with_rates]

    channel_gains: List[Tuple[float, ...]] = []
    overshoot = 0.0
    for clip, samples in zip(clips, decoded):
        gains = pan_gains(clip.pan) if stereo else (1.0,)
        gains = tuple(g * db_to_gain(clip.gain_db) for g in gains)
        channel_gains.append(gains)
        peak = _peak_db(samples)
        if peak != float("-inf") and max(gains) > 0:
            overshoot = max(overshoot, peak + 20.0 * math.log10(max(gains)) - _PEAK_CEILING_DB)

    overshoot = round(overshoot, 2)
    if overshoot >= _NOTE_THRESHOLD_DB:
        notes.append(
            f"Lowered the whole mix by {overshoot:.1f} dB to avoid clipping; "
            "relative volumes between speakers are unchanged."
        )
    trim = db_to_gain(-overshoot)
    tracks = [
        (samples, tuple(g * trim for g in gains))
        for samples, gains in zip(decoded, channel_gains)
    ]
    return Mix(
        sample_rate=rate,
        channels=2 if stereo else 1,
        tracks=tracks,
        clip_durations_ms=[int(round(len(s) * 1000 / rate)) for s in decoded],
        notes=notes,
    )


def export(audio: Mix, output: OutputSettings, path: Path) -> Path:
    """Encode the mix to `path` in the output format."""
    lib = _soundfile()
    encoding = _ENCODINGS[output.format]
    if encoding.format not in lib.available_formats():
        raise AudioError(
            f"This system's libsndfile cannot write {output.format} (version "
            f"{lib.__libsndfile_version__}; MP3 needs 1.1 or newer). Use output format "
            '"WAV", or update libsndfile.'
        )
    options = {}
    if encoding.compression_level is not None:
        options["compression_level"] = encoding.compression_level
    if encoding.bitrate_mode is not None:
        options["bitrate_mode"] = encoding.bitrate_mode
    try:
        with lib.SoundFile(
            str(path),
            mode="w",
            samplerate=audio.sample_rate,
            channels=audio.channels,
            format=encoding.format,
            subtype=encoding.subtype,
            **options,
        ) as file:
            for block in audio.blocks():
                file.write(block)
    except (lib.LibsndfileError, RuntimeError, ValueError, TypeError) as e:
        path.unlink(missing_ok=True)
        raise AudioError(f"Encoding {output.format} failed ({e}).") from e
    return path
