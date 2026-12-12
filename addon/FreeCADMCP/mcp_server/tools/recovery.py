"""Verified recovery checkpoints before expensive feature work.

A checkpoint is a verified FCStd copy of the document written into the
configured recovery directory. It reuses the native ``saveCopy`` path and
the same readback verification the ``export`` tool applies, publishes the
copy through the shared no-clobber publish helper, and never prunes or
deletes previous checkpoints.

A checkpoint failure refuses the impending mutation before its transaction
opens, with reason ``checkpoint_failed`` and nextAction
``inspect_recovery_directory``. Every failure path removes only the staging
file this call created; an existing file at the destination is never
touched.
"""

from __future__ import annotations

import os
import re
import sys
import uuid
from typing import Any

from ..protocol import PATH_NOT_ALLOWED, VALIDATION_FAILED, ToolError

_SUFFIX_PATTERN = re.compile(r"[^A-Za-z0-9_.-]+")
_MAX_NAME = 64


def checkpoint_before_mutation(ctx: Any, doc: Any, label: str) -> dict:
    """Create, verify and publish one recovery copy of ``doc``.

    Returns ``{path, document, generation}`` after successful publication.
    Raises :class:`ToolError` with ``reason: checkpoint_failed`` when the
    copy cannot be created or verified; the caller must refuse the mutation
    rather than continue unverified.
    """

    document_name = str(getattr(doc, "Name", ""))
    generation = int(ctx.document_generation(doc))
    directory = _require_recovery_directory(ctx)
    destination = os.path.join(directory, _checkpoint_file_name(document_name, generation))
    # Native ``saveCopy`` applies FreeCAD's extension handling, so the stage
    # keeps the ``.FCStd`` suffix exactly like the export path it mirrors.
    staged = os.path.join(
        directory,
        f".{os.path.splitext(os.path.basename(destination))[0]}.{uuid.uuid4().hex}.FCStd",
    )
    # Reserve the stage name exclusively: a colliding file must never be
    # overwritten by saveCopy, and cleanup may only remove what this call
    # created. The identity captured here proves this call created the
    # file; it is refreshed after saveCopy so cleanup can also compare
    # size and timestamps against whatever sits at the path later.
    created_identity: tuple[int, ...] | None = None
    try:
        staged_fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            status = os.fstat(staged_fd)
            created_identity = (status.st_dev, status.st_ino)
        finally:
            os.close(staged_fd)
    except FileExistsError as exc:
        raise _checkpoint_failed(
            "a recovery stage file already exists with the generated name",
            {"path": staged},
        ) from exc
    except OSError as exc:
        raise _checkpoint_failed(
            f"recovery stage could not be reserved: {type(exc).__name__}: {exc}",
            {"path": staged},
        ) from exc
    original_file_name = str(getattr(doc, "FileName", "") or "")
    original_label = str(getattr(doc, "Label", "") or "")
    original_modified = getattr(doc, "Modified", None)
    try:
        try:
            doc.saveCopy(staged)
        except Exception as exc:
            raise _checkpoint_failed(
                f"recovery saveCopy failed: {type(exc).__name__}: {exc}",
                {"path": destination},
            ) from exc
        # Recapture the stage identity now that saveCopy wrote its content:
        # Linux filesystems recycle freed inode numbers immediately, so a
        # bare device/inode match would mistake a replacement file for the
        # staged copy this checkpoint created. Size and nanosecond
        # timestamps must match as well before the path may be unlinked.
        try:
            status = os.stat(staged)
            created_identity = (
                status.st_dev,
                status.st_ino,
                status.st_size,
                status.st_mtime_ns,
                status.st_ctime_ns,
            )
        except OSError:
            # The stage vanished before it could be re-identified: nothing
            # at the path is provably ours, so cleanup removes nothing.
            created_identity = None
        if str(getattr(doc, "FileName", "") or "") != original_file_name:
            raise _checkpoint_failed(
                "recovery saveCopy changed the document save identity",
                {"path": destination},
            )
        if str(getattr(doc, "Label", "") or "") != original_label:
            raise _checkpoint_failed(
                "recovery saveCopy changed the document label",
                {"path": destination},
            )
        if (
            isinstance(original_modified, bool)
            and getattr(doc, "Modified", None) != original_modified
        ):
            # The copy must not silently change the source's unsaved state;
            # an unproven restore fails the checkpoint instead.
            raise _checkpoint_failed(
                "recovery saveCopy changed the document's unsaved state",
                {"path": destination},
            )
        _verify_staged_copy(doc, staged, destination)
        # The copy is only a valid pre-operation snapshot if the source did
        # not change while it was written and verified; a changed generation
        # means the caller must stop rather than mutate from an unknown state.
        current_generation = int(ctx.document_generation(doc))
        if current_generation != generation:
            raise _checkpoint_failed(
                "document changed while the recovery copy was written",
                {
                    "path": destination,
                    "expectedGeneration": generation,
                    "actualGeneration": current_generation,
                },
            )
        _publish(ctx, staged, destination)
    finally:
        _remove_created(staged, created_identity)
    return {
        "path": destination,
        "document": document_name,
        "generation": generation,
    }


