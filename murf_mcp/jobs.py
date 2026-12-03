"""
Generations that outlive the tool call that started them.

A long script can take longer to generate than an MCP client waits for a tool call
(many clients give up after 60s, and calls relayed to this computer from another device
after 140s; a client that gives up cancels the call). So text_to_speech starts the
generation as a job, waits for it for a while, and if it isn't done, returns its id;
check_generation waits for it again. Cancelling a tool call stops only the wait, never
the job.

Jobs live in this server process: if the server restarts, running jobs stop and nothing
is saved for them.
"""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Coroutine, Dict, Optional

from murf_mcp.pipeline import GenerationResult, Progress

log = logging.getLogger(__name__)

# Finished jobs kept so their result can still be collected; the oldest go first.
MAX_FINISHED_JOBS = 20


@dataclass
class Job:
    id: str
    progress: Progress
    task: Optional["asyncio.Task[GenerationResult]"]  # dropped once the outcome is kept
    started: float = field(default_factory=time.monotonic)
    finished: Optional[float] = None
    result: Optional[GenerationResult] = None
    error: Optional[BaseException] = None  # without its traceback
    cancelled: bool = False

    @property
    def done(self) -> bool:
        return self.finished is not None

    def elapsed(self) -> float:
        return (self.finished or time.monotonic()) - self.started


class Jobs:
    def __init__(self) -> None:
        self._jobs: Dict[str, Job] = {}

    def start(
        self, generation: Coroutine[None, None, GenerationResult], progress: Progress
    ) -> Job:
        job_id = uuid.uuid4().hex[:8]
        task = asyncio.get_running_loop().create_task(generation, name=f"murf-job-{job_id}")
        job = Job(job_id, progress, task)
        task.add_done_callback(lambda _: self._settle(job))
        self._jobs[job_id] = job
        return job

    def get(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id.strip())

    async def wait(self, job: Job, seconds: float) -> bool:
        """
        Wait up to `seconds` for the job; True if it's done. If the caller is
        cancelled, the job keeps running (asyncio.wait never cancels what it waits for).
        """
        task = job.task
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=seconds)
        if task is not None and task.done():
            self._settle(job)  # in case the done callback hasn't run yet
        return job.done

    def _settle(self, job: Job) -> None:
        """Keep the job's outcome and drop the task (and with it, any traceback frames
        holding the downloaded audio)."""
        task = job.task
        if task is None or not task.done():
            return
        job.task, job.finished = None, time.monotonic()
        if task.cancelled():
            job.cancelled = True
            log.info("text_to_speech job %s cancelled after %.1fs", job.id, job.elapsed())
        elif (error := task.exception()) is not None:
            job.error = _without_traceback(error)
            log.info(
                "text_to_speech job %s failed after %.1fs: %s: %s",
                job.id, job.elapsed(), type(error).__name__, error,
            )
        else:
            job.result = task.result()
            log.info("text_to_speech job %s done after %.1fs", job.id, job.elapsed())
        finished = [j for j in self._jobs.values() if j.done]
        for old in finished[:-MAX_FINISHED_JOBS]:
            del self._jobs[old.id]

    async def cancel_all(self) -> None:
        """Stop running jobs (server shutdown)."""
        running = [job.task for job in self._jobs.values() if job.task and not job.task.done()]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)


def _without_traceback(error: BaseException) -> BaseException:
    """The error with the tracebacks of it and its causes cleared, so their frames are freed."""
    seen = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        current.__traceback__ = None
        current = current.__cause__ or current.__context__
    return error
