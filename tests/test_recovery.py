"""Focused tests for mcp_server/tools/recovery.py staging-file cleanup.

Runs on the host: the module is pure stdlib plus ``mcp_server.protocol``, so
it imports without FreeCAD. The checkpoint itself needs a live document, so
these tests pin the one contract that protects other files: cleanup may
remove only the exact staging file this call created.
"""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ADDON_DIR = Path(__file__).resolve().parents[1] / "addon" / "FreeCADMCP"
if str(ADDON_DIR) not in sys.path:
    sys.path.insert(0, str(ADDON_DIR))

from mcp_server.protocol import PATH_NOT_ALLOWED, ToolError
from mcp_server.tools import recovery


def _identity(path: Path) -> tuple[int, ...]:
    # Mirror the five stat fields production captures for stage ownership.
    status = os.stat(path)
    return (
        status.st_dev,
        status.st_ino,
        status.st_size,
        status.st_mtime_ns,
        status.st_ctime_ns,
    )


def test_remove_created_removes_the_stage_it_still_owns(tmp_path: Path) -> None:
    stage = tmp_path / ".checkpoint-stage.FCStd"
    stage.write_text("ours")

    recovery._remove_created(str(stage), _identity(stage))

    assert not stage.exists()


def test_remove_created_leaves_a_replacement_file_alone(tmp_path: Path) -> None:
    """The reserved stage path can be replaced while save/verify runs.

    Deleting that replacement would destroy a file this checkpoint never
    created, so an identity mismatch must abort the cleanup.
    """

    stage = tmp_path / ".checkpoint-stage.FCStd"
    stage.write_text("ours")
    reserved = _identity(stage)
    stage.unlink()
    stage.write_text("someone else's")

    recovery._remove_created(str(stage), reserved)

    assert stage.exists()
    assert stage.read_text() == "someone else's"


def test_remove_created_ignores_an_unknown_or_missing_stage(tmp_path: Path) -> None:
    stage = tmp_path / "gone.FCStd"

    # No reservation identity (the reserve itself failed): nothing is ours.
    recovery._remove_created(str(stage), None)
    assert not stage.exists()

    # The stage already disappeared: cleanup is a no-op, never an error.
    recovery._remove_created(str(stage), (1, 1))
    assert not stage.exists()


def test_project_recovery_requires_the_scoped_path_check(tmp_path: Path) -> None:
    project = tmp_path / "project"
    outside = tmp_path / "other"
    outside.mkdir()

    def canonical_path(path: str) -> str:
        assert path == str(outside.resolve())
        raise ToolError(PATH_NOT_ALLOWED, "outside the approved project")

    ctx = SimpleNamespace(
        project_root=str(project),
        project_restricted=True,
        settings={"recovery_directory": str(outside)},
        canonical_path=canonical_path,
    )
    with pytest.raises(ToolError) as excinfo:
        recovery._require_recovery_directory(ctx)
    assert excinfo.value.code == "VALIDATION_FAILED"
    assert excinfo.value.details["reason"] == "checkpoint_failed"
    assert excinfo.value.details["nextAction"] == "inspect_recovery_directory"
    assert excinfo.value.details["path"] == str(outside)
    assert list(outside.iterdir()) == []


def test_named_sessions_use_disjoint_working_directories_for_recovery(tmp_path: Path) -> None:
    results = []
    for name in ("alpha", "beta"):
        root = tmp_path / name
        root.mkdir()
        ctx = SimpleNamespace(
            isolated_session=True,
            require_working_folder=lambda folder=root: str(folder),
            canonical_path=lambda path: str(Path(path).resolve()),
        )
        result = Path(recovery._require_recovery_directory(ctx))
        assert result.parent == root
        assert result.is_dir()
        results.append(result)
    assert results[0] != results[1]


def test_named_session_recovery_refuses_a_redirect_outside_its_working_folder(
    tmp_path: Path,
) -> None:
    root, other = tmp_path / "project", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / ".freecad-mcp-recovery").symlink_to(other, target_is_directory=True)
    ctx = SimpleNamespace(
        isolated_session=True,
        require_working_folder=lambda: str(root),
        canonical_path=lambda path: str(Path(path).resolve()),
    )
    with pytest.raises(ToolError) as result:
        recovery._require_recovery_directory(ctx)
    assert result.value.details["reason"] == "checkpoint_failed"
    assert list(other.iterdir()) == []


def test_named_recovery_preserves_working_folder_guidance() -> None:
    def need_folder():
        raise ToolError(
            PATH_NOT_ALLOWED,
            "Select a working folder in FreeCAD before this operation.",
            {"reason": "working_folder_required", "nextAction": "select_working_folder"},
        )

    ctx = SimpleNamespace(isolated_session=True, require_working_folder=need_folder)
    with pytest.raises(ToolError) as error:
        recovery._require_recovery_directory(ctx)
    assert error.value.code == PATH_NOT_ALLOWED
    assert error.value.details == {
        "reason": "working_folder_required",
        "nextAction": "select_working_folder",
    }
