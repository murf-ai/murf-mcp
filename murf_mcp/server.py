"""The Murf MCP server: tool definitions and entry point."""

from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator, List, Literal, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from murf_mcp import config, pipeline, storage
from murf_mcp.jobs import Job, Jobs
from murf_mcp.manifest import write_subtitles
from murf_mcp.model import OutputSettings, Speaker, Turn, VoiceQuery
from murf_mcp.murf_api import MurfAPIError, MurfService
from murf_mcp.planning import RequestError
from murf_mcp.utils import format_voices, search_voice

config.quiet_http_logs()

murf = MurfService()
jobs = Jobs()
# Shown to the model instead of the absolute path, which contains the username.
ROOT = storage.display_path(storage.OUTPUT_ROOT)
TRASH = f"{ROOT}/{storage.TRASH_FOLDER_NAME}"


@asynccontextmanager
async def lifespan(_server: MCPServer) -> AsyncIterator[None]:
    """Load the voice catalogs in the background as soon as the server starts."""
    murf.prefetch_voices()
    try:
        yield
    finally:
        await jobs.cancel_all()
        await murf.aclose()


mcp = MCPServer(
    "Murf",
    instructions=(
        "Murf AI text-to-speech. Use recommend_or_search_voices to pick voices, "
        "text_to_speech to generate a voiceover or conversation into a project folder "
        "(check_generation collects long ones), "
        "read_files to browse or play saved files and manage_files to organize them."
    ),
    lifespan=lifespan,
)


@mcp.tool(
    description=f"""
    Generate speech (one voice or a multi-speaker conversation) with Murf and save it as
    one audio file plus manifest.json (voices, settings, text and word timings).

    Saving: each call creates a numbered folder (e.g. 00-3-dec-2026-8-23pm) in `project`.
    In a new chat, omit `project` to create a new project folder, then pass the returned
    project path on later calls in that chat. If the user moves on to clearly unrelated
    work (a different topic, client or piece), omit `project` again to start a new
    project folder. Use an older project only if the user asks.
    Everything is stored under {ROOT}. If generation fails, nothing is saved.

    Long scripts: if the audio isn't ready within about {config.TOOL_WAIT_SECONDS}s, the
    result says it is still generating and gives a job_id. Generation continues in the
    background: call check_generation with that job_id (repeat while it says still
    generating). Never call text_to_speech again for the same audio meanwhile.

    Script: one `speakers` entry per person (each keeps one distinct voice; put settings
    shared by all their lines on the speaker), and `content` as ordered turns that name a
    speaker_index and may override locale, style, rate or pitch. Long text is split
    automatically.

    Natural conversations: end a turn with "[pause 0.4s]" (0.3 to 0.8s) when another
    speaker talks next; use 1 to 2s for dramatic beats and no pause for quick back-and-
    forth. "[pause <0.1 to 5>s]" works anywhere in text.

    Only when the user asks: volume_offset (never set it otherwise), pan (default:
    speakers spread slightly left/right), subtitles, zero_retention, and other output
    settings (default MP3, stereo, 44100 Hz).

    Models: GEN3 is the default; a turn's model_version picks another. Voices, locales
    and styles can differ per model: check them with recommend_or_search_voices using
    the same model_version.
    Invalid requests return every problem at once; fix them all and call again.

    Length limits ("under 30 seconds"): write the script to fit and generate once. Being a
    few seconds over is fine; don't regenerate for that. Only if the user asks for an
    exact fit, adjust rate or trim the text slightly and generate one new version. Never
    generate several versions of the same audio in one reply.

    After a successful generation, always tell the user in chat the full path of the
    saved audio file (given in the result), then ask whether they want to listen to it.
    Only if they say yes, play it with read_files (action "play", that file path).
    """,
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
    ),
)
async def text_to_speech(
    speakers: List[Speaker],
    content: List[Turn],
    project: Annotated[
        Optional[str],
        Field(description=f"Full path of the project folder inside {ROOT}. Omit in a new chat."),
    ] = None,
    output: Optional[OutputSettings] = None,
) -> str:
    progress = pipeline.Progress()
    job = jobs.start(
        pipeline.generate(
            murf, speakers, content, project, output or OutputSettings(), progress
        ),
        progress,
    )
    return await _report(job)


