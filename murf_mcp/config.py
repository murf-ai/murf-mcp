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
# many characters. Murf allows 3,000 per request, but shorter requests finish well within
# the API gateway's timeout and run in parallel.
MAX_CHARS_PER_CHUNK = int_env("MURF_MAX_CHARS_PER_REQUEST", 1000, 100, MAX_CHARS_PER_REQUEST)

# Synthesis requests in flight at once. Murf's Free and Pay-as-you-go plans allow 5
# concurrent Gen3 requests; staying below that leaves room for other clients on the key.
MAX_CONCURRENT_REQUESTS = int_env("MURF_MAX_CONCURRENCY", 3, 1, 50)

# Seconds before a single Murf API call (or clip download) times out.
REQUEST_TIMEOUT_SECONDS = 120.0

# Synthesis models. Murf's API reference and SDK list GEN2 for Synthesize Speech, the
# newer guide describes GEN3, and some accounts are GEN3-only (they get 400 "Gen2 is not
# available for your account. Please set modelVersion to GEN3."). MURF_MODEL_VERSION
# forces a model; "auto" (default) starts with GEN2 and switches to the model the API
# asks for, remembering it for the session.
SUPPORTED_MODELS = ("GEN2", "GEN3")
DEFAULT_MODEL = "GEN2"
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
