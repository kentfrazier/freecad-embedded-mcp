"""Mutation gate and post-recompute validity checks for MCP v2 tools.

The validity logic is carried over verbatim from
``rpc_server/object_validation.py`` (issue #110 semantics: Invalid/Error/
Touched states are rejected even when ``isValid()`` reports true, and
shapeless objects stay valid). On top of it this module provides:

- ``geometry_report``: a finite, JSON-safe shape report with the shared
  one-solid and positive-volume contract.
- ``check_file_property``: the shared write guard for file-backed properties.
- ``mutation``: the transaction contextmanager every mutating tool enters.
  It never nests inside a user transaction, opens its own transaction,
  recomputes, validates the affected objects *and* their recomputed
  dependents — dependents already valid before the mutation keep their
  observed solid count as the solid contract, new or previously
  invalid/shapeless dependents use the default one-solid contract — and
  commits on success, aborting with an explicit rollback diagnostic on
  any failure.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from . import topology_query as tq
from .protocol import VALIDATION_FAILED, ToolError
from .tool_contracts import MAX_COUNT_CHECKS_PER_TARGET, MAX_COUNT_QUERIES_PER_OPERATION

_FAILED_STATES = {"invalid", "error", "touched"}

# Bounds that keep the gate cheap and its diagnostics JSON-safe.
_MAX_DEPENDENTS = 256
_MAX_DIAGNOSTICS = 16

_FILE_PROPERTY_TYPES = {"PropertyFile", "PropertyFileIncluded", "PropertyPath", "PropertyDir"}
# Native string properties used for file I/O by FreeCAD 1.1:
# Part import features and Mesh::Export in execute(), Inventor in
# ViewProviderInventorObject::updateData(), and VRML in SaveDocFile().
_NATIVE_FILE_PROPERTIES = {
    "FileName": (
        "App::InventorObject",
        "Mesh::Export",
        "Part::CurveNet",
        "Part::ImportBrep",
        "Part::ImportIges",
        "Part::ImportStep",
    ),
    # The Inventor scene parser can load external files referenced by the buffer.
    "Buffer": ("App::InventorObject",),
    "Urls": ("App::VRMLObject",),
    "Resources": ("App::VRMLObject",),
}


def check_file_property(obj: Any, holder: Any, prop: str) -> str:
    """Require native type metadata and refuse properties that drive file I/O."""
    field = prop if holder is obj else f"ViewObject.{prop}"
    name = str(getattr(obj, "Name", "<unknown>"))
    try:
        ptype = holder.getTypeIdOfProperty(prop)
    except Exception:
        ptype = None
    if not isinstance(ptype, str) or not ptype:
        raise ToolError(
            VALIDATION_FAILED,
            f"cannot verify the native type of property '{field}' on object '{name}'",
            {"reason": "property_type_unavailable", "object": name, "property": field},
        )

    # Path::PropertyPath holds a CAM toolpath. App::PropertyPath is a filesystem path.
    namespace, _, kind = ptype.rpartition("::")
    file_type = namespace in ("App", "Gui") and kind in _FILE_PROPERTY_TYPES
    native_types = _NATIVE_FILE_PROPERTIES.get(prop, ()) if holder is obj else ()
    if file_type or (
        native_types
        and (
            obj.TypeId in native_types or any(obj.isDerivedFrom(native) for native in native_types)
        )
    ):
        raise ToolError(
            VALIDATION_FAILED,
            f"file-backed property '{field}' on object '{name}' cannot be assigned by this tool",
            {
                "reason": "file_backed_property",
                "object": name,
                "property": field,
                "propertyType": ptype,
            },
        )
    return ptype


# ---------------------------------------------------------------------------
# Validity (legacy logic, unchanged).
# ---------------------------------------------------------------------------


def _object_states(obj: Any) -> list[str]:
    """Return FreeCAD's state labels without assuming a concrete container."""

    try:
        raw_state = obj.State
    except Exception:
        return []

    if isinstance(raw_state, str):
        return [raw_state]

    try:
        return [str(item) for item in raw_state]
    except Exception:
        return []


def object_validity_error(obj: Any) -> str | None:
    """Return a diagnostic when ``obj`` is invalid, otherwise ``None``.

    Shape presence is deliberately not used as the discriminator. Containers,
    groups, spreadsheets, and empty sketches can all be valid without a shape.
    """

    name = str(getattr(obj, "Name", "<unknown>"))
    states = _object_states(obj)
    failed_states = [state for state in states if state.strip().casefold() in _FAILED_STATES]
    is_valid = getattr(obj, "isValid", None)

    if callable(is_valid):
        try:
            is_valid_result = bool(is_valid())
        except Exception as exc:
            return (
                f"Object '{name}' exists, but its validity could not be checked after "
                f"recompute: {type(exc).__name__}: {exc}. Fix or remove the object "
                "before building on it."
            )
    else:
        is_valid_result = True

    # FreeCAD's isValid() only reflects the Error bit. A feature can still be
    # incomplete after recompute while its State reports Touched, so retain the
    # explicit state check requested by issue #110.
    if is_valid_result and not failed_states:
        return None

    get_status = getattr(obj, "getStatusString", None)
    try:
        reason = str(get_status()).strip() if callable(get_status) else ""
    except Exception:
        reason = ""

    state = ", ".join(states) if states else "unknown"

    detail = f": {reason}" if reason else ""
    return (
        f"Object '{name}' exists but failed to compute{detail} "
        f"(State: {state}). Fix the cause or remove the object before building "
        "on it."
    )


# ---------------------------------------------------------------------------
# Shape reporting.
# ---------------------------------------------------------------------------


