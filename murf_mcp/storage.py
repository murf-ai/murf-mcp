"""
The server's output folder: the only place it may read, write, move or delete files.

Every path from the model must be a full path (absolute or starting with ~) that resolves,
after following symlinks, inside OUTPUT_ROOT. Anything else is rejected before any
filesystem call is made. Nothing is ever deleted for good: deleted and replaced files go
to OUTPUT_ROOT/trash, which the user empties by hand.

Layout:
    ~/Desktop/murf-mcp-outputs/       OUTPUT_ROOT, chosen once and remembered (output_root.py)
      <project>/                      one per chat, or reused when the user asks
        00-3-dec-2026-8-23pm/         one per text_to_speech call
          <name>.mp3
          <name>.srt / <name>.vtt     when subtitles were requested
          manifest.json
      trash/
        2026-12-03_20-23-05-<name>    deleted or replaced items
"""

import os
import re
import shutil
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from murf_mcp.output_root import find_output_root, remember_output_root, settings_file
from murf_mcp.utils import AUDIO_EXTENSIONS, MurfError, open_audio

TRASH_FOLDER_NAME = "trash"
TEXT_EXTENSIONS = frozenset({".json", ".txt", ".md", ".srt", ".vtt", ".csv"})
MAX_READ_BYTES = 256 * 1024
MAX_LIST_ENTRIES = 300


class StorageError(Exception):
    """A file operation was refused or failed. The message is meant for the model."""


# Names Windows refuses for files and folders, whatever the extension (CON, CON.txt...).
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"{port}{n}" for port in ("COM", "LPT") for n in range(1, 10)}
)
_INVALID_NAME_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')

# Not configurable by the model: chosen once per machine and remembered, so the server
# always uses one folder. Tests replace these attributes; code below reads them at call time.
SETTINGS_FILE = settings_file()
OUTPUT_ROOT = find_output_root(SETTINGS_FILE)


def display_path(path: Path) -> str:
    """The path with the home folder shown as ~ (keeps the username out of prompts)."""
    for home in (Path.home(), Path.home().resolve()):
        try:
            # Forward slashes on every OS; Windows accepts them and expands ~ too.
            return (Path("~") / path.relative_to(home)).as_posix()
        except ValueError:
            continue
    return str(path)


def trash_dir() -> Path:
    return OUTPUT_ROOT / TRASH_FOLDER_NAME


def ensure_root() -> Path:
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    remember_output_root(OUTPUT_ROOT, SETTINGS_FILE)
    return OUTPUT_ROOT


def _same_path(a: Path, b: Path) -> bool:
    """
    True when a and b are the same entry. Path equality is case-sensitive on macOS, but
    the disk usually is not (Proj and proj are one folder), so existing entries are
    compared by identity too. A couple of stat calls; no noticeable cost.
    """
    return a == b or _same_file(a, b)


def _is_inside(path: Path, folder: Path) -> bool:
    """True when path is strictly inside folder, whatever casing either was typed in."""
    return any(_same_path(parent, folder) for parent in path.parents)


def _in_trash(path: Path) -> bool:
    return _is_inside(path, trash_dir())


def resolve(path: Optional[str]) -> Path:
    """Validate a model-supplied path and return it resolved. Raises StorageError."""
    example = f"{display_path(OUTPUT_ROOT)}/my-project"
    if not path or not path.strip():
        raise StorageError(f"A path is required, e.g. {example}.")
    candidate = Path(path.strip()).expanduser()
    if not candidate.is_absolute():
        raise StorageError(
            f"'{path}' is not a full path. Use a full path inside "
            f"{display_path(OUTPUT_ROOT)}, e.g. {example}."
        )
    if os.name == "nt":
        # Check names before resolving: Windows reads "a:b.txt" as a data stream, and
        # resolve() can turn it into a path outside the root with a misleading error.
        for part in candidate.parts[1:]:
            if part not in (".", ".."):  # navigation, not names; resolve() handles them
                _check_name(part)
    resolved = candidate.resolve()
    if resolved != OUTPUT_ROOT and OUTPUT_ROOT not in resolved.parents:
        raise StorageError(
            f"Permission denied: {path} is outside the Murf output folder. This server "
            f"can only access files inside {display_path(OUTPUT_ROOT)}."
        )
    if resolved.name != candidate.name and resolved.name.casefold() == candidate.name.casefold():
        # Windows resolve() returns the on-disk casing of an existing entry; keep the
        # requested casing so a case-only rename (a.txt -> A.txt) is not lost. Same
        # parent, so the path stays inside the root.
        resolved = resolved.with_name(candidate.name)
    return resolved


