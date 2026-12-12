"""Server orchestration for the embedded MCP v2 add-on.

Owns startup/shutdown, the registered tool registry, request dispatch
(discovery, tools, tasks, subscriptions and document resources), the
document observer with per-document generations, the shared consent
preflight choreography and the one execution lifecycle for blocking calls
and Tasks.

Deliberately no separate startup/context/runner/capability abstraction
layers: :class:`Server` *is* the ``ctx`` handed to tool handlers, plus a
small per-operation view (:class:`_OpContext`) that carries only what must
be operation-local (cancel event, approved consent target, deadline).

Lifecycle API for the later ``InitGui``/``commands.py`` cutover (GUI
thread)::

    from mcp_server import server as mcp_server_module
    mcp_server_module.start_server()   # -> status dict, duplicate start is
                                       #    idempotent, bind failure unwinds
    mcp_server_module.stop_server()    # -> nonblocking, retains late
                                       #    finalizers until they run
    mcp_server_module.server_status()  # -> {"running": bool, ...}
    mcp_server_module.get_server()     # -> Server | None
"""

from __future__ import annotations

import base64
import binascii
import concurrent.futures
import copy
import hmac
import json
import os
import queue
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from typing import Any

import FreeCAD
import FreeCADGui
from PySide import QtCore

from mcp_server import gui_approval, gui_dispatch, topology_query
from mcp_server.agent_documents import check_document_links, check_session_arguments
from mcp_server.agent_paths import file_identity, folders_overlap, session_file_identity
from mcp_server.agent_sessions import (
    MAX_AGENT_SESSIONS,
    AgentSessionStore,
    SavedAgentSession,
    SavedFolder,
    StaleSessionProfile,
)
from mcp_server.http_server import McpHTTPServer, StreamResponse
from mcp_server.legacy_protocol import authentication_principal
from mcp_server.project_scope import FolderGrant as _FolderGrant
from mcp_server.project_scope import ProjectScope as _ProjectScope
from mcp_server.project_scope import path_in_root, resolve_project_path
from mcp_server.protocol import (
    CONSENT_DENIED,
    DOCUMENT_NOT_FOUND,
    GUI_DISPATCH_FAILED,
    GUI_DISPATCH_STUCK,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    OBJECT_NOT_FOUND,
    PATH_NOT_ALLOWED,
    SERVER_BUSY,
    SESSION_REQUEST_PRINCIPAL,
    SUPPORTED_PROTOCOL_VERSION,
    VALIDATION_FAILED,
    ConsentSigner,
    InputRequired,
    ProtocolError,
    ToolError,
    check_schema,
    complete_result,
    consent_input_request,
    error_response,
    fingerprint,
    input_required_result,
    tool_error_result,
    tool_result,
    validate_schema,
)
from mcp_server.settings import (
    SettingsError,
    connection_credential,
    default_settings_path,
    load_settings,
    suppress_project_trust_warning,
)
from mcp_server.subscriptions import (
    DOCUMENTS_RESOURCE_URI,
    SubscriptionClosed,
    SubscriptionRegistry,
)
from mcp_server.tasks import (
    TASK_ELIGIBLE_OPERATIONS,
    TASKS_EXTENSION_ID,
    TaskStore,
    create_task_wire,
    declares_tasks_capability,
    require_tasks_capability,
)
from mcp_server.tools.documents import (
    HANDLERS as _DOCUMENT_HANDLERS,
)
from mcp_server.tools.documents import (
    TOOL_DEFINITIONS as _DOCUMENT_DEFS,
)
from mcp_server.tools.documents import (
    preflight as _documents_preflight,
)
from mcp_server.tools.export import (
    HANDLERS as _EXPORT_HANDLERS,
)
from mcp_server.tools.export import (
    TOOL_DEFINITIONS as _EXPORT_DEFS,
)
from mcp_server.tools.export import (
    preflight as _export_preflight,
)
from mcp_server.tools.features import (
    HANDLERS as _FEATURES_HANDLERS,
)
from mcp_server.tools.features import (
    TOOL_DEFINITIONS as _FEATURES_DEFS,
)
from mcp_server.tools.fem import (
    HANDLERS as _FEM_HANDLERS,
)
from mcp_server.tools.fem import (
    TOOL_DEFINITIONS as _FEM_DEFS,
)
from mcp_server.tools.geometry import (
    HANDLERS as _GEOMETRY_HANDLERS,
)
from mcp_server.tools.geometry import (
    TOOL_DEFINITIONS as _GEOMETRY_DEFS,
)
from mcp_server.tools.import_model import (
    HANDLERS as _IMPORT_HANDLERS,
)
from mcp_server.tools.import_model import (
    TOOL_DEFINITIONS as _IMPORT_DEFS,
)
from mcp_server.tools.import_model import (
    preflight as _import_preflight,
)
from mcp_server.tools.objects import (
    HANDLERS as _OBJECTS_HANDLERS,
)
from mcp_server.tools.objects import (
    TOOL_DEFINITIONS as _OBJECTS_DEFS,
)
from mcp_server.tools.parameters import (
    HANDLERS as _PARAMETERS_HANDLERS,
)
from mcp_server.tools.parameters import (
    TOOL_DEFINITIONS as _PARAMETERS_DEFS,
)
from mcp_server.tools.script import (
    HANDLERS as _SCRIPT_HANDLERS,
)
from mcp_server.tools.script import (
    TOOL_DEFINITIONS as _SCRIPT_DEFS,
)
from mcp_server.tools.script import (
    preflight as _script_preflight,
)
from mcp_server.tools.sketch import (
    HANDLERS as _SKETCH_HANDLERS,
)
from mcp_server.tools.sketch import (
    TOOL_DEFINITIONS as _SKETCH_DEFS,
)
from mcp_server.tools.view import (
    HANDLERS as _VIEW_HANDLERS,
)
from mcp_server.tools.view import (
    TOOL_DEFINITIONS as _VIEW_DEFS,
)

_READ_ONLY_TOOLS = frozenset(
    {
        "discover_capabilities",
        "inspect_documents",
        "inspect_user_context",
        "inspect_objects",
        "inspect_topology",
        "validate_geometry",
        "measure",
    }
)
_IDEMPOTENT_TOOLS = _READ_ONLY_TOOLS | {"inspect_sketch", "capture_view"}
_SESSION_REQUEST_TOOL = "request_agent_session"
_SESSION_TOKEN_META_KEY = "org.freecad-mcp/sessionToken"

_OPEN_WORLD_TOOLS = frozenset(
    {
        "open_document",
        "import_model",
        "save_document",
        "reload_document",
        "close_document",
        "export",
        "run_fem",
        "run_script",
        "request_project_folder",
        _SESSION_REQUEST_TOOL,
    }
)

#: Settings the request path reads live from ``self.settings``; a saved
#: change takes effect on a running server without a restart.
_LIVE_SETTINGS_KEYS = (
    "allow_scripts",
    "allowed_roots",
    "recovery_enabled",
    "recovery_directory",
    "show_project_trust_warning",
)

#: Settings captured once at bind; a saved change needs a server restart,
#: so the active settings keep the bind-time value until then.
_RESTART_SETTINGS_KEYS = (
    "port",
    "remote_enabled",
    "allowed_ips",
    "local_token",
    "token",
    "session_request_seed",
    "require_agent_sessions",
)
_AGENT_PRINCIPAL_PREFIX = "agent:"


def _tool_annotations(name: str) -> dict[str, bool]:
    """Return the fixed advisory policy for one registered tool."""

    read_only = name in _READ_ONLY_TOOLS
    return {
        "readOnlyHint": read_only,
        "destructiveHint": not read_only,
        "idempotentHint": name in _IDEMPOTENT_TOOLS,
        "openWorldHint": name in _OPEN_WORLD_TOOLS,
    }


#: One operation cap across blocking calls and tasks (plan section 4).
MAX_OPERATIONS = 32
MAX_SUBSCRIPTIONS = 32
MAX_SUBSCRIPTION_ID_LENGTH = 1024

#: Orientation applied when a committed mutation reveals its targets. This
#: is the Isometric perspective ``capture_view`` uses as the first panel of
#: its default overview sheet, so a reveal and an overview capture show
#: the model the same way.
_REVEAL_ORIENTATION = "Isometric"

#: Ordinary GUI deadline; export/measure get 600 s; script/FEM use their
#: ``timeout_s`` argument clamped to 1..3600 (plan section 6).
DEFAULT_DEADLINE_S = 60.0
TOOL_DEADLINE_S = {"export": 600.0, "measure": 600.0}
SCRIPT_TIMEOUT_DEFAULT_S = 90.0
FEM_TIMEOUT_DEFAULT_S = 600.0
ASYNC_TIMEOUT_MIN_S = 1.0
ASYNC_TIMEOUT_MAX_S = 3600.0

_PREFLIGHT_TIMEOUT_S = 30.0
_MIN_LINK_VISIBILITY_WAIT_S = 0.1
_APPROVAL_TIMEOUT_S = 30.0
_RESOURCE_READ_TIMEOUT_S = 10.0

MAX_SCRIPT_SESSIONS = 32


def _client_supports_form(client_capabilities: Mapping[str, Any] | None) -> bool:
    """True when the client can answer a form elicitation round trip.

    Mirrors the legacy adapter's capability normalization: an elicitation
    object with ``form`` (or the backwards-compatible empty elicitation
    object) means form support. FreeCAD approval is independent of it.
    """

    if not isinstance(client_capabilities, Mapping):
        return False
    elicitation = client_capabilities.get("elicitation")
    if not isinstance(elicitation, Mapping):
        return False
    return "form" in elicitation or len(elicitation) == 0


#: Released ``CacheableResult`` hints, applied as TOP-LEVEL ``ttlMs`` /
#: ``cacheScope`` fields on complete discovery/list/resource results (there
#: is no ``io.modelcontextprotocol/caching`` ``_meta`` key).
CACHE_PRIVATE = {"ttlMs": 0, "cacheScope": "private"}

#: Poll granularity while a retained async Future (FEM) is awaited: the
#: wait must wake for the deadline and for a shared cancellation request
#: as well as for the Future itself, so it sleeps in bounded ticks.
_ASYNC_WAIT_TICK_S = 0.05

_CANCELLED_OUTCOME_MARKERS = ("was cancelled", "is draining")


def _rpc_result(request_id: Any, result: dict) -> dict:
    """Full JSON-RPC success response for one dispatched request."""
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _stuck_tool_error(outcome: gui_dispatch.Outcome) -> ToolError:
    """Map one stuck dispatch outcome to its public tool error.

    Carries the dispatcher's structured stuck fields unchanged:
    ``GUI_DISPATCH_STUCK`` with ``reason: "deadline_exceeded"`` and
    ``stillRunning: true`` for the call that timed out while running, and
    ``reason: "dispatcher_stuck"`` with ``started: false`` for a later
    fail-fast refusal. The blocked operation, elapsed and timeout evidence
    ride along as bounded numbers.
    """

    stuck = outcome.stuck
    if stuck is None:  # callers branch on Outcome.stuck first
        raise ProtocolError(INTERNAL_ERROR, "stuck tool error requested for a non-stuck outcome")
    if stuck.code != GUI_DISPATCH_STUCK:
        # The dispatcher owns this code; a mismatch means the structured
        # contract drifted and the wire result would be a lie.
        raise ProtocolError(INTERNAL_ERROR, f"unknown stuck dispatch code: {stuck.code!r}")
    details: dict[str, Any] = {
        "operation": stuck.operation,
        "elapsedSeconds": stuck.elapsed_seconds,
        "timeoutSeconds": stuck.timeout_seconds,
    }
    if stuck.started:
        details["reason"] = "deadline_exceeded"
        details["stillRunning"] = True
    else:
        details["reason"] = "dispatcher_stuck"
        details["started"] = False
    return ToolError(stuck.code, outcome.error or stuck.code, details)


def _target_identity(target: Mapping[str, Any] | None) -> dict | None:
    """Consent-identity of a preflight target.

    Exclude the presentation fields so only changes to the target itself
    invalidate a pending approval.
    """

    if target is None:
        return None
    return {
        key: value
        for key, value in target.items()
        if key not in ("requires_consent", "message", "details_text")
    }


def _clamp_async_timeout(raw: Any, default: float) -> float:
    """Coerce a timeout argument to float and clamp it into the 1..3600 s window."""
    value = default if raw is None else raw
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ProtocolError(
            INVALID_PARAMS, "invalid parameters: timeout_s must be a number"
        ) from None
    return max(ASYNC_TIMEOUT_MIN_S, min(ASYNC_TIMEOUT_MAX_S, value))


def _deadline_for(name: str, arguments: Mapping[str, Any]) -> float:
    """Operation deadline in seconds for one tool call (plan section 6)."""

    if name in ("run_script", "run_fem"):
        default = FEM_TIMEOUT_DEFAULT_S if name == "run_fem" else SCRIPT_TIMEOUT_DEFAULT_S
        return _clamp_async_timeout(arguments.get("timeout_s"), default)
    return TOOL_DEADLINE_S.get(name, DEFAULT_DEADLINE_S)


def _check_freecad_version() -> None:
    """Allow FreeCAD 1.1.3 and later 1.1 patches, or stable 26.3 patches."""

    requirement = "MCP server supports FreeCAD 1.1.3+ within 1.1.x and stable 26.3.x"
    raw = FreeCAD.Version()
    if not isinstance(raw, (list, tuple)):
        raise RuntimeError(f"{requirement}; could not parse version {raw!r}")
    try:
        major, minor, patch = (int(part) for part in raw[:3])
    except (TypeError, ValueError):
        raise RuntimeError(f"{requirement}; could not parse version {raw!r}") from None
    if (major, minor) == (1, 1) and patch >= 3:
        return
    found = f"{major}.{minor}.{patch}"
    if (major, minor) == (26, 3) and patch >= 0:
        # Version()[3] is a build revision. The suffix is a separate config field.
        suffix = FreeCAD.ConfigGet("BuildVersionSuffix")
        if suffix == "":
            return
        found = f"{found}{suffix}"
    raise RuntimeError(f"{requirement}; found {found}")


# Ordinary value edits do not change dependency edges. Unknown property
# kinds, expressions, and structural events still trigger a visibility check.
_LINK_NEUTRAL_PROPERTY_TYPES = frozenset(
    {
        "App::PropertyAngle",
        "App::PropertyBool",
        "App::PropertyFloat",
        "App::PropertyInteger",
        "App::PropertyLength",
        "App::PropertyPlacement",
        "App::PropertyVector",
        "Part::PropertyPartShape",
    }
)


class _DocumentObserver:
    """Plain Python FreeCAD document observer (no invented superclass).

    Increments per-document generations on every needed document, object,
    change and save event, and publishes ``notifications/resources/updated``
    for ``freecad://documents`` to subscribers whose payload could change.
    Callbacks only enqueue subscriber invalidations or defer owned-document
    visibility checks to the next GUI turn. A source document can change
    a target's backlinks without a callback on that target.
    """

    def __init__(self, server: Server) -> None:
        """Bind the owning Server that receives the observer callbacks."""
        self._server = server

    def slotCreatedDocument(self, doc) -> None:
        """Bump the new document's generation and publish a resource update."""
        self._server._queue_link_visibility_check()
        self._server._on_document_event(doc, bump=True, publish=True, created=True)

    def slotDeletedDocument(self, doc) -> None:
        """Bump and publish the deletion, then retire cached supported-types provenance."""
        # Retain the entry after pending updates finish. It keeps stale
        # instances from adopting a new identity and preserves the generation
        # across reopen. It also identifies a Revert on the same object.
        self._server._queue_link_visibility_check()
        self._server._on_document_event(doc, bump=True, publish=True, deleted=True)
        if not self._server.require_agent_sessions:
            self._server._invalidate_capabilities_for_document(doc)

    def slotRelabelDocument(self, doc) -> None:
        """Bump the relabeled document's generation and publish a resource update."""
        self._server._on_document_event(doc, bump=True, publish=True)

    def slotActivateDocument(self, doc) -> None:
        """Publish a resource update on activation without bumping the generation."""
        self._server._on_document_event(doc, bump=False, publish=True)

    def slotBeforeRecomputeDocument(self, doc) -> None:
        """Bump the generation before a document recompute without publishing."""
        self._server._on_document_event(doc, bump=True, publish=False)

    def slotRecomputedDocument(self, doc) -> None:
        """Bump the generation after a document recompute without publishing."""
        self._server._on_document_event(doc, bump=True, publish=False)

    def _on_object_event(self, obj, *, publish: bool, check_links: bool = True) -> None:
        if publish and check_links:
            self._server._queue_link_visibility_check()
        try:
            doc = obj.Document
        except Exception:
            return  # a dying object may no longer answer
        self._server._on_document_event(doc, bump=True, publish=publish)

    def slotCreatedObject(self, obj) -> None:
        """Bump the document's generation and publish a resource update."""
        self._on_object_event(obj, publish=True)

    def slotDeletedObject(self, obj) -> None:
        """Bump the document's generation and publish a resource update."""
        self._on_object_event(obj, publish=True)

    def slotBeforeChangeObject(self, obj, _property_name) -> None:
        """Bump the generation before an object change without publishing."""
        self._on_object_event(obj, publish=False)

    def slotChangedObject(self, obj, property_name) -> None:
        """Record the change and reconcile links for properties that may carry them."""
        check_links = True
        if self._server.require_agent_sessions and property_name != "ExpressionEngine":
            try:
                check_links = (
                    obj.getTypeIdOfProperty(property_name) not in _LINK_NEUTRAL_PROPERTY_TYPES
                )
            except Exception:
                pass  # An unavailable property type cannot rule out a link change.
        self._on_object_event(obj, publish=True, check_links=check_links)

    def slotRemoveDynamicProperty(self, obj, _property_name) -> None:
        """Reconcile the source and target after a dynamic property disappears."""
        self._on_object_event(obj, publish=True)

    def slotRecomputedObject(self, obj) -> None:
        """Bump the generation after an object recompute without publishing."""
        self._on_object_event(obj, publish=False)

    def slotStartSaveDocument(self, doc, _filename) -> None:
        """Bump the generation when a document save starts without publishing."""
        self._server._on_document_event(doc, bump=True, publish=False)

    def slotFinishSaveDocument(self, doc, _filename) -> None:
        """Bump the generation and publish a resource update after a save."""
        self._server._queue_link_visibility_check()
        self._server._on_document_event(doc, bump=True, publish=True)
        # Save As can move the probe source outside the grant that exposed it.
        if self._server.project_restricted:
            self._server._invalidate_capabilities_for_document(doc, saved=True)

    def slotUndoDocument(self, doc) -> None:
        """Bump the generation and publish a resource update after an undo."""
        self._server._queue_link_visibility_check()
        self._server._on_document_event(doc, bump=True, publish=True)

    def slotRedoDocument(self, doc) -> None:
        """Bump the generation and publish a resource update after a redo."""
        self._server._queue_link_visibility_check()
        self._server._on_document_event(doc, bump=True, publish=True)


