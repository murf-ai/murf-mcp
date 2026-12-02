from pathlib import Path

import pytest

from murf_mcp import output_root
from murf_mcp.output_root import ROOT_FOLDER_NAME, find_output_root, remember_output_root


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    home = (tmp_path / "home").resolve()
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(output_root.platformdirs, "user_desktop_dir", lambda: str(home / "Desktop"))
    return home


@pytest.fixture
def settings(tmp_path) -> Path:
    return tmp_path / "config" / "settings.json"


def test_new_root_goes_on_the_os_desktop(home, settings, monkeypatch):
    assert find_output_root(settings) == home / ROOT_FOLDER_NAME  # no Desktop yet
    desktop = home / "OneDrive" / "Desktop"
    desktop.mkdir(parents=True)
    monkeypatch.setattr(output_root.platformdirs, "user_desktop_dir", lambda: str(desktop))
    assert find_output_root(settings) == desktop / ROOT_FOLDER_NAME


def test_existing_folder_is_reused(home, settings):
    (home / "Desktop").mkdir()
    (home / ROOT_FOLDER_NAME).mkdir()  # e.g. created before a Desktop existed
    assert find_output_root(settings) == home / ROOT_FOLDER_NAME


def test_saved_root_always_wins_and_stays_the_same(home, settings, tmp_path):
    remember_output_root(home / ROOT_FOLDER_NAME, settings)
    (home / "Desktop").mkdir()  # a Desktop appearing later must not create a second root
    for _ in range(3):
        assert find_output_root(settings) == home / ROOT_FOLDER_NAME


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"output_root": 5}', '{"output_root": "relative/x"}'])
def test_bad_settings_are_ignored(home, settings, content):
    settings.parent.mkdir(parents=True)
    settings.write_text(content)
    assert find_output_root(settings) == home / ROOT_FOLDER_NAME


def test_never_raises(home, settings, monkeypatch):
    def broken():
        raise RuntimeError("no desktop")

    monkeypatch.setattr(output_root.platformdirs, "user_desktop_dir", broken)
    assert find_output_root(settings) == home / ROOT_FOLDER_NAME
    blocked = settings.parent
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_text("a file where the config folder should be")
    remember_output_root(home / ROOT_FOLDER_NAME, settings)  # ignored, no exception