def _finite(value: Any) -> float | None:
    """Return ``value`` as a finite float, or ``None`` for anything else."""
    try:
        number = float(value)
    except Exception:
        return None
    return number if math.isfinite(number) else None


def shape_is_null(shape: Any) -> bool:
    """True when the shape carries no geometry.

    FreeCAD raises ``RuntimeError: shape is invalid`` for ``.Volume``,
    ``.Area``, ``.ShapeType`` and ``.isValid()`` on such a shape. ``len(Solids)``
    stays safe. A shape without ``isNull()`` (a double) is not null.
    """

    if shape is None:
        return True
    try:
        return bool(shape.isNull())
    except Exception:
        return False


def _shape_bounds(shape: Any) -> list[float] | None:
    """Return the shape's bounds as six finite floats, or ``None`` when unreadable."""
    try:
        box = shape.BoundBox
        coordinates = [
            box.XMin,
            box.YMin,
            box.ZMin,
            box.XMax,
            box.YMax,
            box.ZMax,
        ]
    except Exception:
        return None
    finite = [_finite(coordinate) for coordinate in coordinates]
    if any(coordinate is None for coordinate in finite):
        return None
    return [float(coordinate) for coordinate in finite]  # type: ignore[arg-type]


def _shape_diagnostics(shape: Any, valid: bool | None) -> list[str]:
    """Return bounded ``shape.check()`` diagnostics for a shape not proven valid.

    Native ``check()`` repeats the ``isValid()`` analysis, so a valid shape is skipped;
    for an invalid one it raises ``ValueError`` listing one finding per line.
    """
    if valid is True:
        return []
    try:
        shape.check()
    except Exception as exc:
        lines = [line.strip() for line in str(exc).splitlines()]
        return [line for line in lines if line][:_MAX_DIAGNOSTICS]
    return []


def _solid_count(shape: Any) -> int | None:
    """Return the solid count, or ``None`` when the Solids access fails."""
    try:
        solids = shape.Solids
    except Exception:
        return None
    try:
        return len(solids)
    except Exception:
        return None


def geometry_report(obj: Any, expected_solids: int | None = None) -> dict:
    """Return a JSON-safe shape report for ``obj``; this never raises.

    The report carries the object-level validity verdict plus, when a Shape
    is present, its validity, solid count, volume, bounds, ``check()``
    diagnostics and maximum tolerance. Unavailable or non-finite values are
    reported as ``None`` instead of failing the report.

    The solid contract: an explicit ``expected_solids`` requires the shape to
    have exactly that many solids. The default wants exactly one solid *only*
    for shapes that actually contain solids; zero-solid shapes (wires, empty
    bodies), null shapes, and shapeless objects (groups, sketches,
    spreadsheets, FEM containers) are valid without one. A null shape and a
    shapeless object are both valid without a solid contract. A shape that
    contains solids must also enclose a positive volume: zero, negative, or
    non-finite volume is degenerate and fails the report.
    """

    name = str(getattr(obj, "Name", "<unknown>"))
    validity = object_validity_error(obj)
    report: dict = {
        "name": name,
        "state": _object_states(obj),
        "object_valid": validity is None,
        "shape_valid": None,
        "solid_count": None,
        "volume": None,
        "bounds": None,
        "diagnostics": [],
        "max_tolerance": None,
        "ok": False,
        "error": validity,
    }
    if validity is not None:
        return report

    try:
        shape = obj.Shape
    except Exception:
        shape = None
    if shape_is_null(shape):
        # A null shape is a valid object with no geometry, exactly like a
        # shapeless one: only an explicit positive expected_solids
        # contract can fail it.
        if expected_solids is not None and expected_solids > 0:
            report["error"] = (
                f"Object '{name}' has no geometry; expected_solids="
                f"{expected_solids} cannot be satisfied."
            )
            return report
        report["solid_count"] = 0 if shape is not None else None
        report["ok"] = True
        report["error"] = None
        return report

    try:
        report["shape_valid"] = bool(shape.isValid())
    except Exception:
        report["shape_valid"] = None
    report["solid_count"] = _solid_count(shape)
    try:
        report["volume"] = _finite(shape.Volume)
    except Exception:
        report["volume"] = None
    # Document-space bounds, the same reading the gate's expected_bounds
    # check and validate_geometry/inspect_objects report: a raw
    # ``Shape.BoundBox`` is the triangulated approximation on curved faces
    # and ignores the object's placement, so the same solid read up to
    # 0.05 mm narrower here than in every other tool.
    report["bounds"] = document_bounds(obj)
    if report["bounds"] is None:
        report["geometryUnavailable"] = "document-space bounds unavailable"
    report["diagnostics"] = _shape_diagnostics(shape, report["shape_valid"])
    try:
        report["max_tolerance"] = _finite(shape.getTolerance(1))
    except Exception:
        report["max_tolerance"] = None

    error: str | None = None
    if report["shape_valid"] is False:
        error = f"Object '{name}' has an invalid shape."
    elif report["solid_count"] is not None and report["solid_count"] > 0:
        # Solid-bearing shapes must enclose positive volume; zero, negative,
        # or non-finite volume is degenerate. Zero-solid and shapeless
        # objects stay valid without a volume.
        volume = report["volume"]
        if volume is None or volume <= 0:
            shown = "no finite" if volume is None else repr(volume)
            error = (
                f"Object '{name}' produces {report['solid_count']} solids "
                f"but reports {shown} volume; solid geometry must enclose "
                "positive volume."
            )
    if error is None:
        if expected_solids is not None:
            count = report["solid_count"]
            if count is None:
                error = (
                    f"Object '{name}' did not report a solid count; "
                    f"expected_solids={expected_solids} cannot be verified."
                )
            elif count != expected_solids:
                error = (
                    f"Object '{name}' produces {count} solids, but "
                    f"expected_solids={expected_solids}."
                )
        elif report["solid_count"] is not None and report["solid_count"] > 1:
            error = (
                f"Object '{name}' produces {report['solid_count']} solids; pass "
                "expected_solids explicitly for a multisolid contract."
            )
    report["ok"] = error is None
    report["error"] = error
    return report


