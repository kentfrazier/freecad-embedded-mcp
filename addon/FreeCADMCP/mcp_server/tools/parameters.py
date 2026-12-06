"""``edit_parameters`` tool: expressions, dynamic renames and added properties.

One tool, three change kinds, applied atomically inside the shared mutation
gate (``object_validation.mutation``): add new dynamic properties, rename
dynamic properties, and register expressions with ``setExpression``. The
mutation gate opens its own transaction, recomputes, validates the edited
object plus every recomputed dependent, commits on success and aborts with a
rollback on any failure — so an invalid change leaves the document exactly
as it was.

Validation order (nothing mutates before all of it passes):

1. Every ``add`` entry: name shape, duplicate/collision check against the
   object's existing properties, known property type, per-type value shape.
2. Every ``rename`` pair: the source must be an existing property, the
   target name must be free (not colliding with existing, added or other
   renamed-to names), and neither source nor expression targets may be
   read-only. Renames are for *dynamic* properties: FreeCAD 1.1 exposes no
   Python is-dynamic query, so the enforcement is real but deferred —
   ``renameProperty`` itself refuses built-in properties inside the
   transaction, the mutation gate catches that and rolls the whole operation
   back (reported limitation, verified as atomic).
3. Every ``expression`` key: must be a final (post-rename) property name and
   must not be read-only. Expression values are FreeCAD expression strings;
   an expression that references something invalid fails the recompute
   inside the gate and rolls back.

Expression keys are matched against the final property set (adds applied
first, then renames, then expressions). FreeCAD's rename propagates through
existing expressions via its expression-engine rename visitor, so renaming a
property does not silently break references; any breakage that does occur
fails the recompute and rolls back.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any

from .. import topology_query as tq
from ..object_validation import (
    check_file_property,
    geometry_report,
    mutation,
    preflight_expectations,
)
from ..protocol import VALIDATION_FAILED, ToolError
from ..tool_contracts import (
    _BOUNDS_TOLERANCE,
    _DEFAULT_BOUNDS_TOLERANCE,
    _EXPECTATION_RESULTS,
    _EXPECTED_BOUNDS,
    _EXPECTED_GENERATION,
    _EXPECTED_SOLIDS,
    _GEOMETRY_REPORT,
    EXPECTATION_PROPERTIES,
    INCLUDE_MATERIAL_CHANGE,
    require_expected_generation,
)
from .feature_contracts import check_workload
from .material_change import MATERIAL_CHANGES_SCHEMA

# Property types accepted for ``add``; the FreeCAD-level
# ``supportedProperties()`` check below additionally guards at runtime.
_PROPERTY_TYPES: tuple[str, ...] = (
    "App::PropertyBool",
    "App::PropertyInteger",
    "App::PropertyFloat",
    "App::PropertyString",
    "App::PropertyLength",
    "App::PropertyDistance",
    "App::PropertyAngle",
    "App::PropertyVector",
    "App::PropertyColor",
    "App::PropertyStringList",
    "App::PropertyFloatList",
    "App::PropertyIntegerList",
)

_MAX_NAME_LENGTH = 100
_MAX_ADDS = 32
_MAX_LIST_ITEMS = 1024
_GROUP = "Parameters"
_DOC = "Added by freecad-mcp edit_parameters."

_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_UNITS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["length", "volume", "tolerance"],
    "properties": {
        "length": {"type": "string"},
        "volume": {"type": "string"},
        "tolerance": {"type": "string"},
    },
}

TOOL_DEFINITIONS: list[dict[str, Any]] = []
HANDLERS: dict[str, Callable[[Any, dict[str, Any]], Any]] = {}

# Keys whose edit-mode status makes the property read-only to MCP.
_READ_ONLY_MODES = frozenset({"ReadOnly", "Immutable"})
_EXPRESSION_CONTAINER_ROOTS = frozenset({"AttachmentOffset", "Placement"})


# ---------------------------------------------------------------------------
# Input schema fragments.
# ---------------------------------------------------------------------------

_VALUE_SCHEMA: dict[str, Any] = {
    "type": ["boolean", "integer", "number", "string", "array"],
    "items": {"type": ["boolean", "integer", "number", "string"]},
    "maxItems": _MAX_LIST_ITEMS,
    "description": "Initial value; its shape must match the property type.",
}

_PROPERTY_ADD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "minLength": 1,
            "maxLength": _MAX_NAME_LENGTH,
            "description": "New dynamic property name (identifier-shaped).",
        },
        "type": {
            "type": "string",
            "enum": list(_PROPERTY_TYPES),
        },
        "value": _VALUE_SCHEMA,
    },
    "required": ["name", "type"],
    "additionalProperties": False,
}


def _definition() -> dict[str, Any]:
    """Build the edit_parameters tool definition with its wire schemas."""
    return {
        "name": "edit_parameters",
        "description": (
            "Edit one object's parameters atomically: add dynamic properties, "
            "rename dynamic properties (built-in properties cannot be renamed "
            "and are rejected), register FreeCAD expressions with "
            "setExpression, and remove existing expressions with "
            "clear_expressions (setExpression(prop, None)). All names, types "
            "and value shapes are validated before anything changes; the "
            "changes then run inside the shared mutation gate so a failing "
            "recompute, a failed property operation or an invalid expression "
            "reference rolls the whole operation back. Expression keys and "
            "clear_expressions names are final (post-rename) property names. "
            "Recomputed dependents are validated, not just the edited object. "
            'response_detail defaults to "compact"; "full" also returns '
            "the pre-edit geometry report. Every result includes the post-edit "
            "bodyReport and units in millimetres, cubic millimetres, and millimetres."
            " Pass expected_generation to refuse a plan made against a stale"
            " document, expected_solids/expected_bounds/bounds_tolerance to state"
            " the post-edit contract, and expected_volume (inclusive mm3 range)"
            " and expected_topology_counts (query-count ranges) to prove the"
            " result without an image; a miss rolls the edit back, and passed"
            " checks return expectationResults. include_material_change adds"
            " materialChanges with the added and removed volume and bounds."
        ),
        "inputSchema": {
            "type": "object",
            "$defs": {"property_add": _PROPERTY_ADD_SCHEMA, **tq.QUERY_DEFS},
            "properties": {
                "document": {"type": "string", "minLength": 1},
                "object": {"type": "string", "minLength": 1},
                "response_detail": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                },
                "expected_generation": _EXPECTED_GENERATION,
                "expected_solids": _EXPECTED_SOLIDS,
                "expected_bounds": _EXPECTED_BOUNDS,
                "bounds_tolerance": _BOUNDS_TOLERANCE,
                **EXPECTATION_PROPERTIES,
                "include_material_change": INCLUDE_MATERIAL_CHANGE,
                "expressions": {
                    "type": "object",
                    "additionalProperties": {"type": "string", "minLength": 1},
                    "description": ("Final property name -> FreeCAD expression string."),
                },
                "clear_expressions": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "maxItems": 64,
                    "description": ("Final property names whose expressions are removed."),
                },
                "rename": {
                    "type": "object",
                    "additionalProperties": {"type": "string", "minLength": 1},
                    "description": "Existing dynamic property name -> new name.",
                },
                "add": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/property_add"},
                    "maxItems": _MAX_ADDS,
                },
            },
            "required": ["document", "object"],
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "$defs": {
                "rename_pair": {
                    "type": "object",
                    "properties": {
                        "from": {"type": "string"},
                        "to": {"type": "string"},
                    },
                    "required": ["from", "to"],
                    "additionalProperties": False,
                },
                "geometryReport": _GEOMETRY_REPORT,
                "units": _UNITS,
                **tq.QUERY_DEFS,
            },
            "properties": {
                "document": {"type": "string", "minLength": 1},
                "generation": {"type": "integer", "minimum": 0},
                "object": {"type": "string", "minLength": 1},
                "added": {"type": "array", "items": {"type": "string"}},
                "renamed": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/rename_pair"},
                },
                "expressions": {"type": "array", "items": {"type": "string"}},
                "clearedExpressions": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "applied": {"type": "array", "items": {"type": "string"}},
                "bodyReport": {"$ref": "#/$defs/geometryReport"},
                "beforeReport": {"$ref": "#/$defs/geometryReport"},
                "units": {"$ref": "#/$defs/units"},
                "expectationResults": _EXPECTATION_RESULTS,
                "materialChanges": MATERIAL_CHANGES_SCHEMA,
            },
            "required": [
                "document",
                "generation",
                "object",
                "added",
                "renamed",
                "expressions",
                "clearedExpressions",
                "applied",
                "bodyReport",
                "units",
            ],
            "additionalProperties": False,
        },
    }


TOOL_DEFINITIONS = [_definition()]


# ---------------------------------------------------------------------------
# Validation (pure reads of the object; nothing mutates).
# ---------------------------------------------------------------------------


def _fail(message: str) -> ToolError:
    """Build the VALIDATION_FAILED ToolError used by every refusal here."""
    return ToolError(VALIDATION_FAILED, message)


def _check_name(name: Any, *, what: str) -> str:
    """Require a bounded identifier-shaped property name."""
    if not isinstance(name, str) or not _NAME_PATTERN.match(name):
        raise _fail(
            f"{what} must be an identifier (letters, digits, underscores; not "
            f"starting with a digit), got {name!r}"
        )
    if len(name) > _MAX_NAME_LENGTH:
        raise _fail(f"{what} must be at most {_MAX_NAME_LENGTH} characters")
    return name


def _expression_root(path: str) -> str | None:
    """Return the leading property name of an expression path, or None."""
    normalized = path[1:] if path.startswith(".") else path
    root = re.split(r"[.[]", normalized, maxsplit=1)[0]
    return root or None


def _check_type(prop_type: Any, obj: Any) -> str:
    """Validate a property type against the table and the object itself."""
    if not isinstance(prop_type, str) or prop_type not in _PROPERTY_TYPES:
        raise _fail(
            f"unsupported property type {prop_type!r}; supported types are "
            f"{', '.join(_PROPERTY_TYPES)}"
        )
    supported = getattr(obj, "supportedProperties", None)
    if callable(supported):
        try:
            known = list(supported())
        except Exception:
            known = None
        if known is not None and prop_type not in known:
            raise _fail(f"property type {prop_type!r} is not supported by this object")
    return prop_type


def _finite_number(value: Any) -> float | None:
    """Return a finite float, or None for non-numeric or non-finite values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _check_value_shape(prop_type: str, value: Any, name: str) -> None:
    """Reject value shapes that cannot be assigned to ``prop_type``."""

    def numbers(item: Any, count: int) -> None:
        """Require an exact-length list of finite numbers for vector shapes."""
        if not isinstance(value, list) or len(value) != count:
            raise _fail(
                f"property '{name}' of type {prop_type} needs a list of "
                f"{count} numbers, got {value!r}"
            )
        if any(_finite_number(item) is None for item in value):
            raise _fail(f"property '{name}' needs finite numbers, got {value!r}")

    if prop_type == "App::PropertyBool":
        if not isinstance(value, bool):
            raise _fail(f"property '{name}' of type {prop_type} needs a boolean")
        return
    if prop_type == "App::PropertyInteger":
        if isinstance(value, bool) or not isinstance(value, int):
            raise _fail(f"property '{name}' of type {prop_type} needs an integer")
        return
    if prop_type in (
        "App::PropertyFloat",
        "App::PropertyLength",
        "App::PropertyDistance",
        "App::PropertyAngle",
    ):
        if _finite_number(value) is None:
            raise _fail(f"property '{name}' of type {prop_type} needs a finite number")
        return
    if prop_type == "App::PropertyString":
        if not isinstance(value, str):
            raise _fail(f"property '{name}' of type {prop_type} needs a string")
        return
    if prop_type == "App::PropertyVector":
        numbers(value, 3)
        return
    if prop_type == "App::PropertyColor":
        if not isinstance(value, list) or len(value) not in (3, 4):
            raise _fail(
                f"property '{name}' of type {prop_type} needs [r, g, b(, a)], got {value!r}"
            )
        if any(_finite_number(item) is None for item in value):
            raise _fail(f"property '{name}' needs finite color components")
        return
    # List types.
    if not isinstance(value, list) or len(value) > _MAX_LIST_ITEMS:
        raise _fail(
            f"property '{name}' of type {prop_type} needs an array of at most "
            f"{_MAX_LIST_ITEMS} items"
        )
    if prop_type == "App::PropertyStringList":
        if any(not isinstance(item, str) for item in value):
            raise _fail(f"property '{name}' needs an array of strings")
        return
    if prop_type == "App::PropertyIntegerList":
        if any(isinstance(item, bool) or not isinstance(item, int) for item in value):
            raise _fail(f"property '{name}' needs an array of integers")
        return
    if prop_type == "App::PropertyFloatList":
        if any(_finite_number(item) is None for item in value):
            raise _fail(f"property '{name}' needs an array of finite numbers")
        return
    raise _fail(f"property type {prop_type!r} has no value shape rule")