@dataclass
class _Operation:
    """One in-flight operation, blocking or task (shared 32-op cap)."""

    op_id: str
    name: str
    kind: str  # "blocking" | "task"
    task_id: str | None
    principal: str | None
    deadline_mono: float
    deadline_s: float
    project: _ProjectScope
    cancel_event: threading.Event = field(default_factory=threading.Event)
    deadline_noted: bool = False
    #: Dispatcher handle for submitted work (task path): lets the
    #: deadline sweep mark a detached job timed out without a waiter.
    future: concurrent.futures.Future | None = None
    #: Verified recovery receipt once this operation published a checkpoint.
    #: Kept on the operation, not the context, so timeout and infrastructure
    #: error paths can still report the copy that was created.
    checkpoint: dict | None = None
    project_paths: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _AllowedRoots:
    configured: tuple[str, ...]
    resolved: tuple[str, ...]
    # Redirected destinations provide diagnostics and do not change project visibility.
    redirected: tuple[str, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class _ProjectVisibility:
    folders: tuple[_FolderGrant, ...]
    roots: _AllowedRoots


@dataclass(frozen=True)
class _CheckedFolders:
    available: tuple[_FolderGrant, ...]
    unavailable: tuple[_FolderGrant, ...]


def _working_folder_required(message: str, *, path: str | None = None) -> ToolError:
    details = {"reason": "working_folder_required", "nextAction": "select_working_folder"}
    if path is not None:
        details["path"] = path
    return ToolError(PATH_NOT_ALLOWED, message, details)


def _allowed_root_redirected(*, path: str | None = None) -> ToolError:
    details = {"reason": "allowed_root_redirected", "nextAction": "update_allowed_roots"}
    if path is not None:
        details["path"] = path
    return ToolError(
        PATH_NOT_ALLOWED,
        "An allowed root now points outside its saved location. "
        "To use the new directory, enter its path under Allowed roots in FreeCAD MCP Settings.",
        details,
    )


@dataclass(frozen=True)
class _CapabilityProbe:
    snapshot: dict
    visibility: _ProjectVisibility
    epoch: int
    link_epoch: int
    source_path: str | None
    source_entry: _DocEntry | None = field(default=None, repr=False, compare=False)


class _ProbeLinkVisibilityPending(ToolError):
    """A link event needs a GUI visibility check before using a candidate."""

    def __init__(self) -> None:
        super().__init__(
            VALIDATION_FAILED,
            "Linked document visibility changed. Retry the refresh.",
            {"reason": "project_changed"},
        )


def _capability_deadline_error() -> ToolError:
    return ToolError(
        VALIDATION_FAILED,
        "Capability refresh could not finish within its deadline. Retry the refresh.",
        {"reason": "deadline_exceeded"},
    )


@dataclass
class _AgentDiscovery:
    """Session-local probe and generation, guarded by the capabilities lock."""

    probe: _CapabilityProbe | None = None
    epoch: int = 0


@dataclass(frozen=True)
class _AgentSession:
    # Replacements share discovery state and the revocation event for this session.
    label: str
    token: str = field(repr=False)
    project: _ProjectScope
    discovery: _AgentDiscovery = field(default_factory=_AgentDiscovery)
    revoked: threading.Event = field(default_factory=threading.Event, repr=False)
    persistent: bool = False


def _agent_id(principal: str | None) -> str | None:
    """Extract the application identity from a current or legacy principal."""
    if principal is None or not principal.startswith(_AGENT_PRINCIPAL_PREFIX):
        return None
    return authentication_principal(principal).removeprefix(_AGENT_PRINCIPAL_PREFIX)


class _ProjectContext:
    """Keep relative paths and permissions bound to the scope of this request."""

    __slots__ = ("_server", "operation", "project")

    def __init__(
        self, server: Server, project: _ProjectScope, operation: _Operation | None = None
    ) -> None:
        self._server = server
        self.project = project
        self.operation = operation

    def __getattr__(self, name: str) -> Any:
        return getattr(self._server, name)

    @property
    def project_root(self) -> str | None:
        return self.project.root

    @property
    def project_restricted(self) -> bool:
        return self.project.restricted

    @property
    def isolated_session(self) -> bool:
        return self.project.session_id is not None

    def _record_path(self, path: str) -> None:
        if self.operation is not None and self.project_restricted:
            with self._server._ops_lock:
                self.operation.project_paths.add(path)

    def canonical_path(self, path: Any) -> str:
        resolved = self._server.canonical_path(path, project=self.project)
        self._record_path(resolved)
        return resolved

    def require_working_folder(self) -> str | None:
        """Return the admitted base if restricted, tracking it for cancellation."""
        if not self.project_restricted:
            return None
        root = self.project_root
        if root is None:
            raise _working_folder_required(
                "Select a working folder in FreeCAD before this operation."
            )
        try:
            return self.canonical_path(root)
        except ToolError as exc:
            if (
                exc.code != PATH_NOT_ALLOWED
                or (exc.details or {}).get("reason") == "allowed_root_redirected"
            ):
                raise
            raise ToolError(
                PATH_NOT_ALLOWED,
                "The working folder is no longer allowed. Choose another folder.",
                {"path": root},
            ) from exc

    def check_fem_working_directory(self, path: str) -> None:
        """Recheck the admitted scope and the scratch directory before native loading."""
        self._server._check_project(self.project)
        self._server.canonical_path(path, project=self.project, recovery=False)

    def fem_scratch_roots(self) -> tuple[str, ...]:
        """Use the live file policy when choosing a shared-mode FEM scratch root."""
        roots = self._server._capture_allowed_roots()
        if not roots.resolved and roots.redirected:
            raise _allowed_root_redirected()
        return roots.resolved

    def require_document(self, name: str) -> Any:
        doc = self._server.require_document(name, project=self.project)
        if self.project_restricted:
            path = self._server._project_document_path(doc)
            if path is not None:
                self._record_path(path)
        return doc

    def document_in_scope(self, doc: Any) -> bool:
        return self._server.document_in_scope(doc, project=self.project)

    def track_new_document(self, doc: Any) -> None:
        self._server.track_new_document(doc, project=self.project)

    def claim_opened_document(self, doc: Any) -> None:
        self._server.claim_opened_document(doc, self.project)


class _OpContext(_ProjectContext):
    """Per-operation ``ctx`` view handed to one tool handler.

    Paths and documents use the request's admitted grants. The rest
    delegates to the server.
    ``cancel_event``/``approved_target`` are operation-local and never
    shared across overlapped FEM solves.
    """

    __slots__ = (
        "approved_target",
        "cancel_event",
        "deadline_mono",
    )

    def __init__(
        self,
        server: Server,
        *,
        operation: _Operation,
        approved_target: dict | None,
    ) -> None:
        """Bind the operation record, its cancel event, deadline and approved target."""
        super().__init__(server, operation.project, operation)
        self.cancel_event = operation.cancel_event
        self.approved_target = approved_target
        self.deadline_mono = operation.deadline_mono

    def operation_finished(self, *_args: Any) -> None:
        """Hook for asynchronous handlers (FEM): stop deadline tracking.

        The QProcess has finished; finalization continues through the
        retained Future. The deadline can no longer truthfully expire.
        Accepts and ignores any completion payload the handler passes.
        """

        self.operation.deadline_mono = float("inf")

    def checkpoint_before_mutation(self, doc: Any, label: str) -> dict:
        """Create and verify one recovery copy when recovery is enabled."""

        if not bool(self.settings.get("recovery_enabled", False)):
            return {}
        from .tools.recovery import checkpoint_before_mutation

        receipt = checkpoint_before_mutation(self, doc, label)
        self.operation.checkpoint = receipt
        return receipt

    def reveal_objects(self, doc: Any, targets: list[Any]) -> None:
        """Frame the 3D view on the objects a mutation just changed.

        The user should see a change without hunting for it. The view is
        switched to the Isometric orientation ``capture_view`` uses as the
        first panel of its default overview sheet and then framed on the
        changed objects, so a reveal and an overview capture show the same
        perspective. As with capture, navigation
        animations are disabled around the orientation change: an animated
        camera would otherwise still be mid-flight when the framing runs.

        The mutation's own document is activated first, so a mutation on a
        background document frames that document instead of the visible one,
        and the caller's selection and active document are restored
        afterwards. Never raises: a headless run, an unloaded GUI module or a
        third-party view that rejects the call must not fail the mutation
        that already committed.
        """

        live = [obj for obj in targets if obj is not None]
        if not live:
            return
        try:
            import importlib

            import FreeCADGui

            view_tools = importlib.import_module("mcp_server.tools.view")

            document_name = str(getattr(doc, "Name", ""))
            if not document_name:
                return
            previous_document = FreeCADGui.ActiveDocument
            previous_name = str(getattr(previous_document, "Name", "")) or None
            gui_document = FreeCADGui.getDocument(document_name)
            if gui_document is None:
                return
            view = getattr(gui_document, "ActiveView", None)
            if view is None:
                return
            if isinstance(view, type):
                view = view()

            # ``clearSelection`` is global, so selections in every open
            # document are snapshotted and restored, not just the active one.
            previous_selections: list[tuple[str, list[Any]]] = []
            for other_name in FreeCAD.listDocuments():
                other_gui = FreeCADGui.getDocument(other_name)
                if other_gui is None:
                    continue
                try:
                    entries = list(FreeCADGui.Selection.getSelectionEx(other_name) or ())
                except Exception:
                    entries = []
                if entries:
                    previous_selections.append((other_name, entries))

            if previous_name != document_name:
                self._safe(lambda: self.App.setActiveDocument(document_name))
                self._safe(lambda: FreeCADGui.setActiveDocument(document_name))

            def _reselect(entry: Any, subelement: str | None) -> None:
                """Re-add one snapshot entry; ``None`` restores the whole object."""

                if subelement is None:
                    FreeCADGui.Selection.addSelection(entry.Object)
                else:
                    FreeCADGui.Selection.addSelection(entry.Object, subelement)

            animations = view_tools._disable_navigation_animations()
            try:
                orientation = getattr(view, view_tools._VIEW_METHODS[_REVEAL_ORIENTATION], None)
                if callable(orientation):
                    orientation()
                    gui_dispatch._flush_gui_events()
                FreeCADGui.Selection.clearSelection()
                for obj in live:
                    try:
                        FreeCADGui.Selection.addSelection(obj)
                    except Exception:
                        continue
                # Framing the selection both recenters the camera and zooms
                # it to the changed geometry, so the change is visible in the
                # standard capture perspective whatever the user had open.
                FreeCADGui.SendMsgToActiveView("ViewSelection")
                gui_dispatch._flush_gui_events()
            finally:
                self._safe(lambda: view_tools._restore_navigation_animations(animations))
                self._safe(FreeCADGui.Selection.clearSelection)
                for _other_name, entries in previous_selections:
                    for entry in entries:
                        subelements = [
                            str(sub) for sub in (getattr(entry, "SubElementNames", None) or [])
                        ]
                        if not subelements:
                            self._safe(lambda entry=entry: _reselect(entry, None))
                            continue
                        for subelement in subelements:
                            self._safe(
                                lambda entry=entry, subelement=subelement: _reselect(
                                    entry, subelement
                                )
                            )
                if previous_name is not None and previous_name != document_name:
                    self._safe(lambda: self.App.setActiveDocument(previous_name))
                    self._safe(lambda: FreeCADGui.setActiveDocument(previous_name))
        except Exception:
            return

    @staticmethod
    def _safe(step: Callable[[], None]) -> None:
        """Run one best-effort restore step; failures never skip the rest."""

        try:
            step()
        except Exception:
            return

    @property
    def checkpoint(self) -> dict | None:
        """The recovery receipt of this operation, or ``None``."""

        return self.operation.checkpoint


@dataclass(eq=False)
class _DocEntry:
    """Lifetime identity of one in-session document instance.

    Each lifetime gets a fresh ``uid``. Revert starts a new lifetime when
    FreeCAD emits document deletion and creation callbacks. With only
    object callbacks, ``generation`` advances within the same lifetime.
    Generations are monotonic per name. A retired entry can finish pending
    observer updates but no longer identifies a live document.
    """

    uid: str
    instance: Any
    generation: int
    project_root: str | None = None
    session_id: str | None = None
    visible_to_session: bool = False
    retired: bool = False


class Server:
    """The embedded MCP server and the ``ctx`` for every tool handler."""

    def __init__(
        self,
        *,
        settings: Mapping[str, Any] | None = None,
        settings_path: str | None = None,
        signer: ConsentSigner | None = None,
        task_store: TaskStore | None = None,
        registry: SubscriptionRegistry | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Adopt settings and collaborators, bind FreeCAD modules, register the tools."""
        self.settings = dict(settings) if settings is not None else load_settings(settings_path)
        self._settings_path = settings_path
        self.signer = signer or ConsentSigner()
        self._task_store = task_store or TaskStore()
        self._registry = registry or SubscriptionRegistry(
            supported_resource_uris=(DOCUMENTS_RESOURCE_URI,),
            support_tools_list_changed=True,
        )
        self._clock = clock

        #: Actual FreeCAD modules, bound explicitly so tool handlers can
        #: use ``ctx.App`` / ``ctx.Gui`` (the Server is the ctx type).
        self.App = FreeCAD
        self.Gui = FreeCADGui

        self._state_lock = threading.Lock()
        self._state = "stopped"  # stopped | starting | running | draining
        self._bound = False
        self._project = _ProjectScope()
        self._session_request_scope = _ProjectScope()
        self._agent_sessions: dict[str, _AgentSession] = {}
        self.require_agent_sessions = bool(self.settings.get("require_agent_sessions", False))
        self._agent_store = (
            AgentSessionStore(settings_path or default_settings_path())
            if self.require_agent_sessions
            else None
        )
        self._settings_lock = threading.Lock()
        self._pending_grant_prune_roots: tuple[str, ...] | None = None
        self._http: McpHTTPServer | None = None
        self._observer: _DocumentObserver | None = None
        self._observer_registered = False

        self._doc_lock = threading.Lock()
        self._doc_entries: dict[str, _DocEntry] = {}
        self._ops_lock = threading.Lock()
        # Serialize project changes across the disk write and in-memory commit.
        # Persistent admission also uses it to read a stable profile revision.
        self._project_changes_lock = threading.Lock()
        self._ops: dict[str, _Operation] = {}
        self._direct_gui_jobs = 0  # guarded by _state_lock
        # Stop ownership, guarded by _state_lock: teardown still running,
        # and GUI-thread final cleanup claimed but not yet finished.
        self._shutdown_in_progress = False
        self._stop_cleanup_pending = False
        self._subscription_admission_lock = threading.Lock()

        self._script_lock = threading.Lock()
        self.script_namespaces: dict[str, dict] = {}
        self._solves_lock = threading.Lock()
        self.active_solves: dict[str, dict] = {}

        self._static_capabilities: dict | None = None
        self._capabilities_source_path: str | None = None
        self._capabilities_visibility = self._project_visibility(
            self._project, self._capture_allowed_roots()
        )
        self._capabilities_epoch = 0
        self._capabilities_lock = threading.Lock()
        self._owned_document_updates: dict[_DocEntry, tuple[str, bool]] = {}
        self._owned_document_update_scheduled = False
        self._link_visibility_epoch = 0
        self._checked_link_visibility_epoch = 0
        #: Raw handler-output schemas (capture_view): the public schema
        #: publishes metadata only; the raw one still validates ``data``.
        self._raw_output_schemas: dict[str, dict] = {}
        self._register_tools()

    # ------------------------------------------------------------------
    # Tool registration (finite schemas and handler coverage)
    # ------------------------------------------------------------------

    def _register_tools(self) -> None:
        """Consume every tool module and validate each registered definition."""
        modules = (
            (_DOCUMENT_DEFS, _DOCUMENT_HANDLERS, _documents_preflight),
            (_OBJECTS_DEFS, _OBJECTS_HANDLERS, None),
            (_GEOMETRY_DEFS, _GEOMETRY_HANDLERS, None),
            (_PARAMETERS_DEFS, _PARAMETERS_HANDLERS, None),
            (_EXPORT_DEFS, _EXPORT_HANDLERS, _export_preflight),
            (_VIEW_DEFS, _VIEW_HANDLERS, None),
            (_FEM_DEFS, _FEM_HANDLERS, None),
            (_SCRIPT_DEFS, _SCRIPT_HANDLERS, _script_preflight),
            (_SKETCH_DEFS, _SKETCH_HANDLERS, None),
            (_FEATURES_DEFS, _FEATURES_HANDLERS, None),
            (_IMPORT_DEFS, _IMPORT_HANDLERS, _import_preflight),
        )
        self._handlers: dict[str, Callable[[_OpContext, dict], Any]] = {}
        self._preflights: dict[str, Callable[..., Any]] = {}
        self._normalizers: dict[str, Callable[[dict], dict]] = {}
        self._definitions: dict[str, dict] = {}
        for defs, handlers, preflight in modules:
            for definition in defs:
                self._add_definition(definition, handlers, preflight)
        self._add_definition(
            _discover_definition(),
            {"discover_capabilities": self._tool_discover_capabilities},
            None,
        )
        self._add_definition(
            _inspect_documents_definition(),
            {"inspect_documents": self._handle_inspect_documents},
            None,
        )
        self._add_definition(
            _request_project_folder_definition(),
            {"request_project_folder": self._tool_request_project_folder},
            None,
        )
        self._add_definition(
            _request_agent_session_definition(),
            {_SESSION_REQUEST_TOOL: self._tool_request_agent_session},
            None,
        )
        self._tool_defs = list(self._definitions.values())

    def _session_requests_only(self, principal: str | None) -> bool:
        return (
            self.require_agent_sessions
            and principal is not None
            and authentication_principal(principal) == SESSION_REQUEST_PRINCIPAL
        )

    def _tool_enabled(self, name: str, principal: str | None = None) -> bool:
        """Match the available tool surface to the caller's credential."""
        request_only = self._session_requests_only(principal)
        if request_only or name == _SESSION_REQUEST_TOOL:
            return request_only and name == _SESSION_REQUEST_TOOL
        if name != "run_script":
            return True
        return not self.require_agent_sessions and bool(self.settings.get("allow_scripts", False))

    def _checked_next_tool(self, name: str) -> str:
        """Return ``name`` when it is a registered, enabled tool name.

        The one validator for emitted ``details.nextTool`` hints: a stale
        or disabled target fails loudly instead of advertising a tool the
        wire does not expose.
        """

        if name not in self._definitions or not self._tool_enabled(name):
            raise RuntimeError(f"nextTool hint {name!r} is not an enabled registered tool")
        return name

    def _validate_error_next_tool(self, error: ToolError) -> None:
        """Reject an invalid ``details.nextTool`` hint at the wire boundary.

        Tool-emitted hints must name an enabled registered tool; anything
        else is an output-contract violation surfaced as INTERNAL_ERROR,
        never a silently shipped dead hint.
        """

        details = error.details
        if isinstance(details, Mapping) and "nextTool" in details:
            hint = details["nextTool"]
            if not isinstance(hint, str):
                # A non-string hint is unrenderable evidence; refuse it
                # before the registry lookup, whose membership test would
                # raise a bare TypeError for unhashable values.
                raise ProtocolError(
                    INTERNAL_ERROR,
                    f"tool error carries an invalid nextTool hint: {hint!r}",
                )
            try:
                self._checked_next_tool(hint)
            except RuntimeError:
                # The membership/enablement predicate lives only in
                # _checked_next_tool; the boundary adds the wire mapping.
                raise ProtocolError(
                    INTERNAL_ERROR,
                    f"tool error carries an invalid nextTool hint: {hint!r}",
                ) from None

    def _error_result(self, error: ToolError) -> dict:
        """One boundary for every ToolError crossing to the wire.

        Consent refusals, preflight refusals, task-path failures and
        handler errors all pass through here, so a ``details.nextTool``
        hint is validated against the enabled tool registry exactly once,
        on the same terms as handler outputs.
        """

        self._validate_error_next_tool(error)
        return tool_error_result(error)

    def _add_definition(self, definition: Any, handlers: Any, preflight: Any) -> None:
        """Register one checked tool definition, its handler and optional preflight.

        The public ``capture_view`` and ``inspect_user_context`` schemas are
        rewritten to metadata only (image bytes removed) while the raw
        schemas are kept to validate payloads before image conversion.
        """
        name, description, input_schema, output_schema = _unpack_definition(definition)
        # A liberal-input normalizer rewrites unambiguous synonyms, case,
        # and separator variants to canonical values before schema
        # validation runs. It stays outside the served definition so
        # tools/list never carries a callable.
        normalizer = definition.get("normalize") if isinstance(definition, Mapping) else None
        if normalizer is not None and not callable(normalizer):
            raise RuntimeError(f"tool {name} normalize must be callable")
        if name in self._definitions:
            raise RuntimeError(f"duplicate tool definition: {name}")
        if not isinstance(input_schema, Mapping) or not isinstance(output_schema, Mapping):
            raise RuntimeError(f"tool {name} must declare finite input/output schemas")
        raw_output_schema: Mapping[str, Any] | None = None
        if name in ("capture_view", "inspect_user_context"):
            raw_output_schema = output_schema
            output_schema = _metadata_only_capture_schema(output_schema)
            self._raw_output_schemas[name] = dict(raw_output_schema)
        for schema in (input_schema, output_schema):
            check_schema(schema)  # rejects unsupported constructs at registration
        if raw_output_schema is not None:
            check_schema(raw_output_schema)
        self._definitions[name] = {
            "name": name,
            "description": description,
            "inputSchema": dict(input_schema),
            "outputSchema": dict(output_schema),
            "annotations": _tool_annotations(name),
        }
        self._handlers[name] = self._resolve_handler(name, handlers)
        if preflight is not None:
            self._preflights[name] = preflight
        if normalizer is not None:
            self._normalizers[name] = normalizer

    @staticmethod
    def _resolve_handler(name: str, handlers: Any) -> Callable[..., Any]:
        """Return the registered handler for one tool name, refusing a missing entry."""
        if handlers is None or name not in handlers:
            raise RuntimeError(f"tool {name} has no handler")
        return handlers[name]

    # ------------------------------------------------------------------
    # ctx surface (contract: local://v2-tool-contract.json)
    # ------------------------------------------------------------------

    def _live_doc_entry(self, doc: Any) -> _DocEntry:
        """Resolve (or lazily adopt) the lifetime entry of a live document.

        A stale instance of a deleted/replaced document never adopts the
        live entry and never reports its identity: this raises, which is
        exactly the fail-closed signal the FEM result-loading guard checks
        BEFORE the native loader mutates anything.
        """

        name = doc.Name  # a dying document object may not answer
        with self._doc_lock:
            entry = self._doc_entries.get(name)
            if entry is None:
                # First sighting (e.g. open before observer registration).
                entry = _DocEntry(uid=uuid.uuid4().hex, instance=doc, generation=0)
                self._doc_entries[name] = entry
            elif entry.instance is not doc or entry.retired:
                raise ToolError(
                    VALIDATION_FAILED,
                    f"document '{name}' is no longer the current instance",
                    {"name": name},
                )
            return entry

    def document_identity(self, doc: Any) -> str:
        """Lifetime UUID of the live document instance behind ``doc``.

        Unlike a ``doc.Name`` key, a document closed and reopened under the
        same name gets a fresh identity, so identity/generation-bound
        tokens from the previous instance are stale by construction.
        """

        return self._live_doc_entry(doc).uid

    def document_generation(self, doc: Any) -> int:
        """Monotonic per-name change counter; never resets across reopen."""

        return self._live_doc_entry(doc).generation

    def require_document(self, name: str, *, project: _ProjectScope | None = None) -> Any:
        """Return the named open document, raising DOCUMENT_NOT_FOUND otherwise."""
        if not isinstance(name, str) or not name:
            raise ToolError(DOCUMENT_NOT_FOUND, "document name must be a non-empty string")
        doc = FreeCAD.listDocuments().get(name)
        if doc is None or not self.document_in_scope(doc, project=project):
            raise ToolError(DOCUMENT_NOT_FOUND, f"no such document: {name}", {"name": name})
        return doc

    @property
    def project_root(self) -> str | None:
        """The working folder for new requests."""
        return self._project.root

    @property
    def project_restricted(self) -> bool:
        """Whether shared project grants currently restrict this server."""
        return self._project.restricted

    # -- Named agent credentials and project grants ------------------------

    def _check_agent_session_admission(self, label: str, *, enrollment: bool = False) -> None:
        """Check session creation under the server state lock."""
        if not 1 <= len(label) <= 80:
            raise ToolError(VALIDATION_FAILED, "Enter a session name of 1 to 80 characters.")
        if not label.isprintable():
            raise ToolError(VALIDATION_FAILED, "Use printable characters in the session name.")
        if not self.require_agent_sessions or self._state != "running":
            raise ToolError(SERVER_BUSY, "Start the MCP server with separate sessions enabled.")
        if any(
            session.label.casefold() == label.casefold()
            for session in self._agent_sessions.values()
        ):
            if not enrollment:
                raise ToolError(VALIDATION_FAILED, "Use a distinct name for each agent session.")
            raise ToolError(
                VALIDATION_FAILED,
                "A session already has this name. Verify it is the session you requested before "
                "copying its token or revoking it in Manage Agent Sessions. "
                "Choose a different name for a new request.",
                {"reason": "session_exists", "nextAction": "manage_agent_sessions"},
            )
        if len(self._agent_sessions) >= MAX_AGENT_SESSIONS:
            raise ToolError(SERVER_BUSY, "Revoke a session before creating another.")

    def create_agent_session(
        self,
        label: str,
        *,
        approved_operation: _Operation | None = None,
        approved_folder: SavedFolder | None = None,
    ) -> str:
        """Publish the credential and any initial folder grant together."""
        label = " ".join(label.split())
        roots = None
        checked_grants = frozenset()
        if approved_folder is not None:
            root = approved_folder.path
            roots = self._capture_allowed_roots()
            try:
                current_root = self.project_folder(root, roots=roots)
            except ToolError:
                current_root = None
            if current_root != root or SavedFolder.current(root) != approved_folder:
                raise ToolError(
                    CONSENT_DENIED,
                    "The project folder changed. Approve it again.",
                    {"reason": "folder_target_changed"},
                )
            checked_grants = self.check_project_folder_available(root, None)
        project_change = (
            self._project_changes_lock if approved_folder is not None else nullcontext()
        )
        with project_change, self._state_lock, self._ops_lock:
            self._check_agent_session_admission(label, enrollment=approved_operation is not None)
            session_id = uuid.uuid4().hex
            project = _ProjectScope(session_id=session_id)
            if approved_folder is not None:
                self._check_folder_commit(roots, checked_grants, session_id=None)
                project = _ProjectScope(
                    root=approved_folder.path,
                    folders=(_FolderGrant(approved_folder.path, approved_folder),),
                    session_id=session_id,
                )
            if approved_operation is not None:
                self._check_local_approval(approved_operation)
            self._agent_sessions[session_id] = _AgentSession(
                label, secrets.token_urlsafe(32), project
            )
        return session_id

    def agent_sessions(self) -> list[tuple[str, str]]:
        """Return IDs and labels for the local session manager."""
        with self._state_lock:
            return [(identity, session.label) for identity, session in self._agent_sessions.items()]

    def agent_session_rows(self) -> list[tuple[str, str, bool, bool]]:
        """Snapshot the session manager's rows under one lock."""
        with self._state_lock:
            return [
                (identity, session.label, session.persistent, not session.revoked.is_set())
                for identity, session in self._agent_sessions.items()
            ]

    def agent_session_token(self, session_id: str) -> str:
        session = self._live_agent_session(session_id)
        if session is None:
            raise ToolError(CONSENT_DENIED, "The agent session is no longer available.")
        return session.token

    def agent_session_matches_token(self, session_id: str, value: str) -> bool:
        """Identify the local clipboard value even if the session is unavailable."""
        with self._state_lock:
            session = self._agent_sessions.get(session_id)
            return session is not None and session.token == value

    def agent_session_is_persistent(self, session_id: str) -> bool:
        return self._require_agent_session(session_id).persistent

    def set_agent_session_persistent(self, session_id: str, persistent: bool) -> None:
        """Commit the checkbox change before publishing it to the session manager."""
        with self._project_changes_lock:
            with self._state_lock:
                self._check_project_change(session_id)
                session = self._require_agent_session(session_id)
                if persistent == session.persistent:
                    return
                updated = replace(session, persistent=persistent)
            self._save_agent_sessions({session_id: updated})
            with self._state_lock:
                self._check_project_change(session_id)
                self._agent_sessions[session_id] = updated

    def _saved_agent_sessions(self) -> dict[str, SavedAgentSession]:
        return {
            identity: self._saved_agent_session(identity, session)
            for identity, session in self._agent_sessions.items()
            if session.persistent and not session.revoked.is_set()
        }

    @staticmethod
    def _saved_agent_session(identity: str, session: _AgentSession) -> SavedAgentSession:
        # Every named folder grant records the approved directory's identity.
        return SavedAgentSession(
            identity,
            session.label,
            session.token,
            session.project.root,
            tuple(grant.directory for grant in session.project.folders),
        )

    def _save_agent_sessions(
        self,
        changes: Mapping[str, _AgentSession | None],
        *,
        approved_operation: _Operation | None = None,
        defer_on_stale: bool = False,
    ) -> bool:
        """Write proposed records while holding only the project changes lock."""
        with self._state_lock:
            self._check_project_change(None)
            saved = self._saved_agent_sessions()
        if defer_on_stale and (
            self._agent_store.profile_changed or self._agent_store.profile_unavailable
        ):
            return False
        for session_id, updated in changes.items():
            if updated is not None and updated.persistent:
                saved[session_id] = self._saved_agent_session(session_id, updated)
            else:
                saved.pop(session_id, None)

        def check_commit():
            with self._state_lock:
                self._check_project_change(None, approved_operation)

        try:
            self._agent_store.save(list(saved.values()), before_replace=check_commit)
        except SettingsError as exc:
            if defer_on_stale and (
                isinstance(exc, StaleSessionProfile) or self._agent_store.profile_unavailable
            ):
                return False
            raise ToolError(
                VALIDATION_FAILED,
                "Could not save agent sessions. Check access to the FreeCAD profile. "
                "Restart the server if the saved sessions changed.",
                {"reason": "session_storage"},
            ) from exc
        return True

    def _agent_session_current(self, session: _AgentSession) -> bool:
        return not session.revoked.is_set() and (
            not session.persistent or self._agent_store.is_current()
        )

    def _require_agent_session(self, session_id: str) -> _AgentSession:
        session = self._agent_sessions.get(session_id)
        if session is None:
            raise ToolError(CONSENT_DENIED, "The agent session has ended.")
        return session

    def _require_available_agent_session(self, session_id: str) -> _AgentSession:
        session = self._require_agent_session(session_id)
        if session.revoked.is_set():
            raise ToolError(CONSENT_DENIED, "Reload saved sessions before changing this session.")
        return session

    def revoke_agent_session(self, session_id: str) -> None:
        """Revoke the credential and cancel only that session's outstanding work."""
        session = None
        try:
            with self._project_changes_lock:
                with self._subscription_admission_lock, self._state_lock, self._ops_lock:
                    session = self._agent_sessions.pop(session_id, None)
                    if session is None:
                        return
                    self._end_agent_session_work(session_id, session)
                if session.persistent:
                    self._save_agent_sessions({session_id: None})
        except ToolError as exc:
            self._invalidate_stale_agent_sessions(wait=True)
            raise ToolError(
                VALIDATION_FAILED,
                "The session was revoked in this running server. Its saved credential "
                "may return after a restart until the session file is updated or removed.",
                {"reason": "session_storage"},
            ) from exc
        finally:
            if session is not None:
                self._end_legacy_agent_sessions((session_id,))

    def _end_agent_session_work(self, session_id: str, session: _AgentSession) -> None:
        """Retire the credential, operations and streams under the admission locks."""
        session.revoked.set()
        for op in self._ops.values():
            if op.project.session_id == session_id:
                op.cancel_event.set()
        self._registry.close_matching(lambda principal: _agent_id(principal) == session_id)

    def _end_legacy_agent_sessions(self, session_ids: Iterable[str]) -> None:
        http = self._http
        if http is not None:
            for session_id in session_ids:
                http.legacy.revoke_principal(f"{_AGENT_PRINCIPAL_PREFIX}{session_id}")

    def _invalidate_stale_agent_sessions(self, *, wait: bool = False) -> None:
        """Stop work relying on an obsolete saved profile without changing the file."""
        if self._agent_store is None or not self._project_changes_lock.acquire(blocking=wait):
            return
        try:
            with self._state_lock:
                if self._state != "running":
                    return
                sessions = {
                    identity: session
                    for identity, session in self._agent_sessions.items()
                    if session.persistent and not session.revoked.is_set()
                }
            if not sessions or self._agent_store.is_current():
                return
            self._agent_store.invalidate()
            # The file revision covers the whole saved set. We cannot tell
            # which session or grant changed without reloading the profile.
            with self._subscription_admission_lock, self._state_lock, self._ops_lock:
                for identity, session in sessions.items():
                    if self._agent_sessions.get(identity) is session:
                        self._end_agent_session_work(identity, session)
        finally:
            self._project_changes_lock.release()
        self._end_legacy_agent_sessions(sessions)

    def _check_subscription_profile(self, session_id: str) -> None:
        with self._state_lock:
            session = self._agent_sessions.get(session_id)
        if session is not None and session.persistent:
            self._invalidate_stale_agent_sessions(wait=True)

    def _live_agent_session(self, session_id: str | None) -> _AgentSession | None:
        """Check saved credentials without blocking unrelated state readers."""
        with self._state_lock:
            session = self._agent_sessions.get(session_id)
            if self._state != "running" or session is None or session.revoked.is_set():
                return None
            if not session.persistent:
                return session
        with self._project_changes_lock:
            with self._state_lock:
                session = self._agent_sessions.get(session_id)
            if session is not None and self._agent_session_current(session):
                with self._state_lock:
                    if self._state == "running" and self._agent_sessions.get(session_id) is session:
                        return session
        return None

    def _authenticate_agent(self, candidate: bytes) -> str | None:
        request_token = self.connection_token()
        if request_token and hmac.compare_digest(candidate, request_token.encode("utf-8")):
            if self._agent_principal_is_live(SESSION_REQUEST_PRINCIPAL):
                return SESSION_REQUEST_PRINCIPAL
            return None
        with self._state_lock:
            for session_id, session in self._agent_sessions.items():
                if hmac.compare_digest(candidate, session.token.encode("ascii")):
                    matched_id = session_id
                    break
            else:
                return None
        if self._live_agent_session(matched_id) is None:
            return None
        return f"{_AGENT_PRINCIPAL_PREFIX}{matched_id}"

    def _agent_principal_is_live(self, principal: str) -> bool:
        """Check in-memory admission under the adapter's registration lock."""
        with self._state_lock:
            if self._state != "running":
                return False
            if principal == SESSION_REQUEST_PRINCIPAL:
                return self.require_agent_sessions
            session = self._agent_sessions.get(_agent_id(principal))
            return session is not None and not session.revoked.is_set()

    def _project_for_principal(
        self, principal: str, *, verify_folders: bool = True
    ) -> _ProjectScope:
        if not self.require_agent_sessions:
            return self._project
        session_id = _agent_id(principal)
        while True:
            session = self._live_agent_session(session_id)
            if session is None:
                raise ProtocolError(INVALID_REQUEST, "The agent session has ended.")
            current = session.project
            if not verify_folders:
                return current
            project = self._revalidate_session_folders(current)
            if project is not current:
                with self._project_changes_lock:
                    with self._state_lock:
                        if self._agent_sessions.get(session_id) is not session:
                            continue
                        if session.revoked.is_set():
                            raise ProtocolError(INVALID_REQUEST, "The agent session has ended.")
                    try:
                        self._change_project(project)
                    except ToolError as exc:
                        if (exc.details or {}).get("reason") == "session_storage":
                            raise
                        raise ProtocolError(INVALID_REQUEST, exc.message, exc.details) from exc
                self._publish_documents_updated(session_id)
            return project

    @staticmethod
    def _revalidate_session_folders(project: _ProjectScope) -> _ProjectScope:
        """Retire missing or replaced approvals and retain inaccessible ones."""
        checked = Server._check_directory_identities(project)
        retained = set(checked.available) | set(checked.unavailable)
        return project.with_folders(tuple(grant for grant in project.folders if grant in retained))

    def _current_project(self, session_id: str | None) -> _ProjectScope:
        if session_id is not None:
            return self._require_agent_session(session_id).project
        if self.require_agent_sessions:
            raise ToolError(CONSENT_DENIED, "Select an agent session.")
        return self._project

    def project_status(self, session_id: str | None) -> dict:
        project = (
            self._require_available_agent_session(session_id).project
            if session_id is not None
            else self._current_project(session_id)
        )
        return {
            "projectRoot": project.root,
            "projectFolders": [grant.root for grant in project.folders],
        }

    def _retained_folders(
        self, project: _ProjectScope, verified: tuple[_FolderGrant, ...] | None = None
    ) -> tuple[_FolderGrant, ...]:
        try:
            current = self._current_project(project.session_id)
        except ToolError:
            return ()
        if verified is None:
            return project.retained_folders(current)
        return tuple(grant for grant in project.active_approvals(current) if grant in verified)

    def _request_project_is_valid(
        self, project: _ProjectScope, verified: tuple[_FolderGrant, ...] | None = None
    ) -> bool:
        if project is self._session_request_scope:
            return self._state == "running"
        try:
            if project.folders:
                return bool(self._retained_folders(project, verified))
            return project is self._current_project(project.session_id)
        except ToolError:
            return False

    def _project_contains(self, path: str, project: _ProjectScope) -> bool:
        return any(path_in_root(path, grant.root) for grant in self._retained_folders(project))

    @staticmethod
    def _check_directory_identities(project: _ProjectScope) -> _CheckedFolders:
        available, unavailable = [], []
        for grant in project.folders:
            try:
                if grant.directory is None or SavedFolder.inspect(grant.root) == grant.directory:
                    available.append(grant)
            except OSError:
                unavailable.append(grant)
        return _CheckedFolders(tuple(available), tuple(unavailable))

    def _verify_project_folders(self, project: _ProjectScope) -> _CheckedFolders:
        """Read file identities before taking locks to compare approval lifetimes."""
        if project.session_id is not None and self._live_agent_session(project.session_id) is None:
            raise ToolError(CONSENT_DENIED, "The agent session is no longer available.")
        return self._check_directory_identities(project)

    def _check_project(
        self,
        project: _ProjectScope,
        verified: _CheckedFolders | None = None,
        *,
        allow_unavailable: bool = False,
    ) -> None:
        """Fail a request once it has lost its entire admitted scope."""
        if verified is None:
            verified = self._verify_project_folders(project)
        if project.session_id is not None:
            session = self._require_agent_session(project.session_id)
            if session.revoked.is_set():
                raise ToolError(CONSENT_DENIED, "The agent session has ended.")
        if not self._request_project_is_valid(project, verified.available):
            if verified.unavailable and self._retained_folders(project, verified.unavailable):
                if allow_unavailable:
                    return
                raise ToolError(
                    PATH_NOT_ALLOWED,
                    "The approved project folders are unavailable.",
                    {"reason": "project_folder_unavailable"},
                )
            raise ToolError(
                CONSENT_DENIED,
                "The approved project changed. Retry the request.",
                {"reason": "project_changed"},
            )

    def _allowed_path(
        self, path: str, *, recovery: bool, roots: _AllowedRoots | None = None
    ) -> str:
        real = os.path.realpath(path)
        roots = roots or self._capture_allowed_roots()
        allowed = roots.resolved
        recovery_directory = os.path.expanduser(str(self.settings.get("recovery_directory") or ""))
        if recovery and os.path.isabs(recovery_directory) and os.path.isdir(recovery_directory):
            allowed = (*allowed, os.path.realpath(recovery_directory))
        if any(path_in_root(real, root) for root in allowed):
            return real
        if any(path_in_root(real, root) for root in roots.redirected):
            raise _allowed_root_redirected(path=real)
        raise ToolError(
            PATH_NOT_ALLOWED, f"path is outside the allowed roots: {path}", {"path": real}
        )

    def project_folder(self, path: str, *, roots: _AllowedRoots | None = None) -> str:
        """Validate the directory to display in the local approval dialog."""
        directory = self._allowed_path(os.path.expanduser(path), recovery=False, roots=roots)
        if not os.path.isdir(directory):
            raise ToolError(VALIDATION_FAILED, f"Project folder does not exist: {directory}")
        return directory

    def approve_project_folder(
        self,
        approved_directory: str,
        *,
        session_id: str | None = None,
        approved_operation: _Operation | None = None,
        expected_project: _ProjectScope | None = None,
    ) -> _ProjectScope:
        """Add a grant on the GUI thread and update native document visibility."""
        roots = self._capture_allowed_roots()
        if self.project_folder(approved_directory, roots=roots) != approved_directory:
            raise ToolError(
                CONSENT_DENIED,
                "The project folder changed. Approve it again.",
                {"reason": "folder_target_changed"},
            )
        directory = None
        if session_id is not None:
            directory = SavedFolder.current(approved_directory)
            if directory is None:
                raise ToolError(
                    CONSENT_DENIED,
                    "The project folder changed. Approve it again.",
                    {"reason": "folder_target_changed"},
                )
        checked_grants = self.check_project_folder_available(approved_directory, session_id)
        with self._project_changes_lock:
            with self._state_lock, self._ops_lock:
                self._check_project_change(session_id, approved_operation, expected_project)
                self._check_folder_commit(roots, checked_grants, session_id=session_id)
                current = self._current_project(session_id)
            if any(
                grant.root == approved_directory and grant.is_current() for grant in current.folders
            ):
                return current
            folders = tuple(grant for grant in current.folders if grant.root != approved_directory)
            project = current.with_folders((*folders, _FolderGrant(approved_directory, directory)))
            self._change_project(project, approved_operation=approved_operation)
        self._publish_grant_change(session_id)
        return project

    def _check_folder_commit(
        self,
        roots: _AllowedRoots,
        checked_grants: frozenset[_FolderGrant],
        *,
        session_id: str | None,
    ) -> None:
        """Under state and operation locks, reject additions since the filesystem checks."""
        if roots.configured != self._configured_roots():
            raise ToolError(
                CONSENT_DENIED,
                "Allowed roots changed. Approve the folder again.",
                {"reason": "allowed_roots_changed"},
            )
        if not self._other_session_grants(session_id) <= checked_grants:
            raise ToolError(
                CONSENT_DENIED,
                "Agent folder grants changed. Request approval again.",
                {"reason": "project_changed"},
            )

    def revoke_project_folder(
        self, directory: str | None = None, *, session_id: str | None = None
    ) -> None:
        """Remove grants and update native document visibility on the GUI thread."""
        with self._project_changes_lock:
            with self._state_lock:
                self._check_project_change(session_id)
                current = self._current_project(session_id)
            folders = tuple(
                grant
                for grant in current.folders
                if directory is not None and grant.root != directory
            )
            if folders == current.folders:
                return
            self._change_project(current.with_folders(folders))
        self._publish_grant_change(session_id)

    def set_working_folder(self, directory: str, *, session_id: str | None = None) -> None:
        """Change the relative-path base for future requests within the approved set."""
        with self._project_changes_lock:
            with self._state_lock:
                self._check_project_change(session_id)
                current = self._current_project(session_id)
            if not any(grant.root == directory and grant.is_current() for grant in current.folders):
                raise ToolError(PATH_NOT_ALLOWED, "Select an approved project folder.")
            try:
                project = current.with_working_folder(directory)
            except ValueError as exc:
                raise ToolError(PATH_NOT_ALLOWED, str(exc)) from exc
            if project is current:
                return
            self._change_project(project)
        self._publish_documents_updated(session_id)

    def _other_session_grants(self, session_id: str | None) -> frozenset[_FolderGrant]:
        """Snapshot other grants under state and operation locks, including draining work."""
        if not self.require_agent_sessions:
            return frozenset()
        projects = [session.project for session in self._agent_sessions.values()]
        projects.extend(op.project for op in self._ops.values())
        return frozenset(
            grant
            for project in projects
            if project.session_id != session_id
            for grant in project.folders
        )

    def check_project_folder_available(
        self, directory: str, session_id: str | None
    ) -> frozenset[_FolderGrant]:
        """Check physical folder overlap outside the locks used to commit grants."""
        with self._state_lock, self._ops_lock:
            grants = self._other_session_grants(session_id)
        if grants:
            try:
                overlap = folders_overlap(directory, {grant.root for grant in grants})
            except OSError as exc:
                try:
                    FreeCAD.Console.PrintWarning(
                        f"[MCP] Could not verify folder grant {exc.filename or directory!r}: "
                        f"{exc.strerror or type(exc).__name__}\n"
                    )
                except Exception:
                    pass  # A console failure must not send the filesystem error to the client.
                raise ToolError(
                    PATH_NOT_ALLOWED,
                    "Could not verify a folder grant. The FreeCAD Report view identifies it.",
                    {"reason": "folder_identity_unavailable"},
                ) from None
            if overlap:
                raise ToolError(
                    CONSENT_DENIED,
                    "This folder overlaps another agent session or its draining work.",
                    {"reason": "project_overlap"},
                )
        return grants

    def _check_local_approval(self, operation: _Operation) -> None:
        if operation.cancel_event.is_set():
            raise ToolError(CONSENT_DENIED, "FreeCAD approval cancelled", {"reason": "cancelled"})
        if self._clock() >= operation.deadline_mono:
            raise ToolError(CONSENT_DENIED, "FreeCAD approval timed out", {"reason": "timeout"})

    def _check_project_change(
        self,
        session_id: str | None,
        operation: _Operation | None = None,
        expected_project: _ProjectScope | None = None,
    ) -> None:
        """Check the server and approval lifetime before a project transition."""
        if self._state != "running":
            raise ToolError(SERVER_BUSY, "Start the MCP server before selecting a project.")
        if session_id is not None:
            self._require_available_agent_session(session_id)
        if operation is not None:
            self._check_local_approval(operation)
        if expected_project is not None and expected_project is not self._current_project(
            session_id
        ):
            raise ToolError(
                CONSENT_DENIED,
                "The project folders changed during approval. Request approval again.",
                {"reason": "project_changed"},
            )

    def _change_project(
        self, project: _ProjectScope, *, approved_operation: _Operation | None = None
    ) -> None:
        """Save then publish a scope while holding the project changes lock."""
        session_id = project.session_id
        persistent = False
        if session_id is not None:
            with self._state_lock:
                session = self._require_agent_session(session_id)
                updated = replace(session, project=project)
                persistent = updated.persistent
            if persistent:
                self._save_agent_sessions(
                    {session_id: updated}, approved_operation=approved_operation
                )
        with self._state_lock, self._ops_lock:
            self._check_project_change(session_id, None if persistent else approved_operation)
            if session_id is None:
                self._project = project
            else:
                self._agent_sessions[session_id] = updated
            self._cancel_out_of_scope_operations(approved_operation)

    def _cancel_out_of_scope_operations(self, approved_operation: _Operation | None = None) -> None:
        """Cancel lost scopes and work already known to depend on a revoked path."""
        checked = {}
        for op in self._ops.values():
            # The operation that obtained local approval must return its grant receipt.
            if op is approved_operation:
                continue
            if op.project not in checked:
                try:
                    if op.project is self._session_request_scope:
                        current = self._session_request_scope
                    else:
                        current = self._current_project(op.project.session_id)
                except ToolError:
                    folders, valid = (), False
                else:
                    folders = op.project.active_approvals(current)
                    valid = bool(folders) if op.project.folders else op.project is current
                checked[op.project] = (folders, valid)
            folders, valid = checked[op.project]
            if not valid or any(
                not any(path_in_root(path, grant.root) for grant in folders)
                for path in op.project_paths
            ):
                op.cancel_event.set()

    def track_new_document(self, doc: Any, *, project: _ProjectScope | None = None) -> None:
        """Assign an untitled document to the working folder that created it."""
        project = project or self._project
        if project.root is not None:
            entry = self._live_doc_entry(doc)
            entry.project_root = project.root
            entry.session_id = project.session_id
            if project.session_id is not None:
                entry.visible_to_session = True
                self._publish_documents_updated(project.session_id)

    def claim_opened_document(self, doc: Any, project: _ProjectScope) -> None:
        """Associate a successfully opened file with its authenticated agent."""
        if project.session_id is None:
            return
        entry = self._live_doc_entry(doc)
        if entry.session_id not in (None, project.session_id):
            raise ToolError(DOCUMENT_NOT_FOUND, "This document belongs to a different session.")
        path = self._project_document_path(doc)
        if path is None:
            raise ToolError(DOCUMENT_NOT_FOUND, "The opened document has no approved path.")
        self.canonical_path(path, project=project)
        check_document_links(doc)
        entry.session_id = project.session_id
        entry.visible_to_session = True
        self._publish_documents_updated(project.session_id)

    def _project_document_location(self, doc: Any) -> str | None:
        """Read the native file name or the folder assigned to an untitled document."""
        path = str(doc.FileName or "")
        if path:
            return path if os.path.isabs(path) else None
        return self._live_doc_entry(doc).project_root

    def _project_document_path(self, doc: Any) -> str | None:
        location = self._project_document_location(doc)
        return os.path.realpath(location) if location is not None else None

    def document_in_scope(self, doc: Any, *, project: _ProjectScope | None = None) -> bool:
        """Check saved paths or the native identity of a project-created untitled document."""
        project = project or self._project
        if not project.folders:
            return not project.restricted and project is not self._session_request_scope
        if doc is None:
            return False
        try:
            if (
                project.session_id is not None
                and self._live_doc_entry(doc).session_id != project.session_id
            ):
                return False
            path = self._project_document_path(doc)
            if path is None:
                return False
            self.canonical_path(path, project=project)
            if project.session_id is not None:
                check_document_links(doc)
            return True
        except (ToolError, AttributeError, ReferenceError, RuntimeError):
            return False

    def require_object(self, doc: Any, name: str) -> Any:
        """Return the named object or OBJECT_NOT_FOUND with suggestions and a nextTool hint."""
        obj = doc.getObject(name)
        if obj is None:
            try:
                from .tools.objects import _suggestions

                candidates = [str(entry.Name) for entry in (doc.Objects or ())]
                suggestions = _suggestions(name, candidates)
            except Exception:
                suggestions = []
            raise ToolError(
                OBJECT_NOT_FOUND,
                f"no such object: {name}",
                {
                    "document": doc.Name,
                    "object": name,
                    "suggestions": suggestions,
                    "nextTool": self._checked_next_tool("inspect_objects"),
                },
            )
        return obj

    def check_document_idle(self, doc: Any) -> None:
        """Reject mutations while a FEM solve retains the document."""

        identity = self.document_identity(doc)
        with self._solves_lock:
            solving = identity in self.active_solves
        if solving:
            raise ToolError(
                SERVER_BUSY,
                f"document '{identity}' has a running FEM solve",
                {"reason": "document_solving", "document": identity},
            )

    def canonical_path(
        self, path: Any, *, project: _ProjectScope | None = None, recovery: bool = True
    ) -> str:
        """Resolve a path within allowed roots and any retained project grants.

        Relative project paths use the admitted working folder. Only outside
        project mode is an existing absolute recovery directory implicitly allowed.
        """
        if not isinstance(path, str) or not path:
            raise ToolError(VALIDATION_FAILED, "path must be a non-empty string")
        project = project or self._project
        if project is self._session_request_scope:
            raise ToolError(PATH_NOT_ALLOWED, "Session request credentials cannot access files.")
        if project.session_id is not None and not project.folders:
            raise ToolError(PATH_NOT_ALLOWED, "Request approval for a project folder first.")
        resolved = os.path.expanduser(path)
        if project.folders:
            try:
                resolved = resolve_project_path(resolved, project.root)
            except ValueError as exc:
                if project.root is None:
                    raise _working_folder_required(str(exc), path=path) from exc
                raise ToolError(PATH_NOT_ALLOWED, str(exc), {"path": path}) from exc
        real = self._allowed_path(resolved, recovery=recovery and not project.restricted)
        if project.restricted and not self._project_contains(real, project):
            raise ToolError(
                PATH_NOT_ALLOWED,
                f"path is outside the approved project folders: {path}",
                {"path": real},
            )
        if project.session_id is not None:
            self._guard_session_file(real, project.session_id)
        return real

    def _guard_session_file(self, path: str, session_id: str) -> None:
        """Refuse file aliases and files still held open by another session."""
        try:
            identity = session_file_identity(path)
            for doc in self.App.listDocuments().values():
                try:
                    entry = self._live_doc_entry(doc)
                except ToolError:
                    # Ownership can be unavailable as the native document reloads.
                    entry = None
                if entry is not None and entry.session_id in (None, session_id):
                    continue
                # Revoking a credential leaves its document ownership intact.
                filename = str(doc.FileName or "")
                if not filename:
                    continue
                same_file = os.path.normcase(os.path.realpath(filename)) == os.path.normcase(path)
                if not same_file and identity is not None:
                    try:
                        same_file = file_identity(os.stat(filename)) == identity
                    except FileNotFoundError:
                        pass
                if same_file:
                    raise ToolError(
                        PATH_NOT_ALLOWED,
                        "This file belongs to another agent session.",
                        {"reason": "file_owned_by_another_session"},
                    )
        except OSError as exc:
            raise ToolError(
                PATH_NOT_ALLOWED,
                "Could not verify file ownership.",
                {"reason": "file_identity_unavailable"},
            ) from exc

    def file_fingerprint(self, path: Any) -> dict | None:
        """Stat identity of ``path``; ``None`` when it cannot be statted."""

        try:
            st = os.stat(path)
        except OSError:
            return None
        return {
            "device": st.st_dev,
            "inode": st.st_ino,
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "ctime_ns": st.st_ctime_ns,
        }

    def ensure_script_namespace(self, session_id: str) -> dict:
        """Return the named script session, capped at 32 live sessions.

        One allocator for ``run_script``: new sessions are seeded with the
        FreeCAD/App/Gui bindings, and a 33rd session is refused with
        ``SERVER_BUSY`` instead of evicting live state.
        """

        if not isinstance(session_id, str) or not session_id:
            raise ToolError(VALIDATION_FAILED, "session_id must be a non-empty string")
        with self._script_lock:
            namespace = self.script_namespaces.get(session_id)
            if namespace is None:
                if len(self.script_namespaces) >= MAX_SCRIPT_SESSIONS:
                    raise ToolError(
                        SERVER_BUSY,
                        "script session limit reached; restart the server to reset",
                        {"reason": "session_limit", "limit": MAX_SCRIPT_SESSIONS},
                    )
                namespace = {"FreeCAD": self.App, "App": self.App, "Gui": self.Gui}
                self.script_namespaces[session_id] = namespace
            return namespace

    # ------------------------------------------------------------------
    # Document observer wiring
    # ------------------------------------------------------------------

    def _on_document_event(
        self,
        doc: Any,
        *,
        bump: bool,
        publish: bool,
        created: bool = False,
        deleted: bool = False,
    ) -> None:
        """Track document lifetimes and keep each name's generation monotonic."""

        try:
            name = doc.Name
        except Exception:
            if not deleted:
                return
            # Native teardown can invalidate the wrapper before its name is read.
            with self._doc_lock:
                name = next(
                    (key for key, entry in self._doc_entries.items() if entry.instance is doc),
                    None,
                )
            if name is None:
                return
        replaced = None
        # Cache readers must see retirement even before the deferred GUI pass.
        with self._capabilities_lock, self._doc_lock:
            entry = self._doc_entries.get(name)
            if entry is None:
                entry = _DocEntry(uid=uuid.uuid4().hex, instance=doc, generation=0)
                self._doc_entries[name] = entry
            elif entry.instance is not doc:
                if deleted:
                    return
                # Same-name reopen: new lifetime identity, monotonic count.
                if not entry.retired:
                    replaced = entry
                    replaced.retired = True
                entry = _DocEntry(
                    uid=uuid.uuid4().hex,
                    instance=doc,
                    generation=entry.generation + 1,
                )
                self._doc_entries[name] = entry
            elif entry.retired:
                if not created:
                    return
                # FreeCAD's Revert emits delete and create on the same object.
                # Start a fresh lifetime while preserving that document's owner.
                entry = replace(
                    entry,
                    uid=uuid.uuid4().hex,
                    visible_to_session=False,
                    retired=False,
                )
                self._doc_entries[name] = entry
            if deleted:
                entry.retired = True
            if bump:
                entry.generation += 1
        try:
            if replaced is not None and replaced.session_id is not None:
                self._queue_owned_document_update(name, replaced, invalidate=True)
            if publish:
                session_id = entry.session_id
                if session_id is None and not self.require_agent_sessions:
                    self._publish_documents_updated(None)
                elif session_id is not None:
                    self._queue_owned_document_update(name, entry, invalidate=bump)
        except Exception:
            pass  # observer callbacks must never raise into FreeCAD

    def _queue_owned_document_update(
        self, name: str, entry: _DocEntry, *, invalidate: bool
    ) -> None:
        """Queue a document update, keeping activation separate from model changes."""
        with self._state_lock, self._capabilities_lock:
            session = self._agent_sessions.get(entry.session_id)
            if session is None:
                return
            if invalidate:
                session.discovery.epoch += 1
            previous = self._owned_document_updates.get(entry)
            self._owned_document_updates[entry] = (
                name,
                invalidate or bool(previous and previous[1]),
            )
        self._schedule_owned_document_updates()

    def _queue_link_visibility_check(self) -> None:
        """Defer checks for potential backlink changes to a single GUI pass."""
        if not self.require_agent_sessions:
            return
        with self._state_lock, self._capabilities_lock:
            if not self._agent_sessions:
                return
            self._link_visibility_epoch += 1
        self._schedule_owned_document_updates()

    def _schedule_owned_document_updates(self) -> None:
        with self._capabilities_lock:
            if self._owned_document_update_scheduled:
                return
            if (
                not self._owned_document_updates
                and self._checked_link_visibility_epoch == self._link_visibility_epoch
            ):
                return
            self._owned_document_update_scheduled = True
        try:
            QtCore.QTimer.singleShot(0, self._flush_owned_document_updates)
        except Exception:
            # Keep pending work so the next observer event can schedule it again.
            with self._capabilities_lock:
                self._owned_document_update_scheduled = False

    def _open_documents_for_observer(self) -> dict:
        try:
            return self.App.listDocuments()
        except Exception:
            return {}

    def _owned_document_location(
        self, doc: Any, entry: _DocEntry, project: _ProjectScope
    ) -> str | None:
        """Read native document scope on the GUI thread, outside server locks."""
        if entry.retired:
            return None
        try:
            if doc is entry.instance and self.document_in_scope(doc, project=project):
                return self._project_document_location(doc)
        except Exception:
            pass  # Native objects can disappear during document teardown.
        return None

    def _flush_owned_document_updates(self) -> None:
        """Check each affected document once on the GUI thread after observer callbacks."""
        with self._capabilities_lock:
            updates = dict(self._owned_document_updates)
            link_epoch = self._link_visibility_epoch
            check_targets = link_epoch != self._checked_link_visibility_epoch
        notify = set()
        try:
            documents = self._open_documents_for_observer()
            entries = {entry: name for entry, (name, _) in updates.items()}
            if check_targets:
                with self._doc_lock:
                    for name, entry in self._doc_entries.items():
                        if entry.session_id is not None and (
                            name in documents or entry.visible_to_session
                        ):
                            entries.setdefault(entry, name)
            for entry, name in entries.items():
                session_id = entry.session_id
                with self._state_lock:
                    session = self._agent_sessions.get(session_id)
                    project = session.project if session is not None else None
                if project is None:
                    continue
                source_path = self._owned_document_location(documents.get(name), entry, project)
                with self._state_lock, self._capabilities_lock:
                    current = self._agent_sessions.get(session_id)
                    if (
                        current is None
                        or current.project is not project
                        or current.revoked.is_set()
                    ):
                        continue
                    visible = source_path is not None
                    visibility_changed = visible != entry.visible_to_session
                    if visibility_changed and not visible and not entry.retired:
                        session.discovery.epoch += 1
                    if visibility_changed or (visible and entry in updates):
                        notify.add(session_id)
                    entry.visible_to_session = visible
                    probe = session.discovery.probe
                    if probe and probe.source_entry is entry:
                        if not visible:
                            session.discovery.probe = None
                        elif probe.source_path != source_path:
                            session.discovery.probe = replace(probe, source_path=source_path)
        finally:
            with self._capabilities_lock:
                for key, update in updates.items():
                    if self._owned_document_updates.get(key) is update:
                        self._owned_document_updates.pop(key)
                self._checked_link_visibility_epoch = link_epoch
                self._owned_document_update_scheduled = False
            self._schedule_owned_document_updates()
        for session_id in notify:
            self._publish_documents_updated(session_id)

    def _publish_grant_change(self, session_id: str | None) -> None:
        """Refresh the observer baseline before notifying clients of a GUI grant edit."""
        if session_id is not None:
            with self._state_lock:
                session = self._agent_sessions.get(session_id)
                project = session.project if session is not None else None
            if project is None:
                return
            documents = self._open_documents_for_observer()
            with self._doc_lock:
                owned = [
                    (name, entry)
                    for name, entry in self._doc_entries.items()
                    if entry.session_id == session_id
                ]
            visible = [
                (
                    entry,
                    self._owned_document_location(documents.get(name), entry, project) is not None,
                )
                for name, entry in owned
            ]
            with self._state_lock:
                current = self._agent_sessions.get(session_id)
                if current is None or current.project is not project or current.revoked.is_set():
                    return
                for entry, in_scope in visible:
                    entry.visible_to_session = in_scope
        self._publish_documents_updated(session_id)

    def _publish_documents_updated(self, session_id: str | None) -> None:
        if session_id is None:
            self._registry.publish_resource_updated(DOCUMENTS_RESOURCE_URI)
        else:
            self._registry.publish_resource_updated(
                DOCUMENTS_RESOURCE_URI, matches=lambda principal: _agent_id(principal) == session_id
            )

    def _invalidate_capabilities_for_document(self, doc: Any, *, saved: bool = False) -> None:
        """Retire a closed or moved probe source without exposing its former name."""
        try:
            name = str(doc.Name)
        except Exception:
            name = None
        location = None
        path = None
        if saved:
            try:
                location = self._project_document_location(doc)
                if location is not None:
                    path = self._allowed_path(location, recovery=False)
            except (ToolError, AttributeError, ReferenceError, RuntimeError, OSError):
                pass
        with self._capabilities_lock:
            # A probe in flight may have captured the document before this event.
            self._capabilities_epoch += 1
            snapshot = self._static_capabilities
            if not snapshot or name is None or snapshot.get("supportedTypesDocument") != name:
                return
            folders = self._capabilities_visibility.folders
            if path is None or not any(path_in_root(path, grant.root) for grant in folders):
                self._static_capabilities = self._without_document_types(snapshot)
                self._capabilities_source_path = None
            else:
                self._capabilities_source_path = location

    @staticmethod
    def _without_document_types(snapshot: dict) -> dict:
        return snapshot | {
            "supportedTypesDocument": None,
            "supportedTypes": {"unavailable": "refresh to probe an available document"},
        }

    def _register_observer(self) -> None:
        """Install the document observer with FreeCAD and record it registered."""
        self._observer = _DocumentObserver(self)
        FreeCAD.addDocumentObserver(self._observer)
        self._observer_registered = True

    def _remove_observer(self) -> None:
        """Remove the observer from FreeCAD; keep it recorded when removal fails."""
        if self._observer_registered:
            FreeCAD.removeDocumentObserver(self._observer)
            self._observer_registered = False
            self._observer = None

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def dispatch(self, validated: dict, principal: str, connection_id: Any) -> dict:
        """Route one protocol-validated request. Never raises for tool
        failures (those are complete isError results); raises
        :class:`ProtocolError` for protocol-level failures only."""

        method = validated["method"]
        if self._session_requests_only(principal):
            if method not in {"server/discover", "tools/list", "tools/call"}:
                raise ProtocolError(
                    METHOD_NOT_FOUND, "Use an agent session token for this request."
                )
            project = self._session_request_scope
        else:
            verify_folders = method in {"server/discover", "tools/call"} or (
                method == "resources/read"
                and validated["params"].get("uri") == DOCUMENTS_RESOURCE_URI
            )
            try:
                project = self._project_for_principal(principal, verify_folders=verify_folders)
            except ToolError as exc:
                if method == "tools/call":
                    project = self._project_for_principal(principal, verify_folders=False)
                    return self._dispatch_tools_call(
                        validated, principal, connection_id, project, admission_error=exc
                    )
                if method == "server/discover":
                    project = self._project_for_principal(principal, verify_folders=False)
                    return self._dispatch_discover(validated, project, admission_error=exc)
                raise ProtocolError(INVALID_REQUEST, exc.message, exc.details) from exc
        if method == "server/discover":
            return self._dispatch_discover(validated, project)
        if method == "tools/list":
            return self._dispatch_tools_list(validated, principal)
        if method == "tools/call":
            return self._dispatch_tools_call(validated, principal, connection_id, project)
        if method == "tasks/get":
            return self._dispatch_tasks_get(validated, principal)
        if method == "tasks/update":
            return self._dispatch_tasks_update(validated, principal)
        if method == "tasks/cancel":
            return self._dispatch_tasks_cancel(validated, principal)
        if method == "subscriptions/listen":
            return self._dispatch_listen(validated, principal, connection_id, project=project)
        if method == "resources/list":
            return self._dispatch_resources_list(validated)
        if method == "resources/read":
            return self._dispatch_resources_read(validated, project)
        raise ProtocolError(METHOD_NOT_FOUND, f"unknown method: {method}")

    # -- discovery / tools list (GUI independent, cached responses) ------

    def _dispatch_discover(
        self, validated: dict, project: _ProjectScope, *, admission_error: ToolError | None = None
    ) -> dict:
        """Answer ``server/discover`` from the cache or a GUI refresh when requested."""
        params = validated.get("params") or {}
        unknown = set(params) - {"refresh", "document", "_meta"}
        if unknown:
            raise ProtocolError(
                INVALID_PARAMS,
                f"invalid parameters: unknown discover parameters: {sorted(unknown)}",
            )
        refresh = params.get("refresh", False)
        if not isinstance(refresh, bool):
            raise ProtocolError(INVALID_PARAMS, "invalid parameters: refresh must be a boolean")
        document = params.get("document")
        if document is not None and (not isinstance(document, str) or not document):
            raise ProtocolError(
                INVALID_PARAMS,
                "invalid parameters: document must be a non-empty string",
            )
        if project is self._session_request_scope:
            if refresh or document is not None:
                raise ProtocolError(
                    METHOD_NOT_FOUND, "Use an agent session token for this request."
                )
            payload = {
                "supportedVersions": [SUPPORTED_PROTOCOL_VERSION],
                "capabilities": {"tools": {"listChanged": False}},
            }
            return _with_caching(
                _rpc_result(validated["id"], complete_result(payload)), CACHE_PRIVATE
            )
        if document is not None and refresh is not True:
            return _rpc_result(
                validated["id"],
                self._error_result(
                    ToolError(
                        VALIDATION_FAILED,
                        "document requires refresh=true",
                        {"document": document},
                    )
                ),
            )
        if admission_error is not None:
            snapshot = self._without_document_types(self._static_capabilities or {})
            refresh_error = {
                "code": admission_error.code,
                "message": admission_error.message,
                "details": admission_error.details,
            }
        elif refresh:
            snapshot, refresh_error = self._refresh_capabilities(document, project=project)
            if refresh_error is not None:
                snapshot = self._capability_snapshot(project)
        else:
            snapshot, refresh_error = self._capability_snapshot(project), None
        payload = self._discover_payload(snapshot, refresh_error)
        self._add_session_metadata(payload, project)
        if refresh_error is not None:
            payload["gui"] = _gui_health_snapshot()
        return _with_caching(_rpc_result(validated["id"], complete_result(payload)), CACHE_PRIVATE)

    def _discover_payload(self, snapshot: dict, refresh_error: dict | None) -> dict:
        """Build the discover payload: standard MCP capabilities plus the FreeCAD snapshot.

        ``capabilities`` carries only the spec's ServerCapabilities object so
        clients can see the tools and resources surfaces. The FreeCAD
        snapshot and the live settings flags travel in ``freecadSnapshot``.
        """
        # FreeCAD/OCC/exporter/FEM data plus the live settings flags.
        freecad_snapshot = {
            key: value for key, value in snapshot.items() if key != "supportedTypesDocument"
        }
        freecad_snapshot["scriptingEnabled"] = self._tool_enabled("run_script")
        freecad_snapshot["recoveryEnabled"] = bool(self.settings.get("recovery_enabled", False))
        return {
            "supportedVersions": [SUPPORTED_PROTOCOL_VERSION],
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": True, "listChanged": False},
                # Detached task support, so clients can discover the Tasks extension.
                "extensions": {TASKS_EXTENSION_ID: {}},
            },
            "freecadSnapshot": freecad_snapshot,
            "supportedTypesDocument": snapshot.get("supportedTypesDocument"),
            "refreshError": refresh_error,
        }

    def _wait_for_capability_work(
        self, fn: Callable[[], Any], timeout: float, cancel_event: threading.Event | None = None
    ) -> Any:
        outcome = gui_dispatch.dispatch_to_gui(
            fn,
            timeout=timeout,
            operation_name="discover:refresh",
            cancel_event=cancel_event,
            on_finished=lambda _outcome: self._maybe_finish_draining(),
        )
        if outcome.error is not None:
            if outcome.stuck is not None:
                raise _stuck_tool_error(outcome)
            raise ToolError(
                GUI_DISPATCH_FAILED,
                f"capability refresh failed: {outcome.error}",
                {"traceback": outcome.traceback} if outcome.traceback else None,
            )
        return outcome.value

    def _refresh_capabilities(
        self, document: str | None, *, project: _ProjectScope | None = None
    ) -> tuple[dict, dict | None]:
        """Commit a probe only after its GUI work succeeds and its scope is verified."""
        project = project or self._project
        deadline = self._clock() + _PREFLIGHT_TIMEOUT_S

        def candidate() -> _CapabilityProbe | ToolError:
            try:
                return self._probe_capabilities(project, document)
            except ToolError as exc:
                return exc

        with self._direct_gui_scope("discover:refresh") as rejection:
            if rejection is not None:
                return {}, {"code": GUI_DISPATCH_FAILED, "message": rejection.error}
            try:
                probe = self._wait_for_capability_work(candidate, _PREFLIGHT_TIMEOUT_S)
                if isinstance(probe, ToolError):
                    raise probe
                if not isinstance(probe, _CapabilityProbe):
                    raise ToolError(
                        GUI_DISPATCH_FAILED, "capability refresh returned an invalid snapshot"
                    )
                return self._accept_capability_probe(probe, project, deadline), None
            except ToolError as exc:
                error = {"code": exc.code, "message": exc.message}
                if exc.details is not None:
                    error["details"] = exc.details
                return {}, error

    def _accept_capability_probe(
        self,
        probe: _CapabilityProbe,
        project: _ProjectScope,
        deadline: float,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        """Commit after at most one extra GUI pass to settle link visibility."""
        try:
            return self._publish_capability_probe(
                probe, project, deadline_mono=deadline, cancel_event=cancel_event
            )
        except _ProbeLinkVisibilityPending:
            remaining = deadline - self._clock()
            # A nearly expired read must not mark the whole GUI stuck while
            # running an ordinary, already scheduled visibility pass.
            if remaining < _MIN_LINK_VISIBILITY_WAIT_S:
                raise _capability_deadline_error() from None
            self._wait_for_capability_work(
                self._flush_owned_document_updates, remaining, cancel_event
            )
            return self._publish_capability_probe(
                probe, project, deadline_mono=deadline, cancel_event=cancel_event
            )

    def _configured_roots(self) -> tuple[str, ...]:
        return tuple(self.settings.get("allowed_roots") or ())

    def _capture_allowed_roots(self) -> _AllowedRoots:
        """Read effective root destinations before taking server state locks."""
        settings = self.settings
        configured = tuple(settings.get("allowed_roots") or ())
        resolved = self._resolve_roots(configured)
        if not settings.get("allowed_roots_resolved"):
            return _AllowedRoots(configured, resolved)
        allowed, redirected = [], []
        for root, destination in zip(configured, resolved, strict=True):
            # A recorded directory cannot widen the policy by becoming a link.
            targets = allowed if path_in_root(destination, root) else redirected
            targets.append(destination)
        return _AllowedRoots(configured, tuple(allowed), tuple(redirected))

    @staticmethod
    def _resolve_roots(configured: Iterable[str]) -> tuple[str, ...]:
        return tuple(os.path.realpath(os.path.expanduser(root)) for root in configured)

    def _project_visibility(
        self,
        project: _ProjectScope,
        roots: _AllowedRoots,
        verified: tuple[_FolderGrant, ...] | None = None,
    ) -> _ProjectVisibility:
        return _ProjectVisibility(self._retained_folders(project, verified), roots)

    def _checked_project_visibility(
        self,
        project: _ProjectScope,
        roots: _AllowedRoots,
        verified: _CheckedFolders | None = None,
    ) -> _ProjectVisibility:
        if verified is None:
            verified = self._verify_project_folders(project)
        self._check_project(project, verified)
        if roots.configured != self._configured_roots():
            raise ToolError(
                CONSENT_DENIED,
                "Allowed roots changed. Retry the request.",
                {"reason": "project_changed"},
            )
        return self._project_visibility(project, roots, verified.available)

    def _require_unchanged_visibility(
        self,
        project: _ProjectScope,
        visibility: _ProjectVisibility,
        roots: _AllowedRoots,
        verified: _CheckedFolders | None = None,
    ) -> None:
        if self._checked_project_visibility(project, roots, verified) != visibility:
            raise ToolError(
                CONSENT_DENIED,
                "The approved project changed. Retry the request.",
                {"reason": "project_changed"},
            )

    def _visible_documents(self, project: _ProjectScope) -> dict:
        """Enumerate open documents within the admitted scope on the GUI thread."""
        return {
            name: doc
            for name, doc in FreeCAD.listDocuments().items()
            if self.document_in_scope(doc, project=project)
        }

    @staticmethod
    def _capability_source_in_scope(
        snapshot: dict,
        source_path: str | None,
        visibility: _ProjectVisibility,
        *,
        isolated: bool = False,
    ) -> bool:
        """Check the source file's current location without reading FreeCAD objects."""
        if not visibility.folders:
            return True
        if source_path is None:
            return snapshot.get("supportedTypesDocument") is None
        # Keep the original native path so a redirect along it can invalidate
        # discovery just as it would change the live document inventory.
        try:
            path = os.path.realpath(source_path)
            if isolated:
                session_file_identity(path)
        except (OSError, ToolError):
            return False
        return any(path_in_root(path, root) for root in visibility.roots.resolved) and any(
            path_in_root(path, grant.root) for grant in visibility.folders
        )

    def _capability_epoch(self, project: _ProjectScope) -> int:
        """Read the matching probe generation under the server locks."""
        if project.session_id is None:
            return self._capabilities_epoch
        return self._require_agent_session(project.session_id).discovery.epoch

    def _probe_capabilities(self, project: _ProjectScope, document: str | None) -> _CapabilityProbe:
        """Probe the admitted scope on the GUI thread and record its visibility policy."""
        roots = self._capture_allowed_roots()
        verified = self._verify_project_folders(project)
        with self._state_lock, self._capabilities_lock:
            visibility = self._checked_project_visibility(project, roots, verified)
            epoch = self._capability_epoch(project)
            link_epoch = self._link_visibility_epoch
        if document is not None:
            doc = self.require_document(document, project=project)
        else:
            docs = self._visible_documents(project)
            doc = docs[min(docs)] if docs else None
        source_path = (
            self._project_document_location(doc) if doc is not None and visibility.folders else None
        )
        snapshot = (
            _capture_static_capabilities(fallback_document=False)
            if doc is None and project.restricted
            else _capture_static_capabilities(doc)
        )
        source_entry = (
            self._live_doc_entry(doc)
            if doc is not None and project.session_id is not None
            else None
        )
        return _CapabilityProbe(snapshot, visibility, epoch, link_epoch, source_path, source_entry)

    def _check_probe_visibility(
        self,
        probe: _CapabilityProbe,
        project: _ProjectScope,
        roots: _AllowedRoots,
        source_visible: bool,
        verified: _CheckedFolders,
    ) -> None:
        """Check a verified source and scope while the state lock is held."""
        self._require_unchanged_visibility(project, probe.visibility, roots, verified)
        if not source_visible:
            raise ToolError(
                CONSENT_DENIED,
                "The probe document is no longer visible. Retry the refresh.",
                {"reason": "project_changed"},
            )

    def _publish_capability_probe(
        self,
        probe: _CapabilityProbe,
        project: _ProjectScope,
        *,
        deadline_mono: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        """Publish a successful probe only if its source is still in scope."""
        roots = self._capture_allowed_roots()
        source_visible = self._capability_source_in_scope(
            probe.snapshot,
            probe.source_path,
            probe.visibility,
            isolated=project.session_id is not None,
        )
        snapshot = copy.deepcopy(probe.snapshot)
        verified = self._verify_project_folders(project)
        current = self._current_project(project.session_id)
        current_verified = (
            verified.available if current is project else current.retained_folders(current)
        )
        with self._state_lock, self._capabilities_lock:
            if self._bound and self._state != "running":
                raise ToolError(
                    GUI_DISPATCH_FAILED,
                    f"Capability refresh could not be published. MCP server is {self._state}.",
                    {"reason": "server_not_running"},
                )
            if cancel_event is not None and cancel_event.is_set():
                raise ToolError(
                    CONSENT_DENIED,
                    "Capability refresh cancelled.",
                    {"reason": "cancelled"},
                )
            if deadline_mono is not None and self._clock() >= deadline_mono:
                raise _capability_deadline_error()
            self._check_probe_visibility(probe, project, roots, source_visible, verified)
            source_entry = probe.source_entry
            if probe.epoch != self._capability_epoch(project) or (
                source_entry is not None and source_entry.retired
            ):
                raise ToolError(
                    VALIDATION_FAILED, "Open documents changed during the probe. Retry the refresh."
                )
            if source_entry is not None and probe.link_epoch != self._link_visibility_epoch:
                if self._checked_link_visibility_epoch != self._link_visibility_epoch:
                    raise _ProbeLinkVisibilityPending()
                # The observer may already have marked this source hidden before
                # the probe observed it. Matching epochs alone are insufficient.
                self._check_probe_visibility(
                    probe, project, roots, source_entry.visible_to_session, verified
                )
            if current is self._current_project(
                project.session_id
            ) and probe.visibility == self._project_visibility(current, roots, current_verified):
                if project.session_id is None:
                    self._static_capabilities = probe.snapshot
                    self._capabilities_visibility = probe.visibility
                    self._capabilities_source_path = probe.source_path
                else:
                    self._require_agent_session(project.session_id).discovery.probe = probe
        return snapshot

    def _capability_snapshot(self, project: _ProjectScope | None = None) -> dict:
        """Reuse document-derived data only within the visibility policy that produced it."""
        project = project or self._project
        if project.session_id is not None:
            return self._session_capability_snapshot(project)
        with self._capabilities_lock:
            snapshot = self._static_capabilities
            visibility = self._capabilities_visibility
            source_path = self._capabilities_source_path
            epoch = self._capabilities_epoch
        if not snapshot:
            return {}
        roots = self._capture_allowed_roots()
        source_visible = self._capability_source_in_scope(snapshot, source_path, visibility)
        with self._state_lock, self._capabilities_lock:
            if (
                # A save, close, or another refresh can supersede what we checked.
                epoch != self._capabilities_epoch
                or snapshot is not self._static_capabilities
                or not source_visible
                or not self._request_project_is_valid(project)
                or roots.configured != self._configured_roots()
                or self._project_visibility(project, roots) != visibility
            ):
                snapshot = self._without_document_types(snapshot)
        return copy.deepcopy(snapshot)

    def _session_capability_snapshot(self, project: _ProjectScope) -> dict:
        """Read the named agent's probe, with only static facts as fallback."""
        session_id = project.session_id
        with self._state_lock, self._capabilities_lock:
            session = self._agent_sessions.get(session_id)
            cache = session.discovery if session is not None else None
            probe = cache.probe if cache is not None else None
            if probe is None:
                snapshot = self._static_capabilities
                return copy.deepcopy(self._without_document_types(snapshot)) if snapshot else {}
            epoch = cache.epoch
            link_epoch = self._link_visibility_epoch
        roots = self._capture_allowed_roots()
        snapshot = probe.snapshot
        source_visible = self._capability_source_in_scope(
            snapshot, probe.source_path, probe.visibility, isolated=True
        )
        try:
            verified = self._verify_project_folders(project)
        except ToolError:
            return copy.deepcopy(self._without_document_types(snapshot))
        with self._state_lock, self._capabilities_lock:
            source_entry = probe.source_entry
            update = self._owned_document_updates.get(source_entry)
            if (
                cache.probe is not probe
                or cache.epoch != epoch
                or link_epoch != self._link_visibility_epoch
                or link_epoch != self._checked_link_visibility_epoch
                or (source_entry is not None and source_entry.retired)
                or (update is not None and update[1])
                or not source_visible
                or session.revoked.is_set()
                or not self._request_project_is_valid(project, verified.available)
                or roots.configured != self._configured_roots()
                or self._project_visibility(project, roots, verified.available) != probe.visibility
            ):
                snapshot = self._without_document_types(snapshot)
        return copy.deepcopy(snapshot)

    def _dispatch_tools_list(self, validated: dict, principal: str) -> dict:
        """Return the tools available to the authenticated caller."""
        payload = {
            "tools": [dict(d) for d in self._tool_defs if self._tool_enabled(d["name"], principal)]
        }
        # The exposed surface depends on the active settings, so the list is
        # never publicly cacheable: a cached full list would outlive a
        # restart that disables scripting.
        return _with_caching(_rpc_result(validated["id"], complete_result(payload)), CACHE_PRIVATE)

    def _tool_discover_capabilities(self, ctx: Any, arguments: dict) -> dict | _CapabilityProbe:
        """Return cached facts or carry a private probe out of the GUI job."""
        if arguments.get("refresh") is True:
            return self._probe_capabilities(ctx.project, None)
        return self._discovery_tool_payload(
            ctx.project, arguments, self._capability_snapshot(ctx.project)
        )

    def _discovery_tool_payload(
        self, project: _ProjectScope, arguments: dict, capabilities: dict
    ) -> dict:
        """Project discovery into the validated tool response shape."""
        if arguments.get("detail", "compact") == "full":
            projection = capabilities
        else:
            projection = _compact_capabilities(capabilities)
        # Settings-derived flags are part of every discovery projection, not
        # of the cached static snapshot they are merged into.
        projection["scriptingEnabled"] = self._tool_enabled("run_script")
        projection["recoveryEnabled"] = bool(self.settings.get("recovery_enabled", False))
        result = {"capabilities": projection, "gui": _gui_health_snapshot()}
        self._add_session_metadata(result, project)
        return result

    def _handle_inspect_documents(self, ctx: Any, arguments: dict) -> dict:
        """Read-only inventory of the open documents (GUI thread).

        One row per live document: the same lifetime generation the consent
        targets are bound to, the conservative dirty verdict owned by the
        documents tool (unknown state reads as dirty, never as clean), the
        active document, a pending transaction, and the object FreeCAD
        reports as that document's active object.
        """

        # Sibling import of a private helper, mirroring the FEM probe: the
        # documents tool owns the dirty rule and is imported where used.
        from mcp_server.tools.documents import _is_dirty

        project = ctx.project
        visibility = self._checked_project_visibility(project, self._capture_allowed_roots())
        active_document = getattr(FreeCAD, "ActiveDocument", None)
        documents = []
        active_name = None
        for doc in self._visible_documents(project).values():
            try:
                file_name = str(doc.FileName or "")
            except Exception:
                file_name = ""
            try:
                gui_document = ctx.Gui.getDocument(doc.Name)
            except Exception:
                gui_document = None
            if doc is active_document:
                # Only a listed document can be reported as the active one.
                active_name = str(doc.Name)
            documents.append(
                {
                    "name": str(doc.Name),
                    "label": str(doc.Label),
                    "fileName": file_name,
                    "objectCount": len(getattr(doc, "Objects", None) or ()),
                    "generation": int(ctx.document_generation(doc)),
                    "dirty": bool(_is_dirty(ctx, doc)),
                    "active": doc is active_document,
                    "transactionOpen": bool(getattr(doc, "HasPendingTransaction", False)),
                    "editObject": _active_edit_object(gui_document),
                }
            )
        result = {"documents": documents, "activeDocument": active_name}
        self._require_unchanged_visibility(project, visibility, self._capture_allowed_roots())
        self._add_project_metadata(result, project, visibility.folders)
        return result

    def agent_session_label(self, session_id: str) -> str:
        session = self._require_agent_session(session_id)
        return f"{session.label} ({session_id[:8]})"

    def _add_session_metadata(self, result: dict, project: _ProjectScope) -> None:
        if project.session_id is not None:
            session = self._agent_sessions.get(project.session_id)
            if session is not None:
                result["sessionId"] = project.session_id
                result["sessionLabel"] = session.label

    def _add_project_metadata(
        self, result: dict, project: _ProjectScope, folders: tuple[_FolderGrant, ...]
    ) -> None:
        """Describe the same grants used to produce the result."""
        self._add_session_metadata(result, project)
        if project.root is not None and any(path_in_root(project.root, f.root) for f in folders):
            result["projectRoot"] = project.root
        if folders or project.session_id is not None:
            result["projectFolders"] = [grant.root for grant in folders]

    def suppress_project_trust_warning(self) -> None:
        """Persist the warning preference and adopt it on the running server."""
        with self._settings_lock:
            suppress_project_trust_warning(self._settings_path)
            self.settings = self.settings | {"show_project_trust_warning": False}

    def _save_project_warning_choice(self, suppress_warning: bool) -> None:
        if suppress_warning:
            try:
                self.suppress_project_trust_warning()
            except SettingsError as exc:
                FreeCAD.Console.PrintError(
                    f"[MCP] Could not save the project warning preference: {exc}\n"
                )

    def _tool_request_agent_session(self, ctx: _OpContext, arguments: dict) -> dict:
        """Get one local approval for a temporary session and its optional first folder."""
        label = " ".join(arguments["label"].split())
        reason = " ".join(arguments["reason"].split())
        if not reason:
            raise ToolError(VALIDATION_FAILED, "Explain why an agent session is needed.")
        folder = None
        path = arguments.get("path")
        if path is not None:
            path = os.path.expanduser(path)
            if not os.path.isabs(path) or "\x00" in path:
                raise ToolError(VALIDATION_FAILED, "Provide an absolute project folder path.")
            try:
                directory = self.project_folder(path)
            except ToolError as exc:
                # Give recovery guidance without exposing the resolved path.
                if exc.code == PATH_NOT_ALLOWED:
                    raise ToolError(
                        PATH_NOT_ALLOWED,
                        "Choose a project folder inside Allowed roots in FreeCAD MCP Settings.",
                        {
                            "reason": "project_folder_outside_allowed_roots",
                            "nextAction": "select_allowed_project_folder",
                        },
                    ) from None
                directory = None
            if directory is not None:
                folder = SavedFolder.current(directory)
            if folder is None:
                raise ToolError(
                    VALIDATION_FAILED,
                    "Choose an existing project folder that FreeCAD can access.",
                    {
                        "reason": "enrollment_folder_unavailable",
                        "nextAction": "check_project_folder",
                    },
                )
        with self._state_lock:
            self._check_agent_session_admission(label, enrollment=True)
        if folder is not None:
            self.check_project_folder_available(folder.path, None)
        approved, suppress_warning = gui_approval.confirm_agent_session(
            self.Gui,
            label,
            reason,
            directory=folder.path if folder is not None else None,
            show_warning=folder is not None
            and self.settings.get("show_project_trust_warning", True),
            cancel_event=ctx.cancel_event,
            timeout_s=min(_APPROVAL_TIMEOUT_S, ctx.deadline_mono - self._clock()),
        )
        if approved is not True:
            raise ToolError(CONSENT_DENIED, "FreeCAD approval declined", {"reason": "declined"})
        session_id = self.create_agent_session(
            label, approved_operation=ctx.operation, approved_folder=folder
        )
        self._save_project_warning_choice(suppress_warning)
        result = {
            "sessionId": session_id,
            "sessionLabel": label,
            "persistent": False,
            "token": self.agent_session_token(session_id),
        }
        if folder is not None:
            result["projectRoot"] = folder.path
            result["projectFolders"] = [folder.path]
        return result

    def _tool_request_project_folder(self, ctx: _OpContext, arguments: dict) -> dict:
        """Nominate a folder and apply the grant only after a local decision."""
        path = os.path.expanduser(arguments["path"])
        if not os.path.isabs(path):
            raise ToolError(VALIDATION_FAILED, "Provide an absolute project folder path.")
        reason = " ".join(arguments["reason"].split())
        if not reason:
            raise ToolError(VALIDATION_FAILED, "Explain why the project folder is needed.")
        directory = self.project_folder(path)
        admitted = ctx.project
        session_id = admitted.session_id
        verified = self._verify_project_folders(admitted)
        with self._state_lock:
            # Nominating a new folder does not use any existing grant.
            self._check_project(admitted, verified, allow_unavailable=True)
            self._check_local_approval(ctx.operation)
            folders = self._retained_folders(admitted, verified.available)
            covered = any(path_in_root(directory, grant.root) for grant in folders)
            if not covered:
                self._check_project_change(session_id, ctx.operation, admitted)
        committed = admitted
        if not covered:
            self.check_project_folder_available(directory, session_id)
            approved, suppress_warning = gui_approval.confirm_project_folder(
                self.Gui,
                directory,
                reason=reason,
                show_warning=self.settings.get("show_project_trust_warning", True),
                session_label=self.agent_session_label(session_id) if session_id else None,
                cancel_event=ctx.cancel_event,
                timeout_s=min(_APPROVAL_TIMEOUT_S, ctx.deadline_mono - self._clock()),
            )
            if approved is not True:
                raise ToolError(CONSENT_DENIED, "FreeCAD approval declined", {"reason": "declined"})
            committed = self.approve_project_folder(
                directory,
                session_id=session_id,
                approved_operation=ctx.operation,
                expected_project=admitted,
            )
            self._save_project_warning_choice(suppress_warning)
            folders = committed.folders
        result = {"folder": directory, "alreadyApproved": covered}
        self._add_project_metadata(result, committed, folders)
        return result

    # -- tools/call -------------------------------------------------------

    def _dispatch_tools_call(
        self,
        validated: dict,
        principal: str,
        connection_id: Any,
        project: _ProjectScope,
        *,
        admission_error: ToolError | None = None,
    ) -> dict | StreamResponse:
        """Validate one tools/call, run consent, then route to the task or blocking path."""
        params = validated["params"]
        name = params.get("name")
        if not isinstance(name, str) or not name:
            # A non-string name is unhashable for the registry lookups
            # below; report malformed parameters instead of letting a
            # TypeError escape as an infrastructure failure.
            raise ProtocolError(
                INVALID_PARAMS,
                "invalid parameters: tools/call name must be a non-empty string",
            )
        if name in self._definitions and not self._tool_enabled(name, principal):
            # A disabled tool is not part of the surface: reject it before
            # argument-shape validation, schema checks, consent, operation
            # allocation or GUI dispatch.
            raise ProtocolError(METHOD_NOT_FOUND, f"unknown tool: {name}")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ProtocolError(
                INVALID_PARAMS,
                "invalid parameters: tools/call arguments must be an object",
            )
        definition = self._definitions.get(name)
        if definition is None or name not in self._handlers:
            raise ProtocolError(METHOD_NOT_FOUND, f"unknown tool: {name}")
        # Liberal input, precise storage: fold synonyms and case/separator
        # variants to canonical values first, so schema validation, consent
        # fingerprints, tasks, and handlers all bind one canonical request.
        normalizer = self._normalizers.get(name)
        if normalizer is not None:
            arguments = normalizer(arguments)
        validate_schema(arguments, definition["inputSchema"])

        request_id = validated["id"]
        if admission_error is not None:
            return _rpc_result(request_id, self._error_result(admission_error))
        if project.session_id is not None:
            try:
                check_session_arguments(name, arguments)
            except ToolError as exc:
                return _rpc_result(request_id, self._error_result(exc))
        if name == "discover_capabilities" and arguments.get("refresh") is not True:
            # GUI-independent by design: answered from the startup snapshot
            # even while the GUI thread is stuck on other work. A refresh
            # needs the GUI thread and takes the normal blocking path.
            try:
                payload = self._tool_discover_capabilities(
                    _ProjectContext(self, project), arguments
                )
            except ToolError as exc:
                return _rpc_result(request_id, self._error_result(exc))
            return _with_caching(
                _rpc_result(request_id, self._validated_tool_result(name, payload)),
                CACHE_PRIVATE,
            )
        cancel_event = validated.get("cancel_event")
        if cancel_event is not None and cancel_event.is_set():
            # A legacy cancellation that arrived while the request was
            # queued: no effects, no consent round trip, no registration.
            return _rpc_result(
                request_id,
                self._error_result(
                    ToolError(
                        CONSENT_DENIED,
                        "Operation cancelled before execution",
                        {"reason": "cancelled"},
                    )
                ),
            )
        try:
            target = self._consent_phase(
                name,
                arguments,
                params,
                principal,
                validated["client_capabilities"],
                cancel_event,
                project=project,
            )
        except ToolError as exc:
            return _rpc_result(request_id, self._error_result(exc))
        except InputRequired as exc:
            return _rpc_result(
                request_id, input_required_result(exc.input_requests, exc.request_state)
            )
        if cancel_event is not None and cancel_event.is_set():
            # The event may have been set while consent was pending.
            return _rpc_result(
                request_id,
                self._error_result(
                    ToolError(
                        CONSENT_DENIED,
                        "Operation cancelled before execution",
                        {"reason": "cancelled"},
                    )
                ),
            )

        deadline_s = _deadline_for(name, arguments)
        use_task = self._client_declares_tasks(validated) and name in (TASK_ELIGIBLE_OPERATIONS)
        if use_task:
            return self._start_task_call(
                validated, principal, name, arguments, target, deadline_s, project=project
            )
        return self._start_blocking_call(
            validated, principal, name, arguments, target, deadline_s, project=project
        )

    def _client_declares_tasks(self, validated: dict) -> bool:
        """Return whether the calling client declared the Tasks extension capability."""
        return declares_tasks_capability(validated["client_capabilities"])

    # -- consent choreography ---------------------------------------------

    def _project_covers(self, project: _ProjectScope, name: str, target: dict | None) -> bool:
        """Only allow the directory grant to cover structured file operations."""
        if not project.folders or target is None or not target.get("requires_consent"):
            return False
        path = target.get("path")
        if not isinstance(path, str) or not self._project_contains(path, project):
            return False
        if name == "reload_document":
            return target.get("discardChanges") is False
        return name in {"open_document", "import_model", "save_document", "export"}

    def _consent_phase(
        self,
        name: str,
        arguments: dict,
        params: dict,
        principal: str,
        client_capabilities: Mapping[str, Any] | None,
        cancel_event: threading.Event | None,
        *,
        project: _ProjectScope,
    ) -> dict | None:
        """Run preflight and the client form round trip for clients that support it.

        The signed state is verified on every retry. A successful form
        response allows the request to reach the FreeCAD approval prompt.
        """

        preflight = self._preflights.get(name)
        request_state = params.get("requestState")
        input_responses = params.get("inputResponses")
        method_key = f"tools/call:{name}"

        if preflight is None:
            if request_state is not None or input_responses is not None:
                raise ProtocolError(
                    INVALID_PARAMS,
                    f"invalid parameters: tool '{name}' does not use consent retries",
                )
            return None

        form_capable = _client_supports_form(client_capabilities)
        if request_state is None and input_responses is not None:
            raise ProtocolError(INVALID_PARAMS, "inputResponses requires requestState")
        target = self._run_preflight(name, arguments, cancel_event=cancel_event, project=project)
        identity = _target_identity(target)
        if project.revision:
            identity = {"target": identity, "projectRevision": project.revision}
        covered = self._project_covers(project, name, target)

        if request_state is not None:
            try:
                self.signer.consume(
                    request_state,
                    principal=principal,
                    method=method_key,
                    arguments=arguments,
                    target=identity,
                    input_responses=input_responses,
                )
            except ToolError as exc:
                reason = (exc.details or {}).get("reason")
                if reason == "target_changed" and covered:
                    raise ToolError(
                        CONSENT_DENIED,
                        "A folder grant now covers this target. "
                        "Retry without requestState or inputResponses.",
                        {"reason": "project_grant_covers_target"},
                    ) from exc
                if (
                    reason == "target_changed"
                    and target
                    and target.get("requires_consent")
                    and form_capable
                    and not covered
                ):
                    message = target.get("message") or "Confirm this operation."
                    token = self.signer.challenge(
                        principal=principal,
                        method=method_key,
                        arguments=arguments,
                        target=identity,
                        message=message,
                    )
                    raise InputRequired(token, consent_input_request(message)) from exc
                raise
            return target

        if target is not None and target.get("requires_consent") and form_capable and not covered:
            message = target.get("message") or "Confirm this operation."
            token = self.signer.challenge(
                principal=principal,
                method=method_key,
                arguments=arguments,
                target=identity,
                message=message,
            )
            raise InputRequired(token, consent_input_request(message))
        return target

    def _run_preflight(
        self,
        name: str,
        arguments: dict,
        *,
        cancel_event: threading.Event | None = None,
        project: _ProjectScope | None = None,
    ) -> dict | None:
        """Run the tool's consent preflight on the GUI thread and return its target."""
        project = project or self._project

        def guarded() -> Any:
            """Run the preflight callable, carrying a ToolError through as the outcome value."""
            try:
                self._check_project(project)
                return self._preflights[name](_ProjectContext(self, project), name, arguments)
            except ToolError as exc:
                # Preserve the domain code through the dispatcher: a refused
                # path or a missing file is PATH_NOT_ALLOWED/VALIDATION_FAILED,
                # not a broken GUI dispatch. Same channel the tool handlers
                # use to carry a ToolError back as the outcome value.
                return exc

        with self._direct_gui_scope(f"preflight:{name}") as rejection:
            if rejection is not None:
                raise ToolError(GUI_DISPATCH_FAILED, rejection.error)
            outcome = gui_dispatch.dispatch_to_gui(
                guarded,
                timeout=_PREFLIGHT_TIMEOUT_S,
                cancel_event=cancel_event,
                operation_name=f"preflight:{name}",
                on_finished=lambda _outcome: self._maybe_finish_draining(),
            )
            if outcome.error is not None:
                if outcome.stuck is not None:
                    raise _stuck_tool_error(outcome)
                if cancel_event is not None and cancel_event.is_set():
                    raise ToolError(
                        CONSENT_DENIED,
                        "Operation cancelled before execution",
                        {"reason": "cancelled"},
                    )
                details = {"traceback": outcome.traceback} if outcome.traceback else None
                raise ToolError(
                    GUI_DISPATCH_FAILED,
                    f"preflight for '{name}' failed: {outcome.error}",
                    details,
                )
            target = outcome.value
            if isinstance(target, ToolError):
                raise target
            if target is not None and not isinstance(target, dict):
                raise ToolError(
                    GUI_DISPATCH_FAILED,
                    f"preflight for '{name}' returned an invalid target",
                )
            return target

    def _approve_target(
        self, ctx: _OpContext, name: str, arguments: dict, target: dict | None
    ) -> None:
        """Check the active grant or GUI decision against the current target."""
        project = ctx.project
        self._check_project(project, allow_unavailable=name == "request_project_folder")
        if name == "new_document" and project.session_id is not None and not project.folders:
            raise ToolError(PATH_NOT_ALLOWED, "Request approval for a project folder first.")
        if target is None or not target.get("requires_consent"):
            return

        initial = fingerprint(_target_identity(target))
        document_name = arguments.get("document")

        def check_target() -> dict:
            self._check_project(project)
            current = self._preflights[name](ctx, name, arguments)
            if (
                not isinstance(current, dict)
                or not current.get("requires_consent")
                or fingerprint(_target_identity(current)) != initial
                or ("fingerprint" in current and current["fingerprint"] is None)
            ):
                raise ToolError(
                    CONSENT_DENIED,
                    "The approval target changed or is unavailable. Retry the operation.",
                    {"reason": "target_changed"},
                )
            return current

        current = check_target()
        if not self._project_covers(project, name, current):
            document_identity = None
            if document_name is not None:
                document_identity = self.document_identity(ctx.require_document(document_name))
            message = current.get("message") or "Confirm this operation."
            if document_name is not None and name in {"import_model", "export"}:
                message = f"Document: {document_name}\n\n{message}"
            if project.session_id is not None:
                message = (
                    f"Agent session: {self.agent_session_label(project.session_id)}\n\n{message}"
                )
            approved = gui_approval.confirm_operation(
                self.Gui,
                message,
                cancel_event=ctx.cancel_event,
                timeout_s=min(_APPROVAL_TIMEOUT_S, ctx.deadline_mono - self._clock()),
                details_text=current.get("details_text"),
            )
            if approved is not True:
                raise ToolError(CONSENT_DENIED, "FreeCAD approval declined", {"reason": "declined"})

            current = check_target()
            if document_name is not None and document_identity != self.document_identity(
                ctx.require_document(document_name)
            ):
                raise ToolError(
                    CONSENT_DENIED,
                    "The document changed during approval. Retry the operation.",
                    {"reason": "target_changed"},
                )
        self._check_local_approval(ctx.operation)
        self._check_project(project)
        ctx.approved_target = _target_identity(current)

    # -- operation registry ------------------------------------------------

    def _register_operation(
        self,
        name: str,
        *,
        kind: str,
        task_id: str | None,
        principal: str | None,
        deadline_s: float,
        cancel_event: threading.Event | None = None,
        project: _ProjectScope | None = None,
    ) -> _Operation:
        """Reserve one shared operation slot (32 cap) with its monotonic deadline."""
        verified = self._verify_project_folders(project) if project is not None else None
        # State stays locked through insertion so Stop can never observe
        # an admitted operation missing from the registry.
        with self._state_lock:
            if project is not None:
                self._check_project(
                    project, verified, allow_unavailable=name == "request_project_folder"
                )
            if self._bound and self._state != "running":
                raise ToolError(
                    SERVER_BUSY,
                    "MCP server is stopping; retry after it returns to running",
                    {"reason": "server_not_running", "state": self._state},
                )
            with self._ops_lock:
                if name == _SESSION_REQUEST_TOOL and any(
                    active.name == _SESSION_REQUEST_TOOL for active in self._ops.values()
                ):
                    raise ToolError(
                        SERVER_BUSY,
                        "A session request is already pending in FreeCAD. Wait for it to finish.",
                        {"reason": "session_request_pending"},
                    )
                if len(self._ops) >= MAX_OPERATIONS:
                    raise ToolError(
                        SERVER_BUSY,
                        "Too many active operations; wait for one to finish",
                        {"reason": "operation_limit", "limit": MAX_OPERATIONS},
                    )
                op = _Operation(
                    op_id=uuid.uuid4().hex,
                    name=name,
                    kind=kind,
                    task_id=task_id,
                    principal=principal,
                    deadline_mono=self._clock() + deadline_s,
                    deadline_s=deadline_s,
                    cancel_event=(cancel_event if cancel_event is not None else threading.Event()),
                    project=project or self._project,
                )
                self._ops[op.op_id] = op
                return op

    def _remove_op(self, op: _Operation) -> None:
        """Drop one operation and finish draining once the registry is empty."""
        with self._ops_lock:
            self._ops.pop(op.op_id, None)
            empty = not self._ops
        if empty:
            self._maybe_finish_draining()

    def _remove_op_by_id(self, op_id: str) -> None:
        """Drop an operation by id and finish draining once the registry is empty."""
        with self._ops_lock:
            self._ops.pop(op_id, None)
            empty = not self._ops
        if empty:
            self._maybe_finish_draining()

    @contextmanager
    def _direct_gui_scope(self, operation_name: str):
        """Retain ownership until a direct GUI caller fully unwinds."""

        rejection: gui_dispatch.Outcome | None = None
        with self._state_lock:
            if self._bound and self._state != "running":
                rejection = gui_dispatch.Outcome(
                    error=f"'{operation_name}' was not started: MCP server is {self._state}"
                )
            else:
                self._direct_gui_jobs += 1
        if rejection is not None:
            yield rejection
            return
        try:
            yield None
        finally:
            with self._state_lock:
                self._direct_gui_jobs -= 1
            self._maybe_finish_draining()

    def _operation_checkpoint(self, op_id: str) -> dict | None:
        """Receipt of one registered operation, or ``None``."""

        with self._ops_lock:
            op = self._ops.get(op_id)
        return dict(op.checkpoint) if op is not None and op.checkpoint else None

    def _release_operation_on_outcome(self, op: _Operation, outcome: Any) -> None:
        """Drop the operation at TRUE completion, flattening async futures.

        ``on_finished`` fires exactly once when the GUI callable actually
        completes (never at a waiter timeout). When that completion is a
        retained async Future (FEM), the operation stays registered until
        the Future resolves for real, so deadline tracking and the
        restart refusal remain truthful in between.
        """

        value = outcome.value
        if outcome.error is None and isinstance(value, concurrent.futures.Future):

            def on_resolved(_resolved: concurrent.futures.Future) -> None:
                """Release the operation slot once the retained Future truly resolves."""
                self._remove_op(op)

            try:
                value.add_done_callback(on_resolved)
            except Exception:
                self._remove_op(op)
            return
        self._remove_op(op)

    def _maybe_finish_draining(self) -> None:
        """Once a draining server has no work left, post its final cleanup.

        Qt/observer cleanup must not happen while any GUI work can still
        call back into the server. BOTH queues must be empty: the server's
        retained operations (an async FEM Future keeps its slot after the
        dispatcher job itself completed) AND the dispatcher's own inflight
        jobs (a stuck GUI callable has not returned yet), and Stop's own
        teardown must have finished. Only then is the cleanup claimed once
        and posted to the GUI thread, which removes the observer, disposes
        the waker and publishes stopped (``_finalize_stop_cleanup``). A
        failed post keeps the claim and the draining state.
        """

        with self._state_lock:
            if (
                self._state != "draining"
                or self._shutdown_in_progress
                or self._stop_cleanup_pending
                or self._direct_gui_jobs != 0
                or gui_dispatch.pending_count() != 0
            ):
                return
            with self._ops_lock:
                if self._ops:
                    return
            self._stop_cleanup_pending = True
        gui_dispatch.post_shutdown_cleanup(self._finalize_stop_cleanup)

    def _finalize_stop_cleanup(self) -> None:
        """GUI-thread final Stop cleanup: observer, waker, then stopped.

        Runs only while this server owns a pending cleanup claim and is
        idle; a duplicate or premature call does nothing. The claim is kept
        through native cleanup so a concurrent Start cannot bypass it, and
        a cleanup failure leaves the server draining for a later retry.
        """

        with self._state_lock:
            if not self._stop_cleanup_pending or self._state != "draining":
                return
            with self._ops_lock:
                idle = (
                    not self._shutdown_in_progress
                    and self._direct_gui_jobs == 0
                    and not self._ops
                    and gui_dispatch.pending_count() == 0
                )
            if not idle:
                self._stop_cleanup_pending = False  # let the last finisher re-post
                return
        self._remove_observer()
        gui_dispatch.cleanup_waker()
        with self._state_lock:
            self._stop_cleanup_pending = False
            self._state = "stopped"

    def _overdue_operations(self) -> list[_Operation]:
        """Return operations past their deadline once each, marking them noted."""
        now = self._clock()
        with self._ops_lock:
            overdue = []
            for op in self._ops.values():
                if not op.deadline_noted and now >= op.deadline_mono:
                    op.deadline_noted = True
                    overdue.append(op)
            return overdue

    def has_pending_operations(self) -> bool:
        """True while any operation awaits a late finalizer or Stop cleanup is unfinished."""

        with self._state_lock:
            if self._shutdown_in_progress or self._stop_cleanup_pending:
                return True
            with self._ops_lock:
                return bool(self._ops) or self._direct_gui_jobs != 0

    def pending_operation_count(self) -> int:
        """Number of retained operations (thread-safe read)."""

        with self._state_lock, self._ops_lock:
            return len(self._ops) + self._direct_gui_jobs

    # -- blocking execution -------------------------------------------------

    def _start_blocking_call(
        self,
        validated: dict,
        principal: str,
        name: str,
        arguments: dict,
        target: dict | None,
        deadline_s: float,
        *,
        project: _ProjectScope,
    ) -> dict | StreamResponse:
        """Blocking tools/call streamed over the request SSE.

        The response (final tool result or timeout error) is produced by a
        short-lived producer thread that owns the dispatch wait; the stream
        exists for the whole wait so a client disconnect requests
        cancellation of *that operation only* (queued work is rejected
        before FreeCAD entry; running work only gets a cooperative request).
        """

        request_id = validated["id"]
        # Legacy requests carry a session-owned cancel event and never get
        # a disconnect hook: an SSE disconnect must not cancel legacy work.
        is_legacy = validated.get("legacy_session_id") is not None
        try:
            op = self._register_operation(
                name,
                kind="blocking",
                task_id=None,
                principal=principal,
                deadline_s=deadline_s,
                cancel_event=validated.get("cancel_event"),
                project=project,
            )
        except ToolError as exc:
            return _rpc_result(request_id, self._error_result(exc))
        op_ctx = _OpContext(self, operation=op, approved_target=None)
        handler = self._handlers[name]

        def runner() -> Any:
            """Run the handler, merging the recovery receipt and carrying ToolErrors as values."""
            if not self._tool_enabled(name, principal):
                return ToolError(
                    VALIDATION_FAILED, f"tool '{name}' is disabled", {"reason": "tool_disabled"}
                )
            try:
                self._approve_target(op_ctx, name, arguments, target)
                result = handler(op_ctx, arguments)
                if isinstance(result, dict) and op_ctx.checkpoint:
                    result["checkpoint"] = dict(op_ctx.checkpoint)
                return result
            except ToolError as exc:
                if op_ctx.checkpoint and not isinstance(exc.details, str):
                    merged = dict(exc.details or {})
                    merged.setdefault("checkpoint", dict(op_ctx.checkpoint))
                    exc.details = merged
                return exc  # preserved through the dispatcher as the value

        events: queue.SimpleQueue = queue.SimpleQueue()

        def on_disconnect() -> None:
            """Request cooperative cancellation of this operation on client disconnect."""
            op.cancel_event.set()  # cancellation of that operation only

        def produce() -> None:
            """Dispatch the call and stream one final response plus the terminal sentinel."""
            try:
                outcome = gui_dispatch.dispatch_to_gui(
                    runner,
                    timeout=deadline_s,
                    operation_name=f"tools/call:{name}",
                    cancel_event=op.cancel_event,
                    on_finished=lambda _outcome: self._release_operation_on_outcome(op, _outcome),
                )
                result = self._blocking_result(name, arguments, outcome, op)
            except ProtocolError as exc:
                # Infrastructure failure (e.g. schema-violating output):
                # a JSON-RPC error, never a fabricated tool result.
                events.put(error_response(exc, request_id))
                events.put(None)
                return
            except BaseException as exc:  # never lose the stream silently
                events.put(
                    error_response(
                        ProtocolError(INTERNAL_ERROR, f"unexpected dispatch failure: {exc}"),
                        request_id,
                    )
                )
                events.put(None)
                return
            events.put(_rpc_result(request_id, result))
            events.put(None)  # terminal sentinel: zero-chunk after final result

        try:
            threading.Thread(target=produce, name=f"mcp-blocking-{name}", daemon=True).start()
        except BaseException as exc:
            # No producer owns the reserved slot: release it here.
            self._remove_op(op)
            if not isinstance(exc, Exception):
                raise
            return _rpc_result(
                request_id,
                self._error_result(
                    ToolError(
                        SERVER_BUSY,
                        f"could not start the worker for '{name}'; retry",
                        {"reason": "worker_unavailable"},
                    )
                ),
            )
        return StreamResponse(
            events,
            on_disconnect=None if is_legacy else on_disconnect,
        )

    def _blocking_result(self, name: str, arguments: dict, outcome: Any, op: _Operation) -> dict:
        """Convert one dispatch outcome into the wire tool result.

        A retained async Future (FEM) is flattened here: the SSE response
        completes only at the operation's actual completion, while the
        operation slot itself is released by
        :meth:`_release_operation_on_outcome` at the same real moment. A
        stuck-running timeout keeps the work truthfully running — both the
        dispatcher's stuck outcome for a running callable and this wait's
        own deadline/cancellation check for a retained Future.
        """

        if outcome.error is None:
            value = outcome.value
            if isinstance(value, concurrent.futures.Future):
                value = self._await_async_value(name, value, op)
            if isinstance(value, ToolError):
                self._merge_receipt(value, op.checkpoint)
                return self._error_result(value)
            if name == "discover_capabilities" and isinstance(value, _CapabilityProbe):
                return self._finish_discovery_tool_refresh(value, arguments, op)
            return self._validated_tool_result(name, value)
        error = outcome.error
        if outcome.stuck is not None:
            tool_exc = _stuck_tool_error(outcome)
        else:
            details = {"traceback": outcome.traceback} if outcome.traceback else None
            tool_exc = ToolError(GUI_DISPATCH_FAILED, error, details)
        self._merge_receipt(tool_exc, op.checkpoint)
        return self._error_result(tool_exc)

    def _finish_discovery_tool_refresh(
        self, probe: _CapabilityProbe, arguments: dict, op: _Operation
    ) -> dict:
        """Validate the tool result and accept its cache write on the worker."""
        result = self._validated_tool_result(
            op.name,
            self._discovery_tool_payload(op.project, arguments, copy.deepcopy(probe.snapshot)),
        )
        with self._direct_gui_scope("tools/call:discover_capabilities") as rejection:
            if rejection is not None:
                return self._error_result(ToolError(GUI_DISPATCH_FAILED, rejection.error))
            try:
                self._accept_capability_probe(probe, op.project, op.deadline_mono, op.cancel_event)
            except ToolError as exc:
                return self._error_result(exc)
        return result

    def _merge_receipt(self, error: ToolError, receipt: dict | None) -> None:
        """Report a published checkpoint on a failed operation.

        A verified pre-operation copy already exists; the caller needs its
        path even though the operation failed, timed out, or was cancelled.
        """

        if not receipt:
            return
        if not isinstance(error.details, Mapping):
            error.details = {}
        merged = dict(error.details or {})
        merged.setdefault("checkpoint", dict(receipt))
        error.details = merged

    def _await_async_value(
        self, name: str, future: concurrent.futures.Future, op: _Operation
    ) -> Any:
        """Wait for the retained Future's real result, bounded by ``op``.

        Never fabricates a result: the wait ends at Future resolution, at
        the operation's monotonic deadline, or at a shared cancellation
        request — whichever comes first. Deadline expiry and cancellation
        return a truthful SERVER_BUSY tool error (the work is still
        running and cannot be safely cancelled) while the Future and the
        operation slot stay retained for the real completion. A
        ``ToolError`` resolution is a complete tool failure (isError
        result); any other escape is an infrastructure failure surfaced by
        the producer as a JSON-RPC error.
        """

        resolved = threading.Event()
        future.add_done_callback(lambda _future: resolved.set())
        while not future.done():
            remaining = op.deadline_mono - self._clock()
            if remaining <= 0:
                return ToolError(
                    SERVER_BUSY,
                    f"operation deadline exceeded; '{name}' is still running on the GUI thread",
                    {"reason": "deadline_exceeded", "stillRunning": True},
                )
            if op.cancel_event.is_set():
                return ToolError(
                    SERVER_BUSY,
                    f"cancellation of '{name}' was requested while it is "
                    "still running on the GUI thread",
                    {"reason": "cancelled", "stillRunning": True},
                )
            resolved.wait(timeout=min(_ASYNC_WAIT_TICK_S, remaining))
        try:
            return future.result()
        except concurrent.futures.CancelledError as exc:
            raise ProtocolError(INTERNAL_ERROR, f"async operation '{name}' was cancelled") from exc
        except ToolError as exc:
            return exc

    # -- task execution ------------------------------------------------------

    def _start_task_call(
        self,
        validated: dict,
        principal: str,
        name: str,
        arguments: dict,
        target: dict | None,
        deadline_s: float,
        *,
        project: _ProjectScope,
    ) -> dict:
        """Run a task-eligible call detached, answering immediately with the task record."""
        # The shared operation slot is reserved first so a full operation
        # cap never leaves an orphan task record behind; the record is then
        # created (queryable) before the flat resultType:"task" response is
        # sent. Any required FreeCAD approval runs before the handler.
        try:
            op = self._register_operation(
                name,
                kind="task",
                task_id=None,
                principal=principal,
                deadline_s=deadline_s,
                project=project,
            )
        except ToolError as exc:
            return _rpc_result(validated["id"], self._error_result(exc))
        try:
            record = self._task_store.create(name, arguments, principal=principal)
        except ToolError as exc:
            self._remove_op(op)
            return _rpc_result(validated["id"], self._error_result(exc))
        # ONE shared cancellation event per operation: tasks/cancel, the
        # service-tick deadline sweep, stop() and a blocking disconnect all
        # set the very Event the dispatcher and ctx handlers poll. Built
        # before _OpContext so ctx.cancel_event is that same object. A Stop
        # racing record creation must survive the event replacement.
        with self._state_lock, self._ops_lock:
            op.task_id = record.task_id
            if op.cancel_event.is_set() or (self._bound and self._state != "running"):
                record.cancel_event.set()
            op.cancel_event = record.cancel_event
        op_ctx = _OpContext(self, operation=op, approved_target=None)
        handler = self._handlers[name]

        def runner() -> Any:
            """Run the handler, merging the recovery receipt and carrying ToolErrors as values."""
            if not self._tool_enabled(name):
                return ToolError(
                    VALIDATION_FAILED, f"tool '{name}' is disabled", {"reason": "tool_disabled"}
                )
            try:
                self._approve_target(op_ctx, name, arguments, target)
                result = handler(op_ctx, arguments)
                if isinstance(result, dict) and op_ctx.checkpoint:
                    result["checkpoint"] = dict(op_ctx.checkpoint)
                return result
            except ToolError as exc:
                if op_ctx.checkpoint and not isinstance(exc.details, str):
                    merged = dict(exc.details or {})
                    merged.setdefault("checkpoint", dict(op_ctx.checkpoint))
                    exc.details = merged
                return exc

        task_id = record.task_id
        op_id = op.op_id

        def on_finished(outcome: Any) -> None:
            """Finalize the task record from the dispatch outcome."""
            self._finalize_task(task_id, op_id, principal, name, outcome)

        submitted = gui_dispatch.submit_to_gui(
            runner,
            operation_name=f"tools/call:{name}",
            cancel_event=op.cancel_event,
            on_finished=on_finished,
        )
        # Deadline-sweep handle: lets the service thread mark this detached
        # job timed out without any waiter (see _service_actions).
        op.future = submitted
        return _rpc_result(validated["id"], complete_result(create_task_wire(record)))

    def _finalize_task(
        self,
        task_id: str,
        op_id: str,
        principal: str,
        name: str,
        outcome: Any,
    ) -> None:
        """Exactly-once task finalization after true dispatch completion."""

        if outcome.error is not None:
            error_text = outcome.error
            if getattr(outcome, "stuck", None) is not None:
                # Fail-fast rejection while the dispatcher is stuck: the
                # structured stuck facts must survive into the task result.
                tool_exc = _stuck_tool_error(outcome)
                receipt = self._operation_checkpoint(op_id)
                if receipt:
                    self._merge_receipt(tool_exc, receipt)
                self._task_store.complete(
                    task_id,
                    self._error_result(tool_exc),
                    principal=principal,
                    status_message=error_text,
                )
            elif any(marker in error_text for marker in _CANCELLED_OUTCOME_MARKERS):
                # True completion of work that never started (queued
                # cancellation / dispatcher shutdown): cancelled, not failed.
                self._task_store.finalize_cancelled(
                    task_id, principal=principal, status_message=error_text
                )
            else:
                details = {"traceback": outcome.traceback} if outcome.traceback else None
                tool_exc = ToolError(GUI_DISPATCH_FAILED, error_text, details)
                receipt = self._operation_checkpoint(op_id)
                if receipt:
                    self._merge_receipt(tool_exc, receipt)
                self._task_store.complete(
                    task_id,
                    self._error_result(tool_exc),
                    principal=principal,
                    status_message=error_text,
                )
            self._publish_task_update(task_id, principal)
            self._remove_op_by_id(op_id)
            return

        value = outcome.value
        if isinstance(value, concurrent.futures.Future):
            # Asynchronous FEM: the handler returned its retained Future.
            # The operation stays registered (and the task stays working)
            # until the real QProcess/native result resolves it.
            self._attach_async_finalizer(
                value, name=name, task_id=task_id, op_id=op_id, principal=principal
            )
            return
        self._complete_task_from_value(task_id, op_id, principal, name, value)

    def _complete_task_from_value(
        self, task_id: str, op_id: str, principal: str, name: str, value: Any
    ) -> None:
        """Store the terminal task result for a handler value, validating its output schema."""
        if isinstance(value, ToolError):
            self._validate_error_next_tool(value)
            receipt = self._operation_checkpoint(op_id)
            if receipt:
                self._merge_receipt(value, receipt)
            self._task_store.complete(
                task_id,
                self._error_result(value),
                principal=principal,
                status_message=value.message,
            )
        else:
            try:
                result = self._validated_tool_result(name, value)
            except ProtocolError as exc:
                # A schema-violating output is a protocol infrastructure
                # failure, not a tool failure: the task fails truthfully.
                self._task_store.fail(task_id, exc, principal=principal)
            except (TypeError, ValueError) as exc:
                self._task_store.fail(
                    task_id,
                    ProtocolError(INTERNAL_ERROR, f"tool result not serializable: {exc}"),
                    principal=principal,
                )
            else:
                self._task_store.complete(task_id, result, principal=principal)
        self._publish_task_update(task_id, principal)
        self._remove_op_by_id(op_id)

    def _attach_async_finalizer(
        self,
        future: concurrent.futures.Future,
        *,
        name: str,
        task_id: str,
        op_id: str,
        principal: str,
    ) -> None:
        """Finalize a task from the retained async Future's actual result.

        The callback captures only this operation's values (task id,
        principal, tool name, op id); it never reads mutable
        current-operation state, so late resolution after overlapping
        operations cannot cross wires.
        """

        def on_done(resolved: concurrent.futures.Future) -> None:
            """Complete the task from the resolved Future, failing it truthfully on errors."""
            try:
                value = resolved.result()
                self._complete_task_from_value(task_id, op_id, principal, name, value)
            except BaseException as exc:
                try:
                    if isinstance(exc, ToolError):
                        # Validate at the wire boundary first: a refused
                        # hint must fall through to the failure branch
                        # below, never abandon task finalization.
                        self._task_store.complete(
                            task_id,
                            self._error_result(exc),
                            principal=principal,
                            status_message=exc.message,
                        )
                    else:
                        self._task_store.fail(
                            task_id,
                            ProtocolError(
                                INTERNAL_ERROR,
                                f"async operation failed: {type(exc).__name__}: {exc}",
                            ),
                            principal=principal,
                        )
                    self._publish_task_update(task_id, principal)
                    self._remove_op_by_id(op_id)
                except ProtocolError as boundary:
                    # The boundary refused this error payload (e.g. an
                    # invalid details.nextTool hint): finalize the task
                    # truthfully as an infrastructure failure with its
                    # terminal state, notification, and op cleanup.
                    try:
                        self._task_store.fail(task_id, boundary, principal=principal)
                        self._publish_task_update(task_id, principal)
                        self._remove_op_by_id(op_id)
                    except Exception:
                        pass
                except Exception:
                    pass

        future.add_done_callback(on_done)

    def _publish_task_update(self, task_id: str, principal: str | None) -> None:
        """Publish one task status notification, never breaking finalization."""
        try:
            snapshot = self._task_store.snapshot(task_id, principal=principal)
            if self.require_agent_sessions:
                self._registry.publish_task_status(
                    snapshot, matches=lambda owner: owner == principal
                )
            else:
                self._registry.publish_task_status(snapshot)
        except Exception:
            pass  # notification delivery must never break finalization

    def _validated_tool_result(self, name: str, value: Any) -> dict:
        """Validate handler output against its registered schema, then wrap.

        ``capture_view``-style image payloads (``mimeType``/``data``) are
        released as PNG image content blocks, and their structured payload
        — including the real ``width``/``height`` — is kept as
        ``structuredContent`` so clients that resolve results through the
        declared output schema get the promised fields. A schema violation
        is a -32603 protocol infrastructure failure — never a -32602 input
        error — and non-finite values are rejected.
        """

        if isinstance(value, ToolError):
            return self._error_result(value)
        definition = self._definitions[name]
        raw_schema = self._raw_output_schemas.get(name) or definition["outputSchema"]
        token = None
        if name == _SESSION_REQUEST_TOOL:
            value = dict(value)
            token = value.pop("token")
        try:
            # Validate the handler's raw payload against the registered raw
            # schema BEFORE the capture_view image conversion: the raw
            # schema still describes the handler payload with ``data``.
            validate_schema(value, raw_schema)
        except ProtocolError as exc:
            raise ProtocolError(
                INTERNAL_ERROR,
                f"tool '{name}' output violates its registered schema: {exc.message}",
                exc.data,
            ) from None
        payload: Any = value
        structured: dict | None = None
        if isinstance(payload, Mapping) and payload.get("mimeType") == "image/png":
            # The PNG lives exactly once, in the image content block. The
            # bytes are validated here — the public output schema describes
            # metadata only — and the base64 copy is removed from the
            # structured payload.
            data = payload.get("data")
            if not isinstance(data, str) or not data:
                raise ProtocolError(
                    INTERNAL_ERROR,
                    f"tool '{name}' image payload has no base64 data",
                )
            try:
                decoded = base64.b64decode(data, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ProtocolError(
                    INTERNAL_ERROR,
                    f"tool '{name}' image payload is not valid base64: {exc}",
                ) from None
            if not decoded:
                raise ProtocolError(
                    INTERNAL_ERROR,
                    f"tool '{name}' image payload is empty",
                )
            structured = {key: item for key, item in payload.items() if key != "data"}
            payload = [
                {
                    "type": "image",
                    "mimeType": payload["mimeType"],
                    "data": data,
                }
            ]
        try:
            result = tool_result(payload)
        except (TypeError, ValueError) as exc:
            raise ProtocolError(
                INTERNAL_ERROR,
                f"tool '{name}' produced a non-serializable result: {exc}",
            ) from exc
        if structured is not None:
            result["structuredContent"] = structured
        if token is not None:
            result["_meta"][_SESSION_TOKEN_META_KEY] = token
            result.update(CACHE_PRIVATE)
        return result

    # -- task methods ---------------------------------------------------------

    @staticmethod
    def _require_task_id_value(task_id: Any) -> str:
        """Return one validated task identifier.

        The task store is dict-backed, so a list or object id would raise an
        unhashable ``TypeError`` and escape as an infrastructure failure.
        """

        if not isinstance(task_id, str) or not task_id:
            raise ProtocolError(
                INVALID_PARAMS,
                "invalid parameters: taskId must be a non-empty string",
            )
        return task_id

    @classmethod
    def _require_task_id(cls, params: Mapping[str, Any]) -> str:
        """Return ``params.taskId``, refusing a non-string before store lookup."""

        return cls._require_task_id_value(params.get("taskId"))

    def _dispatch_tasks_get(self, validated: dict, principal: str) -> dict:
        """Return one task snapshot for the validated id (Tasks capability required)."""
        require_tasks_capability(validated["client_capabilities"])
        snapshot = self._task_store.snapshot(
            self._require_task_id(validated["params"]), principal=principal
        )
        return _rpc_result(validated["id"], complete_result(snapshot))

    def _dispatch_tasks_update(self, validated: dict, principal: str) -> dict:
        """Validate the task exists and acknowledge the update with an empty result."""
        require_tasks_capability(validated["client_capabilities"])
        task_id = self._require_task_id(validated["params"])
        self._task_store.get(task_id, principal=principal)
        # All tools elicit before task creation, so no input keys can be
        # outstanding: every supplied key is ignored (never granted
        # authority) and the acknowledgement is empty.
        return _rpc_result(validated["id"], complete_result({}))

    def _dispatch_tasks_cancel(self, validated: dict, principal: str) -> dict:
        """Request cooperative cancellation of one task and acknowledge benignly."""
        require_tasks_capability(validated["client_capabilities"])
        self._task_store.request_cancel(
            self._require_task_id(validated["params"]), principal=principal
        )
        # Honest acknowledgement: a terminal task is not re-cancelled, the
        # cancel event is only a cooperative request either way.
        return _rpc_result(validated["id"], complete_result({}))

    # -- subscriptions ----------------------------------------------------------

    def _dispatch_listen(
        self, validated: dict, principal: str, connection_id: Any, *, project: _ProjectScope
    ) -> StreamResponse:
        """Open one bounded subscription stream for the requested notifications."""
        params = validated["params"]
        notifications = params.get("notifications")
        if notifications is None:
            notifications = {}
        subscription_id = validated["id"]
        if isinstance(subscription_id, str) and len(subscription_id) > MAX_SUBSCRIPTION_ID_LENGTH:
            raise ProtocolError(
                INVALID_PARAMS,
                "invalid parameters: subscription id is too long",
            )
        if not isinstance(notifications, Mapping):
            raise ProtocolError(
                INVALID_PARAMS,
                "invalid parameters: notifications must be an object",
            )
        if notifications.get("taskIds"):
            # A task subscription is a task method: it requires the Tasks
            # extension capability on this request.
            require_tasks_capability(validated["client_capabilities"])
            task_ids = notifications["taskIds"]
            if not isinstance(task_ids, list) or not all(
                isinstance(task_id, str) and task_id for task_id in task_ids
            ):
                # Checked before iteration as well as per member: a truthy
                # non-iterable (5, true) would raise TypeError inside the
                # loop and escape as an infrastructure failure.
                raise ProtocolError(
                    INVALID_PARAMS,
                    "invalid parameters: notifications.taskIds must be a list of non-empty strings",
                )
            for task_id in task_ids:
                # Existence and principal ownership are checked BEFORE the
                # stream is registered; a foreign id is indistinguishable
                # from an unknown one.
                self._task_store.get(task_id, principal=principal)
        with self._subscription_admission_lock, self._state_lock:
            session = self._agent_sessions.get(project.session_id)
            if self._state == "draining" or (self._bound and self._state != "running"):
                raise ProtocolError(INVALID_REQUEST, "The MCP server is stopping.")
            if project.session_id is not None and (session is None or session.revoked.is_set()):
                raise ProtocolError(INVALID_REQUEST, "The agent session has ended.")
            revoked = session.revoked if session is not None else None
            if len(self._registry) >= MAX_SUBSCRIPTIONS:
                raise ToolError(
                    SERVER_BUSY,
                    "Too many active subscriptions; close one and retry",
                    {"reason": "subscription_limit", "limit": MAX_SUBSCRIPTIONS},
                )
            subscription = self._registry.register(
                connection_id,
                subscription_id,
                notifications,
                principal=principal,
            )
        return StreamResponse(
            _SubscriptionStream(
                subscription,
                revoked,
                (lambda: self._check_subscription_profile(project.session_id))
                if revoked is not None
                else None,
            ),
            on_disconnect=subscription.close,
        )

    # -- document resources -------------------------------------------------------

    def _dispatch_resources_list(self, validated: dict) -> dict:
        """Describe the single ``freecad://documents`` resource with private caching."""
        payload = {
            "resources": [
                {
                    "uri": DOCUMENTS_RESOURCE_URI,
                    "name": "FreeCAD documents",
                    "description": "Live list of open FreeCAD documents",
                    "mimeType": "application/json",
                }
            ]
        }
        # Live document data: ttl 0, private scope.
        return _with_caching(_rpc_result(validated["id"], complete_result(payload)), CACHE_PRIVATE)

    def _dispatch_resources_read(self, validated: dict, project: _ProjectScope) -> dict:
        """Read the live document inventory as JSON through one GUI dispatch."""
        uri = validated["params"].get("uri")
        if uri != DOCUMENTS_RESOURCE_URI:
            raise ProtocolError(
                INVALID_PARAMS,
                f"invalid parameters: unknown resource uri: {uri}",
                {"uri": uri},
            )
        with self._direct_gui_scope("resources/read:freecad://documents") as rejection:
            if rejection is not None:
                raise ProtocolError(INTERNAL_ERROR, rejection.error)

            def read():
                try:
                    return self._read_documents(project)
                except ToolError as exc:
                    return exc

            outcome = gui_dispatch.dispatch_to_gui(
                read,
                timeout=_RESOURCE_READ_TIMEOUT_S,
                operation_name="resources/read:freecad://documents",
                on_finished=lambda _outcome: self._maybe_finish_draining(),
            )
            if outcome.error is not None:
                details = {"traceback": outcome.traceback} if outcome.traceback else None
                raise ProtocolError(
                    INTERNAL_ERROR, f"resource read failed: {outcome.error}", details
                )
            documents = outcome.value
            if isinstance(documents, ToolError):
                raise ProtocolError(INVALID_REQUEST, documents.message, documents.details)
            # Native ReadResourceResult: one JSON content entry whose text is
            # the compact document listing. Live document data: ttl 0, private.
            result = complete_result(
                {
                    "contents": [
                        {
                            "uri": DOCUMENTS_RESOURCE_URI,
                            "mimeType": "application/json",
                            "text": json.dumps(
                                documents,
                                ensure_ascii=False,
                                separators=(",", ":"),
                                allow_nan=False,
                            ),
                        }
                    ]
                }
            )
            return _with_caching(_rpc_result(validated["id"], result), CACHE_PRIVATE)

    def _read_documents(self, project: _ProjectScope | None = None) -> dict:
        """Collect the resource inventory within the admitted project scope."""
        project = project or self._project
        visibility = self._checked_project_visibility(project, self._capture_allowed_roots())
        documents = []
        for doc in self._visible_documents(project).values():
            try:
                file_name = doc.FileName or ""
            except Exception:
                file_name = ""
            documents.append(
                {
                    "name": doc.Name,
                    "label": doc.Label,
                    "fileName": file_name,
                    "objectCount": len(doc.Objects),
                }
            )
        self._require_unchanged_visibility(project, visibility, self._capture_allowed_roots())
        result = {"documents": documents}
        self._add_project_metadata(result, project, visibility.folders)
        return result

    # ------------------------------------------------------------------
    def _service_actions(self) -> None:
        """Deadline sweep + task TTL maintenance on the HTTP service thread.

        Wired into ``ThreadingHTTPServer.service_actions`` (see
        ``McpHTTPServer``), so monotonic deadlines are checked independently
        of a stuck GUI. This thread never touches FreeCAD objects, never
        logs through ``FreeCAD.Console`` and never finalizes running work:
        overdue operations get their (shared) cancellation event set and
        task records a truthful status note, and a submitted dispatcher job
        is marked timed out so its health is truthful while the callable
        still runs (a queued one settles cancelled, as a waiter would).
        """

        self._task_store.service_tick()
        self._invalidate_stale_agent_sessions()
        for op in self._overdue_operations():
            # Cooperative request only: OCC/Python work cannot be killed,
            # and the handler's own finalizer decides the real outcome.
            op.cancel_event.set()
            if op.kind == "task" and op.task_id is not None:
                try:
                    self._task_store.request_cancel(
                        op.task_id,
                        principal=op.principal,
                        status_message=(
                            f"deadline exceeded after {op.deadline_s:g}s; still running"
                        ),
                    )
                except Exception:
                    pass  # sweep must never raise into the HTTP loop
            if op.future is not None:
                # Detached job: no waiter would ever mark it, so the sweep
                # does — idempotent with a blocking caller's own timeout.
                try:
                    gui_dispatch.request_timeout(op.future, op.deadline_s)
                except Exception:
                    pass  # sweep must never raise into the HTTP loop

    # ------------------------------------------------------------------
    # Static capability capture (GUI thread, never touches user documents)
    # ------------------------------------------------------------------

    def _capture_static_capabilities(self, document: Any = None) -> None:
        """Capture and store the static capability snapshot on the GUI thread."""
        roots = self._capture_allowed_roots()
        snapshot = _capture_static_capabilities(
            document, fallback_document=not self.require_agent_sessions
        )
        with self._state_lock, self._capabilities_lock:
            self._static_capabilities = snapshot
            self._capabilities_visibility = self._project_visibility(self._project, roots)
            self._capabilities_source_path = None

    # ------------------------------------------------------------------
    # Startup / shutdown
    # ------------------------------------------------------------------

    def _restore_agent_sessions(self) -> list[SavedAgentSession] | None:
        """Load sessions in memory and return any records that still need saving."""
        if self._agent_store is None:
            return
        saved = self._agent_store.load()
        roots = self._configured_roots()
        for session in saved:
            grants = []
            for folder in session.folders:
                problem = None
                try:
                    if SavedFolder.inspect(folder.path) != folder:
                        problem = "The approved directory is missing or its identity changed."
                    elif not any(path_in_root(folder.path, root) for root in roots):
                        problem = "The directory is outside the allowed roots."
                except OSError as exc:
                    problem = exc.strerror or str(exc)
                if problem:
                    FreeCAD.Console.PrintWarning(
                        f"[MCP] Saved session {session.label!r} could not restore folder "
                        f"{folder.path!r}. {problem}\n"
                    )
                    continue
                try:
                    self.check_project_folder_available(folder.path, session.session_id)
                except ToolError as exc:
                    if (exc.details or {}).get("reason") == "project_overlap":
                        raise SettingsError(
                            f"Saved agent sessions have overlapping project folders in "
                            f"{self._agent_store.path}."
                        ) from exc
                    raise SettingsError(exc.message) from exc
                grants.append(_FolderGrant(folder.path, folder))
            grant_paths = {grant.root for grant in grants}
            working = session.working_folder if session.working_folder in grant_paths else None
            self._agent_sessions[session.session_id] = _AgentSession(
                session.label,
                session.token,
                _ProjectScope(working, folders=tuple(grants), session_id=session.session_id),
                persistent=True,
            )
        current = list(self._saved_agent_sessions().values())
        return current if current != saved else None

    def bind(self) -> None:
        """Capture capabilities, initialize the dispatcher, start HTTP,
        then register the observer. Must run on the GUI thread. On failure
        the partial state is unwound and the server never reports running."""

        with self._state_lock:
            if self._state != "stopped":
                raise RuntimeError(f"server is {self._state}, not stopped")
            self._state = "starting"
        try:
            settings = self.settings
            remote = bool(settings.get("remote_enabled", False))
            token = self.connection_token()
            if not token:
                raise RuntimeError("MCP HTTP requires a bearer token")
            pruned_sessions = self._restore_agent_sessions()
            self._capture_static_capabilities()
            gui_dispatch.initialize()
            self._http = McpHTTPServer(
                self.dispatch,
                token=token,
                authenticate=self._authenticate_agent if self.require_agent_sessions else None,
                principal_is_live=self._agent_principal_is_live
                if self.require_agent_sessions
                else None,
                host="0.0.0.0" if remote else "127.0.0.1",
                port=settings["port"],
                allowed_ips=settings.get("allowed_ips", ""),
                remote_enabled=remote,
                service_hook=self._service_actions,
            )
            self._http.start()
            self._register_observer()
            # A failed startup must not invalidate another instance's profile.
            if pruned_sessions is not None:
                self._agent_store.save(pruned_sessions)
            # Deadline sweeping rides the HTTP server's own service loop
            # (ThreadingHTTPServer.service_actions); no GUI timer, no extra
            # thread.
        except BaseException:
            self._unwind()
            raise
        with self._state_lock:
            self._pending_grant_prune_roots = None
            self._state = "running"
            self._bound = True

    def _unwind(self) -> None:
        """Release every partial startup artifact; never reports running."""

        self._remove_observer()
        if self._http is not None:
            try:
                self._http.stop()
            except Exception:
                pass
            self._http = None
        try:
            gui_dispatch.cleanup_waker()
        except Exception:
            pass
        with self._state_lock:
            self._agent_sessions.clear()
            self._state = "stopped"
            self._bound = False

    def stop(self) -> dict:
        """Stop accepting work, close streams, cancel queued jobs and
        request cancellation of running ones. Nonblocking: late finalizers
        of already-running work stay alive and are retained until they
        actually finish (this server object is kept alive by them).

        ``status()`` is never called while ``_state_lock`` is held (it
        takes that lock itself), subscriptions receive their graceful
        final result while the transport is still writable, and the Qt
        waker is only disposed once no retained GUI work is left.
        """

        with self._state_lock:
            if self._state not in ("running", "starting"):
                was_running = False
            else:
                self._state = "draining"
                self._agent_sessions.clear()
                self._project = self._project.with_folders(())
                self._shutdown_in_progress = True
                was_running = True
        if not was_running:
            return self.status()
        # Graceful first: final complete subscription responses go out
        # through transports that are still writable.
        closed = self._registry.shutdown()
        if self._http is not None:
            try:
                self._http.stop()
            finally:
                self._http = None
        counts = gui_dispatch.shutdown()
        # Retained work (e.g. a solve Future) shares these events with its
        # task record and handler: request cooperative cancellation only.
        with self._ops_lock:
            for op in self._ops.values():
                if not op.cancel_event.is_set():
                    op.cancel_event.set()
                    counts["cancel_requested"] += 1
        with self._state_lock:
            self._shutdown_in_progress = False
        # Observer/Qt/waker disposal is deferred until the last retained
        # operation actually finishes (see _maybe_finish_draining).
        self._maybe_finish_draining()
        result = {
            "running": False,
            "state": "draining",
            "closedSubscriptions": closed,
            **counts,
        }
        result.update(self.status())
        return result

    def status(self) -> dict:
        """Report run state, endpoint, pending operations, GUI health and connection settings."""
        with self._state_lock:
            state = self._state
            project = self._project
        port = self._http.port if self._http is not None else None
        return {
            "running": state == "running",
            "state": state,
            "port": port,
            "endpoint": (
                f"http://{self._http.bound_host}:{port}/mcp"
                if self._http is not None and port
                else None
            ),
            "pendingOperations": self.pending_operation_count(),
            "projectRoot": project.root,
            "projectFolders": [grant.root for grant in project.folders],
            # Token-free fields for the native UI: dispatch health plus the
            # ACTIVE connection settings copied from this server's settings.
            "gui": _gui_health_snapshot(),
            "connection": {
                "remote_enabled": bool(self.settings.get("remote_enabled", False)),
                "allowed_ips": str(self.settings.get("allowed_ips", "")),
                "allowed_roots": [str(root) for root in self.settings.get("allowed_roots") or []],
                "configured_port": self.settings.get("port"),
                "allow_scripts": self._tool_enabled("run_script"),
                "require_agent_sessions": self.require_agent_sessions,
                "recovery_enabled": bool(self.settings.get("recovery_enabled", False)),
                "recovery_directory": str(self.settings.get("recovery_directory", "")),
            },
        }

    def connection_token(self) -> str:
        """Return the credential shown in Connection Details for this mode."""
        return connection_credential(self.settings)

    def _enabled_tool_names(self) -> frozenset[str]:
        """Return the tools currently exposed on the wire."""

        return frozenset(name for name in self._definitions if self._tool_enabled(name))

    def check_allowed_roots(self, settings: Mapping[str, Any]) -> None:
        """Validate the next roots before the settings dialog saves them."""
        if self._pending_grant_prune_roots is not None:
            self._check_pending_grant_prune(tuple(settings.get("allowed_roots") or ()))

    def _check_pending_grant_prune(self, roots: tuple[str, ...]) -> None:
        pending = self._pending_grant_prune_roots
        if pending is not None and any(
            not any(path_in_root(root, narrowed) for narrowed in pending) for root in roots
        ):
            raise ToolError(
                CONSENT_DENIED,
                "Restart the MCP server to retire saved grants before widening allowed roots.",
                {"reason": "profile_reload_required"},
            )

    def apply_settings(self, new_settings: Mapping[str, Any]) -> dict:
        """Adopt saved settings on the GUI thread and report pending restart changes.

        Live-tier keys take effect immediately because the request path
        reads them from ``self.settings`` per request. Restart-tier keys
        keep their bind-time values so the connection snapshot and the
        restart hint stay truthful until the server rebinds. When the
        enabled-tool set changes, ``notifications/tools/list_changed`` is
        published to streams that requested it. Returns the changed keys
        per tier as ``{"applied": [...], "restartRequired": [...]}``.
        """

        with self._settings_lock, self._project_changes_lock:
            profile_reload_required = self._pending_grant_prune_roots is not None
            old = self.settings
            active = dict(new_settings)
            # Bind-time transport values stay active until a restart.
            for key in _RESTART_SETTINGS_KEYS:
                if key in old:
                    active[key] = old[key]
            active["require_agent_sessions"] = self.require_agent_sessions
            deferred = set()
            if (
                not self.require_agent_sessions
                and new_settings.get("require_agent_sessions")
                and new_settings.get("recovery_enabled")
                and not os.path.isabs(
                    os.path.expanduser(str(new_settings.get("recovery_directory") or ""))
                )
            ):
                # The saved named-session mode can create its own recovery
                # directory. Shared-mode checkpoints still use the current settings.
                for key in ("recovery_enabled", "recovery_directory"):
                    if old.get(key) != new_settings.get(key):
                        deferred.add(key)
                    if key in old:
                        active[key] = old[key]
                    else:
                        active.pop(key, None)
            roots_changed = old.get("allowed_roots") != active.get("allowed_roots")
            roots = (
                tuple(active.get("allowed_roots") or ())
                if roots_changed or profile_reload_required
                else ()
            )
            self._check_pending_grant_prune(roots)
            if roots_changed:
                old_project, pruned_project, changed = self._scopes_within_roots(roots)
                saved_changes = [session for session in changed.values() if session.persistent]
                if saved_changes and all(session.revoked.is_set() for session in saved_changes):
                    profile_reload_required = True
                elif saved_changes:
                    saved = self._save_agent_sessions(changed, defer_on_stale=True)
                    profile_reload_required = profile_reload_required or not saved
                elif self._agent_store is not None and not self._agent_store.is_current():
                    # Another instance may have saved grants absent from our live snapshot.
                    previous_roots = tuple(old.get("allowed_roots") or ())
                    profile_reload_required = profile_reload_required or any(
                        not any(path_in_root(root, new) for new in roots) for root in previous_roots
                    )
            with self._state_lock, self._ops_lock:
                previous = self._enabled_tool_names()
                self.settings = active
                if roots_changed:
                    if profile_reload_required:
                        self._pending_grant_prune_roots = roots
                    # Stop can clear the current scopes while a disk write is pending.
                    for session_id, session in changed.items():
                        if session_id in self._agent_sessions:
                            self._agent_sessions[session_id] = session
                    if self._project is old_project:
                        self._project = pruned_project
                    self._cancel_out_of_scope_operations()
                    with self._capabilities_lock:
                        self._capabilities_epoch += 1
                        if self._static_capabilities:
                            self._static_capabilities = self._without_document_types(
                                self._static_capabilities
                            )
                            self._capabilities_source_path = None
                changed_tools = previous != self._enabled_tool_names()
                has_saved_sessions = any(
                    session.persistent for session in self._agent_sessions.values()
                )
            if (
                has_saved_sessions
                and not profile_reload_required
                and not self._agent_store.is_current()
            ):
                profile_reload_required = (
                    self._agent_store.profile_changed or self._agent_store.profile_unavailable
                )
        if profile_reload_required:
            self._invalidate_stale_agent_sessions(wait=True)
        if changed_tools:
            self._registry.publish_tools_list_changed()
        if roots_changed:
            if self.require_agent_sessions:
                for session_id, _label in self.agent_sessions():
                    self._publish_grant_change(session_id)
            else:
                self._publish_documents_updated(None)
        applied = sorted(
            key
            for key in _LIVE_SETTINGS_KEYS
            if old.get(key) != active.get(key)
            and (key != "allow_scripts" or not self.require_agent_sessions)
        )
        restart = sorted(
            deferred
            | {key for key in _RESTART_SETTINGS_KEYS if old.get(key) != new_settings.get(key)}
        )
        result = {"applied": applied, "restartRequired": restart}
        if profile_reload_required:
            result["profileReloadRequired"] = True
        return result

    def _scopes_within_roots(
        self, roots: tuple[str, ...]
    ) -> tuple[_ProjectScope, _ProjectScope, dict[str, _AgentSession]]:
        """Stage all affected grants under one state snapshot."""

        def within_roots(project: _ProjectScope) -> _ProjectScope:
            return project.with_folders(
                tuple(
                    grant
                    for grant in project.folders
                    if any(path_in_root(grant.root, root) for root in roots)
                )
            )

        with self._state_lock:
            changed = {}
            for session_id, session in self._agent_sessions.items():
                project = within_roots(session.project)
                if project is not session.project:
                    changed[session_id] = replace(session, project=project)
            return self._project, within_roots(self._project), changed


class _SubscriptionStream:
    """``StreamResponse`` source bridging one ``Subscription``.

    Exposes the queue-like ``get(timeout=...)`` protocol the transport
    expects: wire messages pass through, poll timeouts surface as
    ``queue.Empty`` (SSE keepalive), and a closed subscription — graceful
    final result delivered, overflow, or disconnect — ends the stream
    normally with a ``None`` sentinel. The raw queue is never used
    directly: it cannot report closure once full (final/overflow sentinels
    are dropped), which would hang the stream forever.
    """

    __slots__ = ("_check_revocation", "_revoked", "_subscription")

    def __init__(
        self,
        subscription: Any,
        revoked: threading.Event | None = None,
        check_revocation: Callable[[], None] | None = None,
    ) -> None:
        """Hold one subscription as this stream's message source."""
        self._subscription = subscription
        self._revoked = revoked
        self._check_revocation = check_revocation

    def _discard_if_revoked(self) -> bool:
        if self._check_revocation is not None:
            self._check_revocation()
        if self._revoked is None or not self._revoked.is_set():
            return False
        self._subscription.close(discard_pending=True)
        return True

    def get(self, timeout: float | None = None) -> Any:
        """Return an event or end a stream whose credential has been revoked."""
        if self._discard_if_revoked():
            return None
        try:
            message = self._subscription.receive(timeout=timeout)
        except SubscriptionClosed:
            return None
        if self._discard_if_revoked():
            return None
        if message is None:
            # Still open and the poll timed out: transport keepalive.
            raise queue.Empty
        return message


# ---------------------------------------------------------------------------
# Static capability snapshot helpers (GUI thread).
# ---------------------------------------------------------------------------


def _bounded_unavailable(source: BaseException | str) -> dict:
    """Closed unavailable shape whose reason carries the shared 512-char
    bound. ``source`` is a probe exception or static reason text. The
    renderer lives in the FEM tool module (the lowest producer of
    capability reason strings) and is imported lazily, matching the other
    tool-module helper consumption above.
    """

    from mcp_server.tools.fem import bounded_reason

    reason = f"{type(source).__name__}: {source}" if isinstance(source, BaseException) else source
    return {"unavailable": bounded_reason(reason)}


def _probe(fn: Callable[[], Any]) -> Any:
    """Run one capability probe, converting any failure to a bounded unavailable shape."""
    try:
        return fn()
    except Exception as exc:
        return _bounded_unavailable(exc)


def _module_available(name: str) -> bool:
    """Return whether an importable module spec exists, or False on probe failure."""
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _supported_types_sample(document: Any = None) -> Any:
    """Complete sorted ``supportedTypes`` of the selected document.

    Read-only; never creates or mutates a document. No cut-off: the
    complete array supplies its own count.
    """

    if document is None:
        return {"unavailable": "no open document"}
    try:
        return sorted({str(entry) for entry in document.supportedTypes()})
    except Exception as exc:
        return _bounded_unavailable(exc)


def _capture_static_capabilities(document: Any = None, *, fallback_document: bool = True) -> dict:
    """Private snapshot of versions, workbenches, types, exporters, FEM and
    paths from actual FreeCAD getters. ``App.ApplicationDirectories`` is not
    a directory mapping and is never treated as one.

    ``document`` (or, when None, the first open document by sorted internal
    name) scopes the supported-types probe; the chosen document's name is
    reported as ``supportedTypesDocument``.
    """

    docs = FreeCAD.listDocuments()
    if document is None and fallback_document and docs:
        document = docs[sorted(docs.keys())[0]]
    document_name = None
    if document is not None:
        try:
            document_name = str(document.Name)
        except Exception:
            document_name = None
    try:
        from mcp_server.tools import fem as _fem_module

        availability_getter = getattr(_fem_module, "availability", None)
        fem_readiness = (
            _probe(availability_getter)
            if callable(availability_getter)
            else {"unavailable": "availability probe missing"}
        )
    except Exception as exc:
        fem_readiness = _bounded_unavailable(exc)
    version = list(FreeCAD.Version())
    workbenches = _probe(lambda: sorted(FreeCADGui.listWorkbenches()))
    try:
        import Part

        occ_version = getattr(Part, "OCC_VERSION", None)
    except Exception as exc:
        occ_version = _bounded_unavailable(exc)
    if not isinstance(occ_version, str) or not occ_version:
        # A missing native attribute is capture evidence, not a version:
        # report the closed unavailable shape the schema can render.
        occ_version = {"unavailable": "OCC version unavailable"}
    supported_types = _probe(lambda: _supported_types_sample(document))
    if not isinstance(supported_types, list) or not document_name:
        # Provenance and the type list stand or fall together: a probe
        # without an identified source document is unavailable evidence,
        # so the compact projection can never pair a count with a null
        # document, or the unavailable reason with a document name.
        if isinstance(supported_types, list):
            supported_types = {"unavailable": "the probed document did not report its name"}
        document_name = None
    return {
        "freecad": {
            "version": version[:3] if len(version) >= 3 else version,
            "full": version,
        },
        "occ": {"version": occ_version},
        "workbenches": workbenches,
        "supportedTypes": supported_types,
        "exporters": {
            "mesh": _module_available("Mesh"),
            "meshPart": _module_available("MeshPart"),
            "part": _module_available("Part"),
            "step": _module_available("Import"),
            "fem": _module_available("Fem"),
        },
        "fem": {
            "module": _module_available("Fem"),
            "objectsFem": _module_available("ObjectsFem"),
            "femsolver": _module_available("femsolver"),
            "readiness": fem_readiness,
        },
        "supportedTypesDocument": document_name,
        "geometryQueries": {
            "syntax": "cadquery-string-v1",
            "roles": ["face", "edge"],
            "maxSteps": topology_query.MAX_QUERY_STEPS,
            "maxSelectorLength": topology_query.SELECTOR_MAX_LENGTH,
            "maxCandidates": topology_query.MAX_QUERY_CANDIDATES,
        },
        "paths": {
            "home": _probe(FreeCAD.getHomePath),
            "userAppData": _probe(FreeCAD.getUserAppDataDir),
            "userMacro": _probe(FreeCAD.getUserMacroDir),
            "temp": _probe(FreeCAD.getTempPath),
            "resource": _probe(FreeCAD.getResourceDir),
        },
    }


def _gui_health_snapshot() -> dict:
    """GUI dispatch health without waiting for (or touching) the GUI."""

    try:
        snapshot = gui_dispatch.get_dispatch_status()
    except Exception as exc:
        return _bounded_unavailable(exc)
    return {
        "state": snapshot.get("state"),
        "operation": snapshot.get("operation"),
        "runningForSeconds": snapshot.get("running_for_seconds"),
        "timeoutSeconds": snapshot.get("timeout_seconds"),
        "queuedJobs": snapshot.get("queued_jobs"),
        "draining": snapshot.get("draining"),
    }


def _active_edit_object(gui_document: Any) -> str | None:
    """Name of the document's active object (``ActiveObject``), or None.

    Null-safe probes only: no GUI document (headless, closed, or missing)
    and no active object both answer None, and a value provider is resolved
    through the document object it wraps when it exposes one.

    This is ``App::Document::getActiveObject()`` — the object native
    ``addObject(..., ActivateObject)`` last activated — not an edit session:
    a session lives in ``Gui.Document.getInEdit()``, which only ``setEdit``
    opens and ``resetEdit`` clears.
    """

    active = getattr(gui_document, "ActiveObject", None)
    if active is None:
        return None
    target = getattr(active, "Object", None)
    if target is None:
        target = active
    name = getattr(target, "Name", None)
    return str(name) if name else None


def _unpack_definition(definition: Any) -> tuple[str, str, Any, Any]:
    """Split a definition mapping or tuple into name, description and the schemas."""
    if isinstance(definition, Mapping):
        return (
            definition["name"],
            definition.get("description", ""),
            definition.get("inputSchema"),
            definition.get("outputSchema"),
        )
    name, description, input_schema, output_schema = definition
    return name, description, input_schema, output_schema


#: The capture_view PNG bytes live exactly once, in the image content
#: block. The handler payload still carries the base64 ``data`` key and is
#: validated against the raw schema (the registered definition) before the
#: server strips it; the published schema and the structured content
#: describe metadata only.
_CAPTURE_IMAGE_DATA_KEY = "data"


def _metadata_only_capture_schema(schema: Mapping[str, Any]) -> dict:
    """Return the public image-tool schema without the image bytes.

    ``data`` is removed from ``properties`` and ``required`` so the
    advertised contract describes exactly the metadata that survives in
    ``structuredContent``. Serves both image tools: ``capture_view``
    (mime type, dimensions, document, generation, mode, focus, view name
    and views) and ``inspect_user_context`` (mime type and dimensions as
    optional metadata beside the structured observations).
    """

    public = {
        key: (copy.deepcopy(value) if key in ("properties", "required") else value)
        for key, value in schema.items()
    }
    properties = public.get("properties")
    if isinstance(properties, dict):
        properties.pop(_CAPTURE_IMAGE_DATA_KEY, None)
    required = public.get("required")
    if isinstance(required, list):
        public["required"] = [key for key in required if key != _CAPTURE_IMAGE_DATA_KEY]
    return public


#: Compact ``discover_capabilities`` keeps only the summary blocks; the
#: heavy arrays (workbenches, supportedTypes, paths) need ``detail: "full"``.
_COMPACT_CAPABILITY_KEYS = ("freecad", "occ", "exporters", "fem", "geometryQueries")

#: Complete document-row shape: every field is always present so a client
#: can rely on one stable row layout.
_DOCUMENT_ROW_PROPERTIES = {
    "name": {"type": "string"},
    "label": {"type": "string"},
    "fileName": {"type": "string"},
    "objectCount": {"type": "integer", "minimum": 0},
    "generation": {"type": "integer", "minimum": 0},
    "dirty": {"type": "boolean"},
    "active": {"type": "boolean"},
    "transactionOpen": {"type": "boolean"},
    "editObject": {"type": ["string", "null"]},
}

_DOCUMENT_ROW_REQUIRED = [
    "name",
    "label",
    "fileName",
    "objectCount",
    "generation",
    "dirty",
    "active",
    "transactionOpen",
    "editObject",
]


#: Closed shape shared by every capability probe that can fail at capture
#: time: exactly one bounded ``unavailable`` reason.
_UNAVAILABLE_SCHEMA = {
    "type": "object",
    "properties": {"unavailable": {"type": "string", "maxLength": 512}},
    "required": ["unavailable"],
    "additionalProperties": False,
    "maxProperties": 1,
}

_FREECAD_SCHEMA = {
    "anyOf": [
        {
            "type": "object",
            "properties": {
                "version": {
                    "type": "array",
                    "items": {"type": ["string", "number"]},
                    "maxItems": 16,
                },
                "full": {
                    "type": "array",
                    "items": {"type": ["string", "number"]},
                    "maxItems": 16,
                },
            },
            "required": ["version", "full"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "version": {
                    "type": "array",
                    "items": {"type": ["string", "number"]},
                    "maxItems": 16,
                }
            },
            "required": ["version"],
            "additionalProperties": False,
        },
    ]
}

_OCC_SCHEMA = {
    "type": "object",
    "properties": {"version": {"anyOf": [{"type": "string"}, _UNAVAILABLE_SCHEMA]}},
    "required": ["version"],
    "additionalProperties": False,
}

_EXPORTERS_SCHEMA = {
    "type": "object",
    "properties": {
        "mesh": {"type": "boolean"},
        "meshPart": {"type": "boolean"},
        "part": {"type": "boolean"},
        "step": {"type": "boolean"},
        "fem": {"type": "boolean"},
    },
    "required": ["mesh", "meshPart", "part", "step", "fem"],
    "additionalProperties": False,
}

_FEM_READINESS_SCHEMA = {
    "type": "object",
    "properties": {
        "available": {"type": "boolean"},
        "has_frd_to_vtk": {"type": "boolean"},
        "vtk_support": {"type": "boolean"},
        "calculix_binary": {"type": ["string", "null"], "maxLength": 4096},
        "reason": {"type": ["string", "null"], "maxLength": 512},
    },
    "required": [
        "available",
        "has_frd_to_vtk",
        "vtk_support",
        "calculix_binary",
        "reason",
    ],
    "additionalProperties": False,
}

_FEM_SCHEMA = {
    "type": "object",
    "properties": {
        "module": {"type": "boolean"},
        "objectsFem": {"type": "boolean"},
        "femsolver": {"type": "boolean"},
        "readiness": {"anyOf": [_FEM_READINESS_SCHEMA, _UNAVAILABLE_SCHEMA]},
    },
    "required": ["module", "objectsFem", "femsolver", "readiness"],
    "additionalProperties": False,
}

_GEOMETRY_QUERIES_SCHEMA = {
    "type": "object",
    "properties": {
        "syntax": {"type": "string", "const": "cadquery-string-v1"},
        "roles": {
            "type": "array",
            "items": {"type": "string", "enum": ["face", "edge"]},
            "maxItems": 8,
        },
        "maxSteps": {"type": "integer", "minimum": 0},
        "maxSelectorLength": {"type": "integer", "minimum": 0},
        "maxCandidates": {"type": "integer", "minimum": 0},
    },
    "required": ["syntax", "roles", "maxSteps", "maxSelectorLength", "maxCandidates"],
    "additionalProperties": False,
}

_PATHS_SCHEMA = {
    "type": "object",
    "properties": {
        "home": {"anyOf": [{"type": "string", "maxLength": 4096}, _UNAVAILABLE_SCHEMA]},
        "userAppData": {"anyOf": [{"type": "string", "maxLength": 4096}, _UNAVAILABLE_SCHEMA]},
        "userMacro": {"anyOf": [{"type": "string", "maxLength": 4096}, _UNAVAILABLE_SCHEMA]},
        "temp": {"anyOf": [{"type": "string", "maxLength": 4096}, _UNAVAILABLE_SCHEMA]},
        "resource": {"anyOf": [{"type": "string", "maxLength": 4096}, _UNAVAILABLE_SCHEMA]},
    },
    "required": ["home", "userAppData", "userMacro", "temp", "resource"],
    "additionalProperties": False,
}

_STRING_LIST_SCHEMA = {"type": "array", "items": {"type": "string", "maxLength": 256}}

# Compact projects one of exactly two closed shapes: a captured type list
# (integer count, string provenance, no unavailable key) or the unavailable
# pair (null count and provenance, optional bounded reason). A partially
# cached snapshot omits the summary blocks; the type correlation still
# holds, because the producer nulls the provenance whenever the list is
# missing.
_COMPACT_SUMMARY_PROPERTIES = {
    "freecad": _FREECAD_SCHEMA,
    "occ": _OCC_SCHEMA,
    "exporters": _EXPORTERS_SCHEMA,
    "fem": _FEM_SCHEMA,
    "geometryQueries": _GEOMETRY_QUERIES_SCHEMA,
    "scriptingEnabled": {"type": "boolean"},
    "recoveryEnabled": {"type": "boolean"},
}

_COMPACT_CAPABILITIES_SCHEMA = {
    "anyOf": [
        {
            "type": "object",
            "properties": {
                **_COMPACT_SUMMARY_PROPERTIES,
                "supportedTypesCount": {"type": "integer", "minimum": 0},
                "supportedTypesDocument": {"type": "string", "maxLength": 256},
            },
            "required": [
                "supportedTypesCount",
                "supportedTypesDocument",
                "scriptingEnabled",
                "recoveryEnabled",
            ],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                **_COMPACT_SUMMARY_PROPERTIES,
                "supportedTypesCount": {"const": None},
                "supportedTypesDocument": {"const": None},
                "supportedTypesUnavailable": {"type": "string", "maxLength": 512},
            },
            "required": [
                "supportedTypesCount",
                "supportedTypesDocument",
                "supportedTypesUnavailable",
                "scriptingEnabled",
                "recoveryEnabled",
            ],
            "additionalProperties": False,
        },
    ]
}

_FULL_CAPABILITIES_SCHEMA = {
    "type": "object",
    "properties": {
        "freecad": _FREECAD_SCHEMA,
        "occ": _OCC_SCHEMA,
        "workbenches": {"anyOf": [_STRING_LIST_SCHEMA, _UNAVAILABLE_SCHEMA]},
        "supportedTypes": {"anyOf": [_STRING_LIST_SCHEMA, _UNAVAILABLE_SCHEMA]},
        "exporters": _EXPORTERS_SCHEMA,
        "fem": _FEM_SCHEMA,
        "supportedTypesDocument": {"type": ["string", "null"], "maxLength": 256},
        "geometryQueries": _GEOMETRY_QUERIES_SCHEMA,
        "paths": _PATHS_SCHEMA,
        "scriptingEnabled": {"type": "boolean"},
        "recoveryEnabled": {"type": "boolean"},
    },
    "required": ["scriptingEnabled", "recoveryEnabled"],
    "additionalProperties": False,
}

_GUI_HEALTH_SCHEMA = {
    "type": "object",
    "properties": {
        "state": {"type": "string", "enum": ["healthy", "busy", "stuck"]},
        "operation": {"type": "string", "maxLength": 256},
        "runningForSeconds": {"type": "number", "minimum": 0},
        "timeoutSeconds": {"type": "number", "minimum": 0},
        "queuedJobs": {"type": "integer", "minimum": 0},
        "draining": {"type": "boolean"},
    },
    "required": [
        "state",
        "operation",
        "runningForSeconds",
        "timeoutSeconds",
        "queuedJobs",
        "draining",
    ],
    "additionalProperties": False,
}


def _compact_capabilities(snapshot: Mapping[str, Any]) -> dict:
    """Summary projection of one capability snapshot.

    The four summary blocks plus the supported-types count (``None`` when
    no list was probed, with the reason in ``supportedTypesUnavailable``)
    and the document the types came from. Never mutates ``snapshot``: the
    cache is a shared object.
    """

    compact = {key: snapshot[key] for key in _COMPACT_CAPABILITY_KEYS if key in snapshot}
    supported = snapshot.get("supportedTypes")
    compact["supportedTypesCount"] = len(supported) if isinstance(supported, list) else None
    compact["supportedTypesDocument"] = (
        snapshot.get("supportedTypesDocument") if isinstance(supported, list) else None
    )
    if isinstance(supported, Mapping) and "unavailable" in supported:
        # A snapshot captured with no document open cannot carry the type
        # list; compact must say why instead of reporting bare nulls.
        compact["supportedTypesUnavailable"] = str(supported["unavailable"])
    elif not isinstance(supported, list):
        compact["supportedTypesUnavailable"] = "capability snapshot not captured"
    return compact


def _discover_definition() -> dict:
    """Build the ``discover_capabilities`` tool definition with its wire schemas."""
    return {
        "name": "discover_capabilities",
        "description": (
            "Private snapshot of FreeCAD/OCC versions, workbenches, complete "
            "supportedTypes, exporter and FEM availability, and FreeCAD paths, "
            "plus GUI dispatch health reported separately without waiting for "
            "a GUI dispatch. The default compact detail returns the summary "
            "blocks plus supportedTypesCount and supportedTypesDocument; "
            "when the snapshot was captured with no document open, both are "
            "null and supportedTypesUnavailable carries the reason until a "
            "call with refresh true recaptures them. detail 'full' returns "
            "the complete snapshot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Recapture the static snapshot on the GUI thread before "
                        "answering (default false: the cached snapshot is used)."
                    ),
                },
                "detail": {
                    "type": "string",
                    "enum": ["compact", "full"],
                    "default": "compact",
                    "description": (
                        "compact (default) returns the summary blocks plus "
                        "supportedTypesCount/supportedTypesDocument; full returns "
                        "the complete snapshot including workbenches, "
                        "supportedTypes and paths."
                    ),
                },
            },
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "sessionId": {"type": "string"},
                "sessionLabel": {"type": "string"},
                "capabilities": {
                    "anyOf": [_COMPACT_CAPABILITIES_SCHEMA, _FULL_CAPABILITIES_SCHEMA],
                },
                "gui": {"anyOf": [_GUI_HEALTH_SCHEMA, _UNAVAILABLE_SCHEMA]},
            },
            "required": ["capabilities", "gui"],
            "additionalProperties": False,
        },
    }