def _check_removable(path: Path, action: str) -> None:
    """Refuse moving/deleting the output folder or the trash folder itself."""
    if _same_path(path, OUTPUT_ROOT):
        raise StorageError(f"The Murf output folder itself cannot be {action}.")
    if _same_path(path, trash_dir()):
        raise StorageError(
            f"The trash folder cannot be {action}. The user can empty it manually."
        )


def slugify(text: str, max_words: int = 5, max_length: int = 40) -> str:
    """Readable, file-system safe name from text (keeps non-Latin letters)."""
    cleaned = "".join(
        ch if unicodedata.category(ch)[0] in "LMN" else " " for ch in text.lower()
    )
    slug = "-".join(cleaned.split()[:max_words])[:max_length].strip("-")
    if slug.upper() in _WINDOWS_RESERVED:
        slug += "-audio"
    return slug or "untitled"


def check_portable_names(path: Path) -> None:
    """
    Refuse names that would fail on Windows (or on any OS), for paths about to be
    created, so projects stay usable everywhere and errors are clear.
    """
    for part in path.relative_to(OUTPUT_ROOT).parts:
        _check_name(part)


def _check_name(part: str) -> None:
    stem = part.split(".")[0].upper()
    if _INVALID_NAME_CHARS.search(part) or part.endswith((".", " ")) or stem in _WINDOWS_RESERVED:
        raise StorageError(
            f"'{part}' is not a valid file or folder name on every OS. Avoid "
            '<>:"|?*\\, trailing dots or spaces, and names like CON, NUL, COM1.'
        )


def _folder_stamp(now: datetime) -> str:
    hour = now.strftime("%I").lstrip("0") or "12"
    return f"{now.day}-{now.strftime('%b').lower()}-{now.year}-{hour}-{now.strftime('%M%p').lower()}"


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    n = 2
    while (candidate := path.with_name(f"{path.stem}-{n}{path.suffix}")).exists():
        n += 1
    return candidate


# ----------------------------------------------------------------------------- projects


def validate_project(project: Optional[str]) -> Optional[Path]:
    """
    Check a requested project folder without creating anything.
    None means "start a new project" (named when the generation is saved).
    """
    if not project:
        return None
    folder = resolve(project)
    if _same_path(folder, OUTPUT_ROOT):
        raise StorageError(
            "The project must be a folder inside the output folder, not the output "
            f"folder itself, e.g. {display_path(OUTPUT_ROOT)}/my-project."
        )
    if _same_path(folder, trash_dir()) or _in_trash(folder):
        raise StorageError("Projects cannot be inside the trash folder.")
    if folder.exists() and not folder.is_dir():
        raise StorageError(f"Project path {folder} is a file, not a folder.")
    if not folder.exists():
        check_portable_names(folder)
    return folder


def _new_project_dir(first_text: str, now: datetime) -> Path:
    """Create a new project folder; a name taken meanwhile (two generations finishing at
    once with the same first words) gets the next free name instead of being shared."""
    name = f"{slugify(first_text, max_words=4)}-{now.day}-{now.strftime('%b').lower()}-{now.year}"
    while True:
        project = _unique(OUTPUT_ROOT / name)
        try:
            project.mkdir()
            return project
        except FileExistsError:
            continue


def _new_generation_dir(project: Path, now: datetime) -> Path:
    """Create the next numbered folder in a project, e.g. 03-3-dec-2026-8-24pm."""
    numbers = [
        int(match.group(1))
        for child in project.iterdir()
        if child.is_dir() and (match := re.match(r"(\d+)-", child.name))
    ]
    number = max(numbers) + 1 if numbers else 0
    stamp = _folder_stamp(now)
    while True:
        folder = project / f"{number:02d}-{stamp}"
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            number += 1


def commit_generation(
    project: Optional[Path], first_text: str, files: Sequence[Path]
) -> Tuple[Path, Path]:
    """
    Move finished files into a new numbered folder of the project, creating the project
    folder if needed. This is the only step of a generation that writes to the output
    folder; if it fails, whatever it created is removed again.

    Returns (project folder, generation folder).
    """
    now = datetime.now()
    ensure_root()
    if project is None:
        project, created_project = _new_project_dir(first_text, now), True
    else:  # re-check: the folder may have changed while the audio was generated
        project = validate_project(str(project))
        assert project is not None
        created_project = not project.exists()
        project.mkdir(parents=True, exist_ok=True)
    folder: Optional[Path] = None
    try:
        folder = _new_generation_dir(project, now)
        for file in files:
            shutil.move(str(file), str(folder / file.name))
    except BaseException:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
        if created_project:
            try:
                project.rmdir()
            except OSError:
                pass
        raise
    return project, folder


# ----------------------------------------------------------------------------- trash


