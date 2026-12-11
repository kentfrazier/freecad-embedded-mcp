"""Filesystem identities used to keep named agent projects disjoint."""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

from mcp_server.project_scope import path_in_root
from mcp_server.protocol import PATH_NOT_ALLOWED, ToolError

FileIdentity = tuple[int, int]


def file_identity(info: os.stat_result) -> FileIdentity:
    """Identify the same directory entry across case aliases and hard links."""
    if not info.st_ino:
        raise OSError("The filesystem did not report a file identity.")
    return info.st_dev, info.st_ino


def directory_ancestors(path: str) -> tuple[FileIdentity, ...]:
    """Identify an existing directory and its parents, from leaf to root."""
    directory = Path(os.path.realpath(path))
    identities = []
    for parent in (directory, *directory.parents):
        info = parent.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(str(parent))
        identities.append(file_identity(info))
    return tuple(identities)


def session_file_identity(path: str) -> FileIdentity | None:
    """Check a session file's link count and return its identity if it exists."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        raise ToolError(
            PATH_NOT_ALLOWED,
            "Agent sessions require files with one hard link.",
            {"reason": "multiple_hard_links"},
        )
    return file_identity(info)


def _nearest_existing_directory(path: str) -> Path:
    """Find the ancestor that still exists when a previous grant is unavailable."""
    directory = Path(os.path.realpath(path))
    for candidate in directory.parents:
        try:
            if stat.S_ISDIR(candidate.stat().st_mode):
                return candidate
        except (FileNotFoundError, NotADirectoryError):
            continue
    raise FileNotFoundError(errno.ENOENT, "No existing ancestor of the approved folder", path)


def folders_overlap(directory: str, other_folders: set[str]) -> bool:
    """Compare existing directories by identity, retaining missing grant boundaries."""
    ancestry = directory_ancestors(directory)
    for other in sorted(other_folders):
        if path_in_root(directory, other) or path_in_root(other, directory):
            return True
        try:
            try:
                other_ancestry = directory_ancestors(other)
            except (FileNotFoundError, NotADirectoryError):
                # Reserve the surviving ancestor of a missing grant, including aliases.
                existing = _nearest_existing_directory(other)
                if ancestry[0] in directory_ancestors(os.fspath(existing)):
                    return True
            else:
                if ancestry[0] in other_ancestry or other_ancestry[0] in ancestry:
                    return True
        except OSError as exc:
            # Report which grant requires local attention, even if stat failed on a parent.
            raise OSError(exc.errno, exc.strerror or str(exc), other) from exc
    return False