def _verify_staged_copy(doc: Any, staged: str, destination: str) -> None:
    """Reopen the staged copy and compare it with the live document."""

    import FreeCAD

    try:
        reopened = FreeCAD.openDocument(staged, True)
    except Exception as exc:
        raise _checkpoint_failed(
            f"recovery readback failed: {type(exc).__name__}: {exc}",
            {"path": destination},
        ) from exc
    primary: ToolError | None = None
    try:
        from .export import _verify_reopened_copy

        _verify_reopened_copy(doc, reopened)
    except ToolError as exc:
        primary = exc
    except Exception as exc:
        primary = ToolError(
            VALIDATION_FAILED,
            f"recovery readback failed: {type(exc).__name__}: {exc}",
            {"path": destination},
        )
    finally:
        close_error: str | None = None
        try:
            FreeCAD.closeDocument(str(reopened.Name))
        except Exception as close_exc:
            close_error = f"{type(close_exc).__name__}: {close_exc}"[:512]
        # The readback verdict is primary; a close failure never masks it,
        # and a close failure alone is raised only when verification
        # otherwise succeeded and no other failure is in flight.
        if primary is not None:
            details = {"path": destination, **(primary.details or {})}
            if close_error is not None:
                details["closeError"] = close_error
            raise _checkpoint_failed(
                f"recovery readback failed: {primary.message}",
                details,
            ) from primary
        if close_error is not None and sys.exc_info()[0] is None:
            raise _checkpoint_failed(
                f"recovery readback close failed: {close_error}",
                {"path": destination},
            )


def _publish(ctx: Any, staged: str, destination: str) -> None:
    """Publish the staged copy without ever overwriting an existing file."""

    from .export import publish

    try:
        publish(ctx, staged, destination)
    except ToolError as exc:
        raise _checkpoint_failed(
            f"recovery publish failed: {exc.message}",
            {"path": destination},
        ) from exc
    except Exception as exc:
        raise _checkpoint_failed(
            f"recovery publish failed: {type(exc).__name__}: {exc}",
            {"path": destination},
        ) from exc


def _checkpoint_file_name(document_name: str, generation: int) -> str:
    """Return the bounded `<document>-<generation>-<uuid>.FCStd` name."""

    sanitized = _SUFFIX_PATTERN.sub("-", document_name)[:_MAX_NAME].strip("-")
    if not sanitized:
        sanitized = "document"
    return f"{sanitized}-{generation}-{uuid.uuid4().hex}.FCStd"


def _session_recovery_directory(ctx: Any) -> str:
    """Create a private checkpoint subdirectory inside the admitted working folder."""
    root = ctx.require_working_folder()
    directory = os.path.join(root, ".freecad-mcp-recovery")
    try:
        if ctx.canonical_path(directory) != directory:
            raise ToolError(
                PATH_NOT_ALLOWED, "The recovery folder must be inside the working folder."
            )
        try:
            os.mkdir(directory, mode=0o700)
        except FileExistsError:
            pass
        if ctx.canonical_path(directory) != directory or not os.path.isdir(directory):
            raise ToolError(PATH_NOT_ALLOWED, "The session recovery folder is unavailable.")
    except (OSError, ToolError) as exc:
        if isinstance(exc, ToolError) and exc.code != PATH_NOT_ALLOWED:
            raise
        raise _checkpoint_failed(
            f"Could not use a checkpoint folder inside the session working folder: {exc}",
            {"path": directory},
        ) from exc
    return directory


def _require_recovery_directory(ctx: Any) -> str:
    """Return the configured recovery directory within any active project."""

    if getattr(ctx, "isolated_session", False):
        return _session_recovery_directory(ctx)
    settings = getattr(ctx, "settings", None) or {}
    directory = str(settings.get("recovery_directory", "") or "")
    if not directory.strip():
        raise _checkpoint_failed(
            "recovery is enabled but recovery_directory is empty",
            {},
        )
    expanded = os.path.expanduser(directory)
    if not os.path.isabs(expanded):
        # A relative value would resolve against the process working
        # directory, so it must never become a checkpoint destination.
        raise _checkpoint_failed(
            "recovery_directory must be an absolute path",
            {"path": directory},
        )
    real = os.path.realpath(expanded)
    if ctx.project_restricted:
        # Agent-driven edits can trigger checkpoints. Keep those writes within
        # the grant even when the operator configured a shared recovery folder.
        try:
            real = ctx.canonical_path(real)
        except ToolError as exc:
            if exc.code != PATH_NOT_ALLOWED:
                raise
            raise _checkpoint_failed(
                "recovery_directory must be inside an approved project folder and allowed roots",
                {"path": real},
            ) from exc
    if not os.path.isdir(real):
        raise _checkpoint_failed(
            f"recovery_directory does not exist or is not a directory: {directory}",
            {"path": real},
        )
    return real


def _checkpoint_failed(message: str, details: dict) -> ToolError:
    """Build the shared ``checkpoint_failed`` refusal with recovery next-action details."""
    enriched = dict(details)
    enriched.update(
        {
            "reason": "checkpoint_failed",
            "nextAction": "inspect_recovery_directory",
        }
    )
    return ToolError(VALIDATION_FAILED, message, enriched)


def _remove_created(path: str, identity: tuple[int, ...] | None) -> None:
    """Remove ``path`` only when this checkpoint created and still owns it."""

    if identity is None:
        return
    try:
        current = os.stat(path)
    except OSError:
        return
    current_fields = (
        current.st_dev,
        current.st_ino,
        current.st_size,
        current.st_mtime_ns,
        current.st_ctime_ns,
    )
    if current_fields != identity:
        # A device/inode match alone proves nothing on Linux: freed inode
        # numbers are recycled for the next file created at the same path.
        # The path was replaced after this checkpoint reserved it: the
        # replacement is not ours to remove, and unlinking it would destroy
        # a file another writer created at that path.
        return
    try:
        os.unlink(path)
    except OSError:
        pass
