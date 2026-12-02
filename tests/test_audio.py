import io
import math

import numpy as np
import pytest
import soundfile as sf

from murf_mcp import audio
from murf_mcp.audio import AudioError, Clip, Mix, export, mix, pan_gains
from murf_mcp.model import OutputSettings
from murf_fakes import wav_bytes


def _render(m: Mix) -> np.ndarray:
    return np.concatenate(list(m.blocks()))


def _segments(m: Mix):
    """The rendered mix split back into its clips."""
    data, start = _render(m), 0
    for samples, _ in m.tracks:
        yield data[start : start + len(samples)]
        start += len(samples)


def _peak_db(samples: np.ndarray) -> float:
    peak = float(np.max(np.abs(samples)))
    return 20 * math.log10(peak) if peak else float("-inf")


def test_mono_mix_joins_clips_in_order():
    out = OutputSettings(channels="mono", sample_rate=24000)
    m = mix([Clip(), Clip()], [wav_bytes(300, 24000), wav_bytes(500, 24000)], out)
    assert m.channels == 1 and m.sample_rate == 24000
    assert m.clip_durations_ms == [300, 500]
    assert m.frames == 24000 * 800 // 1000
    assert m.duration_seconds == pytest.approx(0.8)
    assert m.notes == []


def test_requested_rate_is_used_without_conversion():
    m = mix([Clip()], [wav_bytes(400, 48000)], OutputSettings(sample_rate=48000))
    assert m.sample_rate == 48000 and m.notes == [] and m.frames == 19200


def test_other_rate_from_murf_is_kept_as_is():
    m = mix([Clip(), Clip()], [wav_bytes(400, 24000), wav_bytes(600, 24000)], OutputSettings(sample_rate=48000))
    assert m.sample_rate == 24000 and m.frames == 24000
    assert m.clip_durations_ms == [400, 600]
    assert "instead of the requested 48000 Hz" in m.notes[0]


def test_mixed_rates_are_converted_to_the_requested_rate():
    m = mix([Clip(), Clip()], [wav_bytes(400, 24000), wav_bytes(400, 44100)], OutputSettings(sample_rate=44100))
    assert m.sample_rate == 44100 and m.clip_durations_ms == [400, 400]
    assert m.frames == 2 * 17640
    assert "converted to 44100 Hz" in m.notes[0]


def test_rate_mp3_cannot_encode_is_converted(tmp_path):
    out = OutputSettings(format="MP3", sample_rate=44100)
    m = mix([Clip()], [wav_bytes(500, 96000)], out)
    assert m.sample_rate == 44100 and m.clip_durations_ms == [500]
    path = export(m, out, tmp_path / "out.mp3")
    assert sf.info(str(path)).samplerate == 44100


def test_odd_rate_is_kept_for_wav(tmp_path):
    out = OutputSettings(format="WAV", sample_rate=44100)
    m = mix([Clip()], [wav_bytes(500, 22050)], out)
    path = export(m, out, tmp_path / "out.wav")
    assert sf.info(str(path)).samplerate == 22050


def test_convert_rate_keeps_duration_and_level():
    samples = np.sin(2 * np.pi * 440 * np.arange(24000) / 24000).astype(np.float32)
    converted = audio.convert_rate(samples, 24000, 44100)
    assert len(converted) == 44100 and converted.dtype == np.float32
    assert float(np.max(np.abs(converted))) == pytest.approx(1.0, abs=0.01)


def test_stereo_clip_from_murf_is_downmixed():
    buffer = io.BytesIO()
    sf.write(buffer, np.full((2400, 2), 0.25), 24000, format="WAV", subtype="FLOAT")
    m = mix([Clip()], [buffer.getvalue()], OutputSettings(channels="mono", sample_rate=24000))
    assert m.tracks[0][0].ndim == 1 and m.tracks[0][0][0] == pytest.approx(0.25)


def test_gain_is_applied_relative_to_other_clips():
    m = mix([Clip(gain_db=0), Clip(gain_db=-6)], [wav_bytes(), wav_bytes()], OutputSettings(channels="mono"))
    first, second = _segments(m)
    assert _peak_db(first) - _peak_db(second) == pytest.approx(6, abs=0.1)


def test_pan_law_keeps_center_level_and_boosts_hard_pans_3db():
    assert pan_gains(0) == pytest.approx((1.0, 1.0))
    left, right = pan_gains(-1)
    assert 20 * math.log10(left) == pytest.approx(3.01, abs=0.01) and right == pytest.approx(0, abs=1e-9)
    assert pan_gains(5) == pytest.approx(pan_gains(1))  # clamped


def test_stereo_pan_places_speakers():
    m = mix([Clip(pan=-1.0), Clip(pan=1.0)], [wav_bytes(), wav_bytes()], OutputSettings(channels="stereo"))
    assert m.channels == 2
    left_clip, right_clip = _segments(m)
    assert _peak_db(left_clip[:, 0]) > _peak_db(left_clip[:, 1]) + 20
    assert _peak_db(right_clip[:, 1]) > _peak_db(right_clip[:, 0]) + 20


