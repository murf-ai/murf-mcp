"""
Regression tests for the OS command injection in murf-mcp <= 0.1.14, where play ran
os.system(f"open '{file_path}'") and file names came straight from the spoken text.
Playing must never pass a file name through a shell or open anything but audio, and
names built from text must never hold shell or path characters.
"""

import os
import subprocess

import pytest

from murf_mcp import storage, utils
from murf_mcp.utils import AudioPlayerError, FileMissingError, MurfError, open_audio

HOSTILE_NAMES = [
    "it's.mp3",
    "'$(touch pwned)'.mp3",
    "a';touch pwned;'.wav",
    "`touch pwned`.mp3",
    "x; touch pwned.ogg",
    "-a Calculator.flac",
]
SHELL_AND_PATH_CHARACTERS = "'\"$`;&|()<>/\\ .*?!{}[]~"


@pytest.fixture
def player_calls(monkeypatch):
    """Record player commands instead of opening anything; fail on any shell use."""
    calls = []

    def fake_run(args, **kwargs):
        assert isinstance(args, list) and not kwargs.get("shell")
        calls.append(args)
        return subprocess.CompletedProcess(args, 0)

    def no_shell(*args, **kwargs):
        raise AssertionError("a shell must never be used to play audio")

    monkeypatch.setattr(utils.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(utils.subprocess, "run", fake_run)
    monkeypatch.setattr(utils.os, "system", no_shell)
    return calls


@pytest.mark.parametrize("name", HOSTILE_NAMES)
def test_file_name_reaches_the_player_as_one_argument(tmp_path, monkeypatch, player_calls, name):
    monkeypatch.chdir(tmp_path)
    audio = tmp_path / name
    audio.write_bytes(b"ID3")
    open_audio(name)  # a relative path is still passed as an absolute one
    assert player_calls == [["open", str(audio)]]
    assert not (tmp_path / "pwned").exists()


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX stand-in player")
def test_a_real_player_command_does_not_run_the_name(tmp_path, monkeypatch):
    # End to end with a stand-in xdg-open: a shell would run "touch pwned".
    monkeypatch.setattr(utils.platform, "system", lambda: "Linux")
    player = tmp_path / "bin" / "xdg-open"
    player.parent.mkdir()
    player.write_text("#!/bin/sh\nexit 0\n")
    player.chmod(0o755)
    monkeypatch.setenv("PATH", f"{player.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.chdir(tmp_path)
    audio = tmp_path / "'$(touch pwned)'.mp3"
    audio.write_bytes(b"ID3")
    open_audio(str(audio))
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("name", ["run.bat", "x.command", "x.sh", "x.exe", "notes.txt", "noext"])
def test_only_audio_files_are_opened(tmp_path, player_calls, name):
    path = tmp_path / name
    path.write_text("echo hi")
    with pytest.raises(MurfError, match="Only audio files"):
        open_audio(str(path))
    assert player_calls == []


def test_missing_file_or_player(tmp_path, monkeypatch, player_calls):
    with pytest.raises(FileMissingError):
        open_audio(str(tmp_path / "nope.mp3"))
    with pytest.raises(FileMissingError):
        open_audio("")

    def no_player(args, **kwargs):
        raise FileNotFoundError(args[0])

    monkeypatch.setattr(utils.subprocess, "run", no_player)
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"ID3")
    with pytest.raises(AudioPlayerError, match="not found"):
        open_audio(str(audio))


@pytest.mark.parametrize(
    "text",
    [
        "'$(touch pwned)' hello",
        "a';touch pwned;'b",
        "`touch pwned` now",
        "../../etc/passwd",
        "/tmp/evil name",
        "-rf / --no-preserve-root",
        "x & y | z > out",
        "'''",
    ],
)
def test_names_built_from_text_are_safe(text):
    name = storage.slugify(text)
    assert name and not name.startswith("-")
    assert not any(ch in name for ch in SHELL_AND_PATH_CHARACTERS), name


def test_generated_audio_from_hostile_text_has_a_safe_name(output_root, tmp_path):
    staged = tmp_path / "staging" / f"{storage.slugify(HOSTILE_NAMES[1])}.mp3"
    staged.parent.mkdir()
    staged.write_bytes(b"ID3")
    project, folder = storage.commit_generation(None, "'$(touch pwned)' hello", [staged])
    for path in (project, folder, folder / staged.name):
        assert not any(ch in path.name for ch in "'\"$`;&|()<> "), path.name
    assert project.parent == output_root


def test_slugify_keeps_readable_words():
    assert storage.slugify("Hello world, welcome!") == "hello-world-welcome"
    assert storage.slugify("नमस्ते दुनिया") == "नमस्ते-दुनिया"  # vowel signs kept
    assert storage.slugify("'''") == "untitled"
