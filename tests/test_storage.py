import os
import re
from pathlib import Path

import pytest

from murf_mcp import output_root, storage
from murf_mcp.storage import StorageError, manage_action, read_action


@pytest.fixture
def root(output_root) -> Path:
    output_root.mkdir(parents=True)
    return output_root


def _trash_items(root: Path):
    trash = root / "trash"
    return sorted(trash.iterdir()) if trash.exists() else []


# ----------------------------------------------------------------------------- path guard


def test_outside_relative_and_missing_paths_are_refused(root):
    # Path(...).resolve() adds the drive on Windows, so these are absolute everywhere.
    outside = [Path("/etc/passwd").resolve(), Path("/tmp").resolve(), Path(root.anchor)]
    for path in [*map(str, outside), "~/.ssh/id_rsa"]:
        with pytest.raises(StorageError, match="Permission denied"):
            storage.resolve(path)
    for path in ["my-project", "./x", "", "   ", None]:
        with pytest.raises(StorageError):
            storage.resolve(path)


def test_dotdot_escape_is_refused(root):
    with pytest.raises(StorageError, match="Permission denied"):
        storage.resolve(f"{root}/project/../../outside")


def test_dotdot_inside_root_is_fine(root):
    assert storage.resolve(f"{root}/a/../b") == root / "b"


