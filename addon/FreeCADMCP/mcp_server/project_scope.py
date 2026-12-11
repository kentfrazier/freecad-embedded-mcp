"""Folder grants and request scopes, independent of the FreeCAD runtime."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace


def path_in_root(path: str, root: str) -> bool:
    """Test containment of canonical paths, including on different Windows drives."""
    try:
        return os.path.normcase(os.path.commonpath([path, root])) == os.path.normcase(root)
    except ValueError:
        return False


@dataclass(frozen=True, eq=False)
class FolderGrant:
    """One approval lifetime. Reapproving the same path cannot revive old requests."""

    root: str


@dataclass(frozen=True)
class ProjectScope:
    """Approved folders and the base for relative paths at request admission."""

    root: str | None = None
    revision: int = 0
    folders: tuple[FolderGrant, ...] = ()

    def retained_folders(self, current: ProjectScope) -> tuple[FolderGrant, ...]:
        """Keep only approvals whose original lifetime is still active."""
        return tuple(grant for grant in self.folders if grant in current.folders)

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
