#!/usr/bin/env python3
"""
Add the Murf MCP server to Claude Desktop's config (macOS and Windows).

Nothing else needs installing: audio is mixed and encoded in Python (soundfile bundles
its own audio library), so FFmpeg is not required.
"""

import getpass
import json
import os
import platform
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from murf_mcp.setup_docs_mcp.fileio import find_executable


class InstallationError(Exception):
    """Custom exception for installation errors."""


def get_uvx_path() -> str:
    """Full path to uvx, so Claude Desktop finds it without the shell's PATH."""
    path = find_executable("uvx")
    if path:
        return path
    print("Warning: uvx not found in PATH, defaulting to 'uvx'. Install uv: https://docs.astral.sh/uv/")
    return "uvx"


def _load_config(original: Optional[bytes], config_path: Path) -> dict:
    """Parse the existing config. Never guesses: a file we can't read is left alone."""
    if original is None or not original.strip():
        return {}
    try:
        config = json.loads(original.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise InstallationError(
            f"{config_path} is not valid JSON ({e}). It was left unchanged so your other "
            "settings are kept. Fix or remove the file, then run this setup again."
        ) from e
    if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
        raise InstallationError(
            f"{config_path} has an unexpected layout. It was left unchanged; add the Murf "
            "server to its \"mcpServers\" section by hand."
        )
    return config


def _write_config(config_path: Path, text: str, original: Optional[bytes]) -> None:
    """
    Write the config atomically. If anything goes wrong, put back exactly what the user
    had (kept in memory), or remove the file if it didn't exist before.

    The file holds the API key, so it is owner-only (0600) whatever it was before, and
    a symlinked config (dotfiles) is updated where it points instead of being replaced.
    """
    if config_path.is_symlink():
        config_path = config_path.resolve()
    temp = config_path.with_name(f".{config_path.name}.{os.getpid()}.tmp")
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        temp.unlink(missing_ok=True)  # a leftover could have looser permissions
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, config_path)
    except BaseException:
        try:
            if original is None:
                config_path.unlink(missing_ok=True)
            else:
                config_path.write_bytes(original)
        except OSError as restore_error:
            print(f"Warning: could not restore {config_path}: {restore_error}")
        raise
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


CONFIG_NAME = "claude_desktop_config.json"


def _ask_api_key() -> str:
    key = getpass.getpass("Please enter your Murf API key (input is hidden): ").strip()
    if not key:
        raise InstallationError("A Murf API key is required. Get one at https://murf.ai/api/dashboard")
    return key


def _read(config_path: Path) -> Tuple[Optional[bytes], dict]:
    """The file's exact bytes (kept for restoring) and its parsed contents."""
    original = config_path.read_bytes() if config_path.exists() else None
    return original, _load_config(original, config_path)


def _apply(config_path: Path, original: Optional[bytes], config: dict, api_key: str) -> None:
    config.setdefault("mcpServers", {})["Murf"] = {
        "command": get_uvx_path(),
        "args": ["murf-mcp@latest"],
        "env": {"MURF_API_KEY": api_key}
    }
    if original is None:
        print(f"Config file not found at {config_path}, creating it...")
    _write_config(config_path, json.dumps(config, indent=2), original)
    print(f"Config file updated successfully: {config_path}")


def update_config_file(config_path: Path, api_key: Optional[str] = None) -> None:
    """Add the Murf MCP server to one Claude Desktop config file.

    The original file is kept in memory and restored if the update fails. A config that
    isn't valid JSON is never overwritten. Asks for the API key if none is given.
    """
    original, config = _read(config_path)
    _apply(config_path, original, config, api_key or _ask_api_key())


def update_config_files(config_paths: Sequence[Path]) -> None:
    """
    Add the Murf MCP server to every given config file. All files are checked before the
    key is asked for or anything is written, so one unreadable file changes nothing.
    """
    prepared = [(path, *_read(path)) for path in config_paths]
    api_key = _ask_api_key()
    for path, original, config in prepared:
        _apply(path, original, config, api_key)
    print("Restart Claude Desktop to load the Murf MCP server.")


def _windows_config_paths() -> List[Path]:
    """
    Claude Desktop for Windows is installed as an MSIX package (Microsoft Store, WinGet
    and the current installer). Windows redirects such an app's %APPDATA% writes into
    %LOCALAPPDATA%\\Packages\\Claude_<id>\\LocalCache\\Roaming, and Claude reads its config
    from there; "LocalCache" is just Windows' name for that per-app folder. Older
    installs read %APPDATA%\\Claude, which is also what the app's "Edit Config" button
    opens, so that file is kept in sync too.
    """
    paths: List[Path] = []
    local_appdata = os.getenv("LOCALAPPDATA")
    if local_appdata:
        packages = Path(local_appdata) / "Packages"
        try:
            packaged = sorted(d for d in packages.glob("Claude_*") if d.is_dir())
        except OSError:
            packaged = []
        paths += [d / "LocalCache" / "Roaming" / "Claude" / CONFIG_NAME for d in packaged]
    appdata = os.getenv("APPDATA")
    if appdata:
        paths.append(Path(appdata) / "Claude" / CONFIG_NAME)
    if not paths:
        raise InstallationError("APPDATA is not set; cannot find the Claude Desktop config folder.")
    return paths


def claude_config_paths() -> List[Path]:
    """Every Claude Desktop config file this OS's installs may read."""
    system = platform.system()
    if system == "Darwin":
        return [Path.home() / "Library" / "Application Support" / "Claude" / CONFIG_NAME]
    if system == "Windows":
        return _windows_config_paths()
    raise InstallationError(
        f"Automatic setup supports macOS and Windows (this is {system}). Add the server to "
        "your MCP client's config by hand; see the README."
    )


def main() -> None:
    """Main installation function."""
    try:
        print(f"Setting up the Murf MCP server for Claude Desktop ({platform.system()})...")
        update_config_files(claude_config_paths())
    except (InstallationError, OSError) as e:
        sys.exit(f"Installation failed: {e}")
    except KeyboardInterrupt:
        sys.exit("\nCancelled.")


if __name__ == "__main__":
    main()
