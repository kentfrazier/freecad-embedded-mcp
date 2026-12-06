"""Shared loader for the recorded native FreeCAD contract.

AGENTS.md deviation note: this non-collected helper module exists because
many test files must load the same record; a shared import-time binding
is the documented allowed exception to the per-file convention.
"""

from __future__ import annotations

import json
from pathlib import Path

_DIR = Path(__file__).resolve().parent
CONTRACT: dict = json.loads((_DIR / "native_contract.json").read_text(encoding="utf-8"))
CONTRACT_26_3: dict = json.loads((_DIR / "native_contract_26_3.json").read_text(encoding="utf-8"))

#: Every probe name the verification run must capture (Phase 3 list).
REQUIRED: tuple[str, ...] = (
    "server.version",
    "shape.null_attributes",
    "shape.check",
    "attachment.properties",
    "geometry.attributes",
    "geometry.getConstruction",
    "constraint.attributes",
    "constraint.forms",
    "solver.attributes",
    "setDatum.string",
    "setDatum.quantity",
    "object.property_status",
    "mesh.pipeline",
    "part.read",
    "gui.selection",
    "qt.signals",
    "fem.objects",
    "feature.helix",
    "feature.primitives",
    "feature.subshape_binder",
    "feature.multi_transform",
    "feature.scaled",
    "feature.datum_point",
    "hole.thread_enums",
    "view.camera",
    "view.clipping",
    "measure.difference",
    "feature.delete_reroute",
    "gui.edit_session",
    "feature.write_expectations",
    "doc.lifecycle",
)


def probe(name: str) -> dict:
    """Return the raw recorded probe payload; KeyError when absent."""

    return CONTRACT["probes"][name]
