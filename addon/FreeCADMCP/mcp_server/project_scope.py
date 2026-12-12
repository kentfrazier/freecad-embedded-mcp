"""Folder grants and request scopes, independent of the FreeCAD runtime."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import PurePath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .agent_sessions import SavedFolder


def path_in_root(path: str, root: str) -> bool:
    """Test containment of canonical paths, including on different Windows drives."""
    try:
        return os.path.normcase(os.path.commonpath([path, root])) == os.path.normcase(root)
    except ValueError:
        return False


def resolve_project_path(
    path: str, working_folder: str | None, *, path_type: type[PurePath] = PurePath
) -> str:
    """Resolve a project path without falling back to FreeCAD's current directory."""
    requested = path_type(path)
    if requested.is_absolute():
        return path
    if working_folder is None:
        raise ValueError("Select a working folder or use a fully qualified absolute path.")
    # On Windows a rooted path without a drive inherits the working folder's
    # drive or share. A drive-relative path on a different drive stays ambiguous.
    resolved = path_type(working_folder) / requested
    if not resolved.is_absolute():
        raise ValueError("Use a fully qualified absolute path for a different drive.")
    return os.fspath(resolved)


@dataclass(frozen=True, eq=False)
class FolderGrant:
    """One approval lifetime. Reapproving the same path cannot revive old requests."""

    root: str
    directory: SavedFolder | None = None

    def is_current(self) -> bool:
        return self.directory is None or self.directory.is_current()


@dataclass(frozen=True)
class ProjectScope:
    """Approved folders and the base for relative paths at request admission."""

    root: str | None = None
    revision: int = 0
    folders: tuple[FolderGrant, ...] = ()
    session_id: str | None = None

    @property
    def restricted(self) -> bool:
        """Named sessions with no grants still have a restricted scope."""
        return self.session_id is not None or bool(self.folders)

    def active_approvals(self, current: ProjectScope) -> tuple[FolderGrant, ...]:
        """Match original approvals against the currently granted lifetimes."""
        return tuple(grant for grant in self.folders if grant in current.folders)

    def retained_folders(self, current: ProjectScope) -> tuple[FolderGrant, ...]:
        """Keep active approvals for the original directory identities."""
        return tuple(grant for grant in self.active_approvals(current) if grant.is_current())

    def is_valid_for(self, current: ProjectScope) -> bool:
        """Entering project mode invalidates requests admitted with broader access."""
        if not self.folders:
            return self is current
        return bool(self.retained_folders(current))

    def with_folders(self, folders: tuple[FolderGrant, ...]) -> ProjectScope:
        """Replace the grant set and keep the working folder if it remains approved."""
        if folders == self.folders:
            return self
        root = self.root if any(grant.root == self.root for grant in folders) else None
        # Choose a base on first entry. Removing a working folder must not
        # redirect future relative paths into another approved tree.
        if not self.folders and folders:
            root = folders[0].root
        return replace(self, root=root, revision=self.revision + 1, folders=folders)

    def with_working_folder(self, directory: str) -> ProjectScope:
        """Switch the relative-path base without changing grant lifetimes."""
        if not any(grant.root == directory for grant in self.folders):
            raise ValueError("Select an approved project folder.")
        if self.root == directory:
            return self
        return replace(self, root=directory, revision=self.revision + 1)