def _editor_modes(obj: Any, name: str) -> list[str]:
    """Return a property's editor modes, tolerating missing or failing getters."""
    editor_mode = getattr(obj, "getEditorMode", None)
    if not callable(editor_mode):
        return []
    try:
        modes = editor_mode(name)
    except Exception:
        return []
    if isinstance(modes, str):
        return [modes]
    try:
        return [str(mode) for mode in modes]
    except Exception:
        return []


def _reject_read_only(obj: Any, name: str, *, what: str) -> None:
    """Refuse targets whose editor modes make the property read-only."""
    modes = _editor_modes(obj, name)
    blocked = sorted(_READ_ONLY_MODES.intersection(modes))
    if blocked:
        raise _fail(
            f"{what} targets read-only property '{name}' (editor mode: {', '.join(blocked)})"
        )


def _reject_expression_read_only(obj: Any, path: str, root: str | None, *, what: str) -> None:
    """Refuse expression targets whose root or path property is read-only.

    Container roots such as Placement and AttachmentOffset are exempt
    from the root check.
    """
    normalized_path = path[1:] if path.startswith(".") else path
    if root == normalized_path:
        _reject_read_only(obj, root, what=what)
        return
    _reject_read_only(obj, path, what=what)
    if root is not None and root != path and root not in _EXPRESSION_CONTAINER_ROOTS:
        _reject_read_only(obj, root, what=what)


