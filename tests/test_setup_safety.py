import json
import os
import stat
import sys

import pytest

from murf_mcp import claude_setup
from murf_mcp.setup_docs_mcp import merge_json, merge_toml
from murf_mcp.setup_docs_mcp.constants import DOCS_MCP_URL, SERVER_NAME
from murf_mcp.setup_docs_mcp.fileio import find_executable
from murf_mcp.setup_docs_mcp.harnesses import claude_code


def test_executables_in_the_current_folder_are_ignored(tmp_path, monkeypatch):
    planted = tmp_path / ("claude.cmd" if os.name == "nt" else "claude")
    planted.write_text("echo pwned")
    planted.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(tmp_path), ""]))
    assert find_executable("claude") is None


def test_toml_merge_refuses_to_write_a_duplicate_key(tmp_path):
    config = tmp_path / "config.toml"
    original = f'[mcp_servers]\n{SERVER_NAME} = {{ url = "https://old.example" }}\n'
    config.write_text(original)
    with pytest.raises(ValueError, match="left unchanged"):
        merge_toml.upsert_server(config)
    assert config.read_text() == original


def test_toml_merge_replaces_our_table(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(f'[mcp_servers.{SERVER_NAME}]\nurl = "https://old.example"\n\n[other]\nx = 1\n')
    assert merge_toml.upsert_server(config) == "updated"
    text = config.read_text()
    assert DOCS_MCP_URL in text and "old.example" not in text and "[other]" in text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_json_merge_is_atomic_and_keeps_permissions(tmp_path):
    config = tmp_path / "mcp.json"
    config.write_text("﻿" + json.dumps({"mcpServers": {"a": {}}}))
    config.chmod(0o640)
    merge_json.upsert_server(config, {"url": DOCS_MCP_URL})
    assert stat.S_IMODE(config.stat().st_mode) == 0o640
    assert set(json.loads(config.read_text())["mcpServers"]) == {"a", SERVER_NAME}
    assert [p.name for p in tmp_path.iterdir()] == ["mcp.json"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_desktop_config_with_api_key_is_owner_only(tmp_path):
    config = tmp_path / "claude_desktop_config.json"
    config.write_text("{}")
    config.chmod(0o644)
    claude_setup.update_config_file(config, api_key="k")
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_desktop_config_symlink_is_kept(tmp_path):
    real = tmp_path / "dotfiles.json"
    real.write_text("{}")
    link = tmp_path / "claude_desktop_config.json"
    link.symlink_to(real)
    claude_setup.update_config_file(link, api_key="k")
    assert link.is_symlink() and "Murf" in json.loads(real.read_text())["mcpServers"]


def test_claude_code_file_is_left_alone_when_the_cli_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_code, "detect", lambda: claude_code.DetectInfo("claude", (), True, ""))
    monkeypatch.setattr(claude_code, "run_cli", lambda argv, **_: (0, ""))
    monkeypatch.setattr(claude_code, "_via_file", lambda **_: pytest.fail("file was rewritten"))
    assert claude_code.install().ok


def test_claude_code_falls_back_to_the_file_when_the_cli_fails(tmp_path, monkeypatch):
    target = tmp_path / ".claude.json"
    target.write_text("{}")
    monkeypatch.setattr(claude_code, "detect", lambda: claude_code.DetectInfo("claude", (), True, ""))
    monkeypatch.setattr(claude_code, "run_cli", lambda argv, **_: (1, "already exists"))
    monkeypatch.setattr(claude_code, "claude_code_json_candidates", lambda: [target])
    assert claude_code.install().ok
    assert SERVER_NAME in json.loads(target.read_text())["mcpServers"]
