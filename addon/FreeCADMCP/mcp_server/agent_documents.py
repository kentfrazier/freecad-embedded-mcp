"""Keep native document dependencies within the scope of isolated tool calls."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from mcp_server.protocol import PATH_NOT_ALLOWED, VALIDATION_FAILED, ToolError

_MAX_DOCUMENT_XML = 64 * 1024 * 1024
_EXTERNAL_LINK_MESSAGE = "Agent sessions require models without cross-document links."


def check_fcstd_links(path: str) -> None:
    """Check native link metadata before FreeCAD can load linked documents."""
    try:
        with ZipFile(path) as archive:
            for name in ("Document.xml", "GuiDocument.xml"):
                members = [member for member in archive.infolist() if member.filename == name]
                if not members and name == "GuiDocument.xml":
                    continue
                if len(members) != 1 or members[0].file_size > _MAX_DOCUMENT_XML:
                    raise ToolError(VALIDATION_FAILED, f"Cannot verify {name} in the FCStd file.")
                with archive.open(members[0]) as xml:
                    for _, element in ElementTree.iterparse(xml):
                        if element.tag == "XLink" and element.get("file"):
                            raise ToolError(PATH_NOT_ALLOWED, _EXTERNAL_LINK_MESSAGE)
                        element.clear()
    except (BadZipFile, ElementTree.ParseError, OSError, RuntimeError, NotImplementedError) as exc:
        raise ToolError(VALIDATION_FAILED, "Cannot verify the FCStd file's link metadata.") from exc


def check_document_links(doc: Any) -> None:
    """Check live links too, including ones added by the desktop operator."""
    for obj in doc.Objects:
        for name in ("InList", "OutList"):
            for linked in getattr(obj, name, ()):
                if linked.Document is not doc:
                    raise ToolError(PATH_NOT_ALLOWED, _EXTERNAL_LINK_MESSAGE)


def check_session_arguments(name: str, args: dict) -> None:
    """Refuse submitted formulas that FreeCAD can evaluate in its shared process."""
    if name == "edit_parameters":
        submitted = bool(args.get("expressions"))
    elif name == "edit_sketch":
        submitted = any(row.get("expression") for row in args.get("setExpressions") or ())
    elif name in {"create_feature", "edit_feature"}:
        submitted = any(
            isinstance(value, dict) and "expression" in value
            for value in (args.get("parameters") or {}).values()
        )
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
            PATH_NOT_ALLOWED, "Submitted FreeCAD expressions require shared access mode."
        )
