"""Private profile storage for opted-in agent credentials and grants.

The JSON file lives beside FreeCAD's MCP settings. Its revision fences other
running instances from using saved credentials that an operator has changed.
Folder identity is rechecked before accepting a restored grant.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from pathlib import Path, PurePath

from mcp_server.agent_paths import file_identity
from mcp_server.project_scope import path_in_root
from mcp_server.settings import SettingsError, lock_profile_file, write_profile_json

MAX_AGENT_SESSIONS = 32
_SESSION_FILENAME = "freecad_mcp_sessions.json"
_SESSION_ID = re.compile(r"[0-9a-f]{32}")
_SESSION_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class _ProfileStatus(Enum):
    CURRENT = auto()
    CHANGED = auto()
    UNAVAILABLE = auto()


class StaleSessionProfile(SettingsError):
    """The saved session set no longer matches this instance's snapshot."""


@dataclass(frozen=True)
class SavedFolder:
    path: str
    device: int
    inode: int

    @classmethod
    def inspect(cls, path: str) -> SavedFolder | None:
        """Identify a directory, distinguishing absence from inaccessible storage."""
        try:
            info = os.stat(path)
            if stat.S_ISDIR(info.st_mode) and os.path.realpath(path, strict=True) == path:
                return cls(path, *file_identity(info))
        except (FileNotFoundError, NotADirectoryError):
            pass
        return None

    @classmethod
    def current(cls, path: str) -> SavedFolder | None:
        """Return only an identity that can currently be verified."""
        try:
            return cls.inspect(path)
        except OSError:
            return None

    def is_current(self) -> bool:
        return self == self.current(self.path)


@dataclass(frozen=True)
class SavedAgentSession:
    session_id: str
    label: str
    token: str = field(repr=False)
    working_folder: str | None
    folders: tuple[SavedFolder, ...]


def _invalid(path: Path | None = None) -> SettingsError:
    where = path if path is not None else "the FreeCAD profile"
    return SettingsError(f"Invalid saved agent sessions in {where}.")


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
        # Builds before directory identity validation could write a zero inode. Read those
        # records so restore can discard the unusable grant and keep the session.
        if (
            not isinstance(path, str)
            or "\x00" in path
            or not PurePath(path).is_absolute()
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


def _profile_digest(payload: object) -> bytes:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).digest()


class AgentSessionStore:
    """Load privately, then reject writes based on a stale profile snapshot."""

    def __init__(self, settings_path: str) -> None:
        self.path = Path(settings_path).with_name(_SESSION_FILENAME)
        self._stamp: tuple[int, ...] | None = None
        self._digest: bytes | None = None
        self._status = _ProfileStatus.CURRENT

    def _current_stamp(self) -> tuple[int, ...] | None:
        try:
            return _file_stamp(self.path.stat())
        except FileNotFoundError:
            return None

    def invalidate(self) -> None:
        """Require a reload after this instance has retired its saved sessions."""
        if not self.profile_changed:
            self._status = _ProfileStatus.UNAVAILABLE

    @property
    def profile_changed(self) -> bool:
        """Whether a different saved snapshot was observed during this load."""
        return self._status is _ProfileStatus.CHANGED

    @property
    def profile_unavailable(self) -> bool:
        """Whether a read or write failure has already required a reload."""
        return self._status is _ProfileStatus.UNAVAILABLE

    def is_current(self) -> bool:
        try:
            return self._check_current()
        except (OSError, SettingsError):
            return False

    def _check_current(self) -> bool:
        """Compare contents while distinguishing a changed file from a read failure."""
        if self.profile_changed:
            return False
        if self._status is _ProfileStatus.UNAVAILABLE:
            raise SettingsError("Reload saved agent sessions before updating the profile.")
        stamp = self._current_stamp()
        if stamp == self._stamp:
            return True
        if stamp is not None and self._digest is not None:
            # A touch or atomic copy of the same private contents is harmless.
            try:
                raw, stamp = self._read_profile()
                digest = _profile_digest(raw)
            except SettingsError:
                self.invalidate()
                raise
            except (FileNotFoundError, ValueError, RecursionError):
                digest = None
            if digest == self._digest:
                if stamp != self._current_stamp():
                    raise SettingsError("Saved agent sessions changed during verification.")
                self._stamp = stamp
                return True
        self._status = _ProfileStatus.CHANGED
        return False

    def _read_profile(self) -> tuple[object, tuple[int, ...]]:
        with self.path.open(encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
                # Client credentials may already have been exposed.
                raise SettingsError(
                    f"Saved agent sessions must be private to your user. "
                    f"Discard {self.path} and create new sessions if its credentials were exposed."
                )
            return json.load(handle), _file_stamp(info)

    def load(self) -> list[SavedAgentSession]:
        with lock_profile_file(self.path, label="saved sessions file"):
            try:
                raw, stamp = self._read_profile()
            except FileNotFoundError:
                self._stamp = None
                self._digest = None
                self._status = _ProfileStatus.CURRENT
                return []
            except (ValueError, RecursionError):
                raise _invalid(self.path) from None

            if (
                not isinstance(raw, dict)
                or set(raw) != {"version", "sessions"}
                or type(raw["version"]) is not int
                or raw["version"] != 1
                or not isinstance(raw["sessions"], list)
                or len(raw["sessions"]) > MAX_AGENT_SESSIONS
            ):
                raise _invalid(self.path)
            try:
                sessions = [_parse_session(row) for row in raw["sessions"]]
            except SettingsError as exc:
                raise _invalid(self.path) from exc
            for values in (
                {row.session_id for row in sessions},
                {row.label.casefold() for row in sessions},
                {row.token for row in sessions},
            ):
                if len(values) != len(sessions):
                    raise _invalid(self.path)
            self._digest = _profile_digest(raw)
            self._stamp = stamp
            self._status = _ProfileStatus.CURRENT
            return sessions

    def save(
        self,
        sessions: list[SavedAgentSession],
        *,
        before_replace: Callable[[], None] | None = None,
    ) -> None:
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
        digest = _profile_digest(payload)
        committed = False
        try:
            with lock_profile_file(self.path, label="saved sessions file") as directory:
                if not self._check_current():
                    raise StaleSessionProfile(
                        "Saved agent sessions changed. Restart the MCP server."
                    )
                write_profile_json(
                    payload,
                    self.path,
                    directory,
                    label="saved sessions file",
                    before_replace=before_replace,
                )
                committed = True
                self._digest = digest
                # An unavailable stamp blocks future authentication and writes
                # until this profile is loaded again.
                try:
                    self._stamp = self._current_stamp()
                except OSError:
                    self._stamp = None
                if self._stamp is None:
                    self._status = _ProfileStatus.UNAVAILABLE
        except SettingsError:
            # Lock cleanup can fail after the durable replacement. The caller
            # still needs to publish the state of the committed file.
            if not committed:
                raise


def prune_saved_folders(settings_path: str, allowed_roots: tuple[str, ...]) -> bool:
    """Apply the old root policy before replacing it with a wider one."""
    store = AgentSessionStore(settings_path)
    try:
        # A profile without saved sessions needs no session lock file.
        store.path.stat()
    except FileNotFoundError:
        return False
    saved = store.load()
    updated = []
    for session in saved:
        folders = tuple(
            folder
            for folder in session.folders
            if any(path_in_root(folder.path, root) for root in allowed_roots)
        )
        working = (
            session.working_folder
            if any(folder.path == session.working_folder for folder in folders)
            else None
        )
        updated.append(replace(session, folders=folders, working_folder=working))
    if updated == saved:
        return False
    store.save(updated)
    return True