def _inspect_documents_definition() -> dict:
    """Build the ``inspect_documents`` tool definition with its wire schemas."""
    return {
        "name": "inspect_documents",
        "description": (
            "Find a document already open in FreeCAD before calling open_document. "
            "Match the requested file path or use activeDocument when working on the "
            "current document. Reuse the returned internal name across turns while "
            "the document is open. Use reload_document only to refresh from disk. "
            "When project folders are approved, projectFolders lists the trees visible to this "
            "request. If a working folder is selected, projectRoot is the base for relative paths. "
            "A sessionId and sessionLabel identify the authenticated agent session, whose "
            "inventory contains only its own documents. "
            "The inventory includes the Name and Label, file path, object count, live "
            "change generation, conservative dirty verdict, whether it is the "
            "active document, whether a transaction is pending, and the object "
            "FreeCAD reports as that document's active object (the last object "
            "it activated, not an edit session). Read-only: nothing is "
            "recomputed or mutated, and activeDocument is null when no listed "
            "document is active."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "documents": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": dict(_DOCUMENT_ROW_PROPERTIES),
                        "required": list(_DOCUMENT_ROW_REQUIRED),
                        "additionalProperties": False,
                    },
                },
                "activeDocument": {"type": ["string", "null"]},
                "projectRoot": {"type": "string"},
                "projectFolders": {"type": "array", "items": {"type": "string"}},
                "sessionId": {"type": "string"},
                "sessionLabel": {"type": "string"},
            },
            "required": ["documents", "activeDocument"],
            "additionalProperties": False,
        },
    }


