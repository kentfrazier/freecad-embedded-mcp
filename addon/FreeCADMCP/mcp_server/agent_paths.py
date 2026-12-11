"""Filesystem identities used to keep named agent projects disjoint."""

from __future__ import annotations

import os
import stat
from pathlib import Path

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


def folders_overlap(directory: str, other_folders: set[str]) -> bool:
    """Compare directory ancestry using the filesystem instead of path spelling."""
    ancestry = directory_ancestors(directory)
    for other in sorted(other_folders):
        other_ancestry = directory_ancestors(other)
        if ancestry[0] in other_ancestry or other_ancestry[0] in ancestry:
            return True
    return False
