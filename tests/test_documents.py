"""Focused tests for the MCP v2 document lifecycle tools.

Runs on the host without FreeCAD: ``mcp_server.tools.documents`` is imported
against a fake ``ctx`` implementing the agreed server contract (App, Gui,
document identity/generation, canonical paths, file fingerprints, consent
approval) and fake App/Gui documents. The real ``mcp_server.protocol`` module
provides ToolError and fingerprints, so consent-target comparison is tested
against the production primitives.
"""

import hashlib
import os
import sys
from pathlib import Path

import pytest

ADDON_DIR = Path(__file__).resolve().parents[1] / "addon" / "FreeCADMCP"
if str(ADDON_DIR) not in sys.path:
    sys.path.insert(0, str(ADDON_DIR))

from mcp_server.protocol import (
    CONSENT_DENIED,
    PATH_NOT_ALLOWED,
    VALIDATION_FAILED,
    ToolError,
)
from mcp_server.tools import documents


class FakeDoc:
    # probes["doc.lifecycle"]: save/close/reopen keep Name and Label,
    # clear isTouched after recompute, and doc.UndoMode exists (= 1).
    def __init__(
        self,
        name,
        *,
        label=None,
        file_name="",
        modified=False,
        objects=(),
        with_modified_attr=True,
    ):
        self.Name = name
        self.Label = label or name
        self.FileName = file_name
        self.Objects = list(objects)
        if with_modified_attr:
            self.Modified = modified
        # with_modified_attr=False leaves no Modified attribute (unknown state).

    @property
    def object_count(self):
        return len(self.Objects)

    def recompute(self):
        pass


class FakeApp:
    def __init__(self):
        self.documents: dict[str, FakeDoc] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_open_next: Exception | None = None
        self.open_leaves_partial: str | None = None

    def listDocuments(self):
        return dict(self.documents)

    def newDocument(self, name):
        sanitized = name.replace(" ", "_")
        base = sanitized
        counter = 0
        while sanitized in self.documents:
            counter += 1
            sanitized = f"{base}{counter:03d}"
        doc = FakeDoc(sanitized)
        self.documents[sanitized] = doc
        self.calls.append(("newDocument", sanitized))
        return doc

    def openDocument(self, path):
        if self.fail_open_next is not None:
            exc = self.fail_open_next
            self.fail_open_next = None
            if self.open_leaves_partial:
                partial = FakeDoc(self.open_leaves_partial, file_name=path, objects=[object()])
                self.documents[partial.Name] = partial
            raise exc
        if os.path.basename(path).startswith("Existing"):
            doc = FakeDoc("existing", file_name=path)
            self.documents[doc.Name] = doc
            return doc
        for doc in self.documents.values():
            if doc.FileName == path:
                return doc
        raise FileNotFoundError(path)

    def closeDocument(self, name):
        self.calls.append(("closeDocument", name))
        if name not in self.documents:
            raise KeyError(name)
        del self.documents[name]


class _ModifiedHolder:
    def __init__(self, modified: bool):
        self.Modified = modified


class FakeGui:
    def __init__(self, app):
        self._app = app
        self.modified_override: dict[str, bool] = {}

    def getDocument(self, name):
        doc = self._app.documents.get(name)
        if doc is None:
            raise RuntimeError(f"no GUI document '{name}'")
        if name in self.modified_override:
            return _ModifiedHolder(self.modified_override[name])
        return doc