def test_symlink_escape_is_refused(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    try:
        (root / "link").symlink_to(outside)
    except OSError:
        pytest.skip("creating symlinks needs extra rights on Windows")
    with pytest.raises(StorageError, match="Permission denied"):
        storage.resolve(f"{root}/link/secret.txt")
    with pytest.raises(StorageError):
        read_action("read", f"{root}/link/secret.txt")


def test_list_skips_symlinks(root, tmp_path):
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    (outside / "deep" / "secret.txt").write_text("secret")
    (root / "project").mkdir()
    (root / "project" / "notes.txt").write_text("hi")
    try:
        (root / "project" / "link").symlink_to(outside)
        (root / "file-link.txt").symlink_to(outside / "deep" / "secret.txt")
    except OSError:
        pytest.skip("creating symlinks needs extra rights on Windows")
    for recursive in (False, True):
        entries = read_action("list", str(root), recursive=recursive).splitlines()[1:]
        assert not [e for e in entries if "link" in e or "secret" in e], entries
    assert "notes.txt" in read_action("list", str(root), recursive=True)


def test_tilde_paths_work(root, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # what Windows uses for ~
    relative = root.relative_to(tmp_path.resolve())
    assert storage.resolve(f"~/{relative}/p") == root / "p"


def test_display_path_hides_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert storage.display_path(tmp_path / "Desktop" / "x") == "~/Desktop/x"
    assert storage.display_path(Path("/opt/x")) == str(Path("/opt/x"))


def test_root_is_remembered_once_created(root):
    assert not storage.SETTINGS_FILE.exists()
    storage.ensure_root()
    assert output_root.find_output_root(storage.SETTINGS_FILE) == root


def test_portable_names(root):
    for name in ["CON.txt", "nul.txt", "Com1.md", "a:b.txt", "q?.txt", "dir./a.txt", "x/bad|dir/a.txt"]:
        with pytest.raises(StorageError, match="not a valid file or folder name"):
            manage_action("write", f"{root}/{name}", content="x")
    with pytest.raises(StorageError, match="not a valid"):
        manage_action("mkdir", f"{root}/aux")
    with pytest.raises(StorageError, match="not a valid"):
        storage.validate_project(f"{root}/lpt1")
    assert "created" in manage_action("mkdir", f"{root}/console-notes")  # only exact names
    assert storage.slugify("Con") == "con-audio"


@pytest.mark.skipif(
    not Path(__file__).with_name(Path(__file__).name.upper()).exists(), reason="case-sensitive file system"
)
def test_case_only_rename(root):
    (root / "a.txt").write_text("keep")
    manage_action("move", f"{root}/a.txt", destination=f"{root}/A.txt", overwrite=True)
    assert [p.name for p in root.iterdir()] == ["A.txt"]
    assert (root / "A.txt").read_text() == "keep" and _trash_items(root) == []


@pytest.mark.skipif(
    not Path(__file__).with_name(Path(__file__).name.upper()).exists(), reason="case-sensitive file system"
)
def test_case_only_folder_rename_keeps_contents(root):
    (root / "proj").mkdir()
    (root / "proj" / "a.mp3").write_bytes(b"x")
    manage_action("move", f"{root}/proj", destination=f"{root}/Proj")
    assert [p.name for p in root.iterdir()] == ["Proj"]
    assert (root / "Proj" / "a.mp3").read_bytes() == b"x"


@pytest.mark.skipif(
    not Path(__file__).with_name(Path(__file__).name.upper()).exists(), reason="case-sensitive file system"
)
def test_case_variant_folder_into_itself_is_refused(root):
    (root / "proj").mkdir()
    (root / "proj" / "a.mp3").write_bytes(b"x")
    with pytest.raises(StorageError, match="into itself"):
        manage_action("move", f"{root}/proj", destination=f"{root}/PROJ/sub")
    assert (root / "proj" / "a.mp3").read_bytes() == b"x"


@pytest.mark.skipif(
    not Path(__file__).with_name(Path(__file__).name.upper()).exists(), reason="case-sensitive file system"
)
def test_trash_cannot_be_moved_with_other_casing(root):
    (root / "trash").mkdir()
    (root / "p").mkdir()
    with pytest.raises(StorageError, match="trash"):
        manage_action("move", f"{root}/TRASH", destination=f"{root}/p/x")


# ----------------------------------------------------------------------------- read tools


def test_list_and_read(root):
    (root / "p").mkdir()
    (root / "p" / "notes.txt").write_text("hello")
    (root / "p" / "a.mp3").write_bytes(b"x" * 2048)
    listing = read_action("list", f"{root}/p")
    assert "notes.txt" in listing and "a.mp3" in listing
    assert read_action("read", f"{root}/p/notes.txt") == "hello"
    assert "use action 'play'" in read_action("read", f"{root}/p/a.mp3")
    assert "p/" in read_action("list")


def test_list_missing_root_does_not_create_it(output_root):
    assert "(empty)" in read_action("list")
    assert not output_root.exists()


def test_read_refuses_binary_and_large_files(root, monkeypatch):
    (root / "x.bin").write_bytes(b"\0")
    with pytest.raises(StorageError, match="Only text files"):
        read_action("read", f"{root}/x.bin")
    monkeypatch.setattr(storage, "MAX_READ_BYTES", 3)
    (root / "big.txt").write_text("abcdef")
    with pytest.raises(StorageError, match="larger than"):
        read_action("read", f"{root}/big.txt")


def test_read_action_rejects_write_actions(root):
    with pytest.raises(StorageError, match="Unknown action"):
        read_action("delete", f"{root}/x")


def test_play_requires_audio_file(root):
    (root / "x.txt").write_text("x")
    with pytest.raises(StorageError, match="not an audio file"):
        read_action("play", f"{root}/x.txt")


# ----------------------------------------------------------------------------- write/mkdir


def test_write_extension_allowlist(root):
    for name in ["evil.sh", "x.mp3", "x.py", "noext"]:
        with pytest.raises(StorageError, match="Only text files"):
            manage_action("write", f"{root}/{name}", content="x")
        assert not (root / name).exists()


def test_write_and_overwrite_keeps_old_version_in_trash(root):
    target = f"{root}/p/script.md"
    manage_action("write", target, content="v1")
    with pytest.raises(StorageError, match="already exists"):
        manage_action("write", target, content="v2")
    result = manage_action("write", target, content="v2", overwrite=True)
    assert (root / "p" / "script.md").read_text() == "v2"
    [old] = _trash_items(root)
    assert old.read_text() == "v1" and "trash" in result


def test_required_arguments_and_missing_paths(root):
    with pytest.raises(StorageError, match="content"):
        manage_action("write", f"{root}/a.txt")
    with pytest.raises(StorageError):
        manage_action("mkdir", None)
    with pytest.raises(StorageError, match="destination"):
        manage_action("move", f"{root}/a.txt")
    with pytest.raises(StorageError, match="does not exist"):
        manage_action("delete", f"{root}/nope")


def test_mkdir(root):
    assert "created" in manage_action("mkdir", f"{root}/a/b")
    assert "already exists" in manage_action("mkdir", f"{root}/a/b")


# ----------------------------------------------------------------------------- move


def test_move_rename_and_into_folder(root):
    (root / "a.txt").write_text("a")
    (root / "folder").mkdir()
    manage_action("move", f"{root}/a.txt", destination=f"{root}/b.txt")
    assert (root / "b.txt").exists() and not (root / "a.txt").exists()
    manage_action("move", f"{root}/b.txt", destination=f"{root}/folder")
    assert (root / "folder" / "b.txt").exists()


def test_move_overwrite_sends_replaced_item_to_trash(root):
    (root / "a.txt").write_text("new")
    (root / "b.txt").write_text("old")
    with pytest.raises(StorageError, match="already exists"):
        manage_action("move", f"{root}/a.txt", destination=f"{root}/b.txt")
    manage_action("move", f"{root}/a.txt", destination=f"{root}/b.txt", overwrite=True)
    assert (root / "b.txt").read_text() == "new"
    [old] = _trash_items(root)
    assert old.read_text() == "old"


def test_move_folder_into_itself_is_refused(root):
    (root / "a" / "b").mkdir(parents=True)
    with pytest.raises(StorageError, match="into itself"):
        manage_action("move", f"{root}/a", destination=f"{root}/a/b/c")


def test_move_outside_root_is_refused(root, tmp_path):
    (root / "a.txt").write_text("a")
    with pytest.raises(StorageError, match="Permission denied"):
        manage_action("move", f"{root}/a.txt", destination=str(tmp_path / "stolen.txt"))
    assert (root / "a.txt").exists()


@pytest.mark.parametrize("action", ["move", "delete"])
def test_root_and_trash_cannot_be_moved_or_deleted(root, action):
    (root / "trash").mkdir()
    for path in (str(root), f"{root}/trash"):
        with pytest.raises(StorageError, match="cannot be"):
            manage_action(action, path, destination=f"{root}/x", recursive=True)
    assert (root / "trash").is_dir()


# ----------------------------------------------------------------------------- delete


def test_delete_moves_to_trash_with_timestamp(root):
    (root / "p").mkdir()
    (root / "p" / "a.txt").write_text("a")
    result = manage_action("delete", f"{root}/p/a.txt")
    [item] = _trash_items(root)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}-a\.txt", item.name)
    assert item.read_text() == "a" and "recover" in result
    assert not (root / "p" / "a.txt").exists()


def test_delete_same_name_twice_keeps_both(root):
    for content in ("one", "two"):
        (root / "a.txt").write_text(content)
        manage_action("delete", f"{root}/a.txt")
    assert sorted(p.read_text() for p in _trash_items(root)) == ["one", "two"]


def test_delete_non_empty_folder_needs_recursive(root):
    (root / "p").mkdir()
    (root / "p" / "a.txt").write_text("a")
    with pytest.raises(StorageError, match="recursive=true"):
        manage_action("delete", f"{root}/p")
    manage_action("delete", f"{root}/p", recursive=True)
    [item] = _trash_items(root)
    assert (item / "a.txt").read_text() == "a"


def test_delete_empty_folder(root):
    (root / "empty").mkdir()
    manage_action("delete", f"{root}/empty")
    assert not (root / "empty").exists()


def test_items_in_trash_cannot_be_deleted(root):
    (root / "a.txt").write_text("a")
    manage_action("delete", f"{root}/a.txt")
    [item] = _trash_items(root)
    with pytest.raises(StorageError, match="empty the trash folder"):
        manage_action("delete", str(item))
    assert item.exists()


# ----------------------------------------------------------------------------- projects


def test_validate_project(root):
    assert storage.validate_project(None) is None
    assert storage.validate_project(f"{root}/p") == root / "p"
    assert not (root / "p").exists()  # validation never creates anything
    with pytest.raises(StorageError):
        storage.validate_project(str(root))
    with pytest.raises(StorageError, match="trash"):
        storage.validate_project(f"{root}/trash/p")
    (root / "file.txt").write_text("x")
    with pytest.raises(StorageError, match="is a file"):
        storage.validate_project(f"{root}/file.txt")
    with pytest.raises(StorageError, match="Permission denied"):
        storage.validate_project(str(Path("/tmp/p").resolve()))


def _staged(tmp_path: Path, *names: str):
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    files = []
    for name in names:
        (staging / name).write_text(name)
        files.append(staging / name)
    return files


def test_commit_creates_named_project_and_numbered_folders(output_root, tmp_path):
    project, first = storage.commit_generation(None, "Hello there, world! Welcome", _staged(tmp_path, "a.mp3"))
    assert project.parent == output_root
    assert re.fullmatch(r"hello-there-world-welcome-\d+-[a-z]{3}-\d{4}", project.name)
    assert re.fullmatch(r"00-\d+-[a-z]{3}-\d{4}-\d+-\d{2}[ap]m", first.name)
    assert (first / "a.mp3").read_text() == "a.mp3"

    _, second = storage.commit_generation(project, "", _staged(tmp_path, "b.mp3"))
    assert second.name.startswith("01-")

    # A second new project with the same name gets a suffix.
    other, _ = storage.commit_generation(None, "Hello there, world! Welcome", _staged(tmp_path, "c.mp3"))
    assert other.name == project.name + "-2"


def test_commit_numbering_continues_after_highest(output_root, tmp_path):
    project = output_root / "p"
    (project / "07-old").mkdir(parents=True)
    (project / "notes").mkdir()
    _, folder = storage.commit_generation(project, "", _staged(tmp_path, "a.wav"))
    assert folder.name.startswith("08-")


def test_commit_failure_removes_what_it_created(output_root, tmp_path):
    missing = tmp_path / "staging" / "missing.mp3"
    files = _staged(tmp_path, "a.mp3") + [missing]
    with pytest.raises(OSError):
        storage.commit_generation(output_root / "new-project", "x", files)
    assert not (output_root / "new-project").exists()


def test_commit_failure_keeps_existing_project(output_root, tmp_path):
    project = output_root / "p"
    (project / "00-old").mkdir(parents=True)
    with pytest.raises(OSError):
        storage.commit_generation(project, "x", [tmp_path / "missing.mp3"])
    assert sorted(os.listdir(project)) == ["00-old"]


def test_slugify_keeps_non_latin_letters():
    assert storage.slugify("नमस्ते दुनिया, hello!") == "नमस्ते-दुनिया-hello"
    assert storage.slugify("!!!") == "untitled"


def test_new_project_taken_meanwhile_is_not_shared(output_root, tmp_path, monkeypatch):
    # Another generation creates the same project folder between the name check and mkdir.
    real_unique = storage._unique
    calls = []

    def racing_unique(path):
        candidate = real_unique(path)
        if not calls:
            candidate.mkdir(parents=True)  # the other generation wins the name
        calls.append(candidate)
        return candidate

    monkeypatch.setattr(storage, "_unique", racing_unique)
    project, _ = storage.commit_generation(None, "Same words", _staged(tmp_path, "a.mp3"))
    assert project != calls[0] and project.name == calls[0].name + "-2"
    assert list(calls[0].iterdir()) == []  # the other generation's folder is untouched


@pytest.mark.parametrize("target", ["run.bat", "x.command", "x.sh", "x.mp3", "noext"])
def test_move_cannot_turn_text_into_another_file_type(root, target):
    (root / "a.txt").write_text("echo hi")
    with pytest.raises(StorageError, match="would change its file type"):
        manage_action("move", f"{root}/a.txt", destination=f"{root}/{target}")
    assert (root / "a.txt").exists() and not (root / target).exists()


def test_move_keeps_audio_as_audio_but_allows_text_to_text(root):
    (root / "a.mp3").write_bytes(b"ID3")
    for target in ("a.txt", "a.wav", "a.bat"):
        with pytest.raises(StorageError, match=r"Keep the same extension \(\.mp3\)"):
            manage_action("move", f"{root}/a.mp3", destination=f"{root}/{target}")
    manage_action("move", f"{root}/a.mp3", destination=f"{root}/renamed.MP3")  # case only
    (root / "notes.txt").write_text("n")
    manage_action("move", f"{root}/notes.txt", destination=f"{root}/notes.md")
    assert (root / "renamed.MP3").exists() and (root / "notes.md").exists()


def test_folders_can_still_be_renamed(root):
    (root / "take.1").mkdir()
    manage_action("move", f"{root}/take.1", destination=f"{root}/final")
    assert (root / "final").is_dir()
