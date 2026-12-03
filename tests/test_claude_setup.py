import json

import pytest

from murf_mcp import claude_setup
from murf_mcp.claude_setup import InstallationError, update_config_file


@pytest.fixture(autouse=True)
def no_prompts(monkeypatch):
    monkeypatch.setattr(claude_setup.getpass, "getpass", lambda prompt="": "  test-key  ")
    monkeypatch.setattr(claude_setup, "get_uvx_path", lambda: "uvx")


def test_adds_murf_and_keeps_other_servers(tmp_path):
    config = tmp_path / "claude_desktop_config.json"
    config.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
    update_config_file(config)
    saved = json.loads(config.read_text())
    assert saved["mcpServers"]["other"] == {"command": "x"}
    assert saved["theme"] == "dark"
    assert saved["mcpServers"]["Murf"]["env"] == {"MURF_API_KEY": "test-key"}
    assert [p.name for p in tmp_path.iterdir()] == [config.name]  # no temp file left


def test_creates_missing_config(tmp_path):
    config = tmp_path / "Claude" / "claude_desktop_config.json"
    update_config_file(config)
    assert "Murf" in json.loads(config.read_text())["mcpServers"]


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '{"mcpServers": []}'])
def test_unreadable_config_is_left_untouched(tmp_path, content):
    config = tmp_path / "claude_desktop_config.json"
    config.write_text(content)
    with pytest.raises(InstallationError, match="unchanged"):
        update_config_file(config)
    assert config.read_text() == content


def test_failed_write_restores_original(tmp_path, monkeypatch):
    config = tmp_path / "claude_desktop_config.json"
    original = b'{\n  "mcpServers": {"other": {"command": "x"}}\n}'
    config.write_bytes(original)

    def broken_replace(src, dst):
        config.write_text("half-written")  # simulate damage before the failure
        raise OSError("disk full")

    monkeypatch.setattr(claude_setup.os, "replace", broken_replace)
    with pytest.raises(OSError):
        update_config_file(config)
    assert config.read_bytes() == original
    assert [p.name for p in tmp_path.iterdir()] == [config.name]


def test_failed_write_of_new_config_removes_it(tmp_path, monkeypatch):
    config = tmp_path / "claude_desktop_config.json"

    def broken_replace(src, dst):
        config.write_text("partial")
        raise OSError("disk full")

    monkeypatch.setattr(claude_setup.os, "replace", broken_replace)
    with pytest.raises(OSError):
        update_config_file(config)
    assert not config.exists()


def test_empty_key_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_setup.getpass, "getpass", lambda prompt="": " ")
    config = tmp_path / "claude_desktop_config.json"
    config.write_text("{}")
    with pytest.raises(InstallationError, match="API key"):
        update_config_file(config)
    assert config.read_text() == "{}"


def test_windows_finds_msix_and_classic_configs(tmp_path, monkeypatch):
    local, roaming = tmp_path / "Local", tmp_path / "Roaming"
    (local / "Packages" / "Claude_pzs8sxrjxfjjc").mkdir(parents=True)
    (local / "Packages" / "SomeOtherApp_123").mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setattr(claude_setup.platform, "system", lambda: "Windows")
    assert claude_setup.claude_config_paths() == [
        local / "Packages" / "Claude_pzs8sxrjxfjjc" / "LocalCache" / "Roaming" / "Claude"
        / "claude_desktop_config.json",
        roaming / "Claude" / "claude_desktop_config.json",
    ]


def test_windows_without_msix_uses_appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setattr(claude_setup.platform, "system", lambda: "Windows")
    assert claude_setup.claude_config_paths() == [
        tmp_path / "Roaming" / "Claude" / "claude_desktop_config.json"
    ]


def test_linux_is_refused(monkeypatch):
    monkeypatch.setattr(claude_setup.platform, "system", lambda: "Linux")
    with pytest.raises(InstallationError, match="macOS and Windows"):
        claude_setup.claude_config_paths()


def test_update_config_files_writes_all_with_one_prompt(tmp_path, monkeypatch):
    prompts = []
    monkeypatch.setattr(claude_setup.getpass, "getpass", lambda prompt="": prompts.append(1) or "k")
    first, second = tmp_path / "a" / "config.json", tmp_path / "b" / "config.json"
    second.parent.mkdir()
    second.write_text(json.dumps({"mcpServers": {"other": {}}}))
    claude_setup.update_config_files([first, second])
    assert len(prompts) == 1
    for path in (first, second):
        assert json.loads(path.read_text())["mcpServers"]["Murf"]["env"] == {"MURF_API_KEY": "k"}
    assert "other" in json.loads(second.read_text())["mcpServers"]


def test_update_config_files_checks_every_file_first(tmp_path):
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text("{}")
    bad.write_text("{oops")
    with pytest.raises(InstallationError, match="not valid JSON"):
        claude_setup.update_config_files([good, bad])
    assert good.read_text() == "{}" and bad.read_text() == "{oops"