# ---------------------------------------------------------------------------
# Mutation gate.
# ---------------------------------------------------------------------------


def _describe(exc: BaseException) -> str:
    """Render an exception as ``TypeName: message`` for diagnostics."""
    return f"{type(exc).__name__}: {exc}"


def _rollback_failure_details(stage: str, exc: BaseException) -> dict:
    """Explicit ``rollbackFailed`` payload preserving the original error.

    A rollback that failed halfway must never read as a valid rollback: the
    stage names which step (``abort`` or ``recompute``) broke, and the
    original mutation failure — with its diagnostics for tool errors — is
    carried in the details and the exception chain.
    """

    details: dict = {
        "operationState": "rollback_failed",
        "rollbackFailed": True,
        "rollbackStage": stage,
        "originalError": _describe(exc),
    }
    if isinstance(exc, ToolError) and exc.details is not None:
        details["originalDetails"] = exc.details
    return details


def _mark_rolled_back(exc: ToolError) -> None:
    """Attach the ``rolled_back`` state to a ToolError lacking one.

    Errors that already carry an explicit state (the commit-failure
    ``may_have_changed``) pass through unchanged.
    """

    details = exc.details if isinstance(exc.details, dict) else {}
    if "operationState" not in details:
        details["operationState"] = "rolled_back"
        details["nextAction"] = "retry_from_original_state"
    exc.details = details


def _own_transaction_active(ctx: Any, label: str) -> bool:
    """True when ``label``'s own transaction is still on FreeCAD's stack.

    ``App.getActiveTransaction()`` answers ``(label, id)`` for the innermost
    open transaction, so the label separates this operation's transaction
    from a user's without ever touching the latter.
    """

    getter = getattr(getattr(ctx, "App", None), "getActiveTransaction", None)
    if not callable(getter):
        return False
    try:
        active = getter()
    except Exception:
        return False
    return isinstance(active, (tuple, list)) and bool(active) and str(active[0]) == label


def _force_close_surviving_transaction(ctx: Any, doc: Any, label: str) -> None:
    """Close a transaction FreeCAD kept on the stack for ``label``.

    FreeCAD 1.1 keeps a transaction alive past ``commitTransaction`` (an
    empty one) and past ``abortTransaction`` whenever the transaction body
    raised — a native or a Python error; every later mutation would then be
    refused with "user transaction already active". The single argument of
    ``closeActiveTransaction`` is the native abort flag, so a transaction
    that still holds changes is discarded, never committed. Only a
    transaction carrying this operation's own label is ever closed.
    """

    if not _own_transaction_active(ctx, label):
        return
    closer = getattr(getattr(ctx, "App", None), "closeActiveTransaction", None)
    if not callable(closer):
        return
    try:
        closer(True)
    except Exception:
        pass  # a wedged cleanup must never mask the caller's own outcome


def _reject_user_transaction(ctx: Any, doc: Any) -> None:
    """Refuse to nest MCP mutations inside a user transaction."""

    app = getattr(ctx, "App", None)
    if app is not None:
        getter = getattr(app, "getActiveTransaction", None)
        if callable(getter):
            try:
                active = getter()
            except Exception as exc:
                raise ToolError(
                    VALIDATION_FAILED,
                    f"cannot check for an active user transaction: {_describe(exc)}",
                ) from exc
            if active:
                raise ToolError(
                    VALIDATION_FAILED,
                    "a user transaction is already active in FreeCAD; refusing "
                    "to nest an MCP mutation in it",
                    {"reason": "user_transaction_active"},
                )
    if bool(getattr(doc, "HasPendingTransaction", False)):
        raise ToolError(
            VALIDATION_FAILED,
            f"document '{getattr(doc, 'Name', '<unknown>')}' has a pending user "
            "transaction; refusing to nest an MCP mutation in it",
            {"reason": "pending_transaction"},
        )


def _dependents_of(targets: list[Any], limit: int = _MAX_DEPENDENTS) -> tuple[list[Any], bool]:
    """Transitive InList closure of ``targets`` and whether it was truncated.

    The closure walk stops at ``limit``; the truncated flag lets
    callers refuse the complexity instead of silently skipping dependents.
    """

    seen = {str(getattr(obj, "Name", "")) for obj in targets}
    dependents: list[Any] = []
    truncated = False
    queue = list(targets)
    while queue:
        obj = queue.pop(0)
        try:
            links = list(obj.InList)
        except Exception:
            continue
        for dep in links:
            dep_name = str(getattr(dep, "Name", ""))
            if not dep_name or dep_name in seen:
                continue
            if len(dependents) >= limit:
                truncated = True
                break
            seen.add(dep_name)
            dependents.append(dep)
            queue.append(dep)
        if truncated:
            break
    return sorted(dependents, key=lambda item: str(getattr(item, "Name", ""))), truncated