def move_to_trash(path: Path) -> Path:
    """Move a file or folder to the trash folder; returns where it went."""
    trash = trash_dir()
    trash.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    target = _unique(trash / f"{stamp}-{path.name}")
    shutil.move(str(path), str(target))
    return target


# ----------------------------------------------------------------------------- actions


def _size(num_bytes: float) -> str:
    for unit in ("B", "KB", "MB"):
        if num_bytes < 1024:
            return f"{num_bytes:.0f} {unit}" if unit == "B" else f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f} GB"


def _describe(path: Path, base: Path) -> str:
    stat = path.stat()
    modified = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
    name = str(path.relative_to(base))
    if path.is_dir():
        return f"{name}/  (folder, modified {modified})"
    return f"{name}  ({_size(stat.st_size)}, modified {modified})"


def _is_link(path: Path) -> bool:
    """Symlink, or a Windows junction (Python 3.12+ can tell)."""
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction and is_junction())


def _entries(folder: Path, recursive: bool) -> List[Path]:
    """
    A folder's contents without symlinks or junctions, and never descending into one:
    a link placed in the output folder could point anywhere on the disk.
    """
    if not recursive:
        return [entry for entry in folder.iterdir() if not _is_link(entry)]
    found: List[Path] = []
    for current, dirnames, filenames in os.walk(folder):  # followlinks=False
        base = Path(current)
        kept = [d for d in dirnames if not _is_link(base / d)]
        dirnames[:] = kept  # don't walk into skipped links
        found += [base / d for d in kept]
        found += [base / f for f in filenames if not _is_link(base / f)]
    return found


def list_path(path: Path, recursive: bool) -> str:
    if not path.exists():
        raise StorageError(f"{path} does not exist.")
    if path.is_file():
        return _describe(path, path.parent)
    entries = sorted(_entries(path, recursive))
    lines = [_describe(entry, path) for entry in entries[:MAX_LIST_ENTRIES]]
    if len(entries) > MAX_LIST_ENTRIES:
        lines.append(f"... and {len(entries) - MAX_LIST_ENTRIES} more")
    body = "\n".join(lines) if lines else "(empty)"
    return f"{path}:\n{body}"


def read_file(path: Path) -> str:
    if not path.is_file():
        raise StorageError(f"{path} is not a file.")
    if path.suffix.lower() in AUDIO_EXTENSIONS:
        return f"{_describe(path, path.parent)}\nAudio file: use action 'play' to listen."
    if path.suffix.lower() not in TEXT_EXTENSIONS:
        raise StorageError(f"Only text files can be read ({', '.join(sorted(TEXT_EXTENSIONS))}).")
    if path.stat().st_size > MAX_READ_BYTES:
        raise StorageError(f"{path} is larger than {_size(MAX_READ_BYTES)}.")
    return path.read_text(encoding="utf-8", errors="replace")


def check_writable(path: Path, overwrite: bool) -> None:
    """Refuse writing anything but text files, or replacing a file without overwrite."""
    if path.suffix.lower() not in TEXT_EXTENSIONS:
        raise StorageError(
            f"Only text files can be written ({', '.join(sorted(TEXT_EXTENSIONS))}). "
            "Audio is created with text_to_speech."
        )
    if path.is_dir():
        raise StorageError(f"{path} is a folder.")
    if path.exists() and not overwrite:
        raise StorageError(f"{path} already exists. Pass overwrite=true to replace it.")


def write_text(path: Path, content: str, overwrite: bool) -> str:
    """Write a text file; a file it replaces goes to the trash."""
    check_writable(path, overwrite)
    check_portable_names(path)
    note = ""
    if path.exists():
        note = f" The previous version was moved to {move_to_trash(path)}."
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return f"Wrote {path} ({_size(path.stat().st_size)}).{note}"


def make_dir(path: Path) -> str:
    if path.is_file():
        raise StorageError(f"{path} is a file.")
    existed = path.is_dir()
    if not existed:
        check_portable_names(path)
    path.mkdir(parents=True, exist_ok=True)
    return f"Folder {'already exists' if existed else 'created'}: {path}"


