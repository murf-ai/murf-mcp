"""Safe config writes and executable lookup for the setup commands."""

import os
import shutil
import stat
import tempfile
from pathlib import Path


def write_atomic(path: Path, text: str) -> None:
    """
    Replace a config file in one step, so a crash, Ctrl-C or a full disk never leaves
    it half-written (Claude Code rewrites ~/.claude.json all the time). Writes through
    symlinks (dotfile setups) and keeps the file's permissions; new files are 0600.
    """
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = 0o600
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, mode)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def find_executable(name: str) -> str | None:
    """
    Like shutil.which, but never from the current folder. Windows searches the current
    folder first, so running setup inside a downloaded repo could otherwise run (and
    save into Claude's config) a planted claude.cmd or npx.bat.
    """
    cwd = os.path.normcase(os.path.abspath(os.getcwd()))
    folders = []
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        entry = entry.strip().strip('"')
        if entry and os.path.normcase(os.path.abspath(entry)) != cwd:
            folders.append(entry)
    if os.name != "nt":
        return shutil.which(name, path=os.pathsep.join(folders))
    # Not shutil.which: on Windows it adds the current folder back (Python 3.11).
    if os.path.splitext(name)[1]:
        extensions = [""]
    else:
        extensions = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
    for folder in folders:
        for extension in extensions:
            candidate = os.path.join(folder, name + extension)
            if os.path.isfile(candidate):
                return candidate
    return None