def _baseline_solid_counts(dependents: list[Any]) -> dict[str, int]:
    """Capture the observed solid counts of currently valid dependents.

    Taken before the mutation body runs, this baseline becomes the explicit
    solid contract each already-valid dependent is revalidated against after
    recompute, so a preexisting multisolid dependent (e.g. a compound created
    with ``expected_solids=2``) stays valid when an input object is edited.
    Only a fully valid geometry report may grandfather its count — object
    validity, a valid shape, the exact observed count, and a positive
    volume. Invalid-shape, non-positive-volume, or otherwise failing
    dependents stay under the default contract, shapeless dependents are
    valid without one anyway, and zero-solid shapes carry no count worth
    preserving.
    """

    baseline: dict[str, int] = {}
    for dep in dependents:
        name = str(getattr(dep, "Name", ""))
        if not name or name in baseline:
            continue
        if object_validity_error(dep) is not None:
            continue
        try:
            shape = dep.Shape
        except Exception:
            continue
        if shape is None:
            continue
        count = _solid_count(shape)
        if count is None or count <= 0:
            continue
        # Grandfather only a fully valid report: geometry_report enforces
        # shape validity and positive volume for solid-bearing shapes, so
        # an invalid-shape, non-positive-volume, or otherwise failing
        # dependent can never have its count captured as a contract.
        if not geometry_report(dep, count)["ok"]:
            continue
        baseline[name] = count
    return baseline


def compare_expected_bounds(
    measured: Sequence[float] | None,
    expected: Sequence[float],
    tolerance: float,
) -> tuple[str, list[float] | None]:
    """Shared six-coordinate bounds comparison.

    Returns ``("match" | "mismatch" | "unavailable", deviations)``; the
    deviations are the per-coordinate absolute differences against
    ``expected`` in document-space order, or ``None`` when no measured
    bounds exist. ``validate_geometry`` verdicts and the ``mutation``
    commit condition are both built on this one comparison.
    """

    if measured is None:
        return "unavailable", None
    deviations = [abs(float(a) - float(b)) for a, b in zip(measured, expected, strict=True)]
    if any(value > tolerance for value in deviations):
        return "mismatch", deviations
    return "match", deviations


def document_bounds(obj: Any) -> list[float] | None:
    """Document-space bounds of ``obj`` or ``None`` when unavailable.

    Reads the placed shape (global placement applied exactly once) through
    the lazily imported ``tools.geometry.placed_shape``; this module stays
    FreeCAD-free at import time.
    """

    try:
        from .tools.geometry import placed_shape
    except Exception:
        return None
    try:
        return _shape_bounds(placed_shape(obj))
    except Exception:
        return None


def dependent_count(targets: Sequence[Any], limit: int = _MAX_DEPENDENTS) -> int:
    """Count the transitive dependent closure of ``targets``, bounded.

    A closure larger than ``limit`` reports ``limit``: the count is a
    bounded diagnostic for change summaries, never a completeness claim.
    """

    dependents, _truncated = _dependents_of(list(targets), limit)
    return len(dependents)


def _reveal(ctx: Any, doc: Any, targets: Sequence[Any]) -> None:
    """Ask the context to frame the mutated objects in the 3D view.

    Purely presentational: an unavailable GUI, a headless run or a refused
    hook must never turn a committed mutation into a failure, and this
    module still imports no FreeCAD or Qt.
    """

    hook = getattr(ctx, "reveal_objects", None)
    if not callable(hook):
        return
    try:
        hook(doc, list(targets))
    except BaseException:
        # Presentation is best effort even for a KeyboardInterrupt raised
        # inside the hook: the mutation has already committed, so letting
        # anything escape here would report a committed change as failed.
        return


# ---------------------------------------------------------------------------
# Write-time expectations: expected_volume and expected_topology_counts.
# ---------------------------------------------------------------------------


def _expectation_error(
    message: str, reason: str, owner: str | None, extra: Mapping[str, Any] | None = None
) -> ToolError:
    """Build the shared pre-effect refusal for a malformed expectation."""

    # The refusal details always name the stable reason token.
    details: dict[str, Any] = {"reason": reason}
    if owner is not None:
        details["object"] = owner
    if extra:
        details.update(extra)
    return ToolError(VALIDATION_FAILED, message, details)


def _expectation_sources(
    expectations: Mapping[str, Mapping[str, Any]] | None,
    expected_volume: Mapping[str, Any] | None,
    expected_topology_counts: Sequence[Mapping[str, Any]] | None,
) -> list[tuple[str | None, Any, Any]]:
    """List ``(owner, volume, counts)`` for every source stating a check.

    The keyed ``expectations`` mapping wins over the single-target pair,
    exactly like ``expected_solids``; a ``None`` owner means every target.
    """

    if expectations is None:
        # A single-target request states one source that covers every target.
        sources: list[tuple[str | None, Any, Any]] = [
            (None, expected_volume, expected_topology_counts)
        ]
    else:
        # A keyed request states one source per named target.
        sources = [
            (str(key), entry.get("expected_volume"), entry.get("expected_topology_counts"))
            for key, entry in expectations.items()
            if isinstance(entry, Mapping)
        ]
    return [source for source in sources if source[1] is not None or source[2] is not None]


def _check_expectation_range(
    minimum: Any,
    maximum: Any,
    *,
    label: str,
    empty_reason: str,
    invalid_reason: str,
    owner: str | None,
    extra: Mapping[str, Any] | None = None,
) -> None:
    """Refuse a range without an endpoint or with ``min`` above ``max``."""

    if minimum is None and maximum is None:
        raise _expectation_error(f"{label} requires min or max", empty_reason, owner, extra)
    if minimum is not None and maximum is not None and minimum > maximum:
        raise _expectation_error(f"{label} has min greater than max", invalid_reason, owner, extra)