def _request_agent_session_definition() -> dict:
    """Describe enrollment using the profile credential in separate session mode."""
    return {
        "name": _SESSION_REQUEST_TOOL,
        "description": (
            "Ask the user in FreeCAD to create a temporary agent session. Optionally include "
            "an absolute project folder path to request a folder grant in the same prompt. "
            "Use the issued bearer token from the result metadata for a new connection."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "minLength": 1, "maxLength": 80},
                "reason": {"type": "string", "minLength": 1, "maxLength": 400},
                "path": {"type": "string", "minLength": 1, "maxLength": 4096},
            },
            "required": ["label", "reason"],
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "sessionId": {"type": "string"},
                "sessionLabel": {"type": "string"},
                "persistent": {"type": "boolean", "enum": [False]},
                "projectRoot": {"type": "string"},
                "projectFolders": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["sessionId", "sessionLabel", "persistent"],
            "additionalProperties": False,
        },
    }


def _request_project_folder_definition() -> dict:
    """Describe the local approval request and its session grant receipt."""
    return {
        "name": "request_project_folder",
        "description": (
            "Use when the user asks for folder-level approval, such as asking to stop "
            "confirming individual document operations in a project. Ask FreeCAD to "
            "show the nominated directory and reason to the user. A local approval "
            "adds that folder and its subfolders to the current server session. Reuse "
            "an existing grant when the folder is already covered. The receipt includes "
            "projectRoot when a working folder is selected."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                "reason": {"type": "string", "minLength": 1, "maxLength": 400},
            },
            "required": ["path", "reason"],
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "folder": {"type": "string"},
                "alreadyApproved": {"type": "boolean"},
                "projectRoot": {"type": "string"},
                "projectFolders": {"type": "array", "items": {"type": "string"}},
                "sessionId": {"type": "string"},
                "sessionLabel": {"type": "string"},
            },
            "required": ["folder", "alreadyApproved", "projectFolders"],
            "additionalProperties": False,
        },
    }