class FakeCtx:
    """Fake server context implementing the agreed contract."""

    def __init__(self, tmp_path):
        self.App = FakeApp()
        self.Gui = FakeGui(self.App)
        self.allowed_root = (tmp_path / "roots" / "home").resolve()
        self.allowed_root.mkdir(parents=True, exist_ok=True)
        self._generations: dict[int, int] = {}
        self.approved_target = None
        self.idle_checks: list[str] = []
        self.busy: str | None = None

    # -- documents ---------------------------------------------------------

    def add_document(self, doc):
        self.App.documents[doc.Name] = doc

    def require_working_folder(self):
        return None

    def track_new_document(self, doc):
        """This fixture uses the unrestricted document inventory."""

    def require_document(self, name):
        doc = self.App.documents.get(name)
        if doc is None:
            raise ToolError("DOCUMENT_NOT_FOUND", f"document '{name}' not found", None)
        return doc

    def document_identity(self, doc):
        return f"identity:{doc.Name}"

    def document_generation(self, doc):
        return self._generations.setdefault(id(doc), 1)

    def check_document_idle(self, doc):
        self.idle_checks.append(doc.Name)
        if self.busy:
            raise ToolError("SERVER_BUSY", f"document busy: {self.busy}", None)

    # -- paths -------------------------------------------------------------

    def canonical_path(self, path):
        real = os.path.realpath(str(path))
        root = str(self.allowed_root)
        if real != root and not real.startswith(root + os.sep):
            raise ToolError(PATH_NOT_ALLOWED, f"path '{path}' is outside the allowed roots", None)
        return real

    def file_fingerprint(self, path):
        path = str(path)
        try:
            stat = os.stat(path)
        except OSError:
            return None
        with open(path, "rb") as handle:
            digest = hashlib.sha256(handle.read()).hexdigest()
        return {
            "size": stat.st_size,
            "digest": digest,
            "mtime_ns": stat.st_mtime_ns,
        }

    def write_file(self, path, content="x"):
        Path(path).write_text(content)
        return str(path)


class _ShiftingPathCtx(FakeCtx):
    """FakeCtx whose canonical_path answers ``first`` once, then ``after``.

    Models a caller path whose resolution is not stable across reads: a
    handler that resolves the same argument twice would consent on one
    path and act on the other. The lifecycle handlers must resolve the
    caller path exactly once and bind consent to that resolution.
    """

    def __init__(self, tmp_path, first, after):
        super().__init__(tmp_path)
        self.canonical_calls: list[str] = []
        self._first = first
        self._after = after

    def canonical_path(self, path):
        self.canonical_calls.append(str(path))
        if len(self.canonical_calls) == 1:
            return self._first
        return self._after


# ---------------------------------------------------------------------------
# new_document.
# ---------------------------------------------------------------------------


def test_new_document_returns_actual_sanitized_name(tmp_path):
    ctx = FakeCtx(tmp_path)
    payload = documents.HANDLERS["new_document"](ctx, {"name": "My Doc"})
    assert payload["name"] == "My_Doc"
    assert ctx.App.calls == [("newDocument", "My_Doc")]
    assert payload["objectCount"] == 0


# ---------------------------------------------------------------------------
# preflight consent targets (pure: no mutations).
# ---------------------------------------------------------------------------


def test_open_preflight_untrusted_returns_file_target_without_mutation(tmp_path):
    ctx = FakeCtx(tmp_path)
    path = ctx.write_file(ctx.allowed_root / "Thing.FCStd")
    target = documents.preflight(ctx, "open_document", {"path": path})
    assert target["kind"] == "file"
    assert target["purpose"] == "open"
    assert target["requires_consent"] is True
    assert "untrusted" in target["message"]
    assert target["fingerprint"] == ctx.file_fingerprint(path)
    assert ctx.App.calls == []  # preflight never mutates


def test_open_preflight_legacy_flag_does_not_change_the_target(tmp_path):
    ctx = FakeCtx(tmp_path)
    path = ctx.write_file(ctx.allowed_root / "Trusted.FCStd")
    target = documents.preflight(ctx, "open_document", {"path": path, "untrusted": False})
    assert target == documents.preflight(ctx, "open_document", {"path": path})


def test_open_preflight_rejects_bad_extension_and_missing_file(tmp_path):
    ctx = FakeCtx(tmp_path)
    text = ctx.write_file(ctx.allowed_root / "Thing.txt")
    with pytest.raises(ToolError) as excinfo:
        documents.preflight(ctx, "open_document", {"path": text})
    assert excinfo.value.code == VALIDATION_FAILED

    with pytest.raises(ToolError) as excinfo:
        documents.preflight(
            ctx,
            "open_document",
            {"path": str(ctx.allowed_root / "Nope.FCStd")},
        )
    assert excinfo.value.code == VALIDATION_FAILED


def test_open_preflight_rejects_path_outside_allowed_roots(tmp_path):
    ctx = FakeCtx(tmp_path)
    with pytest.raises(ToolError) as excinfo:
        documents.preflight(ctx, "open_document", {"path": "/tmp/evil.FCStd"})
    assert excinfo.value.code == PATH_NOT_ALLOWED