def test_pan_ignored_in_mono():
    m = mix([Clip(pan=-1.0)], [wav_bytes()], OutputSettings(channels="mono"))
    assert m.channels == 1 and _render(m).shape[1] == 1


def test_clipping_guard_lowers_whole_mix_keeping_relative_levels():
    clips = [Clip(gain_db=12), Clip(gain_db=0)]
    m = mix(clips, [wav_bytes(volume_db=-3), wav_bytes(volume_db=-3)], OutputSettings(channels="mono"))
    first, second = _segments(m)
    assert _peak_db(first) <= -0.99  # stays under the -1 dBFS ceiling
    assert _peak_db(first) - _peak_db(second) == pytest.approx(12, abs=0.1)
    assert m.notes and "Lowered the whole mix" in m.notes[0]


def test_clipping_guard_counts_pan_boost():
    m = mix([Clip(pan=-1.0)], [wav_bytes(volume_db=-1.5)], OutputSettings(channels="stereo"))
    assert _peak_db(_render(m)) <= -0.99


def test_small_headroom_trims_are_silent():
    m = mix([Clip(gain_db=0)], [wav_bytes(volume_db=-0.5)], OutputSettings(channels="mono"))
    assert m.notes == []


def test_silent_clip_is_fine():
    buffer = io.BytesIO()
    sf.write(buffer, np.zeros(8820), 44100, format="WAV", subtype="PCM_16")
    m = mix([Clip(gain_db=10)], [buffer.getvalue()], OutputSettings())
    assert m.clip_durations_ms == [200] and not _render(m).any()


@pytest.mark.parametrize("payload", [b"", b"not audio at all"])
def test_bad_payload_raises_audio_error(payload):
    with pytest.raises(AudioError, match="Murf returned"):
        mix([Clip()], [payload], OutputSettings())


def test_export_wav(tmp_path):
    out = OutputSettings(format="WAV")
    m = mix([Clip()], [wav_bytes()], out)
    path = export(m, out, tmp_path / "out.wav")
    data, rate = sf.read(path, always_2d=True)
    assert data.shape == (m.frames, 2) and rate == 44100


@pytest.mark.parametrize("fmt", ["MP3", "FLAC", "OGG", "WAV"])
@pytest.mark.parametrize("rate", [8000, 24000, 44100, 48000])
@pytest.mark.parametrize("channels", ["mono", "stereo"])
def test_every_format_rate_and_layout_encodes(tmp_path, fmt, rate, channels):
    """No FFmpeg: soundfile's bundled libsndfile must handle every supported output."""
    out = OutputSettings(format=fmt, sample_rate=rate, channels=channels)
    m = mix([Clip(pan=-0.3), Clip(pan=0.3)], [wav_bytes(600, rate), wav_bytes(400, rate)], out)
    path = export(m, out, tmp_path / f"out ünïcode.{fmt.lower()}")
    info = sf.info(str(path))
    assert info.samplerate == rate
    assert info.channels == (2 if channels == "stereo" else 1)
    assert info.duration == pytest.approx(1.0, abs=0.06)


def test_mp3_is_about_192_kbps(tmp_path):
    out = OutputSettings(format="MP3")
    m = mix([Clip()], [wav_bytes(5000, 44100)], out)
    path = export(m, out, tmp_path / "out.mp3")
    kbps = path.stat().st_size * 8 / 5 / 1000
    assert 170 < kbps < 215


def test_export_failure_is_explained_and_leaves_no_file(tmp_path, monkeypatch):
    out = OutputSettings(format="MP3")
    m = mix([Clip()], [wav_bytes()], out)

    def broken_blocks():
        yield np.zeros((10, 2), dtype=np.float32)
        raise sf.LibsndfileError(0, "disk full")

    monkeypatch.setattr(m, "blocks", broken_blocks)
    path = tmp_path / "x.mp3"
    with pytest.raises(AudioError, match="Encoding MP3 failed"):
        export(m, out, path)
    assert not path.exists()


def test_missing_mp3_support_suggests_wav(tmp_path, monkeypatch):
    monkeypatch.setattr(audio.sf, "available_formats", lambda: {"WAV": "WAV"})
    out = OutputSettings(format="MP3")
    with pytest.raises(AudioError, match='"WAV"'):
        export(mix([Clip()], [wav_bytes()], out), out, tmp_path / "x.mp3")


def test_missing_libsndfile_is_explained(monkeypatch):
    monkeypatch.setattr(audio, "sf", None)
    monkeypatch.setattr(audio, "_IMPORT_ERROR", OSError("sndfile library not found"))
    with pytest.raises(AudioError, match="libsndfile"):
        mix([Clip()], [b"x"], OutputSettings())
