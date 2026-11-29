"""Host portal identity and opt-in storage for the Linux desktop application.

Entry creation belongs to an explicit Enable action, on a worker. It does not
register keys or capture anything. This app ID is separate from the answer
panel's WM_CLASS and capture-exclusion identity.
"""
import os
from pathlib import Path
import tempfile

from shortcuts import (
    _config_lock, _fsync_directory, _lock_and_update, _open_regular_nofollow,
    _read_config_object, _refuse_unsafe_target, default_config_path,
)

APP_ID = "io.github.rashidtvmr.Floaty"
_MARKER = "X-Floaty-Managed=true"


def _exec_argument(value):
    value = str(value)
    if any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in value):
        raise ValueError("Desktop launch paths must not contain control characters")
    # Exec quoting is followed by Desktop Entry string unescaping. Never use a
    # shell; double percent signs so paths are not interpreted as field codes.
    quoted = value.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    return '"' + quoted.replace("\\", "\\\\").replace("%", "%%") + '"'


def _absolute_path(value):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("Desktop launch paths must be absolute")
    # Resolving a venv Python symlink would lose the venv at the next launch.
    return path


def desktop_entry_text(python, script, root, cli):
    python, script, root, cli = map(_absolute_path, (python, script, root, cli))
    if not root.is_dir() or not script.is_file():
        raise ValueError("Desktop launch directory or script is unavailable")
    if any(not path.is_file() or not os.access(path, os.X_OK) for path in (python, cli)):
        raise ValueError("Desktop launch executable is unavailable")
    arguments = (f"SOCKET_STREAM_HOME={root}", f"SOCKET_STREAM_CLI={cli}", python, script)
    return ("[Desktop Entry]\nType=Application\nName=Floaty OSS\n"
            "Comment=Screen and audio practice assistant\nExec=/usr/bin/env "
            + " ".join(_exec_argument(value) for value in arguments)
            + "\nIcon=preferences-desktop-accessibility\nTerminal=false\n"
            "Categories=Utility;Accessibility;\nStartupNotify=true\n" + _MARKER + "\n")


def ensure_desktop_entry(python, script, root, cli, *, applications_dir=None):
    """Install/update only Floaty's managed entry; preserve an existing user entry."""
    text = desktop_entry_text(python, script, root, cli)
    directory = _absolute_path(applications_dir if applications_dir is not None else
                               Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
                               / "applications")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (APP_ID + ".desktop")
    _refuse_unsafe_target(target)
    with _config_lock(target):
        _refuse_unsafe_target(target)
        if target.exists():
            descriptor = _open_regular_nofollow(target, os.O_RDONLY)
            with os.fdopen(descriptor, "rb") as handle:
                if os.fstat(handle.fileno()).st_size > 65536:
                    raise ValueError("Existing desktop entry exceeds the size limit")
                existing = handle.read(65537).decode("utf-8")
            if len(existing.encode("utf-8")) > 65536:
                raise ValueError("Existing desktop entry exceeds the size limit")
            lines = existing.splitlines()
            if _MARKER not in lines:
                if "[Desktop Entry]" not in lines or "Type=Application" not in lines:
                    raise ValueError("Existing desktop entry is not a valid application entry")
                return target
            if existing == text:
                return target
        descriptor, temporary = tempfile.mkstemp(prefix=target.name + ".", dir=directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
            _fsync_directory(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return target


def load_desktop_shortcuts_enabled(path=None):
    data = _read_config_object(path if path is not None else default_config_path())
    shortcuts = (data or {}).get("shortcuts", {})
    if not isinstance(shortcuts, dict):
        raise ValueError("Shortcuts preferences must be an object")
    enabled = shortcuts.get("desktop_enabled", False)
    if type(enabled) is not bool:
        raise ValueError("Desktop shortcut opt-in must be a boolean")
    return enabled


def save_desktop_shortcuts_enabled(enabled, *, path=None):
    if type(enabled) is not bool:
        raise ValueError("Desktop shortcut opt-in must be a boolean")

    def update(data):
        shortcuts = data.setdefault("shortcuts", {})
        if not isinstance(shortcuts, dict):
            raise ValueError("Shortcuts preferences must be an object")
        shortcuts["desktop_enabled"] = enabled
        return data

    return _lock_and_update(path if path is not None else default_config_path(), update)
