"""Private profile storage for opted-in agent credentials and grants."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from mcp_server.settings import SettingsError, _settings_lock, _write_settings

MAX_AGENT_SESSIONS = 32
_SESSION_FILENAME = "freecad_mcp_sessions.json"
_SESSION_ID = re.compile(r"[0-9a-f]{32}")
_SESSION_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class SavedFolder:
    path: str
    device: int
    inode: int

    @classmethod
    def current(cls, path: str) -> SavedFolder | None:
        """Identify the canonical directory, including replacements at the same path."""
        try:
            info = os.stat(path)
            if stat.S_ISDIR(info.st_mode) and os.path.realpath(path) == path:
                return cls(path, info.st_dev, info.st_ino)
        except OSError:
            pass
        return None


@dataclass(frozen=True)
class SavedAgentSession:
    session_id: str
    label: str
    token: str = field(repr=False)
    working_folder: str | None
    folders: tuple[SavedFolder, ...]


def _invalid() -> SettingsError:
    return SettingsError("Invalid saved agent sessions in the FreeCAD profile.")


def _parse_session(raw: object) -> SavedAgentSession:
    if not isinstance(raw, dict) or set(raw) != {
        "id",
        "label",
        "token",
        "workingFolder",
        "folders",
    }:
        raise _invalid()
    session_id = raw["id"]
    token = raw["token"]
    label = raw["label"]
    if (
        not isinstance(session_id, str)
        or _SESSION_ID.fullmatch(session_id) is None
        or not isinstance(token, str)
        or _SESSION_TOKEN.fullmatch(token) is None
        or not isinstance(label, str)
        or not 1 <= len(label) <= 80
        or " ".join(label.split()) != label
        or not isinstance(raw["folders"], list)
    ):
        raise _invalid()

    folders = []
    paths = set()
    for row in raw["folders"]:
        if not isinstance(row, dict) or set(row) != {"path", "device", "inode"}:
            raise _invalid()
        path, device, inode = row["path"], row["device"], row["inode"]
        if (
            not isinstance(path, str)
            or "\x00" in path
            or not os.path.isabs(path)
            or path in paths
            or type(device) is not int
            or type(inode) is not int
            or device < 0
            or inode < 0
        ):
            raise _invalid()
        paths.add(path)
        folders.append(SavedFolder(path, device, inode))

    working_folder = raw["workingFolder"]
    if working_folder is not None and (
        not isinstance(working_folder, str) or working_folder not in paths
    ):
        raise _invalid()

    return SavedAgentSession(session_id, label, token, working_folder, tuple(folders))


def _file_stamp(info: os.stat_result) -> tuple[int, ...]:
    """Detect file replacement, permission changes, and edits by another instance."""
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


class AgentSessionStore:
    """Load privately, then reject writes based on a stale profile snapshot."""

    def __init__(self, settings_path: str) -> None:
        self.path = Path(settings_path).with_name(_SESSION_FILENAME)
        self._stamp: tuple[int, ...] | None = None

    def _current_stamp(self) -> tuple[int, ...] | None:
        try:
            return _file_stamp(self.path.stat())
        except FileNotFoundError:
            return None

    def is_current(self) -> bool:
        try:
            return self._current_stamp() == self._stamp
        except OSError:
            return False

    def load(self) -> list[SavedAgentSession]:
        with _settings_lock(self.path):
            try:
                with self.path.open(encoding="utf-8") as handle:
                    info = os.fstat(handle.fileno())
                    if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
                        raise SettingsError("Saved agent sessions must be private to your user.")
                    raw = json.load(handle)
                    stamp = _file_stamp(info)
            except FileNotFoundError:
                self._stamp = None
                return []
            except (ValueError, RecursionError):
                raise _invalid() from None

            if (
                not isinstance(raw, dict)
                or set(raw) != {"version", "sessions"}
                or type(raw["version"]) is not int
                or raw["version"] != 1
                or not isinstance(raw["sessions"], list)
                or len(raw["sessions"]) > MAX_AGENT_SESSIONS
            ):
                raise _invalid()
            sessions = [_parse_session(row) for row in raw["sessions"]]
            for values in (
                {row.session_id for row in sessions},
                {row.label.casefold() for row in sessions},
                {row.token for row in sessions},
            ):
                if len(values) != len(sessions):
                    raise _invalid()
            self._stamp = stamp
            return sessions

    def save(self, sessions: list[SavedAgentSession]) -> None:
        payload = {
            "version": 1,
            "sessions": [
                {
                    "id": session.session_id,
                    "label": session.label,
                    "token": session.token,
                    "workingFolder": session.working_folder,
                    "folders": [
                        {"path": folder.path, "device": folder.device, "inode": folder.inode}
                        for folder in session.folders
                    ],
                }
                for session in sessions
            ],
        }
        with _settings_lock(self.path) as directory:
            if not self.is_current():
                raise SettingsError("Saved agent sessions changed. Restart the MCP server.")
            _write_settings(payload, self.path, directory)
            self._stamp = self._current_stamp()
