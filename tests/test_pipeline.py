import asyncio
import json
import tempfile
import time

import httpx
import pytest

from murf_mcp import pipeline
from murf_mcp.audio import AudioError
from murf_mcp.manifest import write_subtitles
from murf_mcp.model import OutputSettings, Speaker, Turn
from murf_mcp.pipeline import GenerationError, generate, split_turn, summarize
from murf_mcp.planning import RequestError, plan_request
from murf_mcp.storage import StorageError
from murf_fakes import CDN, default_voices

WAV = OutputSettings(format="WAV")
SPEAKERS = [Speaker(name="Host", voice_id="en-US-natalie"), Speaker(name="Guest", voice_id="en-US-ken")]
CONVERSATION = [
    Turn(text="Welcome to the show. [pause 0.4s]", speaker_index=0),
    Turn(text="Thanks for having me here today.", speaker_index=1),
]


@pytest.fixture
def staging_dir(tmp_path, monkeypatch):
    """Route the pipeline's temporary files somewhere we can inspect."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def _all_files(root):
    return sorted(p for p in root.rglob("*")) if root.exists() else []


async def test_generates_audio_manifest_and_summary(service, fake_murf, output_root, staging_dir):
    result = await generate(service, SPEAKERS, CONVERSATION, None, WAV)

    assert result.audio_path.exists() and result.audio_path.suffix == ".wav"
    assert result.audio_path.parent == result.folder and result.folder.parent == result.project
    assert result.project.parent == output_root and result.folder.name.startswith("00-")
    assert sorted(p.name for p in result.folder.iterdir()) == ["manifest.json", "welcome-to-the-show.wav"]
    assert list(staging_dir.iterdir()) == []  # temporary files cleaned up

    manifest = json.loads(result.manifest_path.read_text())
    assert manifest["audio_file"] == result.audio_path.name
    assert manifest["models"] == ["GEN3"] and manifest["word_timing"] == "estimated"
    first, second = manifest["turns"]
    assert first["start_ms"] == 0 and first["end_ms"] == second["start_ms"] == 400
    assert second["end_ms"] == 800
    assert [w[0] for w in first["words"]] == ["Welcome", "to", "the", "show."]
    assert all(400 <= w[1] <= w[2] <= 800 for w in second["words"])  # absolute positions
    assert [s["pan"] for s in manifest["speakers"]] == [-0.3, 0.3]

    summary = summarize(result)
    assert f"Audio file saved to: {result.audio_path}" in summary
    assert summary.endswith("then ask if they want to listen to it.")
    assert '- speaker 0 ("Host"): en-US-natalie, pan -0.30 (left)' in summary
    assert "Remaining Murf characters" in summary

    # Each request asks for lossless mono with the turn's voice.
    assert [r["voiceId"] for r in fake_murf.requests] == ["en-US-natalie", "en-US-ken"]
    assert all(r["format"] == "WAV" and r["channelType"] == "MONO" for r in fake_murf.requests)


async def test_second_generation_reuses_project(service, output_root):
    first = await generate(service, SPEAKERS, CONVERSATION, None, WAV)
    second = await generate(service, SPEAKERS, CONVERSATION, str(first.project), WAV)
    assert second.project == first.project and second.folder.name.startswith("01-")


async def test_murf_word_timings_are_offset_by_clip_position(service, fake_murf, output_root):
    fake_murf.word_durations = True
    result = await generate(service, SPEAKERS, CONVERSATION, None, WAV)
    manifest = json.loads(result.manifest_path.read_text())
    assert manifest["word_timing"] == "murf"
    second = manifest["turns"][1]["words"]
    assert second[0] == ["Thanks", 400, 466]  # 400 ms clip, 6 words; starts after clip 1


async def test_subtitles_are_written_with_the_audio(service, output_root):
    output = OutputSettings(format="WAV", subtitles="both")
    result = await generate(service, SPEAKERS, CONVERSATION, None, output)
    assert sorted(p.suffix for p in result.subtitle_paths) == [".srt", ".vtt"]
    assert all(p.parent == result.folder for p in result.subtitle_paths)
    srt = result.audio_path.with_suffix(".srt").read_text()
    vtt = result.audio_path.with_suffix(".vtt").read_text()
    assert srt.startswith("1\n00:00:00,000 --> ") and "Welcome to the show." in srt
    assert "[pause" not in srt
    assert vtt.startswith("WEBVTT") and "<v Guest>Thanks for having me here today.</v>" in vtt
    assert "estimated" in summarize(result)


async def test_subtitles_action_rebuilds_from_manifest(service, output_root):
    result = await generate(service, SPEAKERS, CONVERSATION, None, WAV)
    message = write_subtitles(result.manifest_path, "srt", overwrite=False)
    srt = result.audio_path.with_suffix(".srt")
    assert str(srt) in message and "Thanks for having me" in srt.read_text()

    with pytest.raises(StorageError, match="already exists"):
        write_subtitles(result.manifest_path, "both", overwrite=False)
    assert not result.audio_path.with_suffix(".vtt").exists()  # checked before writing any
    write_subtitles(result.manifest_path, "both", overwrite=True)
    assert result.audio_path.with_suffix(".vtt").exists()
    assert any(p.name.endswith(".srt") for p in (output_root / "trash").iterdir())


async def test_subtitles_action_rejects_bad_manifests(output_root):
    folder = output_root / "p" / "00-x"
    folder.mkdir(parents=True)
    manifest = folder / "manifest.json"
    with pytest.raises(StorageError, match="not a manifest.json"):
        write_subtitles(folder / "notes.json", "srt", False)
    manifest.write_text("{not json")
    with pytest.raises(StorageError, match="Cannot build subtitles"):
        write_subtitles(manifest, "srt", False)
    manifest.write_text(json.dumps({"audio_file": "a.mp3", "turns": [{"text": "old"}]}))
    with pytest.raises(StorageError, match="older version"):
        write_subtitles(manifest, "srt", False)
    manifest.write_text(json.dumps({"turns": [{"words": [["a", "x", 1]]}]}))
    with pytest.raises(StorageError, match="malformed"):
        write_subtitles(manifest, "srt", False)


async def test_failed_chunk_cancels_others_and_writes_nothing(service, fake_murf, output_root, staging_dir):
    async def behaviour(body, n):
        if body["text"].startswith("FAIL"):
            await asyncio.sleep(0.05)
            return httpx.Response(402, json={"errorMessage": "Character limit exceeded"})
        await asyncio.sleep(10)

    fake_murf.on_generate = behaviour
    turns = [Turn(text=t, speaker_index=0) for t in ("slow one", "FAIL here", "slow two")]
    started = time.monotonic()
    with pytest.raises(GenerationError) as info:
        await generate(service, [Speaker(voice_id="en-US-ken")], turns, None, WAV)
    assert time.monotonic() - started < 5  # siblings were cancelled, not awaited
    message = str(info.value)
    assert "nothing was saved" in message and "402" in message and "quota" in message
    assert fake_murf.completed == [] and fake_murf.downloads == []
    assert _all_files(output_root) == [] and list(staging_dir.iterdir()) == []


async def test_validation_errors_spend_nothing(service, fake_murf, output_root):
    with pytest.raises(RequestError):
        await generate(service, [Speaker(voice_id="en-US-nobody")], CONVERSATION[:1], None, WAV)
    with pytest.raises(StorageError):
        await generate(service, SPEAKERS, CONVERSATION, "/tmp/elsewhere", WAV)
    assert fake_murf.requests == [] and _all_files(output_root) == []


async def test_download_failure_writes_nothing(service, fake_murf, output_root, staging_dir):
    fake_murf.download_failures = [404] * 10
    with pytest.raises(GenerationError) as info:
        await generate(service, SPEAKERS, CONVERSATION, None, WAV)
    message = str(info.value)
    assert "downloading it failed" in message and "HTTP error 404" in message
    assert CDN not in message and "MURF_API_KEY" not in message
    assert _all_files(output_root) == [] and list(staging_dir.iterdir()) == []


async def test_zero_retention_uses_inline_audio(service, fake_murf, output_root):
    output = OutputSettings(format="WAV", zero_retention=True)
    result = await generate(service, SPEAKERS, CONVERSATION, None, output)
    assert fake_murf.downloads == []
    assert all(r["encodeAsBase64"] and r["modelVersion"] == "GEN3" for r in fake_murf.requests)
    assert result.audio_path.exists() and "zero retention" in summarize(result)


async def test_zero_retention_rejection_is_explained(service, fake_murf, output_root):
    fake_murf.on_generate = lambda body, n: httpx.Response(403, json={"errorMessage": "Not allowed for plan"})
    with pytest.raises(GenerationError, match="Enterprise plan"):
        await generate(service, SPEAKERS, CONVERSATION, None, OutputSettings(zero_retention=True))
    assert _all_files(output_root) == []

    fake_murf.on_generate = lambda body, n: httpx.Response(503, text="Service Unavailable")
    with pytest.raises(GenerationError) as info:
        await generate(service, SPEAKERS, CONVERSATION, None, OutputSettings(zero_retention=True))
    assert "Enterprise" not in str(info.value)  # an outage, not a plan problem


async def test_model_switch_is_reported(service, fake_murf, output_root):
    fake_murf.gen2_available = False
    conversation = [turn.model_copy(update={"model_version": "GEN2"}) for turn in CONVERSATION]
    result = await generate(service, SPEAKERS, conversation, None, WAV)
    assert result.models == ["GEN3"]
    assert "GEN2 is not available for this Murf account, so GEN3 was used." in summarize(result)


async def test_encoding_failure_writes_nothing(service, output_root, staging_dir, monkeypatch):
    def broken_export(*args):
        raise AudioError("Encoding MP3 failed (disk full).")

    monkeypatch.setattr(pipeline, "export", broken_export)
    with pytest.raises(GenerationError, match="Encoding MP3 failed"):
        await generate(service, SPEAKERS, CONVERSATION, None, OutputSettings())
    assert _all_files(output_root) == [] and list(staging_dir.iterdir()) == []


async def test_volume_offset_is_applied_locally(service, fake_murf, output_root):
    speakers = [Speaker(voice_id="en-US-ken", volume_offset=-25)]
    result = await generate(service, speakers, CONVERSATION[:1], None, WAV)
    assert "volumeOffset" not in fake_murf.requests[0] and "volume_offset" not in fake_murf.requests[0]
    assert "volume offset -25" in summarize(result)
    assert pipeline.local_gain_db(plan_request(speakers, CONVERSATION[:1], default_voices())[1][0]) == -6


def test_split_turn_merges_pause_only_pieces_and_keeps_audio_duration_turns():
    voices = default_voices()
    text = "First sentence here. [pause 2s] Second sentence here. Third one."
    _, [plan] = plan_request([Speaker(voice_id="en-US-ken")], [Turn(text=text, speaker_index=0)], voices)
    chunks = split_turn(plan, max_chars=22)
    assert all(pipeline.has_speech(c.text) for c in chunks)
    assert "[pause 2s]" in " ".join(c.text for c in chunks)
    assert len(chunks) >= 3

    _, [fixed] = plan_request(
        [Speaker(voice_id="en-US-ken")], [Turn(text=text, speaker_index=0, audio_duration=5)], voices
    )
    assert [c.text for c in split_turn(fixed, max_chars=22)] == [text]


def test_generate_params():
    voices = default_voices()
    turn = Turn(text="Hi", speaker_index=0, style="promo", pronunciation_dictionary={"Hi": {"type": "SAY_AS", "pronunciation": "hey"}})
    _, [plan] = plan_request([Speaker(voice_id="en-US-natalie", locale="en-US")], [turn], voices)
    params = pipeline.generate_params(pipeline.Chunk(plan, "Hi"), 44100)
    assert params == {
        "text": "Hi", "voice_id": "en-US-natalie", "format": "WAV", "channel_type": "MONO",
        "sample_rate": 44100.0, "rate": 0, "pitch": 0, "variation": 1, "locale": "en-US",
        "style": "Promo", "pronunciation_dictionary": {"Hi": {"type": "SAY_AS", "pronunciation": "hey"}},
    }


async def test_sample_rate_murf_returns_is_reported(service, fake_murf, output_root, monkeypatch):
    """If Murf sends another rate than requested, generation still succeeds and says so."""
    original = fake_murf._generate

    async def other_rate(body):
        body = {**body, "sampleRate": 24000}
        return await original(body)

    monkeypatch.setattr(fake_murf, "_generate", other_rate)
    result = await generate(service, SPEAKERS, CONVERSATION, None, OutputSettings(sample_rate=48000))
    assert result.output.sample_rate == 24000
    manifest = json.loads(result.manifest_path.read_text("utf-8"))
    assert manifest["output"]["sample_rate"] == 24000
    text = summarize(result)
    assert "24000 Hz" in text and "instead of the requested 48000 Hz" in text


async def test_generation_logs_request_summary_and_timings(service, fake_murf, output_root, staging_dir, caplog):
    caplog.set_level("INFO", logger="murf_mcp")
    await generate(service, SPEAKERS, CONVERSATION, None, WAV)
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("murf_mcp")]
    assert lines[0] == "text_to_speech: 2 turn(s), 2 chunk(s), 65 chars, up to 5 requests at once"
    assert any(line.startswith("Murf chunk 2/2 (turn 2, 32 chars): GEN3 try 1 ok in") for line in lines)
    assert lines[-1].startswith("text_to_speech: synthesis ")


async def test_failed_generation_logs_how_long_it_took(service, fake_murf, output_root, staging_dir, caplog):
    caplog.set_level("INFO", logger="murf_mcp")
    fake_murf.on_generate = lambda body, n: httpx.Response(504, text="Gateway Time-out")
    with pytest.raises(GenerationError):
        await generate(service, SPEAKERS, CONVERSATION, None, WAV)
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("murf_mcp")]
    assert any("failed after" in line and line.endswith("HTTP 504") for line in lines)
    assert lines[-1].startswith("text_to_speech: synthesis failed after ")


async def test_cancelled_save_waits_for_the_thread_before_cleanup():
    import threading

    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def slow_save():
        started.set()
        release.wait(5)
        finished.set()
        return "saved"

    task = asyncio.create_task(pipeline._in_thread_to_completion(slow_save))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()  # still waiting for the thread, not abandoning it
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


async def test_each_models_catalog_is_loaded_for_validation(service, fake_murf, output_root):
    from murf_fakes import make_voice

    fake_murf.voices_by_model["gen2"] = [make_voice("en-US-ken", "Male", {"en-US": ["Conversational"]})]
    turns = [Turn(text="Hello.", speaker_index=0, style="Narration", model_version="GEN2")]
    with pytest.raises(RequestError, match="style 'Narration' is not available"):
        await generate(service, [Speaker(voice_id="en-US-ken")], turns, None, WAV)
    assert fake_murf.requests == []  # rejected before any characters were spent
    assert set(fake_murf.voice_requests) == {"gen2", "gen3"}
    # The same style is fine on GEN3, where ken has it.
    ok = [Turn(text="Hello.", speaker_index=0, style="Narration")]
    assert (await generate(service, [Speaker(voice_id="en-US-ken")], ok, None, WAV)).audio_path.exists()
