"""
Where the output folder lives, decided once and then remembered.

The server must always use exactly one output folder, because every file tool is
confined to it. The location is picked on first use and saved to a small settings file
in the user's config folder (outside the output folder, so the model can't change it):

    1. The location saved in the settings file, if there is one.
    2. Otherwise an existing murf-mcp-outputs folder (on the Desktop, then in home),
       so users of earlier versions keep their folder.
    3. Otherwise murf-mcp-outputs on the Desktop, as the OS reports it (handles a
       OneDrive-redirected Desktop on Windows and XDG/localized Desktop names on
       Linux), or in the home folder when there is no Desktop.

Finding the folder never raises: any error falls back to the next option.
"""

import json
import os
import tempfile
from pathlib import Path
from typing import List, Optional

import platformdirs

ROOT_FOLDER_NAME = "murf-mcp-outputs"
SETTINGS_KEY = "output_root"


def _safe(call) -> Optional[Path]:
    try:
        result = call()
        return Path(result) if result else None
    except Exception:
        return None


def settings_file() -> Path:
    config_dir = _safe(lambda: platformdirs.user_config_dir("murf-mcp", appauthor=False))
    return (config_dir or Path(tempfile.gettempdir()) / "murf-mcp") / "settings.json"


def _home() -> Path:
    return _safe(Path.home) or Path(tempfile.gettempdir())


def _desktop_dirs() -> List[Path]:
    """The OS-reported Desktop first, then ~/Desktop; only folders that exist."""
    found: List[Path] = []
    for desktop in (_safe(platformdirs.user_desktop_dir), _home() / "Desktop"):
        try:
            if desktop and desktop.is_dir() and desktop not in found:
                found.append(desktop)
        except OSError:
            continue
    return found


def _saved_root(settings: Path) -> Optional[Path]:
    try:
        saved = json.loads(settings.read_text(encoding="utf-8")).get(SETTINGS_KEY)
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(saved, str) or not saved.strip():
        return None
    path = Path(saved).expanduser()
    return path if path.is_absolute() else None


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path.absolute()


def find_output_root(settings: Optional[Path] = None) -> Path:
    """The output folder to use (absolute and resolved). Never raises; creates nothing."""
    settings = settings or settings_file()
    saved = _saved_root(settings)
    if saved is not None:
        return _resolved(saved)

    candidates = [d / ROOT_FOLDER_NAME for d in _desktop_dirs()]
    candidates.append(_home() / ROOT_FOLDER_NAME)
    for candidate in candidates:
        try:
            if candidate.is_dir():
                return _resolved(candidate)
        except OSError:
            continue
    return _resolved(candidates[0])


def remember_output_root(root: Path, settings: Optional[Path] = None) -> None:
    """Save the folder so later runs use the same one. Best effort: errors are ignored."""
    settings = settings or settings_file()
    saved = _saved_root(settings)
    if saved is not None and _resolved(saved) == root:
        return
    try:
        settings.parent.mkdir(parents=True, exist_ok=True)
        temp = settings.with_name(f".{settings.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps({SETTINGS_KEY: str(root)}, indent=2), encoding="utf-8")
        os.replace(temp, settings)  # atomic, so a crash never leaves a half-written file
    except OSError:
        pass