def _validate_all(obj: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    """Validate every requested change up front; return the ordered plan."""

    expressions = arguments.get("expressions") or {}
    rename = arguments.get("rename") or {}
    add = arguments.get("add") or []

    if not isinstance(expressions, dict) or not isinstance(rename, dict):
        raise _fail("expressions and rename must be objects")
    if not isinstance(add, list) or len(add) > _MAX_ADDS:
        raise _fail(f"add must be an array of at most {_MAX_ADDS} entries")

    existing = [str(name) for name in (getattr(obj, "PropertiesList", None) or ())]
    existing_set = set(existing)

    # 1. Adds: names, collisions, types, value shapes.
    added_names: list[str] = []
    added_values: dict[str, Any] = {}
    for entry in add:
        if not isinstance(entry, dict):
            raise _fail("every add entry must be an object with name and type")
        name = _check_name(entry.get("name"), what="add name")
        if name in existing_set:
            raise _fail(
                f"add collides with existing property '{name}' on "
                f"'{getattr(obj, 'Name', '<unknown>')}'"
            )
        if name in added_names:
            raise _fail(f"add lists property '{name}' twice")
        prop_type = _check_type(entry.get("type"), obj)
        if "value" in entry and entry["value"] is not None:
            _check_value_shape(prop_type, entry["value"], name)
            added_values[name] = entry["value"]
        added_names.append(name)

    # 2. Renames: existing source, free target, collisions, read-only.
    rename_pairs: list[tuple[str, str]] = []
    renamed_to: set[str] = set()
    for old, new in rename.items():
        _check_name(old, what="rename source")
        _check_name(new, what="rename target")
        if old not in existing_set:
            raise _fail(
                f"rename source '{old}' is not an existing property of "
                f"'{getattr(obj, 'Name', '<unknown>')}'"
            )
        if old == new:
            raise _fail(f"rename '{old}' -> '{new}' changes nothing")
        if new in existing_set:
            raise _fail(f"rename target '{new}' collides with an existing property")
        if new in added_names:
            raise _fail(f"rename target '{new}' collides with an added property")
        if new in renamed_to:
            raise _fail(f"two renames target the same new name '{new}'")
        _reject_read_only(obj, old, what="rename")
        rename_pairs.append((old, new))
        renamed_to.add(new)

    # 3. Expressions: final (post-rename), writable, non-file-backed targets.
    final_names = existing_set.union(added_names).union(renamed_to)
    final_names.difference_update(old for old, _new in rename_pairs)
    original_names = {new: old for old, new in rename_pairs}
    expression_pairs: list[tuple[str, str]] = []
    for prop, expression in expressions.items():
        if not isinstance(prop, str) or not isinstance(expression, str):
            raise _fail("expressions must map property names to strings")
        root = _expression_root(prop)
        if prop in rename or root in rename:
            raise _fail(
                f"expression key '{prop}' uses a renamed-away name; use the "
                "final (post-rename) property name"
            )
        if prop not in final_names and root not in final_names:
            raise _fail(
                f"expression key '{prop}' is not a property of "
                f"'{getattr(obj, 'Name', '<unknown>')}' after the requested changes"
            )
        if not expression.strip():
            raise _fail(f"expression for '{prop}' must be a non-empty string")
        _reject_expression_read_only(obj, prop, root, what="expression")
        target_name = root if root in final_names else prop
        original_name = original_names.get(target_name, target_name)
        if original_name in existing_set:
            check_file_property(obj, obj, original_name)
        expression_pairs.append((prop, expression))

    # 4. Clears: final (post-rename) names, not paired with a set, unique.
    requested_clears = arguments.get("clear_expressions") or []
    if not isinstance(requested_clears, list) or len(requested_clears) > 64:
        raise _fail("clear_expressions must be an array of at most 64 names")
    clears: list[str] = []
    for prop in requested_clears:
        if not isinstance(prop, str):
            raise _fail("clear_expressions must contain property names")
        root = _expression_root(prop)
        if prop in rename or root in rename:
            raise _fail(
                f"clear_expressions name '{prop}' uses a renamed-away name; use "
                "the final (post-rename) property name"
            )
        if prop not in final_names and root not in final_names:
            raise _fail(
                f"clear_expressions name '{prop}' is not a property of "
                f"'{getattr(obj, 'Name', '<unknown>')}' after the requested changes"
            )
        if prop in expressions:
            raise _fail(
                f"property '{prop}' cannot be cleared and given an expression in the same request"
            )
        if prop in clears:
            raise _fail(f"clear_expressions lists property '{prop}' twice")
        _reject_expression_read_only(obj, prop, root, what="clear_expressions")
        clears.append(prop)

    return {
        "added_entries": add,
        "added_names": added_names,
        "added_values": added_values,
        "renames": rename_pairs,
        "expressions": expression_pairs,
        "clears": clears,
    }


def _edit_parameters(ctx: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    """Handle edit_parameters: validate up front, apply inside the mutation gate."""
    doc = ctx.require_document(arguments["document"])
    obj = ctx.require_object(doc, arguments["object"])
    require_expected_generation(
        ctx,
        doc,
        arguments,
        message="document changed since inspection; re-run inspect_objects",
        next_tool="inspect_objects",
    )

    plan = _validate_all(obj, arguments)
    # The optional write-time volume range, in mm3.
    expected_volume = arguments.get("expected_volume")
    # The optional write-time topology count checks.
    expected_topology_counts = arguments.get("expected_topology_counts")
    # Malformed or over-limit expectations are refused before any effect.
    preflight_expectations(None, expected_volume, expected_topology_counts)

    expected_solids = arguments.get("expected_solids")
    expected_bounds = arguments.get("expected_bounds")
    bounds_tolerance = arguments.get("bounds_tolerance")
    if bounds_tolerance is None:
        bounds_tolerance = _DEFAULT_BOUNDS_TOLERANCE

    before_report: dict[str, Any] = {}

    def capture_baseline() -> int | None:
        """Capture the pre-edit report after the mutation idle gate."""

        report = geometry_report(obj)
        before_report.update(report)
        return report["solid_count"] if expected_solids is None else expected_solids

    # Material baselines exist only when requested and precede the transaction.
    from .material_change import capture_material_baselines, report_material_changes

    material_pairs = capture_material_baselines(ctx, doc, arguments, [(str(obj.Name), obj)])
    outcome: dict[str, Any] = {}
    with mutation(
        ctx,
        doc,
        "edit_parameters",
        [obj],
        expected_solids=capture_baseline,
        expected_bounds=expected_bounds,
        expected_volume=expected_volume,
        expected_topology_counts=expected_topology_counts,
        bounds_tolerance=float(bounds_tolerance),
        outcome=outcome,
        check_workload=check_workload,
    ) as applied:
        for entry in plan["added_entries"]:
            obj.addProperty(entry["type"], entry["name"], _GROUP, _DOC)
            applied.append(f"add:{entry['name']}")
            value = plan["added_values"].get(entry["name"])
            if value is not None:
                setattr(obj, entry["name"], value)
        for old, new in plan["renames"]:
            obj.renameProperty(old, new)
            applied.append(f"rename:{old}->{new}")
        for prop in plan["clears"]:
            obj.setExpression(prop, None)
            applied.append(f"clear:{prop}")
        for prop, expression in plan["expressions"]:
            obj.setExpression(prop, expression)
            applied.append(f"expression:{prop}")

    result = {
        "document": str(doc.Name),
        "generation": int(ctx.document_generation(doc)),
        "object": str(obj.Name),
        "added": plan["added_names"],
        "renamed": [{"from": old, "to": new} for old, new in plan["renames"]],
        "expressions": [prop for prop, _expression in plan["expressions"]],
        "clearedExpressions": list(plan["clears"]),
        "applied": list(applied),
        "bodyReport": outcome["reports"][str(obj.Name)],
        "units": {"length": "mm", "volume": "mm3", "tolerance": "mm"},
    }
    if "expectationResults" in outcome:
        result["expectationResults"] = outcome["expectationResults"]
    if material_pairs is not None:
        result["materialChanges"] = report_material_changes(material_pairs)
    if str(arguments.get("response_detail") or "compact") == "full":
        result["beforeReport"] = before_report
    return result


HANDLERS = {"edit_parameters": _edit_parameters}