def preflight_expectations(
    expectations: Mapping[str, Mapping[str, Any]] | None = None,
    expected_volume: Mapping[str, Any] | None = None,
    expected_topology_counts: Sequence[Mapping[str, Any]] | None = None,
) -> None:
    """Refuse malformed ``expected_volume``/``expected_topology_counts`` before any effect.

    Handlers call this before a checkpoint or a transaction; the gate calls
    it again as a backstop. It refuses a range without an endpoint
    (``empty_volume_range``/``empty_count_range``), a reversed range
    (``invalid_volume_range``/``invalid_count_range``), a malformed or
    unparsable count query, and more than 32 count queries in one
    operation (``expectation_query_limit``). Structural schema violations
    never reach this function: the wire schema refuses them first.
    """

    # Every source that states at least one check.
    sources = _expectation_sources(expectations, expected_volume, expected_topology_counts)
    # The count-query load of the whole operation.
    queries = sum(len(counts) for _owner, _volume, counts in sources if counts is not None)
    if queries > MAX_COUNT_QUERIES_PER_OPERATION:
        raise _expectation_error(
            f"the operation states {queries} topology count queries; at most "
            f"{MAX_COUNT_QUERIES_PER_OPERATION} are allowed per operation",
            "expectation_query_limit",
            None,
            {"limit": MAX_COUNT_QUERIES_PER_OPERATION, "requested": queries},
        )
    for owner, volume, counts in sources:
        if volume is not None:
            _check_expectation_range(
                volume.get("min"),
                volume.get("max"),
                label="expected_volume",
                empty_reason="empty_volume_range",
                invalid_reason="invalid_volume_range",
                owner=owner,
            )
        if counts is None:
            continue
        if len(counts) > MAX_COUNT_CHECKS_PER_TARGET:
            raise _expectation_error(
                f"expected_topology_counts accepts at most {MAX_COUNT_CHECKS_PER_TARGET} "
                "checks per target",
                "expectation_query_limit",
                owner,
                {"limit": MAX_COUNT_CHECKS_PER_TARGET, "requested": len(counts)},
            )
        for index, check in enumerate(counts):
            _check_expectation_range(
                check.get("min"),
                check.get("max"),
                label=f"expected_topology_counts[{index}]",
                empty_reason="empty_count_range",
                invalid_reason="invalid_count_range",
                owner=owner,
                extra={"checkIndex": index},
            )
            # Normalizing parses every selector, so a syntax error or an
            # unsupported step order is refused before any effect.
            tq.normalize_query(check.get("query"), f"expected_topology_counts[{index}].query")


def _range_echo(source: Mapping[str, Any]) -> dict[str, Any]:
    """Echo the stated ``min``/``max`` endpoints of an expectation range."""

    return {key: source[key] for key in ("min", "max") if source.get(key) is not None}


def _within_range(measured: float, expected: Mapping[str, Any]) -> bool:
    """True when ``measured`` lies inside the inclusive ``min``/``max`` endpoints."""

    # The stated inclusive lower endpoint, if any.
    minimum = expected.get("min")
    # The stated inclusive upper endpoint, if any.
    maximum = expected.get("max")
    return (minimum is None or measured >= minimum) and (maximum is None or measured <= maximum)


def _count_check_error(exc: Exception, name: str, index: int) -> ToolError:
    """Re-raise a failed count query with its object and check index.

    Failures that already name a selector reason keep it; any other failure
    to read the shape becomes ``expected_topology_count_unavailable``.
    """

    # The original details survive; reason, object and check index are added.
    details: dict[str, Any] = (
        dict(exc.details) if isinstance(exc, ToolError) and exc.details else {}
    )
    details.setdefault("reason", "expected_topology_count_unavailable")
    details["object"] = name
    details["checkIndex"] = index
    # The original message survives; a foreign exception is described instead.
    message = exc.message if isinstance(exc, ToolError) else _describe(exc)
    return ToolError(VALIDATION_FAILED, message, details)