def test_save_preflight_overwrite_target_but_own_path_and_new_path_none(tmp_path):
    ctx = FakeCtx(tmp_path)
    own = ctx.write_file(ctx.allowed_root / "own.FCStd")
    doc = FakeDoc("doc", file_name=own)
    ctx.add_document(doc)

    other = ctx.write_file(ctx.allowed_root / "other.FCStd")
    target = documents.preflight(ctx, "save_document", {"document": "doc", "path": other})
    assert target["kind"] == "file"
    assert target["purpose"] == "overwrite"
    assert target["requires_consent"] is True

    assert documents.preflight(ctx, "save_document", {"document": "doc"}) is None
    # Own current file: normal save, no consent.
    assert documents.preflight(ctx, "save_document", {"document": "doc", "path": own}) is None
    # Fresh new path: nothing to overwrite.
    fresh = str(ctx.allowed_root / "fresh.FCStd")
    assert documents.preflight(ctx, "save_document", {"document": "doc", "path": fresh}) is None


def test_save_preflight_rejects_missing_parent_directory(tmp_path):
    ctx = FakeCtx(tmp_path)
    own = ctx.write_file(ctx.allowed_root / "own.FCStd")
    doc = FakeDoc("doc", file_name=own)
    ctx.add_document(doc)
    with pytest.raises(ToolError) as excinfo:
        documents.preflight(
            ctx,
            "save_document",
            {"document": "doc", "path": str(ctx.allowed_root / "nope" / "n.FCStd")},
        )
    assert excinfo.value.code == VALIDATION_FAILED


def test_implicit_save_and_reload_reject_a_file_outside_allowed_roots(tmp_path):
    """A document opened manually from outside the containment policy must not
    be written or read back through an implicit save/reload, which carry no
    explicit path argument to validate."""

    ctx = FakeCtx(tmp_path)
    outside = tmp_path / "outside" / "escaped.FCStd"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("foreign")
    ctx.add_document(FakeDoc("escaped", file_name=str(outside)))

    with pytest.raises(ToolError) as excinfo:
        documents.preflight(ctx, "save_document", {"document": "escaped"})
    assert excinfo.value.code == PATH_NOT_ALLOWED

    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["save_document"](ctx, {"document": "escaped"})
    assert excinfo.value.code == PATH_NOT_ALLOWED

    with pytest.raises(ToolError) as excinfo:
        documents.preflight(ctx, "reload_document", {"document": "escaped"})
    assert excinfo.value.code == PATH_NOT_ALLOWED

    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["reload_document"](ctx, {"document": "escaped"})
    assert excinfo.value.code == PATH_NOT_ALLOWED

    # Refused before any native write or close/reopen.
    assert ctx.App.calls == []
    assert outside.read_text() == "foreign"


def test_close_preflight_dirty_consent_and_clean_none(tmp_path):
    ctx = FakeCtx(tmp_path)
    dirty = FakeDoc("dirty", modified=True, objects=[object()])
    clean = FakeDoc("clean", file_name=str(ctx.allowed_root / "c.FCStd"), modified=False)
    unsaved_nonempty = FakeDoc("scratch", modified=False, objects=[object()])
    ctx.add_document(dirty)
    ctx.add_document(clean)
    ctx.add_document(unsaved_nonempty)

    target = documents.preflight(ctx, "close_document", {"document": "dirty"})
    assert target["kind"] == "document"
    assert target["identity"] == ctx.document_identity(dirty)
    assert target["generation"] == 1
    assert target["requires_consent"] is True

    assert documents.preflight(ctx, "close_document", {"document": "clean"}) is None
    assert documents.preflight(ctx, "close_document", {"document": "scratch"}) is not None


def test_gui_modified_conservative_beats_app_false_after_save(tmp_path):
    """App doc reports Modified False but Gui doc still true: prompt anyway."""
    ctx = FakeCtx(tmp_path)
    doc = FakeDoc("stubborn", file_name=str(ctx.allowed_root / "s.FCStd"))
    doc.Modified = False
    ctx.add_document(doc)
    ctx.Gui.modified_override["stubborn"] = True
    assert documents.preflight(ctx, "close_document", {"document": "stubborn"}) is not None