def _with_caching(response: dict, hints: Mapping[str, Any]) -> dict:
    """Stamp the released ``CacheableResult`` fields on one result.

    ``ttlMs`` and ``cacheScope`` are TOP-LEVEL result fields per the
    released schema — never an invented ``_meta`` caching key.
    """

    result = response.get("result")
    if isinstance(result, dict):
        result["ttlMs"] = hints["ttlMs"]
        result["cacheScope"] = hints["cacheScope"]
    return response


# ---------------------------------------------------------------------------
# Module lifecycle (the later commands.py/InitGui cutover calls these).
# ---------------------------------------------------------------------------

_server_lock = threading.RLock()
_server: Server | None = None


def get_server() -> Server | None:
    """The live server, if one exists (running or draining)."""

    with _server_lock:
        return _server


def start_server() -> dict:
    """Start the embedded MCP server. GUI thread only.

    The FreeCAD version guard runs before any binding or observer
    registration; invalid settings fail closed. A duplicate start of an
    already-running server returns its existing state. A start refused
    while a previous server's GUI work is still active raises an actionable
    error; a bind failure unwinds observers/waker and never reports running.
    """

    global _server
    with _server_lock:
        current = _server
        if current is not None:
            # Finish a due Stop cleanup on this GUI thread; no-op otherwise.
            current._finalize_stop_cleanup()
            with current._state_lock:
                state = current._state
            if state == "running":
                return current.status()
            if state == "starting":
                raise RuntimeError("MCP server is starting; retry in a moment")
            # draining/stopped: refuse while late GUI work or cleanup is active.
            if (
                state == "draining"
                or current.has_pending_operations()
                or gui_dispatch.pending_count() > 0
            ):
                raise RuntimeError(
                    "previous MCP server still has running GUI operations; "
                    "restart is refused until they finish"
                )
        _check_freecad_version()
        settings = load_settings()  # SettingsError propagates: fail closed
        server = Server(settings=settings)
        server.bind()
        _server = server
        return server.status()


