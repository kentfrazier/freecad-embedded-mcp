"""Headless contracts for named-session file and model validation."""

import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

ADDON_DIR = Path(__file__).resolve().parents[1] / "addon" / "FreeCADMCP"
if str(ADDON_DIR) not in sys.path:
    sys.path.insert(0, str(ADDON_DIR))

from mcp_server import agent_documents
from mcp_server.protocol import PATH_NOT_ALLOWED, VALIDATION_FAILED, ToolError


@pytest.mark.parametrize("gui_metadata", [False, True])
def test_archive_link_metadata_is_checked(tmp_path, gui_metadata):
    archive_path = tmp_path / "model.FCStd"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("Document.xml", '<Document><XLink file=""/></Document>')
        if gui_metadata:
            archive.writestr("GuiDocument.xml", '<Document><XLink file="other.FCStd"/></Document>')
    if gui_metadata:
        with pytest.raises(ToolError) as result:
            agent_documents.check_fcstd_links(str(archive_path))
        assert result.value.details == {"reason": "cross_document_links"}
    else:
        agent_documents.check_fcstd_links(str(archive_path))


@pytest.mark.parametrize("problem", ["missing", "malformed", "invalid_zip", "oversized"])
def test_invalid_archive_validation_has_a_stable_reason(tmp_path, monkeypatch, problem):
    archive_path = tmp_path / "model.FCStd"
    if problem == "invalid_zip":
        archive_path.write_text("invalid archive")
    else:
        with ZipFile(archive_path, "w") as archive:
            if problem != "missing":
                archive.writestr(
                    "Document.xml", "<Document" if problem == "malformed" else "<Doc/>"
                )
    if problem == "oversized":
        monkeypatch.setattr(agent_documents, "_MAX_DOCUMENT_XML", 4)
    with pytest.raises(ToolError) as result:
        agent_documents.check_fcstd_links(str(archive_path))
    assert result.value.code == VALIDATION_FAILED
    assert result.value.details == {"reason": "invalid_document_archive"}


def test_archive_reader_handles_truncated_metadata(tmp_path, monkeypatch):
    archive_path = tmp_path / "model.FCStd"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("Document.xml", "<Document/>")

    def refused(_stream):
        raise EOFError("incomplete XML stream")

    monkeypatch.setattr(agent_documents, "_check_link_xml", refused)
    with pytest.raises(ToolError) as result:
        agent_documents.check_fcstd_links(str(archive_path))
    assert result.value.code == VALIDATION_FAILED


def test_link_metadata_reader_caps_actual_decompressed_input(monkeypatch):
    monkeypatch.setattr(agent_documents, "_MAX_DOCUMENT_XML", 8)
    with pytest.raises(ToolError, match="too large"):
        agent_documents._check_link_xml(BytesIO(b"<Document/>"))


def test_live_links_allow_empty_lists_and_refuse_external_owners():
    doc = SimpleNamespace(Objects=[])
    obj = SimpleNamespace(InList=None, OutList=[SimpleNamespace(Document=doc)])
    doc.Objects.append(obj)
    agent_documents.check_document_links(doc)

    obj.OutList.append(SimpleNamespace(Document=object()))
    with pytest.raises(ToolError) as result:
        agent_documents.check_document_links(doc)
    assert result.value.details == {"reason": "cross_document_links"}


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("edit_parameters", {"expressions": [{"property": "Length", "expression": "1 mm"}]}),
        ("edit_sketch", {"setExpressions": [{"expression": "1 mm"}]}),
        ("create_feature", {"parameters": {"length": {"expression": "1 mm"}}}),
        ("edit_feature", {"parameters": {"transformations": [{"length": {"expression": "1 mm"}}]}}),
        ("create_object", {"properties": {"cells": {"A1": "=1+1"}}}),
        ("edit_object", {"properties": {"cells": {"A1": " =1+1"}}}),
        ("create_objects", {"entries": [{"properties": {"cells": {"A1": "=1+1"}}}]}),
        ("edit_objects", {"edits": [{"properties": {"cells": {"A1": "=1+1"}}}]}),
    ],
)
def test_agent_session_refuses_submitted_expressions(name, arguments):
    with pytest.raises(ToolError) as result:
        agent_documents.check_session_arguments(name, arguments)
    assert result.value.code == PATH_NOT_ALLOWED
    assert result.value.details == {
        "reason": "session_expressions_disabled",
        "nextAction": "use_literal_values",
    }


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("edit_parameters", {"clear_expressions": ["Length"]}),
        ("edit_sketch", {"setExpressions": [{"expression": None}]}),
        ("edit_feature", {"parameters": {"transformations": [{"length": 1}]}}),
        ("edit_objects", {"edits": [{"properties": {"cells": {"A1": "text"}}}]}),
    ],
)
def test_agent_session_keeps_literal_edits_and_expression_clearing(name, arguments):
    agent_documents.check_session_arguments(name, arguments)


def test_truncated_native_archive_returns_a_validation_error(tmp_path):
    path = tmp_path / "truncated.FCStd"
    with ZipFile(path, "w") as archive:
        archive.writestr("Document.xml", "<Document/>")
    with path.open("r+b") as archive:
        archive.truncate(path.stat().st_size // 2)
    with pytest.raises(ToolError) as error:
        agent_documents.check_fcstd_links(str(path))
    assert error.value.code == VALIDATION_FAILED
    assert error.value.details == {"reason": "invalid_document_archive"}
