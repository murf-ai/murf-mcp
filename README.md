# Murf MCP Server

![Murf AI Logo](https://murf.ai/public-assets/home/Murf_Logo.png)

## Table of Contents

- [Overview](#overview)
- [Tools](#tools)
- [Installation](#installation)
  - [Claude Desktop](#claude-desktop)
  - [Claude Code](#claude-code)
  - [Other MCP clients](#other-mcp-clients)
- [Configuration](#configuration)
- [Usage](#usage)
  - [About models](#about-models)
  - [Output folder](#output-folder)
  - [Conversations](#conversations)
  - [Long text](#long-text)
  - [Subtitles](#subtitles)
  - [Zero retention](#zero-retention)
  - [Reliability](#reliability)
- [Murf docs MCP](#murf-docs-mcp)
- [Local development](#local-development)
- [Troubleshooting](#troubleshooting)
- [Contributing](#contributing)

---

## Overview

The Murf MCP Server connects MCP clients such as [Claude Desktop](https://claude.ai/download) and [Claude Code](https://claude.com/claude-code) to the [Murf AI](https://murf.ai) text-to-speech API. Ask the model for a voiceover, podcast or narration and it picks voices, locales and styles, generates the audio with Murf's Gen2/Gen3 synthesis models and saves it, with a manifest, in a project folder under `~/Desktop/murf-mcp-outputs`.

Murf offers 150+ voices across 35+ languages, with multiple speaking styles per voice.

---

## Tools

| Tool | What it does |
| --- | --- |
| `text_to_speech` | Generates a voiceover or multi-speaker conversation as one audio file (MP3, WAV, FLAC or OGG; stereo by default), optionally with SRT/VTT subtitles. Each speaker gets a distinct voice and can have their own volume and stereo position. Long scripts are split automatically and generated in parallel; if one takes longer than about 45 seconds, the call returns a `job_id` and generation continues in the background. Supports locale, style, rate, pitch, variation, target duration, custom pronunciations and `[pause 0.5s]` pauses. Invalid requests are rejected up front with a plain-text list of every problem. All-or-nothing: if any part fails, nothing is saved. |
| `check_generation` | Waits for a long `text_to_speech` generation by its `job_id` and returns the saved file paths (or the error). Read-only. |
| `recommend_or_search_voices` | Finds voices matching a query (gender, accent, name, locale, style) in a model's catalog (`model_version`, GEN3 by default) and returns their voice IDs, supported locales and styles per locale. Read-only. |
| `read_files` | Browses the output folder: `list`, `read` (e.g. manifests) and `play`. Read-only, so clients can auto-approve it. |
| `manage_files` | Organizes the output folder: `write` text files, `mkdir`, `move`/rename, `delete` (to the trash folder) and `subtitles` (build SRT/VTT from a manifest). |

The tools carry MCP annotations (`readOnlyHint`, `destructiveHint`, `openWorldHint`), so clients can tell the read-only tools from the ones that change files.

---

## Installation

### Prerequisites

1. A Murf API key from the [Murf API Dashboard](https://murf.ai/api/dashboard).
2. [`uv`](https://docs.astral.sh/uv/getting-started/installation/):

   **macOS / Linux:**
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

   **Windows:**
   ```powershell
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```

### Claude Desktop

**Option 1: Automated setup (recommended)**

```bash
uvx --from murf-mcp@latest setup-murf-mcp-claude
```

This asks for your Murf API key (typed input is hidden) and adds the server to `claude_desktop_config.json`, keeping your other servers. On Windows it updates both config locations listed below. If an existing file isn't valid JSON it is left untouched, and if writing fails the original is restored. Nothing else needs to be installed. Automated setup supports macOS and Windows; on Linux, use the manual setup.

**Option 2: Manual setup**

1. Open the config file from **Claude → Settings → Developer → Edit Config**, or directly:
   - **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
   - **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
   - **Windows (Microsoft Store / WinGet / current installer, MSIX):** `%LOCALAPPDATA%\Packages\Claude_<id>\LocalCache\Roaming\Claude\claude_desktop_config.json`. Claude reads this one; the "Edit Config" button may open the `%APPDATA%` file instead. The automated setup updates both.

2. Add Murf to `mcpServers`:

   ```json
   {
     "mcpServers": {
       "Murf": {
         "command": "uvx",
         "args": ["murf-mcp@latest"],
         "env": {
           "MURF_API_KEY": "YOUR_MURF_API_KEY"
         }
       }
     }
   }
   ```

   `murf-mcp@latest` makes `uvx` fetch the newest release instead of reusing an old cached one.

3. Fully quit and restart Claude Desktop. The Murf tools appear under the tools (hammer / connectors) menu in the chat box.

**Note:** On Windows, enable Developer Mode in Claude Desktop (menu → **Help** → **Enable Developer Mode**) to use MCP servers.

### Claude Code

```bash
claude mcp add murf --scope user -e MURF_API_KEY=YOUR_MURF_API_KEY -- uvx murf-mcp@latest
```

Run `/mcp` inside Claude Code to check that `murf` is connected.

### Other MCP clients

Any client that supports stdio MCP servers works. Use command `uvx`, args `["murf-mcp@latest"]` and set `MURF_API_KEY` in the environment.

---

## Configuration

| Environment variable | Required | Description |
| --- | --- | --- |
| `MURF_API_KEY` | Yes | Your Murf API key. |
| `MURF_MODEL_VERSION` | No | `auto` (default: GEN3), `GEN2` or `GEN3`. See [About models](#about-models). |
| `MURF_MAX_CHARS_PER_REQUEST` | No | Longest text sent in one Murf request, 100–3000. Default `400`. See [Long text](#long-text). |
| `MURF_TOOL_WAIT_SECONDS` | No | How long `text_to_speech` and `check_generation` wait for a generation before answering "still generating", 5–3600. Default `45`. See [Long text](#long-text). |
| `MURF_MAX_CONCURRENCY` | No | Most Murf requests in flight at once. Default `5`, Murf's Gen3 limit on Free and Pay-as-you-go. Raise it only if your Enterprise plan allows more; the server lowers its live limit automatically if Murf answers 429. |

All of these are settings of this MCP server, set in the `env` block of its config. Only `MURF_API_KEY` is required. The output folder is fixed (see [Output folder](#output-folder)) and not configurable.

---

## Usage

Prompt the model to create a voiceover, for example:

- *Create a one-minute podcast on Generative AI featuring a conversation between two speakers. Choose suitable voice styles and accents, add natural pauses, and generate a voiceover for it.*
- *Create a 15-second introduction for my YouTube channel about indoor plants in a friendly, conversational tone.*
- *Read this paragraph in Spanish (es-ES) with a Narration style.*

The audio is saved in a project folder (see [Output folder](#output-folder)) and the file path is returned, so you can then ask the model to play it.

Ask for voice recommendations:

- *What is the best voice for a YouTube video about indoor plants?*
- *Find me a British male narrator.*

The tools expose the main [Synthesize Speech](https://murf.ai/api/docs/api-reference/text-to-speech/generate) options: `locale`, `style`, `rate`, `pitch`, `variation`, `audio_duration` and `pronunciation_dictionary`. You can ask the model to apply them to a whole speaker or to single lines.

### Output folder

Everything is saved under one folder, `murf-mcp-outputs`, chosen the first time the server saves something and remembered from then on (in `settings.json` in the OS config folder: `~/Library/Application Support/murf-mcp` on macOS, `%LOCALAPPDATA%\murf-mcp` on Windows, `~/.config/murf-mcp` on Linux). It goes on your Desktop as the OS reports it (including a OneDrive Desktop on Windows and localized Desktop folders on Linux), or in your home folder if there is no Desktop. An existing `murf-mcp-outputs` folder is reused. File and folder names that would break on Windows (`CON`, `NUL`, `<>:"|?*`...) are refused on every OS so projects stay portable:

```
murf-mcp-outputs/
  plant-podcast-intro-3-dec-2026/      ← project: one per chat
    00-3-dec-2026-8-23pm/              ← one per text_to_speech call, numbered so they sort
      plant-podcast-intro.mp3
      plant-podcast-intro.srt          ← only when subtitles were requested
      manifest.json                    ← voices, settings, text, turn and word timings
    01-3-dec-2026-8-24pm/
      ...
  trash/                               ← deleted and replaced items
    2026-12-03_20-31-05-old-take.mp3
```

- A new chat gets a new project folder, named after the first words of the script, unless you ask to continue an earlier project. Within a chat the model keeps reusing the same project.
- You can ask the model to organize things: create folders, rename or move outputs (also between projects), read manifests, write notes or scripts as text files, delete files or folders, and play audio. It browses with `read_files` and changes things with `manage_files`.
- **Nothing is deleted for good.** Deleting moves the item to `trash/` with a timestamp, and files replaced by `overwrite=true` go there too. Recover items by moving them out of `trash/` yourself, and empty it by hand when you like. The server refuses to delete items already in the trash or the trash folder itself.
- **The server never touches anything outside this folder.** Every path must be a full path (`~/...` works), and it's checked before any file operation: paths outside the folder, `..` tricks and symlinks pointing elsewhere get "Permission denied", and listings skip symlinks. Only text files (`.json .txt .md .srt .vtt .csv`) can be written, audio is only created by `text_to_speech`, and `play` only opens audio files.
- **A rename can't change a file's type.** `move` lets a text file switch only between text extensions, and every other file (audio included) keeps its extension, so a file written as `.txt` can't become `run.bat` or `x.command`.

### Conversations

`text_to_speech` takes three parts:

- **`speakers`**: one entry per person, with a voice `query` (or exact `voice_id`), an optional `name`, and defaults for all of that speaker's lines: `locale`, `style`, `rate`, `pitch`, `volume_offset` and `pan`. Every speaker keeps one voice for the whole script, and speakers found by query always get different voices.
- **`content`**: the script as ordered turns. Each turn has `text` and a `speaker_index`, and can override the speaker's `locale`, `style`, `rate` and `pitch`, or add a per-line `volume_offset`.
- **`output`** (optional): `format` (`MP3` default, `WAV`, `FLAC`, `OGG`), `channels` (`stereo` default, or `mono`), `sample_rate` (`44100` default, `48000`, `24000`, `8000`), `subtitles` (`none` default, `srt`, `vtt`, `both`) and `zero_retention` (see [Zero retention](#zero-retention)).

Turns are joined back to back, so the tool tells the model to end a turn with a short pause such as `[pause 0.4s]` before a different speaker replies, use longer pauses for dramatic beats, and skip the pause for quick back-and-forth.

**Volume.** Leave it alone unless you ask: the tool tells the model not to set `volume_offset` unless the user asks for a loudness change, and when it's unset the audio is kept exactly as Murf generated it. It uses Murf's own `volumeOffset` scale, `-50` (much quieter) to `50` (much louder). Set it per speaker and adjust single lines on top (for example `-20` for a whisper). Speakers are **not** normalized to the same loudness, so the volumes you ask for are kept.

Murf's API only accepts `volumeOffset` on Falcon streaming, which this server doesn't use. So the server applies it after generation, mapped linearly to ±12 dB (`-25` ≈ -6 dB). If the requested boosts would distort, the whole mix is lowered evenly, keeping the differences between speakers.

**Stereo.** Output is stereo by default. With two or more speakers and no `pan` set, speakers are spread slightly across the stereo field (within ±0.3) so they're easy to tell apart. Set `pan` per speaker from `-1` (left) to `1` (right), use `0` to center everyone, or ask for mono output.

Examples:

- *Make a two-person podcast intro; put the host on the left and the guest on the right.*
- *Make the narrator a bit quieter than the characters.*
- *Generate it in mono as a WAV.*

**Validation.** Before anything is generated, the server checks the whole request against Murf's voice catalog (loaded in the background when the server starts, kept in memory and refreshed hourly): unknown voice IDs, two speakers sharing a voice, undefined `speaker_index`, empty lines, locales the voice doesn't support and styles not available for that voice and locale. All problems are returned at once, in plain text with the allowed values, so the model can fix them in one retry.

Audio is fetched from Murf as lossless mono WAV, mixed locally with numpy and encoded once in the output format with [soundfile](https://python-soundfile.readthedocs.io/) (MP3 at 192 kbps, OGG Vorbis, 16-bit FLAC or WAV). soundfile's wheels bundle libsndfile for macOS, Windows and Linux (x86_64 and ARM64), so FFmpeg and other system tools are not needed. Clips are requested at the output sample rate; if Murf sends another rate, the file is built at the rate Murf sent (or clips are converted to one rate when they differ), and the tool result says so.

### About models

This server uses Murf's non-streaming [Synthesize Speech](https://murf.ai/api/docs/api-reference/text-to-speech/generate) endpoint. Murf's API reference and Python SDK list **GEN2** for it, while Murf's newer Synthesize guide describes **GEN3**. Some accounts only have access to GEN3 and get `Gen2 is not available for your account. Please set modelVersion to GEN3.`

By default (`MURF_MODEL_VERSION=auto`) the server:

1. Uses `GEN3`. `GEN2` is used only when you ask for it (the model then sets `model_version: "GEN2"` on those items) or when `MURF_MODEL_VERSION=GEN2` forces it.
2. If Murf replies that the account needs the other model, retries with that model and keeps using it for the rest of the session.

The tool result reports which model was used, and says so when it had to switch.

Each model has its own voice catalog, and a voice's locales and styles can differ between them. `recommend_or_search_voices` takes `model_version` to search the catalog the model will generate with, and `text_to_speech` checks every item against the catalog of the model that item uses (a speaker's voice is looked up in the model of its first item), so a voice or style a model doesn't have is rejected before any characters are spent. Falcon 2.1 voices are streaming-only and are not used by this server.

### Long text

Murf accepts up to 3,000 characters per request, and long requests can hit the API's gateway timeout (504). So `text_to_speech` splits each content item into chunks of at most `MURF_MAX_CHARS_PER_REQUEST` characters, generates them in parallel (at most `MURF_MAX_CONCURRENCY` at a time, 5 by default) and joins the audio in the original order. If Murf still answers 429 (for example because another app uses the same API key), the server lowers its limit to just below what was in flight (once per burst of refusals) and retries the refused requests (without using up their retries); after a run of successes it tries one more again. Server errors, timeouts and network errors are retried up to 4 times with growing waits.

A script of several minutes can still take longer than an MCP client waits for a tool call (many clients give up after 60 seconds, and Claude after 140 seconds on calls relayed to your computer from another device). So `text_to_speech` waits at most `MURF_TOOL_WAIT_SECONDS` (45 by default). If the audio isn't ready by then, it answers "still generating" with a `job_id` and how many parts are done (finished results stay available for the last 20 generations), and the generation keeps running in the server; the model then calls `check_generation` with that `job_id` until the files are saved. A client that cancels a tool call stops only the wait, not the generation. Jobs live in the server process: if the server restarts (for example when you quit the client), a running generation stops and nothing is saved.

Chunks break at the strongest boundary available, using delimiters only:

1. Paragraphs (blank lines), then line breaks
2. Sentences: `.` `!` `?` `…`, Hindi/Devanagari `।` `॥`, CJK `。` `！` `？`, Arabic/Urdu `؟` `۔`
3. Clauses: `,` `;` `:` and their CJK/Arabic forms, dashes
4. Words (spaces), and as a last resort a fixed number of characters

Numbers and names such as `3.5`, `1,000`, `10:30`, `example.com`, `Dr.` and `e.g.` are not treated as boundaries, and `[pause …]` tags are never split. Each chunk keeps its turn's voice, locale, style, volume and other settings. Turns with `audio_duration` set are not split, because the duration applies per request.

### Subtitles

Ask for subtitles and `text_to_speech` saves `.srt` and/or `.vtt` files next to the audio (`output.subtitles`). You can also add them later: the `subtitles` action of `manage_files` builds them from any generation's `manifest.json`.

Cues follow common captioning rules: at most two lines of about 42 characters (CJK characters count double), at most 6 seconds, and a new cue after each sentence or long pause. A cue never spans two speakers, and multi-speaker VTT files mark each cue with the speaker's name.

Timings come from the word timings stored in `manifest.json` (milliseconds from the start of the audio file). Murf's own word timings are used when it returns them; Gen3 currently returns none, so then the server estimates them from each clip's exact length and the `[pause]` tags. Estimated subtitles stay in sync per clip (a few seconds of speech) but aren't word-exact; the tool result says when they are estimated, and the model is told to pass that on to you.

### Zero retention

With `output.zero_retention`, Murf returns the audio inline (`encodeAsBase64`) instead of storing it and returning a download link, so no copy is kept on Murf's servers. It is Gen3-only, and Murf lists it as an [Enterprise plan](https://murf.ai/api/docs/enterprise) feature. The tool tells the model to use it only when you explicitly ask for it; if Murf refuses it for your plan, the error says so.

### Reliability

- **All or nothing.** Every request of a generation must succeed. If one fails for good, the others are cancelled (no more characters spent), temporary files are deleted, and nothing is written to the output folder. Audio is mixed in a temporary folder and only moved into the project at the very end.
- **Retries.** Rate limits (429), request timeouts (408), Murf server errors (500/502/503/504) and network errors are tried up to 4 times, for generation, voice listing and clip downloads. Waits grow exponentially (about 0.5-1s, 1-2s, 2-4s, with jitter so parallel requests spread out). When Murf sends a `Retry-After` header (documented for some endpoints) that wait is used instead.
- **Logs** don't contain your API key or Murf's signed audio links.

---

## Murf docs MCP

This package also ships a helper that connects the **Murf API docs** MCP server to your coding tools (Claude Code, Claude Desktop, Cursor, Codex), so your assistant can search Murf's API reference:

```bash
uvx --from murf-mcp@latest setup-murf-mcp-docs
```

---

## Local development

```bash
git clone https://github.com/murf-ai/murf-mcp.git
cd murf-mcp
uv sync
```

Run the server against your local checkout from Claude Desktop:

```json
{
  "mcpServers": {
    "Murf": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/murf-mcp", "run", "murf-mcp"],
      "env": { "MURF_API_KEY": "YOUR_MURF_API_KEY" }
    }
  }
}
```

Or inspect it with the MCP Inspector:

```bash
npx @modelcontextprotocol/inspector uv --directory /absolute/path/to/murf-mcp run murf-mcp
```

You can also put `MURF_API_KEY` in a `.env` file in the project root.

Run the tests (no network or API key needed), the linter and the type checker:

```bash
uv run pytest
uv run ruff check murf_mcp tests
uv run pyright
```

Build the package:

```bash
uv build
```

---

## Troubleshooting

- **`400 ... model is required` from `text_to_speech` or `recommend_or_search_voices`**
  Murf's List Voices API now requires a `model` parameter. This is fixed in `murf-mcp` 0.2.0. Use `murf-mcp@latest` in your config (or run `uv cache clean murf-mcp`) and restart your client.

- **`Gen2 is not available for your account. Please set modelVersion to GEN3.`**
  Upgrade to the latest `murf-mcp`: it switches to GEN3 automatically. You can also set `"MURF_MODEL_VERSION": "GEN3"` in the server's `env` block.

- **`Murf API error 504: Gateway Time-out`**
  Murf's API timed out while generating. The server already splits long text and retries automatically. If it still happens, lower `MURF_MAX_CHARS_PER_REQUEST` (for example `300`) or `MURF_MAX_CONCURRENCY`. Each request's timing is in the MCP server log (in Claude Desktop: `~/Library/Logs/Claude/mcp-server-Murf.log`).

- **`Device ... did not respond within 140s`, or a tool call that never returns**
  The client stopped waiting for `text_to_speech`. Since this version the tool answers within `MURF_TOOL_WAIT_SECONDS` (45s) with a `job_id`, and `check_generation` collects the audio when it's done. If you still see this, lower `MURF_TOOL_WAIT_SECONDS`.

- **`Murf API error 429`**: too many requests at once for your Murf plan. The server lowers its own limit and retries, so this only shows up when Murf refuses even one request at a time, usually because another app is using the same API key. Try again shortly.

- **Deleted something by mistake?** It's in the `trash` folder inside `murf-mcp-outputs`. Move it back.

- **Server fails to start with `No module named 'mcp.server.fastmcp'`**
  Versions before 0.2.0 break with the MCP Python SDK 2.x. Upgrade to `murf-mcp@latest`.

- **`spawn uvx ENOENT`**
  Claude Desktop can't find `uvx`. Run `which uvx` (macOS/Linux) or `where uvx` (Windows) and put the absolute path in the `command` field, then restart Claude Desktop.

- **`MURF_API_KEY is not set`**
  Add the key to the `env` block of the server config and restart the client.

- **Murf API error 401/403**: the API key is invalid or expired. **402**: subscription expired or character quota used up.

- **Murf tools don't appear in Claude Desktop on Windows**
  Claude Desktop from the Microsoft Store, WinGet or the current installer reads its config from `%LOCALAPPDATA%\Packages\Claude_<id>\LocalCache\Roaming\Claude\`, not `%APPDATA%\Claude\`. Run the automated setup again (it updates both), or add the server to that file by hand, then fully quit and restart Claude Desktop.

- **Setup says the config `is not valid JSON`**
  The existing `claude_desktop_config.json` couldn't be parsed, so setup left it unchanged. Fix the file (or remove it if it's empty), then run setup again.

- **Note: `Murf returned ... Hz audio instead of the requested ... Hz`**
  Informational only: the file was saved, at the sample rate Murf sent. Convert it in an audio editor if you need an exact rate.

- **`libsndfile could not be loaded`**: only on platforms soundfile has no wheel for (for example Alpine Linux, or Linux with glibc older than 2.28). Install libsndfile with the system package manager (`apt install libsndfile1`, `apk add libsndfile`), or use output format WAV if MP3 is reported as unsupported.

- **Logs**
  - **macOS:** `~/Library/Logs/Claude/mcp-server-Murf.log`
  - **Windows:** `%APPDATA%\Claude\logs\mcp-server-Murf.log` (Microsoft Store / MSIX installs: `%LOCALAPPDATA%\Packages\Claude_<id>\LocalCache\Roaming\Claude\logs\`)

---

## Contributing

Contributions are welcome:

1. Fork the repository and clone it.
2. Create a branch for your feature or fix.
3. Make your changes, run `uv run pytest` and check that the server runs (`uv run murf-mcp`).
4. Write clear commit messages.
5. Open a pull request describing your changes.

Feel free to open an issue for questions or feature requests.