def test_reload_preflight_requires_saved_existing_path(tmp_path):
    ctx = FakeCtx(tmp_path)
    scratch = FakeDoc("scratch", objects=[object()])
    ctx.add_document(scratch)
    with pytest.raises(ToolError) as excinfo:
        documents.preflight(ctx, "reload_document", {"document": "scratch"})
    assert excinfo.value.code == VALIDATION_FAILED

    lost = FakeDoc("lost", file_name=str(ctx.allowed_root / "gone.FCStd"))
    ctx.add_document(lost)
    with pytest.raises(ToolError) as excinfo:
        documents.preflight(ctx, "reload_document", {"document": "lost"})
    assert excinfo.value.code == VALIDATION_FAILED


def test_reload_preflight_warns_only_dirty_documents_about_losing_changes(tmp_path):
    ctx = FakeCtx(tmp_path)
    dirty_path = ctx.write_file(ctx.allowed_root / "d.FCStd")
    clean_path = ctx.write_file(ctx.allowed_root / "c.FCStd")
    dirty = FakeDoc("dirty", file_name=dirty_path, modified=True)
    clean = FakeDoc("clean", file_name=clean_path, modified=False)
    ctx.add_document(dirty)
    ctx.add_document(clean)
    dirty_target = documents.preflight(ctx, "reload_document", {"document": "dirty"})
    clean_target = documents.preflight(ctx, "reload_document", {"document": "clean"})
    assert dirty_target["requires_consent"] is True
    assert clean_target["requires_consent"] is True
    assert dirty_target["discardChanges"] is True
    assert clean_target["discardChanges"] is False


# ---------------------------------------------------------------------------
# open_document.
# ---------------------------------------------------------------------------


def test_open_document_requires_consent_and_does_nothing_without_it(tmp_path):
    ctx = FakeCtx(tmp_path)
    path = ctx.write_file(ctx.allowed_root / "Thing.FCStd")
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["open_document"](ctx, {"path": path})
    assert excinfo.value.code == CONSENT_DENIED
    assert excinfo.value.details["reason"] == "target_changed"
    assert ctx.App.calls == []  # no mutation without an approved target


def test_open_document_with_approved_target_opens_and_reports_identity(tmp_path):
    ctx = FakeCtx(tmp_path)
    path = ctx.write_file(ctx.allowed_root / "Existing.FCStd")
    target = documents.preflight(ctx, "open_document", {"path": path})
    ctx.approved_target = target
    payload = documents.HANDLERS["open_document"](ctx, {"path": path})
    assert payload["name"] == "existing"
    assert payload["path"] == path


def test_open_document_target_changed_between_consent_and_effect(tmp_path):
    ctx = FakeCtx(tmp_path)
    path = ctx.allowed_root / "Thing.FCStd"
    ctx.write_file(path, "v1")
    target = documents.preflight(ctx, "open_document", {"path": str(path)})
    ctx.approved_target = target
    ctx.write_file(path, "v2")  # file changed after consent
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["open_document"](ctx, {"path": str(path)})
    assert excinfo.value.code == CONSENT_DENIED
    assert ctx.App.calls == []


def test_open_document_legacy_flag_cannot_skip_approval(tmp_path):
    ctx = FakeCtx(tmp_path)
    path = ctx.write_file(ctx.allowed_root / "ExistingTrusted.FCStd")
    arguments = {"path": path, "untrusted": False}
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["open_document"](ctx, arguments)
    assert excinfo.value.code == CONSENT_DENIED
    assert ctx.App.calls == []
    ctx.approved_target = documents.preflight(ctx, "open_document", arguments)
    payload = documents.HANDLERS["open_document"](ctx, arguments)
    assert payload["alreadyOpen"] is False


def test_open_document_failure_cleans_only_newly_introduced(tmp_path):
    ctx = FakeCtx(tmp_path)
    keep = FakeDoc("keep", file_name="keep.FCStd", objects=[object()])
    ctx.add_document(keep)
    path = ctx.write_file(ctx.allowed_root / "Bad.FCStd")
    target = documents.preflight(ctx, "open_document", {"path": path})
    ctx.approved_target = target
    ctx.App.fail_open_next = ValueError("corrupt FCStd")
    ctx.App.open_leaves_partial = "bad_partial"
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["open_document"](ctx, {"path": path})
    assert excinfo.value.code == VALIDATION_FAILED
    assert "corrupt FCStd" in excinfo.value.message
    assert excinfo.value.details["removedFailedOpenDocuments"] == ["bad_partial"]
    assert "keep" in ctx.App.documents  # preexisting documents untouched


