"""Keep native document dependencies within the scope of isolated tool calls."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

try:
    from lzma import LZMAError
except ImportError:  # optional in bundled Python builds
    _LZMA_ERRORS = ()
else:
    _LZMA_ERRORS = (LZMAError,)

try:
    from zlib import error as DeflateError
except ImportError:  # zipfile also allows interpreters without zlib
    _DEFLATE_ERRORS = ()
else:
    _DEFLATE_ERRORS = (DeflateError,)

from mcp_server.protocol import PATH_NOT_ALLOWED, VALIDATION_FAILED, ToolError

_MAX_DOCUMENT_XML = 64 * 1024 * 1024
_EXTERNAL_LINK_MESSAGE = "Agent sessions require models without cross-document links."


def _cross_document_links() -> ToolError:
    return ToolError(PATH_NOT_ALLOWED, _EXTERNAL_LINK_MESSAGE, {"reason": "cross_document_links"})


def _invalid_link_metadata(message: str) -> ToolError:
    return ToolError(VALIDATION_FAILED, message, {"reason": "invalid_document_archive"})


def _check_link_xml(stream: Any) -> None:
    """Bound decompressed input while checking native link metadata."""
    parser = ElementTree.XMLPullParser(events=("end",))
    remaining = _MAX_DOCUMENT_XML
    while chunk := stream.read(min(65536, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            raise _invalid_link_metadata("The FCStd document metadata is too large to verify.")
        parser.feed(chunk)
        for _, element in parser.read_events():
            if element.tag == "XLink" and element.get("file"):
                raise _cross_document_links()
            element.clear()
    parser.close()


def check_fcstd_links(path: str) -> None:
    """Check native link metadata before FreeCAD can load linked documents."""
    try:
        with ZipFile(path) as archive:
            for name in ("Document.xml", "GuiDocument.xml"):
                members = [member for member in archive.infolist() if member.filename == name]
                if not members and name == "GuiDocument.xml":
                    continue
                if len(members) != 1 or members[0].file_size > _MAX_DOCUMENT_XML:
                    raise _invalid_link_metadata(f"Cannot verify {name} in the FCStd file.")
                with archive.open(members[0]) as xml:
                    _check_link_xml(xml)
    except (
        BadZipFile,
        ElementTree.ParseError,
        OSError,
        RuntimeError,
        NotImplementedError,
        EOFError,
        ValueError,
        *_DEFLATE_ERRORS,
        *_LZMA_ERRORS,
    ) as exc:
        raise _invalid_link_metadata("Cannot verify the FCStd file's link metadata.") from exc


def check_document_links(doc: Any) -> None:
    """Check live links too, including ones added by the desktop operator."""
    for obj in doc.Objects or ():
        for name in ("InList", "OutList"):
            for linked in getattr(obj, name, None) or ():
                if getattr(linked, "Document", None) is not doc:
                    raise _cross_document_links()


def _has_expression(value: Any) -> bool:
    """Check scalar inputs, including the nested steps of a feature."""
    if isinstance(value, Mapping):
        return any(
            (key == "expression" and item is not None) or _has_expression(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_has_expression(item) for item in value)
    return False


def check_session_arguments(name: str, args: dict) -> None:
    """Refuse submitted formulas that FreeCAD can evaluate in its shared process."""
    if name == "edit_parameters":
        submitted = bool(args.get("expressions"))
    elif name == "edit_sketch":
        submitted = any(row.get("expression") for row in args.get("setExpressions") or ())
    elif name in {"create_feature", "edit_feature"}:
        submitted = _has_expression(args.get("parameters"))
    else:
        if name in {"create_object", "edit_object"}:
            rows = (args,)
        elif name == "create_objects":
            rows = args["entries"]
        elif name == "edit_objects":
            rows = args["edits"]
        else:
            return

        def has_formula(row: dict) -> bool:
            cells = (row.get("properties") or {}).get("cells")
            return isinstance(cells, Mapping) and any(
                isinstance(cell, str) and cell.lstrip().startswith("=") for cell in cells.values()
            )

        submitted = any(has_formula(row) for row in rows)
    if submitted:
        raise ToolError(
            PATH_NOT_ALLOWED,
            "Submitted expressions and formulas are disabled in separate agent sessions.",
            {"reason": "session_expressions_disabled", "nextAction": "use_literal_values"},
        )