@mcp.tool(
    description="""
    Wait for a text_to_speech generation that was still running, by the job_id its
    result gave. Returns the saved file paths when done (handle them as text_to_speech
    describes), its error if it failed, or "still generating" again (then call this
    again).
    """,
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
async def check_generation(
    job_id: Annotated[str, Field(description="The job_id from text_to_speech.")],
) -> str:
    job = jobs.get(job_id)
    if job is None:
        raise ToolError(
            f"No running or recent generation has job_id {job_id!r}. Either the Murf "
            "server restarted (a generation that was still running then stopped and "
            "nothing was saved), or it finished long ago. Look for it in the project "
            "folder with read_files; if it isn't there, tell the user and ask before "
            "generating it again."
        )
    return await _report(job)


_GENERATION_ERRORS = (storage.StorageError, RequestError, MurfAPIError, pipeline.GenerationError)


async def _report(job: Job) -> str:
    """Wait a while for the job: its summary, its error, or "still generating"."""
    if not await jobs.wait(job, config.TOOL_WAIT_SECONDS):
        return (
            f"Still generating (job_id: {job.id}): {job.progress.describe()} after "
            f"{job.elapsed():.0f}s. Nothing is saved yet. It continues in the background: "
            f"call check_generation with job_id {job.id!r} to wait for it. Do not call "
            "text_to_speech again for this audio."
        )
    if job.cancelled:
        raise ToolError("The generation was stopped because the Murf server is shutting down.")
    if isinstance(job.error, _GENERATION_ERRORS):
        raise ToolError(str(job.error))
    if job.error is not None:
        raise ToolError(
            f"Generation failed unexpectedly ({type(job.error).__name__}); nothing was saved."
        )
    assert job.result is not None
    return pipeline.summarize(job.result)


@mcp.tool(
    description="""
    Find Murf voices by keywords: gender (male, female, nonbinary), accent, voice name,
    locale (en-US, hi-IN...) or style (Conversational, Narration...). Returns each voice's
    voice_id, locales and the styles available per locale. Use it before text_to_speech
    to choose voices, locales and styles, searching the catalog of the model_version you
    will generate with (GEN3 unless you set one).
    """,
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
)
async def recommend_or_search_voices(
    speakers: Annotated[List[VoiceQuery], Field(description="One search per speaker.")],
    max_results: Annotated[int, Field(ge=1, le=20, description="Voices per search.")] = 3,
    model_version: Annotated[
        Optional[Literal["GEN2", "GEN3"]],
        Field(description="Model whose voice catalog to search. Omit for the default (GEN3)."),
    ] = None,
) -> str:
    for index, speaker in enumerate(speakers):
        if not speaker.voice_id and not speaker.query:
            raise ToolError(f"Search {index} needs a 'query' or a 'voice_id'.")
    try:
        model = murf.model_for(model_version)
        voices = await murf.get_voices(model)
    except MurfAPIError as e:
        raise ToolError(str(e)) from e
    sections = []
    for index, speaker in enumerate(speakers):
        matched = search_voice(
            voices=voices, query=speaker.query, voice_id=speaker.voice_id, max_results=max_results
        )
        label = speaker.query or speaker.voice_id
        sections.append(f"Search {index} ({label}):\n{format_voices(matched)}")
    return f"Recommended {model} voices:\n\n" + "\n\n---\n\n".join(sections)


_PATH_RULE = f"Every path must be a full path inside {ROOT} (e.g. {ROOT}/my-project)."


@mcp.tool(
    description=f"""
    Browse the Murf output folder {ROOT}. Never changes anything. {_PATH_RULE}

    Actions:
    - list: folder contents (recursive=true for all levels). No path = output folder.
    - read: a text file such as manifest.json (audio files show size and date).
    - play: open an audio file in the system player.
    """,
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def read_files(
    action: Literal["list", "read", "play"],
    path: Annotated[Optional[str], Field(description="Full path inside the output folder.")] = None,
    recursive: Annotated[bool, Field(description="For list.")] = False,
) -> str:
    try:
        return storage.read_action(action, path, recursive)
    except storage.StorageError as e:
        raise ToolError(str(e)) from e


@mcp.tool(
    description=f"""
    Organize the Murf output folder {ROOT}. {_PATH_RULE}

    Actions:
    - write: a text file (.json .txt .md .srt .vtt .csv); overwrite=true to replace.
    - mkdir: create a folder.
    - move: move or rename path to destination (into it if it's a folder).
    - delete: a file or folder (recursive=true if not empty). Only when the user asks.
    - subtitles: build subtitles from a generation's manifest.json (path) into the same
      folder; format srt, vtt or both. If the result says timings are estimated, tell
      the user Murf has no word timestamps for that model, so timing is approximate.

    Nothing is deleted permanently: deleted and replaced items go to {TRASH}, where the
    user can recover them or empty it manually. Items already in the trash, and the
    trash folder itself, cannot be deleted.
    """,
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def manage_files(
    action: Literal["write", "mkdir", "move", "delete", "subtitles"],
    path: Annotated[str, Field(description="Full path inside the output folder.")],
    destination: Annotated[Optional[str], Field(description="Full target path, for move.")] = None,
    content: Annotated[Optional[str], Field(description="File text, for write.")] = None,
    recursive: Annotated[bool, Field(description="For delete.")] = False,
    overwrite: Annotated[bool, Field(description="For write, move and subtitles.")] = False,
    format: Annotated[
        Literal["srt", "vtt", "both"], Field(description="For subtitles.")
    ] = "srt",
) -> str:
    try:
        if action == "subtitles":
            return write_subtitles(storage.resolve(path), format, overwrite)
        return storage.manage_action(action, path, destination, content, recursive, overwrite)
    except storage.StorageError as e:
        raise ToolError(str(e)) from e


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