def test_open_document_missing_file_fails_before_any_mutation(tmp_path):
    ctx = FakeCtx(tmp_path)
    missing = str(ctx.allowed_root / "Missing.FCStd")
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["open_document"](ctx, {"path": missing})
    assert excinfo.value.code == VALIDATION_FAILED
    assert ctx.App.calls == []


def test_open_document_binds_consent_to_its_own_single_resolution(tmp_path):
    """The handler rechecks the approved target against the one canonical
    path it resolved itself: a foreign approval is CONSENT_DENIED with no
    native open, and a matching target keeps the ordinary behavior."""
    probe = FakeCtx(tmp_path)
    existing = probe.write_file(probe.allowed_root / "ExistingA.FCStd")
    missing = str(probe.allowed_root / "MissingB.FCStd")

    ctx = _ShiftingPathCtx(tmp_path, first=existing, after=missing)
    ctx.approved_target = {  # approval minted for a different file
        "kind": "file",
        "path": str(probe.allowed_root / "Elsewhere.FCStd"),
        "fingerprint": None,
        "purpose": "open",
    }
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["open_document"](ctx, {"path": "caller.FCStd"})
    assert excinfo.value.code == CONSENT_DENIED
    assert ctx.App.documents == {}  # no native open ran
    assert ctx.canonical_calls == ["caller.FCStd"]  # resolved exactly once

    matched = _ShiftingPathCtx(tmp_path, first=existing, after=missing)
    matched.approved_target = documents._open_target(matched, existing)
    payload = documents.HANDLERS["open_document"](matched, {"path": "caller.FCStd"})
    assert payload["name"] == "existing"
    assert payload["path"] == existing


# ---------------------------------------------------------------------------
# save_document.
# ---------------------------------------------------------------------------


def test_save_document_new_path_saveas_without_consent(tmp_path):
    ctx = FakeCtx(tmp_path)
    own = ctx.write_file(ctx.allowed_root / "own.FCStd")
    doc = FakeDoc("doc", file_name=own)
    ctx.add_document(doc)
    target = str(ctx.allowed_root / "new.FCStd")
    doc.saveAs = lambda p: setattr(doc, "FileName", p)
    payload = documents.HANDLERS["save_document"](ctx, {"document": "doc", "path": target})
    assert payload["path"] == target


def test_save_document_overwrite_requires_approved_target(tmp_path):
    ctx = FakeCtx(tmp_path)
    own = ctx.write_file(ctx.allowed_root / "own.FCStd")
    doc = FakeDoc("doc", file_name=own)
    ctx.add_document(doc)
    other = ctx.write_file(ctx.allowed_root / "other.FCStd")

    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["save_document"](ctx, {"document": "doc", "path": other})
    assert excinfo.value.code == CONSENT_DENIED

    target = documents.preflight(ctx, "save_document", {"document": "doc", "path": other})
    ctx.approved_target = target
    doc.saveAs = lambda p: setattr(doc, "FileName", p)
    payload = documents.HANDLERS["save_document"](ctx, {"document": "doc", "path": other})
    assert payload["path"] == other


def test_save_document_overwrite_target_changed_after_consent(tmp_path):
    ctx = FakeCtx(tmp_path)
    own = ctx.write_file(ctx.allowed_root / "own.FCStd")
    doc = FakeDoc("doc", file_name=own)
    ctx.add_document(doc)
    other = ctx.allowed_root / "other.FCStd"
    ctx.write_file(other, "v1")
    target = documents.preflight(ctx, "save_document", {"document": "doc", "path": str(other)})
    ctx.approved_target = target
    ctx.write_file(other, "v2")

    def _no_save_as(path):
        raise AssertionError("saveAs must not run on a changed target")

    doc.saveAs = _no_save_as
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["save_document"](ctx, {"document": "doc", "path": str(other)})
    assert excinfo.value.code == CONSENT_DENIED