def move(source: Path, destination: Path, overwrite: bool) -> str:
    _check_removable(source, "moved")
    if not source.exists():
        raise StorageError(f"{source} does not exist.")
    # Compare strings: WindowsPath equality ignores case, which would skip case-only renames.
    if str(destination) == str(source):
        return f"{source} is already there."
    # A destination differing only in case (proj -> Proj) is the source itself on a
    # case-insensitive disk (macOS, Windows): rename it, never treat it as a folder to
    # move into. Treating it as one would copy the folder into itself and then delete it.
    if not _same_file(source, destination) and destination.is_dir():
        destination = destination / source.name  # like `mv`: moving into an existing folder
        if str(destination) == str(source):
            return f"{source} is already there."
    if source.is_dir() and _is_inside(destination, source):
        raise StorageError(
            f"A folder cannot be moved into itself: {destination} is inside {source} "
            "(folder names that differ only in upper/lower case are "
            "the same folder on this disk). To rename the folder, pass the new full path "
            f"next to it, e.g. {source.parent / ('renamed-' + source.name)}."
        )
    if source.is_file():
        _check_file_type_kept(source, destination)
    check_portable_names(destination)
    note = ""
    if _same_file(source, destination):
        # Case-only rename on a case-insensitive disk (macOS, Windows): same entry.
        os.replace(source, destination)
        return f"Renamed {source} -> {destination}."
    if destination.exists():
        if not overwrite:
            raise StorageError(f"{destination} already exists. Pass overwrite=true to replace it.")
        note = f" The replaced item was moved to {move_to_trash(destination)}."
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(destination))
    return f"Moved {source} -> {destination}.{note}"


def _check_file_type_kept(source: Path, destination: Path) -> None:
    """
    A rename can't change what kind of file it is. Otherwise write + move would get around
    write's text-only rule (x.txt -> run.bat or x.command, which the system would run).
    Text files may switch between text extensions; any other file keeps its extension.
    """
    old, new = source.suffix.lower(), destination.suffix.lower()
    if old == new or (old in TEXT_EXTENSIONS and new in TEXT_EXTENSIONS):
        return
    if old in TEXT_EXTENSIONS:
        allowed = f"another text extension ({', '.join(sorted(TEXT_EXTENSIONS))})"
    else:
        allowed = f"the same extension ({old or 'none'})"
    raise StorageError(
        f"Renaming {source.name} to {destination.name} would change its file type. "
        f"Keep {allowed}."
    )


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def delete(path: Path, recursive: bool) -> str:
    _check_removable(path, "deleted")
    if _in_trash(path):
        raise StorageError(
            f"{path} is already in the trash. The user can empty the trash folder "
            f"({trash_dir()}) manually."
        )
    if not path.exists():
        raise StorageError(f"{path} does not exist.")
    if path.is_dir() and any(path.iterdir()) and not recursive:
        raise StorageError(
            f"{path} is not empty. Pass recursive=true to delete it with its contents."
        )
    target = move_to_trash(path)
    return f"Moved {path} to the trash: {target}. The user can recover it from there."


def play(path: Path) -> str:
    if not path.is_file() or path.suffix.lower() not in AUDIO_EXTENSIONS:
        raise StorageError(f"{path} is not an audio file ({', '.join(sorted(AUDIO_EXTENSIONS))}).")
    try:
        open_audio(str(path))
    except MurfError as e:
        raise StorageError(f"Could not play audio: {e}") from e
    return f"Playing {path}"


def _run(action: str, operation: Callable[[], str]) -> str:
    try:
        return operation()
    except OSError as e:
        raise StorageError(f"{action} failed: {e.strerror or e}") from e


def read_action(action: str, path: Optional[str] = None, recursive: bool = False) -> str:
    """list, read or play. Never changes anything."""
    target = resolve(path) if path else OUTPUT_ROOT
    if action == "list" and target == OUTPUT_ROOT and not OUTPUT_ROOT.exists():
        return f"{OUTPUT_ROOT}:\n(empty)"
    handlers: Dict[str, Callable[[], str]] = {
        "list": lambda: list_path(target, recursive),
        "read": lambda: read_file(target),
        "play": lambda: play(target),
    }
    if action not in handlers:
        raise StorageError(f"Unknown action '{action}'.")
    return _run(action, handlers[action])


def manage_action(
    action: str,
    path: Optional[str],
    destination: Optional[str] = None,
    content: Optional[str] = None,
    recursive: bool = False,
    overwrite: bool = False,
) -> str:
    """write, mkdir, move or delete. Every path is validated before anything changes."""
    if action not in ("write", "mkdir", "move", "delete"):
        raise StorageError(f"Unknown action '{action}'.")
    if action == "write" and content is None:
        raise StorageError("'content' is required for write.")
    if action == "move" and not destination:
        raise StorageError("'destination' is required for move.")
    target = resolve(path)
    moved_to = resolve(destination) if action == "move" else target
    handlers: Dict[str, Callable[[], str]] = {
        "write": lambda: write_text(target, content or "", overwrite),
        "mkdir": lambda: make_dir(target),
        "move": lambda: move(target, moved_to, overwrite),
        "delete": lambda: delete(target, recursive),
    }
    ensure_root()
    return _run(action, handlers[action])
