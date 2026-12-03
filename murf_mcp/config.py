"""
Server settings, read once from the environment (and a local .env file).

Only MURF_API_KEY is required. The output folder is deliberately not configurable:
see storage.OUTPUT_ROOT.
"""

import logging
import os
from typing import Optional

from dotenv import load_dotenv

from murf_mcp.text_split import MAX_CHARS_PER_REQUEST

load_dotenv()


def int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    """Integer setting clamped to [minimum, maximum]; invalid values use the default."""
    try:
        value = int(os.getenv(name, default))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


# Long text is split at paragraph/sentence/clause boundaries into chunks of at most this
# many characters. Murf allows 3,000 per request, but its API gateway gives up after
# about 28 seconds (HTTP 504), and under load Gen3 requests of 450+ characters often
# take that long. 400-character requests finish well within it and run in parallel.
MAX_CHARS_PER_CHUNK = int_env("MURF_MAX_CHARS_PER_REQUEST", 400, 100, MAX_CHARS_PER_REQUEST)

# Most synthesis requests in flight at once. Murf's Free and Pay-as-you-go plans allow 5
# concurrent Gen3 (Synthesize) requests; Enterprise limits are custom, so those accounts
# can raise this. It is a ceiling: each "429 too many requests" (e.g. another app using
# the same key) lowers the live limit until Murf stops refusing, and it creeps back up
# after a run of successes (see AdaptiveLimit in murf_api.py).
MAX_CONCURRENT_REQUESTS = int_env("MURF_MAX_CONCURRENCY", 5, 1, 50)

# Longest audio one text_to_speech call may produce, in minutes (estimated from the
# text before anything is sent to Murf). Stops a runaway or injected request from
# spending a large part of the account's characters at once.
MAX_AUDIO_MINUTES = int_env("MURF_MAX_AUDIO_MINUTES", 30, 1, 240)

# Seconds before a single Murf API call (or clip download) times out.
REQUEST_TIMEOUT_SECONDS = 120.0

# Longest a text_to_speech or check_generation call waits for a generation before
# returning "still generating" (the generation keeps running in the server). MCP clients
# give up on tool calls after a while (often 60s; calls relayed to this computer from
# another device: 140s), so this stays below that.
TOOL_WAIT_SECONDS = int_env("MURF_TOOL_WAIT_SECONDS", 45, 5, 3600)

# Synthesis models. Murf's API reference and SDK list GEN2 for Synthesize Speech, the
# newer guide describes GEN3, and some accounts are GEN3-only (they get 400 "Gen2 is not
# available for your account. Please set modelVersion to GEN3."). GEN3 is the default;
# GEN2 is used only when a request asks for it (model_version) or MURF_MODEL_VERSION
# forces it. If Murf says the account needs the other model, the server switches to it
# and remembers that for the session.
SUPPORTED_MODELS = ("GEN2", "GEN3")
DEFAULT_MODEL = "GEN3"
# Base64 inline audio (zero retention) is Gen3-only.
ZERO_RETENTION_MODEL = "GEN3"


def configured_model() -> Optional[str]:
    """The model forced by MURF_MODEL_VERSION, or None for automatic selection."""
    value = (os.getenv("MURF_MODEL_VERSION") or "auto").strip().upper()
    return value if value in SUPPORTED_MODELS else None


def api_key() -> Optional[str]:
    return (os.getenv("MURF_API_KEY") or "").strip() or None


def quiet_http_logs() -> None:
    """
    Keep request URLs out of the logs.

    httpx logs every request at INFO, including Murf's signed audio download URLs and
    the query string of API calls. Warnings and errors still get through.
    """
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