def _evaluate_expectations(
    ctx: Any,
    doc: Any,
    obj: Any,
    volume: Mapping[str, Any] | None,
    counts: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Evaluate one direct target's volume and count checks in document space.

    Returns the closed result row of the checks that passed; the first
    failing check raises ``VALIDATION_FAILED`` so the gate rolls back. The
    volume verdict comes from the evaluator ``validate_geometry`` uses, and
    counts resolve declarative queries as sets, so zero matches count as zero.
    """

    from .tools.geometry import evaluate_volume_range, placed_shape, resolve_query

    # The live object name labels every row and refusal.
    name = str(getattr(obj, "Name", "<unknown>"))
    # The result row grows with each passed check.
    row: dict[str, Any] = {"object": name}
    if volume is not None:
        try:
            # The document-space copy of the shape, or the reason it is missing.
            shape, shape_error = placed_shape(obj), None
        except Exception as exc:
            shape = None
            shape_error = str(getattr(exc, "message", None) or exc)[:256]
        # The shared evaluator's verdict on the placed shape.
        verdict = evaluate_volume_range(shape, volume.get("min"), volume.get("max"), shape_error)
        if verdict["status"] != "pass":
            raise ToolError(
                VALIDATION_FAILED,
                f"Object '{name}' volume is not inside expected_volume "
                f"({verdict['status']}); the mutation was rolled back.",
                {
                    "reason": "expected_volume",
                    "object": name,
                    "expected": _range_echo(volume),
                    "measured": verdict["measured"],
                    "status": verdict["status"],
                    "checkReason": verdict["reason"],
                },
            )
        row["volume"] = {**_range_echo(volume), "measured": verdict["measured"]}
    if counts is not None:
        # One result row per passed count check, in request order.
        rows: list[dict[str, Any]] = []
        for index, check in enumerate(counts):
            try:
                # Only the final index set matters; zero matches is an empty list.
                _obj, _role, indices = resolve_query(
                    ctx,
                    doc,
                    {"object": name, "query": check["query"]},
                    f"expected_topology_counts[{index}].query",
                )
            except Exception as exc:
                raise _count_check_error(exc, name, index) from exc
            # The number of unique root indices in the final query stage.
            measured = len(set(indices))
            if not _within_range(measured, check):
                raise ToolError(
                    VALIDATION_FAILED,
                    f"Object '{name}' topology count check {index} matched {measured} "
                    "subshapes outside its expected range; the mutation was rolled back.",
                    {
                        "reason": "expected_topology_count",
                        "object": name,
                        "checkIndex": index,
                        "query": check["query"],
                        "expected": _range_echo(check),
                        "measured": measured,
                    },
                )
            rows.append({"query": check["query"], **_range_echo(check), "measured": measured})
        row["topologyCounts"] = rows
    return row


@contextmanager
def mutation(
    ctx: Any,
    doc: Any,
    label: str,
    objects: Iterable[Any] | Callable[[], Iterable[Any]],
    expected_solids: int | Callable[[], int | None] | None = None,
    expected_bounds: Sequence[float] | None = None,
    bounds_tolerance: float = 0.000001,
    expectations: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    outcome: dict | None = None,
    validate_after_recompute: Callable[[], None] | None = None,
    check_workload: Callable[[Any, list[Any]], None] | None = None,
    expected_volume: Mapping[str, Any] | None = None,
    expected_topology_counts: Sequence[Mapping[str, Any]] | None = None,
) -> Any:
    """Run one tool mutation inside its own FreeCAD transaction.

    Yields ``applied``: the actual sanitized Names of the mutated objects,
    filled only after a validated commit and left ``[]`` whenever anything
    rolled back. ``objects`` is an iterable of the affected objects or a
    zero-argument callable returning them; the callable is evaluated inside
    the transaction just before recompute, so create flows can hand back the
    object they only create inside the ``with`` body.

    ``outcome`` is an optional caller-owned dict the gate fills on the commit
    path, just before ``commitTransaction`` so a handler reading it after the
    ``with`` block sees values matching the committed state (one GUI thread,
    nothing runs in between): ``reports`` maps the live ``Name`` of every
    target and dependent the gate validated to the exact
    :func:`geometry_report` dict instance it built (never a copy and never a
    recompute), ``dependentCountBefore`` is the size of the pre-mutation
    dependent closure the gate walked for solid-count baselines (0 for create
    flows, whose targets do not exist before the body), and
    ``dependentCountAfter`` is the size of the post-recompute live dependent
    closure excluding the target names. On any failure the gate raises as
    today and the outcome content is unspecified; the gate's own validation
    is unconditional and never depends on ``outcome``.

    Order of operations: reject busy/FEM-locked documents (via
    ``ctx.check_document_idle``) and preexisting user transactions
    (``App.getActiveTransaction`` plus ``doc.HasPendingTransaction``);
    preserve UndoMode and enable undo only for this operation; open the
    transaction; run the body; recompute; validate the affected objects with
    ``object_validity_error`` plus ``geometry_report(expected_solids)`` *and*
    every recomputed dependent with ``object_validity_error`` plus a solid
    contract: dependents already valid before the mutation are held to their
    captured pre-mutation solid count (preserving explicit multisolid
    contracts the API cannot restate per dependent), while new or previously
    invalid/shapeless dependents use the default ``geometry_report`` solid
    contract. A dependent closure larger
    than 256 is refused before any effects for direct targets (and rolled
    back for create flows) instead of being silently skipped; an explicit
    ``expected_bounds`` is compared against the direct target's
    document-space bounds through :func:`compare_expected_bounds` after
    recompute, and any unavailable or exceeding coordinate fails the
    commit condition. Commit on success; abort on any assignment,
    recompute, validation, bounds or commit failure. FreeCAD's abort
    undoes recorded changes without recomputing,
    so every rollback recomputes to clear the stale Touched/Invalid cached
    state and restore usable pre-mutation geometry. Abort or rollback
    recompute failures surface explicitly as ``rollbackFailed`` tool errors
    naming the failing stage, with the original error and diagnostics
    preserved — never as a valid rollback. UndoMode is restored in every
    exit path.

    Every error raised after the transaction opens carries
    ``details.operationState``: ``"rolled_back"`` (with
    ``nextAction: "retry_from_original_state"``) when the abort and
    rollback recompute succeeded, ``"rollback_failed"`` when either step
    broke, and ``"may_have_changed"`` (with
    ``nextAction: "inspect_target"``) for a commit failure whose prior
    state the gate cannot prove restored. Failures before the transaction
    opens stay without ``operationState`` because nothing started.

    ``expected_volume`` (an inclusive mm3 ``min``/``max`` range) and
    ``expected_topology_counts`` (up to eight query-count ranges) state
    write-time proof for every direct target; a keyed ``expectations`` entry
    carries the same two fields for one named target instead. Malformed or
    over-limit requests are refused before the transaction opens
    (:func:`preflight_expectations`). After the dependent validation and
    before the commit, the gate evaluates the checks on the direct targets
    in document space; a miss raises ``VALIDATION_FAILED`` with reason
    ``expected_volume``, ``expected_topology_count`` or
    ``expected_topology_count_unavailable`` and rolls the mutation back. The
    rows of the checks that passed fill ``outcome["expectationResults"]``.
    """

    ctx.check_document_idle(doc)
    _reject_user_transaction(ctx, doc)
    preflight_expectations(expectations, expected_volume, expected_topology_counts)
    if callable(expected_solids):
        expected_solids = expected_solids()
    # Reject runaway complexity before any effects when the targets are
    # known up front; create flows (callable) re-check after the body and
    # roll back explicitly instead of skipping dependents.
    pre_targets: list[Any] | None = None
    baseline: dict[str, int] = {}
    pre_target_names: set[str] = set()
    # Only pre-known targets own a pre-mutation closure: a create flow's
    # callable yields objects that do not exist before the body, so its
    # before-count is empty by construction and reported as 0.
    pre_dependent_count = 0
    if not callable(objects):
        pre_targets = list(objects)
        pre_target_names = {str(getattr(obj, "Name", "")) for obj in pre_targets}
        pre_dependents, exceeded = _dependents_of(pre_targets)
        if exceeded:
            raise ToolError(
                VALIDATION_FAILED,
                f"mutation '{label}' would affect more than {_MAX_DEPENDENTS} "
                "dependent objects; refusing before any effects",
                {"reason": "too_many_dependents"},
            )
        pre_dependent_count = len(pre_dependents)
        # Capture the pre-mutation solid counts of the known dependents
        # before the transaction or the body can change anything. Deps that
        # only appear afterwards (dynamic links, created objects) have no
        # baseline and stay under the default solid contract.
        baseline = _baseline_solid_counts(pre_dependents)

    undo_mode = getattr(doc, "UndoMode", 0)
    applied: list[str] = []
    try:
        doc.UndoMode = 1
    except Exception as exc:
        raise ToolError(
            VALIDATION_FAILED,
            f"cannot enable undo for mutation '{label}': {_describe(exc)}",
        ) from exc

    try:
        try:
            doc.openTransaction(label)
        except Exception as exc:
            raise ToolError(
                VALIDATION_FAILED,
                f"cannot open mutation transaction '{label}': {_describe(exc)}",
            ) from exc

        # Only the success path below sets this: the abort handler always
        # raises, so a still-open transaction after a successful commit is
        # detected after the handler without being confused with a
        # rolled-back failure.
        survived_commit = False
        try:
            yield applied

            targets = pre_targets if pre_targets is not None else list(objects())
            if not targets:
                raise ToolError(
                    VALIDATION_FAILED,
                    f"mutation '{label}' affected no objects",
                )
            dependents, exceeded = _dependents_of(targets)
            if exceeded:
                raise ToolError(
                    VALIDATION_FAILED,
                    f"mutation '{label}' would affect more than "
                    f"{_MAX_DEPENDENTS} dependent objects; rolled back",
                    {"reason": "too_many_dependents"},
                )
            target_names = {str(getattr(obj, "Name", "")) for obj in targets}

            # A removal inside the body kills its wrapper's Name, so the
            # reported names were captured at entry for pre-known targets.
            target_names = pre_target_names or {str(getattr(obj, "Name", "")) for obj in targets}

            if check_workload is not None:
                check_workload(ctx, targets)
                # Upstream edits recompute their dependents: a sketch driving
                # an oversized pattern must be refused by the same admission,
                # not only a direct pattern target.
                check_workload(ctx, dependents)
            doc.recompute()
            if validate_after_recompute is not None:
                validate_after_recompute()
            # A removed object's Python wrapper can survive the removal with
            # a dead Name; it is no longer document content and must not be
            # validated (its Touched state would roll every deletion back).
            live_names: set[str] = set()
            for entry in getattr(doc, "Objects", None) or ():
                try:
                    name = entry.Name
                except Exception:
                    continue
                if name:
                    live_names.add(str(name))
            if not live_names:
                # A document double without an Objects list cannot report
                # liveness; keep every target under validation.
                live_names = {str(getattr(obj, "Name", "")) for obj in targets} | {
                    str(getattr(dep, "Name", "")) for dep in dependents
                }
            targets = [obj for obj in targets if str(getattr(obj, "Name", "") or "") in live_names]
            dependents = [
                dep for dep in dependents if str(getattr(dep, "Name", "") or "") in live_names
            ]
            # Reports of what this gate validated, kept only to hand a caller
            # its own ``outcome``: the very dict instances built below, so a
            # handler never pays for a second report or a copy.
            reports: dict[str, dict] = {}
            errors: list[str] = []
            for obj in targets:
                name = str(getattr(obj, "Name", "<unknown>"))
                if expectations is None:
                    target_solids = expected_solids
                    target_bounds = expected_bounds
                    target_tolerance = bounds_tolerance
                else:
                    entry = expectations.get(name) or {}
                    target_solids = entry.get("expected_solids")
                    target_bounds = entry.get("expected_bounds")
                    target_tolerance = float(entry.get("bounds_tolerance", bounds_tolerance))
                problem = object_validity_error(obj)
                if problem is not None:
                    errors.append(problem)
                    continue
                report = geometry_report(obj, target_solids)
                if outcome is not None:
                    reports[name] = report
                if not report["ok"]:
                    errors.append(str(report["error"]))
                if target_bounds is None:
                    continue
                measured = document_bounds(obj)
                verdict, deviations = compare_expected_bounds(
                    measured, target_bounds, target_tolerance
                )
                if verdict == "match":
                    continue
                raise ToolError(
                    VALIDATION_FAILED,
                    (
                        f"Object '{name}' has no document-space bounds; "
                        "expected_bounds cannot be verified."
                        if verdict == "unavailable"
                        else f"Object '{name}' bounds deviate from "
                        "expected_bounds by more than "
                        f"bounds_tolerance={target_tolerance}."
                    ),
                    {
                        "reason": "expected_bounds",
                        "object": name,
                        "expected": [float(v) for v in target_bounds],
                        "measured": measured,
                        "deviations": deviations,
                        "tolerance": float(target_tolerance),
                    },
                )
            for dep in dependents:
                dep_name = str(getattr(dep, "Name", ""))
                if dep_name in target_names:
                    continue
                problem = object_validity_error(dep)
                if problem is not None:
                    errors.append(problem)
                    continue
                # A dependent captured valid before the mutation keeps its
                # observed solid count as the contract; everything else —
                # new dependents, previously invalid or shapeless ones —
                # falls back to the default contract (expected_solids=None).
                dep_report = geometry_report(dep, baseline.get(dep_name))
                if outcome is not None:
                    reports[dep_name] = dep_report
                if not dep_report["ok"]:
                    errors.append(str(dep_report["error"]))
            if errors:
                raise ToolError(
                    VALIDATION_FAILED,
                    "recompute left the document invalid; the mutation was rolled back",
                    {"errors": errors[:_MAX_DIAGNOSTICS]},
                )
            # Result rows of the write-time checks that passed, in target order.
            expectation_rows: list[dict[str, Any]] = []
            for obj in targets:
                name = str(getattr(obj, "Name", "<unknown>"))
                if expectations is None:
                    # The single-target pair applies to every direct target.
                    target_volume, target_counts = expected_volume, expected_topology_counts
                else:
                    entry = expectations.get(name) or {}
                    # A keyed entry states the checks of this target only.
                    target_volume = entry.get("expected_volume")
                    target_counts = entry.get("expected_topology_counts")
                if target_volume is None and target_counts is None:
                    continue
                expectation_rows.append(
                    _evaluate_expectations(ctx, doc, obj, target_volume, target_counts)
                )
            if outcome is not None:
                # Filled before the commit, while the validated objects are
                # still the committed ones: nothing runs between this block
                # and the handler's read after the ``with`` block.
                outcome["reports"] = reports
                outcome["dependentCountBefore"] = pre_dependent_count
                outcome["dependentCountAfter"] = sum(
                    1 for dep in dependents if str(getattr(dep, "Name", "")) not in target_names
                )
                if expectation_rows:
                    outcome["expectationResults"] = expectation_rows
            try:
                doc.commitTransaction()
            except Exception as commit_exc:
                # Once the commit begins, the gate can no longer prove that
                # an abort restores the prior state: report the truthful
                # may-have-changed state even when the best-effort rollback
                # below succeeds.
                raise ToolError(
                    VALIDATION_FAILED,
                    f"mutation '{label}' failed during commit: {_describe(commit_exc)}",
                    {
                        "operationState": "may_have_changed",
                        "nextAction": "inspect_target",
                        "commitError": _describe(commit_exc),
                    },
                ) from commit_exc
            _force_close_surviving_transaction(ctx, doc, label)
            survived_commit = _own_transaction_active(ctx, label)
            # A committed change should be visible without the user hunting
            # for it: frame the view on what changed. This is presentation
            # only and never fails the mutation.
            _reveal(ctx, doc, targets)
        except BaseException as exc:
            applied.clear()
            try:
                doc.abortTransaction()
            except Exception as abort_exc:
                raise ToolError(
                    VALIDATION_FAILED,
                    f"mutation '{label}' failed and its rollback also failed: "
                    f"{_describe(abort_exc)}",
                    _rollback_failure_details("abort", exc),
                ) from abort_exc
            # A raised body leaves the transaction on the application stack
            # even though abortTransaction undid its changes; close this
            # operation's own transaction before the rollback recompute, or
            # every later mutation is refused as a user transaction.
            _force_close_surviving_transaction(ctx, doc, label)
            if _own_transaction_active(ctx, label):
                raise ToolError(
                    VALIDATION_FAILED,
                    f"mutation '{label}' failed and left its transaction open; "
                    "later mutations are refused until it is closed or FreeCAD "
                    "restarts",
                    _rollback_failure_details("close_transaction", exc),
                ) from exc
            # FreeCAD's abortTransaction undoes the recorded changes without
            # recomputing: targets and dependents can stay Touched/Invalid
            # with stale cached state, leaving the previous valid geometry
            # unusable. Recompute so the pre-mutation state is usable again.
            try:
                doc.recompute()
            except Exception as recompute_exc:
                raise ToolError(
                    VALIDATION_FAILED,
                    f"mutation '{label}' failed and its rollback recompute "
                    f"also failed: {_describe(recompute_exc)}",
                    _rollback_failure_details("recompute", exc),
                ) from exc
            if isinstance(exc, Exception):
                if isinstance(exc, ToolError):
                    _mark_rolled_back(exc)
                    raise
                raise ToolError(
                    VALIDATION_FAILED,
                    f"mutation '{label}' failed and was rolled back: {_describe(exc)}",
                    {
                        "operationState": "rolled_back",
                        "nextAction": "retry_from_original_state",
                    },
                ) from exc
            raise

        if survived_commit:
            # The commit succeeded, but FreeCAD kept the transaction on its
            # stack: without this report the caller would believe the gate
            # left a clean state while every later mutation is refused as a
            # nested user transaction.
            raise ToolError(
                VALIDATION_FAILED,
                f"mutation '{label}' committed, but its transaction is still "
                "open; later mutations are refused until it is closed or "
                "FreeCAD restarts",
                {
                    "operationState": "may_have_changed",
                    "nextAction": "inspect_target",
                    "reason": "transaction_still_open",
                },
            )
    finally:
        doc.UndoMode = undo_mode

    applied.extend(sorted(target_names - {""}))
