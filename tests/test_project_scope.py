"""Folder approval lifetimes and working-folder selection without FreeCAD."""

import sys
from pathlib import Path, PureWindowsPath

import pytest

ADDON_DIR = Path(__file__).resolve().parents[1] / "addon" / "FreeCADMCP"
if str(ADDON_DIR) not in sys.path:
    sys.path.insert(0, str(ADDON_DIR))

from mcp_server.project_scope import FolderGrant, ProjectScope, path_in_root, resolve_project_path


def test_reapproval_does_not_restore_an_admitted_scope(tmp_path):
    initial = ProjectScope()
    grant = FolderGrant(str(tmp_path))
    approved = initial.with_folders((grant,))
    assert approved.root == grant.root
    assert approved.revision == 1
    assert initial.is_valid_for(initial)
    assert not initial.is_valid_for(approved)
    removed = approved.with_folders(())
    reapproved = removed.with_folders((FolderGrant(grant.root),))
    assert not approved.is_valid_for(reapproved)
    assert approved.with_folders(approved.folders) is approved


def test_working_folder_is_explicit_after_revocation(tmp_path):
    first, second = (FolderGrant(str(tmp_path / name)) for name in ("first", "second"))
    admitted = ProjectScope().with_folders((first, second))
    remaining = admitted.with_folders((second,))
    assert admitted.is_valid_for(remaining)
    assert admitted.retained_folders(remaining) == (second,)
    assert remaining.root is None
    assert remaining.revision == admitted.revision + 1
    with pytest.raises(ValueError, match="Select an approved project folder"):
        remaining.with_working_folder(first.root)
    selected = remaining.with_working_folder(second.root)
    assert selected.root == second.root
    assert selected.revision == remaining.revision + 1
    assert selected.with_working_folder(second.root) is selected


def test_containment_excludes_siblings_and_mixed_absolute_and_relative_paths(tmp_path):
    root = tmp_path / "project"
    assert path_in_root(str(root), str(root))
    assert path_in_root(str(root / "part"), str(root))
    assert not path_in_root(str(tmp_path / "project-other"), str(root))
    assert not path_in_root("part", str(root))


@pytest.mark.parametrize(
    ("path", "base", "resolved"),
    [
        (r"\project\part.FCStd", r"D:\project", r"D:\project\part.FCStd"),
        (r"\project\part.FCStd", r"\\host\share\working", r"\\host\share\project\part.FCStd"),
        (r"parts\plate.FCStd", r"D:\project", r"D:\project\parts\plate.FCStd"),
        (r"C:\project\part.FCStd", r"D:\project", r"C:\project\part.FCStd"),
        (r"C:\project\part.FCStd", None, r"C:\project\part.FCStd"),
    ],
)
def test_windows_project_paths_use_a_qualified_destination(path, base, resolved):
    assert resolve_project_path(path, base, path_type=PureWindowsPath) == resolved


@pytest.mark.parametrize(
    ("path", "base"), [(r"\project\part.FCStd", None), (r"C:part.FCStd", r"D:\project")]
)
def test_windows_project_paths_reject_unknown_drive(path, base):
    with pytest.raises(ValueError, match="fully qualified absolute path"):
        resolve_project_path(path, base, path_type=PureWindowsPath)
