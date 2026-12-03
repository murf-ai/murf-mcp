import logging
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from murf_mcp import config, server
from murf_mcp.murf_api import MurfService


def test_int_env_is_clamped(monkeypatch):
    monkeypatch.delenv("MURF_TEST_INT", raising=False)
    assert config.int_env("MURF_TEST_INT", 7, 1, 50) == 7
    for value, expected in [("12", 12), ("abc", 7), ("-5", 1), ("999", 50)]:
        monkeypatch.setenv("MURF_TEST_INT", value)
        assert config.int_env("MURF_TEST_INT", 7, 1, 50) == expected


def test_configured_model(monkeypatch):
    assert config.configured_model() is None
    for value, expected in [("auto", None), ("gen3", "GEN3"), (" GEN2 ", "GEN2"), ("GEN9", None)]:
        monkeypatch.setenv("MURF_MODEL_VERSION", value)
        assert config.configured_model() == expected


def test_model_selection_order(monkeypatch):
    service = MurfService("k")
    assert service.current_model() == "GEN3"  # default
    service.learned_model = "GEN2"
    assert service.current_model() == "GEN2"  # learned from the API
    monkeypatch.setenv("MURF_MODEL_VERSION", "GEN2")
    assert service.current_model() == "GEN2"  # forced by configuration


def test_http_request_logs_are_quiet():
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING


async def test_tool_annotations_and_descriptions():
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    assert set(tools) == {
        "text_to_speech", "check_generation", "recommend_or_search_voices", "read_files", "manage_files"
    }

    hints = {
        name: (t.annotations.read_only_hint, t.annotations.destructive_hint, t.annotations.open_world_hint)
        for name, t in tools.items()
    }
    assert hints["read_files"] == (True, False, False)
    assert hints["manage_files"] == (False, True, False)
    assert hints["recommend_or_search_voices"][0] is True and hints["recommend_or_search_voices"][2] is True
    assert hints["text_to_speech"] == (False, False, True)
    assert hints["check_generation"] == (True, False, False)
    assert "check_generation" in tools["text_to_speech"].description  # long scripts

    home = str(Path.home())
    for tool in tools.values():
        dumped = tool.model_dump_json()
        assert home not in dumped  # no username in prompts
    assert "~/" in tools["manage_files"].description
    assert "trash" in tools["manage_files"].description
    assert "Enterprise" in tools["text_to_speech"].model_dump_json()
    # After generating, the model offers playback instead of playing or staying silent.
    assert "ask" in tools["text_to_speech"].description and "play" in tools["text_to_speech"].description
    assert "unrelated" in tools["text_to_speech"].description  # new project for new work
    assert "several versions" in tools["text_to_speech"].description  # one take per request
    assert set(tools["read_files"].input_schema["properties"]["action"]["enum"]) == {"list", "read", "play"}
    assert set(tools["manage_files"].input_schema["properties"]["action"]["enum"]) == {
        "write", "mkdir", "move", "delete", "subtitles"
    }


def test_file_tools_turn_storage_errors_into_tool_errors(output_root):
    outside = str(output_root.parent / "outside.txt")  # absolute on every OS, unlike /etc/hosts
    with pytest.raises(ToolError, match="Permission denied"):
        server.read_files("read", outside)
    with pytest.raises(ToolError, match="Permission denied"):
        server.manage_files("delete", outside)
    with pytest.raises(ToolError, match="not a manifest.json"):
        server.manage_files("subtitles", f"{output_root}/x.txt")
    assert "(empty)" in server.read_files("list")


async def test_text_to_speech_errors_are_tool_errors(output_root, monkeypatch, service):
    monkeypatch.setattr(server, "murf", service)
    with pytest.raises(ToolError, match="speaker_index 3 is not defined"):
        await server.text_to_speech(
            speakers=[server.Speaker(voice_id="en-US-ken")],
            content=[server.Turn(text="Hi", speaker_index=3)],
        )


async def test_missing_api_key_is_a_tool_error(monkeypatch):
    monkeypatch.setattr(server, "murf", MurfService())
    with pytest.raises(ToolError, match="MURF_API_KEY is not set"):
        await server.recommend_or_search_voices(speakers=[server.VoiceQuery(query="female")])


def test_default_concurrency_matches_murf_gen3_plan_limit(monkeypatch):
    # Murf's Free and Pay-as-you-go plans allow 5 concurrent Gen3 (Synthesize) requests.
    monkeypatch.delenv("MURF_MAX_CONCURRENCY", raising=False)
    assert config.int_env("MURF_MAX_CONCURRENCY", 5, 1, 50) == 5
    assert config.MAX_CONCURRENT_REQUESTS == 5
    assert MurfService("k").limit.limit == 5
    monkeypatch.setenv("MURF_MAX_CONCURRENCY", "20")  # Enterprise accounts can raise it
    assert config.int_env("MURF_MAX_CONCURRENCY", 5, 1, 50) == 20


def test_defaults_keep_requests_and_tool_calls_short(monkeypatch):
    # Murf's gateway answers 504 after ~28s; long Gen3 requests often take that long.
    assert config.MAX_CHARS_PER_CHUNK == 400
    # Clients give up on tool calls (often after 60s; 140s for calls relayed from another device).
    assert config.TOOL_WAIT_SECONDS == 45