def test_save_document_checks_idle_gate(tmp_path):
    ctx = FakeCtx(tmp_path)
    own = ctx.write_file(ctx.allowed_root / "own.FCStd")
    doc = FakeDoc("doc", file_name=own)
    ctx.add_document(doc)
    doc.save = lambda: None
    ctx.busy = "run_fem"
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["save_document"](ctx, {"document": "doc"})
    assert excinfo.value.code == "SERVER_BUSY"
    ctx.busy = None
    documents.HANDLERS["save_document"](ctx, {"document": "doc"})
    assert ctx.idle_checks == ["doc", "doc"]


def test_save_document_binds_consent_to_its_own_single_resolution(tmp_path):
    """The save handler resolves the caller path once and rechecks the
    overwrite target for that exact destination. With resolutions A (an
    existing file) then B (missing), a second resolution saw only B,
    skipped the prompt and would have written A without any consent."""
    source = FakeCtx(tmp_path)
    own = source.write_file(source.allowed_root / "own.FCStd")
    destination_a = source.write_file(source.allowed_root / "DestinationA.FCStd")
    missing_b = str(source.allowed_root / "MissingB.FCStd")

    def shifting_ctx():
        doc = FakeDoc("doc", file_name=own)
        ctx = _ShiftingPathCtx(tmp_path, first=destination_a, after=missing_b)
        ctx.add_document(doc)
        save_as: list[str] = []
        doc.saveAs = lambda path: (save_as.append(path), setattr(doc, "FileName", path))
        return ctx, doc, save_as

    # No approval: the existing destination A must refuse before saveAs
    # even though a second resolution would only ever see missing B.
    ctx, _, save_as = shifting_ctx()
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["save_document"](ctx, {"document": "doc", "path": "caller.FCStd"})
    assert excinfo.value.code == CONSENT_DENIED
    assert save_as == []
    assert ctx.canonical_calls == ["caller.FCStd"]  # resolved exactly once

    # Approval for B (the second resolution, a missing file) never
    # authorizes the handler's actual destination A.
    ctx_b, doc_b, save_as_b = shifting_ctx()
    ctx_b.approved_target = documents._overwrite_target(ctx_b, doc_b, missing_b)
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["save_document"](ctx_b, {"document": "doc", "path": "caller.FCStd"})
    assert excinfo.value.code == CONSENT_DENIED
    assert save_as_b == []
    assert ctx_b.canonical_calls == ["caller.FCStd"]

    # Approval for A still allows saveAs(A).
    ctx_a, doc_a, save_as_a = shifting_ctx()
    ctx_a.approved_target = documents._overwrite_target(ctx_a, doc_a, destination_a)
    payload = documents.HANDLERS["save_document"](
        ctx_a, {"document": "doc", "path": "caller.FCStd"}
    )
    assert payload["path"] == destination_a
    assert save_as_a == [destination_a]


# ---------------------------------------------------------------------------
# close_document.
# ---------------------------------------------------------------------------


def test_close_document_clean_closes_without_consent(tmp_path):
    ctx = FakeCtx(tmp_path)
    clean = FakeDoc("clean", file_name=str(ctx.allowed_root / "c.FCStd"), modified=False)
    ctx.add_document(clean)
    payload = documents.HANDLERS["close_document"](ctx, {"document": "clean"})
    assert payload == {
        "document": "clean",
        "path": clean.FileName,
        "discardedChanges": False,
        "generation": 1,
    }
    assert "clean" not in ctx.App.documents


def test_close_document_dirty_requires_consent(tmp_path):
    ctx = FakeCtx(tmp_path)
    dirty = FakeDoc("dirty", modified=True, objects=[object()])
    ctx.add_document(dirty)
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["close_document"](ctx, {"document": "dirty"})
    assert excinfo.value.code == CONSENT_DENIED
    assert "dirty" in ctx.App.documents  # nothing closed

    target = documents.preflight(ctx, "close_document", {"document": "dirty"})
    ctx.approved_target = target
    payload = documents.HANDLERS["close_document"](ctx, {"document": "dirty"})
    assert payload["path"] is None
    assert payload["discardedChanges"] is True
    assert "dirty" not in ctx.App.documents


