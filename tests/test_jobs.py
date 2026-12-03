"""Long generations continue past the tool call that started them."""

import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from murf_mcp import config, server
from murf_mcp.jobs import Jobs
from murf_mcp.model import Speaker, Turn
from murf_mcp.pipeline import Progress

SPEAKERS = [Speaker(voice_id="en-US-ken")]
TURNS = [Turn(text="First part.", speaker_index=0), Turn(text="Second part.", speaker_index=0)]


@pytest.fixture
def tools(monkeypatch, service):
    monkeypatch.setattr(server, "murf", service)
    monkeypatch.setattr(server, "jobs", Jobs())
    return server


def slow_murf(fake_murf, release: asyncio.Event):
    async def behaviour(body, n):
        await release.wait()  # then the fake's normal response

    fake_murf.on_generate = behaviour


async def test_quick_generation_returns_the_result_directly(tools, output_root):
    summary = await tools.text_to_speech(speakers=SPEAKERS, content=TURNS)
    assert summary.startswith("Audio file saved to:")


async def test_slow_generation_returns_a_job_then_check_generation_collects_it(
    tools, fake_murf, output_root, monkeypatch
):
    release = asyncio.Event()
    slow_murf(fake_murf, release)
    monkeypatch.setattr(config, "TOOL_WAIT_SECONDS", 0.05)

    pending = await tools.text_to_speech(speakers=SPEAKERS, content=TURNS)
    assert pending.startswith("Still generating (job_id: ")
    assert "0 of 2 parts synthesized" in pending and "Nothing is saved yet" in pending
    job_id = pending.split("job_id: ")[1].split(")")[0]
    assert "check_generation" in pending and job_id in pending

    assert (await tools.check_generation(job_id)).startswith("Still generating")
    release.set()
    monkeypatch.setattr(config, "TOOL_WAIT_SECONDS", 5)
    summary = await tools.check_generation(job_id)
    assert summary.startswith("Audio file saved to:")
    assert summary == await tools.check_generation(job_id)  # can be collected again


async def test_cancelled_tool_call_does_not_stop_the_generation(tools, fake_murf, output_root):
    release = asyncio.Event()
    slow_murf(fake_murf, release)
    call = asyncio.create_task(tools.text_to_speech(speakers=SPEAKERS, content=TURNS))
    await asyncio.sleep(0.05)
    call.cancel()  # the client gave up on the call
    with pytest.raises(asyncio.CancelledError):
        await call

    (job,) = tools.jobs._jobs.values()
    assert not job.done
    release.set()
    assert (await tools.check_generation(job.id)).startswith("Audio file saved to:")
    assert list(output_root.rglob("*.mp3"))


async def test_failed_generation_is_a_tool_error_when_collected(tools, fake_murf, output_root, monkeypatch):
    release = asyncio.Event()

    async def refuse(body, n):
        await release.wait()
        return httpx.Response(402, json={"errorMessage": "Character limit exceeded"})

    fake_murf.on_generate = refuse
    monkeypatch.setattr(config, "TOOL_WAIT_SECONDS", 0.05)
    pending = await tools.text_to_speech(speakers=SPEAKERS, content=TURNS)
    job_id = pending.split("job_id: ")[1].split(")")[0]
    release.set()
    monkeypatch.setattr(config, "TOOL_WAIT_SECONDS", 5)
    with pytest.raises(ToolError, match="nothing was saved"):
        await tools.check_generation(job_id)


async def test_unknown_job_id(tools):
    with pytest.raises(ToolError, match="restarted"):
        await tools.check_generation("nope")


async def test_finished_jobs_are_pruned(monkeypatch):
    jobs = Jobs()
    monkeypatch.setattr("murf_mcp.jobs.MAX_FINISHED_JOBS", 2)

    async def done():
        return None

    started = [jobs.start(done(), Progress()) for _ in range(4)]
    await asyncio.gather(*(job.task for job in started))
    await asyncio.sleep(0)  # let done callbacks run
    assert [jobs.get(j.id) for j in started[:2]] == [None, None]
    assert all(jobs.get(j.id) for j in started[2:])


async def test_shutdown_cancels_running_jobs():
    jobs = Jobs()
    job = jobs.start(asyncio.sleep(10), Progress())
    await jobs.cancel_all()
    assert job.cancelled and job.task is None


def test_progress_description():
    assert Progress().describe() == "checking the request"
    assert Progress("synthesizing", 3, 30).describe() == "3 of 30 parts synthesized"
    assert Progress("downloading the audio").describe() == "downloading the audio"


async def test_unexpected_failure_is_a_plain_tool_error(tools, monkeypatch, caplog):
    async def broken(*args):
        raise ValueError("something internal")

    monkeypatch.setattr(server.pipeline, "generate", broken)
    with caplog.at_level("INFO", logger="murf_mcp.jobs"):
        with pytest.raises(ToolError, match=r"unexpectedly \(ValueError\); nothing was saved"):
            await tools.text_to_speech(speakers=SPEAKERS, content=TURNS)
    assert "failed after" in caplog.text and "ValueError: something internal" in caplog.text


async def test_failed_job_keeps_the_error_without_its_traceback():
    jobs = Jobs()

    async def fails():
        payloads = [b"audio" * 1000]  # noqa: F841 - would stay alive via the traceback
        try:
            raise OSError("disk full")
        except OSError as e:
            raise RuntimeError("could not save") from e

    job = jobs.start(fails(), Progress())
    assert await jobs.wait(job, 1)
    assert job.task is None and isinstance(job.error, RuntimeError)
    assert job.error.__traceback__ is None and job.error.__cause__.__traceback__ is None


async def test_pruned_job_points_to_the_project_folder(tools):
    with pytest.raises(ToolError, match="read_files"):
        await tools.check_generation("0000abcd")