def stop_server() -> dict:
    """Stop the server. GUI thread preferred (observer/waker cleanup).
    Nonblocking; safe to call when not running."""

    global _server
    with _server_lock:
        server = _server
    if server is None:
        return {"running": False, "state": "stopped"}
    result = server.stop()
    with _server_lock:
        # Retain the drained-but-still-finishing server so its late
        # finalizers and GUI cleanup can complete; forget it only once it
        # has confirmed stopped.
        with server._state_lock:
            stopped = server._state == "stopped"
        if _server is server and stopped:
            _server = None
    return result


def server_status() -> dict:
    """Report the module-level server's status or the stopped default when absent."""
    with _server_lock:
        server = _server
    if server is None:
        return {
            "running": False,
            "state": "stopped",
            "port": None,
            "endpoint": None,
            "pendingOperations": 0,
            "gui": _gui_health_snapshot(),
            "connection": {},
        }
    return server.status()


def apply_settings(settings: Mapping[str, Any]) -> dict:
    """Apply saved settings to the running server without a restart.

    A stopped or absent server reports nothing pending: the next start
    reloads the saved file anyway. Returns the changed keys per tier as
    ``{"applied": [...], "restartRequired": [...]}``.
    """

    with _server_lock:
        server = _server
    if server is None or server.status().get("state") != "running":
        return {"applied": [], "restartRequired": []}
    return server.apply_settings(settings)