def test_close_document_checks_idle_gate(tmp_path):
    ctx = FakeCtx(tmp_path)
    doc = FakeDoc("clean", file_name=str(ctx.allowed_root / "c.FCStd"), modified=False)
    ctx.add_document(doc)
    ctx.busy = "run_fem"
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["close_document"](ctx, {"document": "clean"})
    assert excinfo.value.code == "SERVER_BUSY"


# ---------------------------------------------------------------------------
# reload_document.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("modified", [False, True])
def test_reload_document_with_consent_reopens(tmp_path, modified):
    ctx = FakeCtx(tmp_path)
    path = ctx.write_file(ctx.allowed_root / "Existing.FCStd")
    doc = FakeDoc("d", file_name=path, modified=modified)
    ctx.add_document(doc)
    target = documents.preflight(ctx, "reload_document", {"document": "d"})
    ctx.approved_target = target
    payload = documents.HANDLERS["reload_document"](ctx, {"document": "d"})
    assert payload["name"] == "existing"  # actual reopened identity
    assert payload["path"] == path
    assert ("closeDocument", "d") in ctx.App.calls


@pytest.mark.parametrize("modified", [False, True])
def test_reload_document_without_consent_refuses(tmp_path, modified):
    ctx = FakeCtx(tmp_path)
    doc = FakeDoc("d", file_name=ctx.write_file(ctx.allowed_root / "d.FCStd"), modified=modified)
    ctx.add_document(doc)
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["reload_document"](ctx, {"document": "d"})
    assert excinfo.value.code == CONSENT_DENIED
    assert "d" in ctx.App.documents


def test_reload_document_does_not_close_if_the_approved_file_changed(tmp_path):
    ctx = FakeCtx(tmp_path)
    path = ctx.allowed_root / "Existing.FCStd"
    doc = FakeDoc("d", file_name=ctx.write_file(path, "v1"), modified=True)
    ctx.add_document(doc)
    arguments = {"document": "d"}
    ctx.approved_target = documents.preflight(ctx, "reload_document", arguments)
    ctx.write_file(path, "v2")

    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["reload_document"](ctx, arguments)
    assert excinfo.value.code == CONSENT_DENIED
    assert ctx.App.calls == []
    assert ctx.App.documents["d"] is doc


def test_reload_document_failed_reopen_reports_truthfully(tmp_path):
    ctx = FakeCtx(tmp_path)
    path = ctx.write_file(ctx.allowed_root / "d.FCStd")
    doc = FakeDoc("d", file_name=path, modified=True)
    ctx.add_document(doc)
    target = documents.preflight(ctx, "reload_document", {"document": "d"})
    ctx.approved_target = target
    ctx.App.fail_open_next = OSError("file unreadable")
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["reload_document"](ctx, {"document": "d"})
    assert excinfo.value.code == VALIDATION_FAILED
    message = excinfo.value.message
    assert "closed" in message
    assert "reopening" in message
    assert "rollback" not in message.casefold()
    assert "d" not in ctx.App.documents  # the close really happened


def test_reload_document_does_not_reopen_replaced_file_after_close(tmp_path, monkeypatch):
    ctx = FakeCtx(tmp_path)
    path = ctx.allowed_root / "Existing.FCStd"
    doc = FakeDoc("d", file_name=ctx.write_file(path, "v1"), modified=True)
    ctx.add_document(doc)
    arguments = {"document": "d"}
    ctx.approved_target = documents.preflight(ctx, "reload_document", arguments)
    close_document = ctx.App.closeDocument

    def close_and_replace(name):
        close_document(name)
        ctx.write_file(path, "v2")

    monkeypatch.setattr(ctx.App, "closeDocument", close_and_replace)
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["reload_document"](ctx, arguments)
    assert excinfo.value.code == CONSENT_DENIED
    assert "was closed" in excinfo.value.message
    assert ctx.App.calls == [("closeDocument", "d")]


def test_reload_document_unsaved_scratch_is_actionable(tmp_path):
    ctx = FakeCtx(tmp_path)
    doc = FakeDoc("scratch", objects=[object()], modified=False)
    ctx.add_document(doc)
    with pytest.raises(ToolError) as excinfo:
        documents.HANDLERS["reload_document"](ctx, {"document": "scratch"})
    assert excinfo.value.code == VALIDATION_FAILED
    assert ctx.App.calls == []


# ---------------------------------------------------------------------------
# Tool definitions sanity.
# ---------------------------------------------------------------------------


def test_definitions_are_finite_and_bound():
    from mcp_server.protocol import check_schema

    for definition in documents.TOOL_DEFINITIONS:
        check_schema(definition["inputSchema"])
        check_schema(definition["outputSchema"])
        assert definition["inputSchema"]["additionalProperties"] is False
        assert definition["outputSchema"]["additionalProperties"] is False


@pytest.mark.parametrize("operation", ["open_document", "reload_document"])
def test_isolated_document_checks_archive_before_open_or_close(tmp_path, monkeypatch, operation):
    ctx = FakeCtx(tmp_path)
    ctx.isolated_session = True
    path = ctx.write_file(ctx.allowed_root / "Existing.FCStd")
    ctx.add_document(FakeDoc("previous", file_name=path))
    arguments = {"path": path} if operation == "open_document" else {"document": "previous"}
    ctx.approved_target = documents.preflight(ctx, operation, arguments)

    def reject(_path):
        assert ctx.App.calls == []
        raise ToolError(PATH_NOT_ALLOWED, "A self-contained document is required.")

    monkeypatch.setattr(documents, "check_fcstd_links", reject)
    with pytest.raises(ToolError, match="self-contained"):
        documents.HANDLERS[operation](ctx, arguments)
    assert ctx.App.calls == []


@pytest.mark.parametrize("operation", ["open_document", "reload_document"])
def test_failed_isolated_claim_cleans_new_documents_and_preserves_error(
    tmp_path, monkeypatch, operation
):
    ctx = FakeCtx(tmp_path)
    ctx.isolated_session = True
    path = ctx.write_file(ctx.allowed_root / "Existing.FCStd")
    ctx.add_document(FakeDoc("keep"))
    if operation == "reload_document":
        ctx.add_document(FakeDoc("previous", file_name=path))
    arguments = {"path": path} if operation == "open_document" else {"document": "previous"}
    ctx.approved_target = documents.preflight(ctx, operation, arguments)
    monkeypatch.setattr(documents, "check_fcstd_links", lambda _path: None)

    def reject_claim(doc):
        assert doc.Name == "existing"
        ctx.add_document(FakeDoc("introduced"))
        raise ToolError(
            PATH_NOT_ALLOWED, "Cross-document link.", {"reason": "cross_document_links"}
        )

    ctx.claim_opened_document = reject_claim
    with pytest.raises(ToolError) as result:
        documents.HANDLERS[operation](ctx, arguments)
    assert result.value.code == PATH_NOT_ALLOWED
    assert result.value.details["reason"] == "cross_document_links"
    assert result.value.details["removedFailedOpenDocuments"] == ["existing", "introduced"]
    assert set(ctx.App.documents) == {"keep"}
    if operation == "reload_document":
        assert result.value.details["closedDocument"] == "previous"


def test_failed_load_reports_only_documents_actually_removed(tmp_path, monkeypatch):
    ctx = FakeCtx(tmp_path)
    path = ctx.write_file(ctx.allowed_root / "Existing.FCStd")
    ctx.isolated_session = True
    args = {"path": path}
    ctx.approved_target = documents.preflight(ctx, "open_document", args)
    monkeypatch.setattr(documents, "check_fcstd_links", lambda _path: None)

    def refuse_claim(_doc):
        ctx.add_document(FakeDoc("remaining"))
        raise ToolError(PATH_NOT_ALLOWED, "Model claim refused.")

    ctx.claim_opened_document = refuse_claim
    close_document = ctx.App.closeDocument

    def close(name):
        if name == "remaining":
            raise OSError("document is busy")
        close_document(name)

    monkeypatch.setattr(ctx.App, "closeDocument", close)
    with pytest.raises(ToolError) as error:
        documents.HANDLERS["open_document"](ctx, args)
    assert error.value.details["removedFailedOpenDocuments"] == ["existing"]
    assert error.value.details["remainingFailedOpenDocuments"] == ["remaining"]
    assert "document is busy" in error.value.details["cleanupFailures"][0]
