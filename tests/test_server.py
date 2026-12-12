"""Isolated tests for the v2 server orchestration (mcp_server/server).

Runs the real server module against stubbed FreeCAD/PySide and stubbed tool
modules (contract-shaped), defending: the exact 24-tool registry and plan
order, GUI-independent discovery/list, wire result envelopes, task creation
and lifecycle, the Tasks capability gate, consent preflight ordering and
single-use nonces and local approval, the shared 32-operation cap, blocking deadline
semantics, document observer generations with resources/updated events, and
startup failure cleanup / duplicate / refused-restart semantics.

No sockets: requests are driven through ``protocol.validate_request`` +
``Server.dispatch`` exactly as the HTTP layer does.
"""

import base64
import errno
import json
import os
import queue
import struct
import sys
import threading
import time
import types
import zlib
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Runtime stubs (installed before mcp_server.server is imported).
# ---------------------------------------------------------------------------

ADDON_DIR = Path(__file__).resolve().parents[1] / "addon" / "FreeCADMCP"
if str(ADDON_DIR) not in sys.path:
    sys.path.insert(0, str(ADDON_DIR))

FC_STATE = {
    "version": ["1", "1", "3", "dev"],
    "documents": {},  # name -> FakeDoc
    "active_document": None,  # FreeCAD.ActiveDocument (PEP 562 probe)
    "observers": [],
}

#: GUI document doubles (``FreeCADGui.getDocument``); only the active-edit
#: probe of inspect_documents is consumed from them.
FC_GUI_STATE: dict = {"documents": {}}


class FakeConsole:
    messages: list[str] = []

    @staticmethod
    def PrintMessage(message: str) -> None:
        FakeConsole.messages.append(str(message))

    @staticmethod
    def PrintWarning(message: str) -> None:
        FakeConsole.messages.append(str(message))

    @staticmethod
    def PrintError(message: str) -> None:
        FakeConsole.messages.append(str(message))


class FakeDoc:
    # probes["doc.lifecycle"] / probes["shape.null_attributes"]: the
    # contract doubles keep Name/Label/FileName/Objects only; shape
    # behavior lives in the tool-level suites.
    def __init__(self, name: str, label: str | None = None) -> None:
        self.Name = name
        self.Label = label or name
        self.FileName = ""
        self.Objects: list = []


class FakeGuiDocument:
    """GUI document double: ``ActiveObject`` is the only consumed member."""

    def __init__(self, active_object=None) -> None:
        self.ActiveObject = active_object


def _install_freeCAD_stubs() -> None:
    freecad = types.ModuleType("FreeCAD")
    freecad.Console = FakeConsole

    def _version() -> list:
        return list(FC_STATE["version"])

    freecad.Version = _version
    freecad.listDocuments = lambda: dict(FC_STATE["documents"])
    freecad.addDocumentObserver = lambda obs: FC_STATE["observers"].append(obs)
    freecad.removeDocumentObserver = lambda obs: (
        FC_STATE["observers"].remove(obs) if obs in FC_STATE["observers"] else None
    )
    freecad.ConfigGet = lambda _key: ""

    def _module_getattr(name: str):
        # Real FreeCAD always exposes ActiveDocument; the harness answers it
        # from FC_STATE so one fixture can express "no active document".
        if name == "ActiveDocument":
            return FC_STATE["active_document"]
        raise AttributeError(name)

    freecad.__getattr__ = _module_getattr
    for getter in (
        "getHomePath",
        "getUserAppDataDir",
        "getUserMacroDir",
        "getTempPath",
        "getResourceDir",
    ):
        setattr(
            freecad,
            getter,
            lambda _getter=getter: f"/tmp/fc-stub/{_getter}",
        )

    freecad_gui = types.ModuleType("FreeCADGui")
    freecad_gui.listWorkbenches = lambda: {"Part": object(), "Mesh": object()}
    freecad_gui.updateGui = lambda: None
    freecad_gui.getDocument = lambda name: FC_GUI_STATE["documents"].get(name)

    timer_calls: list = []
    qt_core = types.SimpleNamespace(
        QObject=object,
        Signal=FakeQtSignal,
        Slot=lambda *_types: lambda fn: fn,
        Qt=types.SimpleNamespace(QueuedConnection=0, NoButton=0, WaitCursor=0),
        QEventLoop=types.SimpleNamespace(ExcludeUserInputEvents=1, ExcludeSocketNotifiers=2),
        QThread=types.SimpleNamespace(msleep=lambda _d: None),
        QTimer=types.SimpleNamespace(singleShot=lambda delay, cb: timer_calls.append((delay, cb))),
    )
    qt_widgets = types.SimpleNamespace(
        QApplication=types.SimpleNamespace(
            mouseButtons=lambda: 0,
            activePopupWidget=lambda: None,
            activeModalWidget=lambda: None,
            instance=lambda: None,  # real Qt returns None without an app
        )
    )
    pyside = types.ModuleType("PySide")
    pyside.QtCore = qt_core
    pyside.QtWidgets = qt_widgets

    sys.modules["FreeCAD"] = freecad
    sys.modules["FreeCADGui"] = freecad_gui
    sys.modules["PySide"] = pyside
    sys.modules["PySide.QtCore"] = qt_core
    sys.modules["PySide.QtWidgets"] = qt_widgets
    _install_freeCAD_stubs.timer_calls = timer_calls  # type: ignore[attr-defined]


#: Fake GUI event queue: cleanup callables posted through the waker's
#: cleanup signal wait here until a test delivers them explicitly on its
#: designated fake GUI thread (``run_gui_cleanups``).
GUI_CLEANUPS: list = []


class FakeQtSignal:
    """Signal double: argument-carrying emissions queue on the fake GUI loop.

    The zero-argument wake signal stays inert (tests install their own
    wakers); a typed signal emission is posted to ``GUI_CLEANUPS``.
    """

    def __init__(self, *_types) -> None:
        self.callback = None

    def connect(self, callback, *_args) -> None:
        self.callback = callback

    def emit(self, *args) -> None:
        if args:
            callback = self.callback
            GUI_CLEANUPS.append(lambda: callback(*args))


def run_gui_cleanups() -> int:
    """Deliver queued cleanup callbacks on the calling (fake GUI) thread."""
    delivered = 0
    while GUI_CLEANUPS:
        GUI_CLEANUPS.pop(0)()
        delivered += 1
    return delivered


_install_freeCAD_stubs()


# ---------------------------------------------------------------------------
# Stub tool modules (mcp_server.tools.*), contract-shaped.
# ---------------------------------------------------------------------------

STUB_CALLS: list[tuple[str, object, dict]] = []
PREFLIGHT_RESULTS: dict[str, dict | None] = {}
STUB_HANDLERS: dict[str, object] = {}

_DOCUMENT_TOOLS = (
    "new_document",
    "open_document",
    "save_document",
    "close_document",
    "reload_document",
)
_OBJECT_TOOLS = (
    "inspect_objects",
    "create_object",
    "create_objects",
    "edit_object",
    "edit_objects",
    "delete_object",
)
_GEOMETRY_TOOLS = ("validate_geometry", "measure", "inspect_topology")
_OTHER_TOOLS = {
    "parameters": ("edit_parameters",),
    "sketch": ("inspect_sketch", "edit_sketch"),
    "features": ("create_feature", "edit_feature"),
    "export": ("export",),
    "view": ("capture_view", "inspect_user_context"),
    "fem": ("run_fem",),
    "script": ("run_script",),
}
CONSENT_TOOLS = _DOCUMENT_TOOLS + _GEOMETRY_TOOLS  # documents + export preflights


def _stub_schema() -> dict:
    return {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }


def _stub_definition(name: str) -> dict:
    return {
        "name": name,
        "description": f"stub {name}",
        "inputSchema": _stub_schema(),
        "outputSchema": {"type": "object"},
    }


def _make_handler(name: str):
    def handler(ctx, arguments):
        STUB_CALLS.append((name, ctx, dict(arguments)))
        override = STUB_HANDLERS.get(name)
        if override is not None:
            return override(ctx, arguments)
        return {"tool": name, "arguments": dict(arguments)}

    return handler


def _documents_preflight(ctx, name, arguments):
    return PREFLIGHT_RESULTS.get(name)


def _stub_is_dirty(ctx, doc) -> bool:
    """Contract double of the documents tool's conservative dirty rule.

    Mirrors the real helper: the GUI document's ``Modified`` wins when it
    answers, anything that is not a bool reads dirty, and an unsaved
    nonempty document is dirty even when ``Modified`` reports clean.
    """

    modified = None
    try:
        gui_doc = ctx.Gui.getDocument(doc.Name)
    except Exception:
        gui_doc = None
    if gui_doc is not None:
        modified = getattr(gui_doc, "Modified", None)
    if modified is None:
        modified = getattr(doc, "Modified", None)
    if not isinstance(modified, bool) or modified:
        return True
    return not getattr(doc, "FileName", "") and bool(getattr(doc, "Objects", None))


def _export_preflight(ctx, name, arguments):
    return PREFLIGHT_RESULTS.get(name)


def _import_preflight(ctx, name, arguments):
    return PREFLIGHT_RESULTS.get(name)


def _install_tool_modules() -> None:
    package = types.ModuleType("mcp_server.tools")
    package.__path__ = []  # namespace-style marker; submodules are injected
    sys.modules["mcp_server.tools"] = package

    def _module(modname, tools, preflight):
        mod = types.ModuleType(f"mcp_server.tools.{modname}")
        mod.TOOL_DEFINITIONS = [_stub_definition(t) for t in tools]
        mod.HANDLERS = {t: _make_handler(t) for t in tools}
        if preflight is not None:
            mod.preflight = preflight
        sys.modules[f"mcp_server.tools.{modname}"] = mod
        setattr(package, modname, mod)

    _module("documents", _DOCUMENT_TOOLS, _documents_preflight)
    # server.py lazily consumes the documents tool's dirty rule.
    sys.modules["mcp_server.tools.documents"]._is_dirty = _stub_is_dirty
    _module("objects", _OBJECT_TOOLS, None)
    _module("geometry", _GEOMETRY_TOOLS, None)
    _module("parameters", _OTHER_TOOLS["parameters"], None)
    _module("sketch", _OTHER_TOOLS["sketch"], None)
    _module("features", _OTHER_TOOLS["features"], None)
    _module("import_model", ("import_model",), _import_preflight)
    _module("export", _OTHER_TOOLS["export"], _export_preflight)
    _module("view", _OTHER_TOOLS["view"], None)
    _module("fem", _OTHER_TOOLS["fem"], None)
    sys.modules["mcp_server.tools.fem"].availability = lambda: {
        "available": False,
        "has_frd_to_vtk": False,
        "vtk_support": False,
        "calculix_binary": None,
        "reason": "stub",
    }

    # server.py's capability probes consume the FEM module's shared
    # bounded-reason renderer lazily; the stub mirrors its wire contract
    # (512-char bound, head cut, explicit truncation suffix).
    def _stub_bounded_reason(text, *, limit=512):
        if len(text) <= limit:
            return text
        return text[: limit - len("...[truncated]")] + "...[truncated]"

    def _stub_bounded_exception_reason(exc, prefix="", *, limit=512):
        return _stub_bounded_reason(f"{prefix}{type(exc).__name__}: {exc}", limit=limit)

    sys.modules["mcp_server.tools.fem"].bounded_reason = _stub_bounded_reason
    sys.modules["mcp_server.tools.fem"].bounded_exception_reason = _stub_bounded_exception_reason
    _module("script", _OTHER_TOOLS["script"], None)
    sys.modules["mcp_server.tools.script"].preflight = None


_install_tool_modules()

import mcp_server.server as server_module
import mcp_server.subscriptions as subs_module
import mcp_server.tasks as tasks_module
from mcp_server import (
    gui_dispatch,
    protocol,
)

_confirm_operation = server_module.gui_approval.confirm_operation


def _drop_stub_tool_modules() -> None:
    """Remove the stub tool package from ``sys.modules`` after server import.

    ``server_module`` captured the stub definitions, handlers and the
    documents dirty rule at import time and keeps direct references to them,
    so the stub modules are not needed in ``sys.modules`` afterwards. Leaving
    them there shadowed the real ``mcp_server.tools.*`` for every test file
    imported later in the same process, which made the suite pass or fail
    depending on the file order. Removing them here lets any later import
    load the real tool modules again, whatever the order.
    """

    for _name in [
        _key
        for _key in list(sys.modules)
        if _key == "mcp_server.tools" or _key.startswith("mcp_server.tools.")
    ]:
        del sys.modules[_name]


_drop_stub_tool_modules()

# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------

PRINCIPAL = "sha256:testprincipal"
CONN = "conn-1"
TASKS_CAPS = {"extensions": {tasks_module.TASKS_EXTENSION_ID: {}}}
META_PROTOCOL_VERSION = protocol.META_PROTOCOL_VERSION
META_CLIENT_INFO = protocol.META_CLIENT_INFO
META_CLIENT_CAPABILITIES = protocol.META_CLIENT_CAPABILITIES
META_SERVER_INFO = protocol.META_SERVER_INFO
META_SUBSCRIPTION_ID = protocol.META_SUBSCRIPTION_ID


class ThreadedWaker:
    """Drain the GUI job queue from background threads (real-Qt-like)."""

    def __init__(self) -> None:
        self.threads: list[threading.Thread] = []
        # Cleanup posts go to the fake GUI queue, like the real waker.
        self._cleanup_sig = FakeQtSignal(object)
        self._cleanup_sig.connect(gui_dispatch._run_cleanup)

    def wake(self) -> None:
        thread = threading.Thread(
            target=lambda: gui_dispatch.process_gui_tasks(reschedule=False),
            daemon=True,
        )
        self.threads.append(thread)
        thread.start()

    def join(self, timeout: float = 5.0) -> None:
        for thread in list(self.threads):
            thread.join(timeout=timeout)


def make_server(clock=None) -> "server_module.Server":
    # A None clock must never reach Server: deadlines are monotonic-clock
    # based, so the fixture default is time.monotonic.
    return server_module.Server(
        settings={
            "port": 9876,
            "local_token": "test-loopback-token",
            "token": "test-token",
            "auto_start": False,
            "remote_enabled": False,
            "allowed_ips": "127.0.0.1",
            "allowed_roots": ["/tmp/fc-test"],
            "allow_scripts": True,
            "recovery_enabled": False,
            "recovery_directory": "",
        },
        signer=protocol.ConsentSigner(ttl_s=60.0),
        task_store=tasks_module.TaskStore(),
        registry=subs_module.SubscriptionRegistry(support_tools_list_changed=True),
        clock=time.monotonic if clock is None else clock,
    )


def validated_view(method, params=None, *, rpc_id=1, capabilities=None):
    params = dict(params or {})
    params["_meta"] = {
        META_PROTOCOL_VERSION: "2026-07-28",
        META_CLIENT_INFO: {"name": "t", "version": "1"},
        META_CLIENT_CAPABILITIES: {} if capabilities is None else capabilities,
    }
    message = {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params}
    headers = {"mcp-protocol-version": "2026-07-28", "mcp-method": method}
    name_sources = {
        "tools/call": "name",
        "resources/read": "uri",
        "tasks/get": "taskId",
        "tasks/update": "taskId",
        "tasks/cancel": "taskId",
    }
    source = name_sources.get(method)
    if source is not None and source in params:
        headers["mcp-name"] = str(params[source])
    return protocol.validate_request(message, headers)


def dispatch(server, method, params=None, *, rpc_id=1, capabilities=None):
    view = validated_view(method, params, rpc_id=rpc_id, capabilities=capabilities)
    return server.dispatch(view, PRINCIPAL, CONN)


_POLL_COND = threading.Condition()


def wait_until(predicate, timeout: float = 3.0, interval: float = 0.005) -> bool:
    """Poll predicate on a condition variable until the deadline passes.

    Bounded condition wait for cross-thread completion that has no event
    surface (task publication, dispatch drain). Not a blind sleep: a notify
    can wake it early.
    """
    deadline = time.monotonic() + timeout
    with _POLL_COND:
        while not predicate():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _POLL_COND.wait(min(interval, remaining))
    return True


def _drain_gui_queue() -> int:
    """Drop stale dispatcher queue items so the next GUI tick runs jobs.

    ``gui_dispatch.shutdown()`` (teardown, and module-level stop paths)
    enqueues a stop sentinel; a sentinel left behind would make the next
    test's first drain tick swallow it and return, leaving real jobs
    queued until a 30s preflight timeout — the artifact://255 failure.
    """

    drained = 0
    while True:
        try:
            gui_dispatch._gui_request_queue.get_nowait()
        except queue.Empty:
            return drained
        drained += 1


def install_waker() -> ThreadedWaker:
    waker = ThreadedWaker()
    gui_dispatch._waker = waker
    return waker


def drain_stream(stream, expected: int, timeout: float = 3.0) -> list:
    events = []
    for _ in range(expected):
        events.append(stream.events.get(timeout=timeout))
    return events


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.setattr(server_module.gui_approval, "confirm_operation", lambda *_a, **_kw: True)
    STUB_CALLS.clear()
    PREFLIGHT_RESULTS.clear()
    STUB_HANDLERS.clear()
    FC_STATE["documents"] = {}
    FC_STATE["active_document"] = None
    FC_GUI_STATE["documents"] = {}
    FC_STATE["observers"] = []
    FakeConsole.messages.clear()
    GUI_CLEANUPS.clear()
    server_module._server = None
    previous_waker = gui_dispatch._waker
    gui_dispatch._waker = None
    gui_dispatch._draining = False
    gui_dispatch._dispatch_health._active_task_id = 0
    gui_dispatch._dispatch_health._timed_out = False
    gui_dispatch._dispatch_health._timeout_seconds = 0.0
    gui_dispatch._inflight.clear()
    gui_dispatch._queued_jobs = 0
    gui_dispatch._last_defer = None
    gui_dispatch._mouse_defer_since = None
    _drain_gui_queue()
    yield
    gui_dispatch.shutdown()
    _drain_gui_queue()  # drop the sentinel shutdown just queued
    gui_dispatch._queued_jobs = 0
    gui_dispatch.cleanup_waker()
    gui_dispatch._waker = previous_waker
    server_module._server = None


def _reset_dispatcher_for_tests() -> ThreadedWaker:
    gui_dispatch.initialize()
    return install_waker()


# ---------------------------------------------------------------------------
# Registry and discovery.
# ---------------------------------------------------------------------------


def test_tools_list_returns_registered_tools():
    server = make_server()
    response = dispatch(server, "tools/list")
    result = response["result"]
    assert all(
        {"name", "description", "inputSchema", "outputSchema"} <= set(tool)
        for tool in result["tools"]
    )
    assert result["resultType"] == "complete"
    assert result["_meta"][META_SERVER_INFO] == protocol.SERVER_INFO
    # The exposed surface follows the active settings, so it is never
    # publicly cacheable.
    assert result["ttlMs"] == 0
    assert result["cacheScope"] == "private"


def test_reveal_never_raises_when_the_gui_is_unavailable():
    server = make_server()
    op = server_module._Operation(
        op_id="op",
        name="edit_object",
        kind="blocking",
        task_id=None,
        principal=None,
        deadline_mono=0.0,
        deadline_s=60.0,
        project=server._project,
    )
    ctx = server_module._OpContext(server, operation=op, approved_target=None)

    # No such document: the reveal is a no-op rather than a mutation failure.
    ctx.reveal_objects(types.SimpleNamespace(Name="Missing"), [object()])


def test_apply_settings_toggles_run_script_without_restart():
    """A saved allow_scripts change reaches the wire immediately."""
    server = make_server()
    _reset_dispatcher_for_tests()
    server.settings["allow_scripts"] = False
    saved = dict(server.settings)

    outcome = server.apply_settings({**saved, "allow_scripts": True})
    assert outcome == {"applied": ["allow_scripts"], "restartRequired": []}
    names = [tool["name"] for tool in dispatch(server, "tools/list")["result"]["tools"]]
    assert "run_script" in names
    response = dispatch(server, "tools/call", {"name": "run_script", "arguments": {}})
    [event] = drain_stream(response, 1)
    assert event["result"]["resultType"] == "complete"

    outcome = server.apply_settings({**server.settings, "allow_scripts": False})
    assert outcome == {"applied": ["allow_scripts"], "restartRequired": []}
    names = [tool["name"] for tool in dispatch(server, "tools/list")["result"]["tools"]]
    assert "run_script" not in names
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(server, "tools/call", {"name": "run_script", "arguments": {}})
    assert exc.value.code == protocol.METHOD_NOT_FOUND


def test_apply_settings_publishes_tools_list_changed_once():
    """Subscribers that requested the filter learn about the new surface."""
    server = make_server()
    server.settings["allow_scripts"] = False
    subscription = server._registry.register(
        CONN, "sub-tools", {"toolsListChanged": True}, principal=PRINCIPAL
    )
    subscription.receive(timeout=0)  # drain the acknowledgement

    server.apply_settings({**server.settings, "allow_scripts": True})
    event = subscription.receive(timeout=0)
    assert event["method"] == "notifications/tools/list_changed"
    assert event["params"]["_meta"][subs_module.SUBSCRIPTION_ID_META_KEY] == "sub-tools"

    # An apply that keeps the enabled set unchanged publishes nothing.
    server.apply_settings({**server.settings, "allowed_roots": ["/tmp/other"]})
    assert subscription.receive(timeout=0) is None


def test_apply_settings_keeps_bind_time_transport_values():
    """Restart-tier changes stay out of the active settings until a restart."""
    server = make_server()
    saved = {
        **server.settings,
        "port": 9999,
        "remote_enabled": True,
        "local_token": "changed-loopback-token",
    }

    outcome = server.apply_settings(saved)
    assert outcome["applied"] == []
    assert outcome["restartRequired"] == ["local_token", "port", "remote_enabled"]
    assert server.settings["port"] == 9876
    assert server.settings["remote_enabled"] is False
    assert server.connection_token() == "test-loopback-token"
    assert server.status()["connection"]["configured_port"] == 9876

    # A live-tier change in the same save still applies.
    outcome = server.apply_settings({**server.settings, "allowed_roots": ["/tmp/other"]})
    assert outcome == {"applied": ["allowed_roots"], "restartRequired": []}
    assert server.settings["allowed_roots"] == ["/tmp/other"]


def test_discovery_is_gui_independent_and_complete():
    # A GUI dispatch would hang or poison this: make any dispatch attempt fail loudly.
    def _forbid(*_args, **_kwargs):
        raise AssertionError("discovery must not dispatch to the GUI")

    original = gui_dispatch.dispatch_to_gui
    gui_dispatch.dispatch_to_gui = _forbid
    try:
        server = make_server()
        server._static_capabilities = {"freecad": {"version": [1, 1, 3]}}
        response = dispatch(server, "server/discover")
    finally:
        gui_dispatch.dispatch_to_gui = original
    result = response["result"]
    assert result["supportedVersions"] == ["2026-07-28"]
    # Default discover returns the latest successful immutable cache.
    # Contract: DiscoverResult.capabilities is the standard MCP ServerCapabilities
    # object. Spec-following clients (@ai-sdk/mcp) read ``capabilities.tools`` and
    # refuse to list tools without it. Plausible defect: FreeCAD snapshot keys
    # copied into ``capabilities`` again (the reported regression). The legacy
    # ``initialize`` test covers only the other era, so nothing else guards this.
    assert "tools" in result["capabilities"]
    assert "resources" in result["capabilities"]
    assert "io.modelcontextprotocol/tasks" in result["capabilities"]["extensions"]
    assert "freecad" not in result["capabilities"]
    assert "scriptingEnabled" not in result["capabilities"]
    assert result["freecadSnapshot"] == {
        "freecad": {"version": [1, 1, 3]},
        "scriptingEnabled": True,
        "recoveryEnabled": False,
    }
    assert result["supportedTypesDocument"] is None
    assert result["refreshError"] is None
    assert "gui" not in result
    assert result["ttlMs"] == 0
    assert result["cacheScope"] == "private"


def test_discover_capabilities_tool_never_touches_the_gui():
    def _forbid(*_args, **_kwargs):
        raise AssertionError("discover_capabilities must not dispatch to the GUI")

    original = gui_dispatch.dispatch_to_gui
    gui_dispatch.dispatch_to_gui = _forbid
    try:
        server = make_server()
        server._static_capabilities = _capability_snapshot_fixture()
        response = dispatch(
            server,
            "tools/call",
            {"name": "discover_capabilities", "arguments": {}},
        )
    finally:
        gui_dispatch.dispatch_to_gui = original
    result = response["result"]
    assert result["resultType"] == "complete"
    assert set(result["structuredContent"]) == {"capabilities", "gui"}
    # Compact by default: the summary blocks plus the supported-types
    # summary; workbenches/paths/supportedTypes need detail "full".
    assert result["structuredContent"]["capabilities"] == {
        "freecad": {"version": [1, 1, 3], "full": ["1", "1", "3", "dev"]},
        "occ": {"version": "7.8.0"},
        "exporters": {
            "mesh": True,
            "meshPart": True,
            "part": True,
            "step": True,
            "fem": True,
        },
        "fem": {
            "module": True,
            "objectsFem": True,
            "femsolver": True,
            "readiness": {
                "available": True,
                "has_frd_to_vtk": True,
                "vtk_support": True,
                "calculix_binary": "/usr/bin/ccx",
                "reason": None,
            },
        },
        "geometryQueries": {
            "syntax": "cadquery-string-v1",
            "roles": ["face", "edge"],
            "maxSteps": 8,
            "maxSelectorLength": 256,
            "maxCandidates": 256,
        },
        "supportedTypesCount": 2,
        "supportedTypesDocument": "Alpha",
        "scriptingEnabled": True,
        "recoveryEnabled": False,
    }
    assert set(result["structuredContent"]["gui"]) == {
        "state",
        "operation",
        "runningForSeconds",
        "timeoutSeconds",
        "queuedJobs",
        "draining",
    }
    assert STUB_CALLS == []
    # Machine-specific capability data: cached, private, GUI independent.
    assert result["ttlMs"] == 0
    assert result["cacheScope"] == "private"


def test_unknown_tool_and_unknown_method_are_protocol_errors():
    server = make_server()
    with pytest.raises(protocol.ProtocolError) as tool_exc:
        dispatch(server, "tools/call", {"name": "nope", "arguments": {}})
    assert tool_exc.value.code == protocol.METHOD_NOT_FOUND
    with pytest.raises(protocol.ProtocolError) as method_exc:
        dispatch(server, "other/method", {})
    assert method_exc.value.code == protocol.METHOD_NOT_FOUND


def test_tool_arguments_are_schema_validated():
    server = make_server()
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(
            server,
            "tools/call",
            {"name": "inspect_objects", "arguments": {"unexpected": 1}},
        )
    assert exc.value.code == protocol.INVALID_PARAMS


def _raw_view(method, params, *, capabilities=None, rpc_id=1):
    """Dispatch dictionary shaped like the legacy adapter's normalization.

    Built directly so a malformed member can reach dispatch without passing
    the routing-header mirroring that would refuse it first.
    """

    return {
        "id": rpc_id,
        "is_notification": False,
        "method": method,
        "params": params,
        "_meta": {
            META_PROTOCOL_VERSION: "2026-07-28",
            META_CLIENT_INFO: {"name": "t", "version": "1"},
            META_CLIENT_CAPABILITIES: {} if capabilities is None else capabilities,
        },
        "protocol_version": "2026-07-28",
        "client_info": {"name": "t", "version": "1"},
        "client_capabilities": {} if capabilities is None else capabilities,
    }


@pytest.mark.parametrize("name", [[], {}, 5])
def test_unhashable_tool_name_is_invalid_params_not_an_internal_error(name):
    server = make_server()
    with pytest.raises(protocol.ProtocolError) as exc:
        server.dispatch(_raw_view("tools/call", {"name": name, "arguments": {}}), PRINCIPAL, CONN)
    assert exc.value.code == protocol.INVALID_PARAMS


@pytest.mark.parametrize("task_id", [[], {}, 5])
def test_unhashable_task_id_is_invalid_params_not_an_internal_error(task_id):
    server = make_server()
    for method in ("tasks/get", "tasks/update", "tasks/cancel"):
        with pytest.raises(protocol.ProtocolError) as exc:
            server.dispatch(
                _raw_view(method, {"taskId": task_id}, capabilities=TASKS_CAPS),
                PRINCIPAL,
                CONN,
            )
        assert exc.value.code == protocol.INVALID_PARAMS


@pytest.mark.parametrize("task_id", [[], {}, 5])
def test_unhashable_listen_task_id_is_invalid_params_not_an_internal_error(task_id):
    """The listen filter checks task existence before registry validation, so
    it needs the same identifier guard as the tasks/* methods."""

    server = make_server()
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(
            server,
            "subscriptions/listen",
            {"notifications": {"taskIds": [task_id]}},
            capabilities=TASKS_CAPS,
        )
    assert exc.value.code == protocol.INVALID_PARAMS


@pytest.mark.parametrize("task_ids", [5, True, "t1"])
def test_non_list_listen_task_ids_is_invalid_params_not_an_internal_error(task_ids):
    """A truthy non-iterable taskIds must be refused, not iterated."""

    server = make_server()
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(
            server,
            "subscriptions/listen",
            {"notifications": {"taskIds": task_ids}},
            capabilities=TASKS_CAPS,
        )
    assert exc.value.code == protocol.INVALID_PARAMS


def test_tasks_extension_with_a_non_object_value_never_detaches():
    """A client that declares the extension with a scalar cannot poll or
    cancel a task, so it must receive a blocking result instead."""

    server = make_server()
    capabilities = {"extensions": {tasks_module.TASKS_EXTENSION_ID: None}}
    assert not server._client_declares_tasks({"client_capabilities": capabilities})
    assert not server._client_declares_tasks({"client_capabilities": {"extensions": {}}})
    assert server._client_declares_tasks({"client_capabilities": TASKS_CAPS})


# ---------------------------------------------------------------------------
# Blocking tools/call lifecycle.
# ---------------------------------------------------------------------------


def test_blocking_call_streams_complete_tool_result():
    server = make_server()
    waker = _reset_dispatcher_for_tests()
    response = dispatch(
        server,
        "tools/call",
        {"name": "new_document", "arguments": {}},
        rpc_id=11,
    )
    assert isinstance(response, server_module.StreamResponse)
    events = drain_stream(response, 2)
    assert events[1] is None  # terminal sentinel
    result = events[0]["result"]
    assert events[0] == {
        "jsonrpc": "2.0",
        "id": 11,
        "result": result,
    }
    assert result["resultType"] == "complete"
    assert result["structuredContent"] == {
        "tool": "new_document",
        "arguments": {},
    }
    assert result["_meta"][META_SERVER_INFO] == protocol.SERVER_INFO
    assert wait_until(lambda: not server.has_pending_operations())
    waker.join()


def test_blocking_tool_error_is_a_complete_is_error_result():
    server = make_server()
    _reset_dispatcher_for_tests()
    STUB_HANDLERS["new_document"] = lambda ctx, args: (_ for _ in ()).throw(
        protocol.ToolError(protocol.DOCUMENT_NOT_FOUND, "no such document")
    )
    response = dispatch(server, "tools/call", {"name": "new_document", "arguments": {}}, rpc_id=3)
    events = drain_stream(response, 2)
    result = events[0]["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "DOCUMENT_NOT_FOUND"


def test_blocked_running_deadline_reports_still_running_then_completes():
    server = make_server()
    _reset_dispatcher_for_tests()
    release = threading.Event()
    started = threading.Event()

    def blocked(ctx, arguments):
        started.set()
        release.wait(timeout=5.0)
        return {"tool": "inspect_objects"}

    STUB_HANDLERS["inspect_objects"] = blocked
    original_deadline = server_module.DEFAULT_DEADLINE_S
    server_module.DEFAULT_DEADLINE_S = 0.3
    try:
        response = dispatch(
            server,
            "tools/call",
            {"name": "inspect_objects", "arguments": {}},
            rpc_id=7,
        )
        # The job must be running before the deadline expires; otherwise
        # the queued-timeout path would win instead.
        assert started.wait(timeout=5.0)
        events = drain_stream(response, 2, timeout=5.0)
        result = events[0]["result"]
        assert result["structuredContent"]["error"]["code"] == "GUI_DISPATCH_STUCK"
        assert result["structuredContent"]["error"]["details"]["stillRunning"] is True
        # Truthful: the operation is still tracked until it actually ends.
        assert server.has_pending_operations()
        follow_up = dispatch(
            server,
            "tools/call",
            {"name": "inspect_objects", "arguments": {}},
            rpc_id=12,
        )
        follow_up_events = drain_stream(follow_up, 2, timeout=5.0)
        follow_up_error = follow_up_events[0]["result"]["structuredContent"]["error"]
        assert follow_up_error["code"] == "GUI_DISPATCH_STUCK"
        assert follow_up_error["details"]["reason"] == "dispatcher_stuck"
        assert follow_up_error["details"]["started"] is False
        release.set()
        assert wait_until(lambda: not server.has_pending_operations())
    finally:
        server_module.DEFAULT_DEADLINE_S = original_deadline


def _minimal_png(width: int = 4, height: int = 3) -> bytes:
    """Build a structurally valid grayscale PNG with stdlib only."""

    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + ctype
            + payload
            + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    scanlines = b"".join(b"\x00" + b"\xff" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(scanlines))
        + _chunk(b"IEND", b"")
    )


def _assert_decodable_png(raw: bytes, width: int, height: int) -> None:
    """Decode the PNG stream: signature, CRC-checked chunks, IHDR dims."""
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    offset = 8
    seen_ihdr = False
    terminated = False
    while offset + 12 <= len(raw):
        length, ctype = struct.unpack(">I4s", raw[offset : offset + 8])
        end = offset + 8 + length
        payload = raw[offset + 8 : end]
        assert len(payload) == length, "PNG chunk is truncated"
        (crc,) = struct.unpack(">I", raw[end : end + 4])
        assert crc == zlib.crc32(ctype + payload) & 0xFFFFFFFF
        if ctype == b"IHDR":
            assert struct.unpack(">IIBBBBB", payload)[:2] == (width, height)
            seen_ihdr = True
        if ctype == b"IEND":
            assert end + 4 == len(raw)
            terminated = True
            break
        offset = end + 4
    assert terminated, "PNG stream is truncated"
    assert seen_ihdr, "PNG stream has no IHDR"


def test_capture_image_content_carries_decodable_png_exactly_once():
    """The validated capture path publishes the PNG exactly once: the image
    content block holds the decodable bytes, and ``structuredContent`` keeps
    metadata only, with no ``data`` key anywhere else on the wire."""
    server = make_server()
    raw_schema = {
        "type": "object",
        "properties": {
            "mimeType": {"type": "string", "enum": ["image/png"]},
            "data": {"type": "string", "minLength": 1},
            "width": {"type": "integer", "minimum": 1},
            "height": {"type": "integer", "minimum": 1},
        },
        "required": ["mimeType", "data", "width", "height"],
        "additionalProperties": False,
    }
    server._raw_output_schemas["capture_view"] = raw_schema
    server._definitions["capture_view"]["outputSchema"] = {
        "type": "object",
        "properties": {
            "mimeType": {"type": "string", "enum": ["image/png"]},
            "width": {"type": "integer", "minimum": 1},
            "height": {"type": "integer", "minimum": 1},
        },
        "required": ["mimeType", "width", "height"],
        "additionalProperties": False,
    }
    png = _minimal_png(width=4, height=3)
    data = base64.b64encode(png).decode("ascii")

    result = server._validated_tool_result(
        "capture_view",
        {"mimeType": "image/png", "data": data, "width": 4, "height": 3},
    )

    assert result["content"] == [{"type": "image", "mimeType": "image/png", "data": data}]
    decoded = base64.b64decode(result["content"][0]["data"], validate=True)
    assert decoded == png
    _assert_decodable_png(decoded, width=4, height=3)
    assert result["structuredContent"] == {
        "mimeType": "image/png",
        "width": 4,
        "height": 3,
    }
    assert "data" not in result["structuredContent"]
    # One wire copy of the bytes: duplication in any other field fails here.
    assert json.dumps(result).count(data) == 1


def test_queued_deadline_cancels_before_execution():
    server = make_server()
    gui_dispatch._waker = None  # nothing drains the queue: job never starts
    original_deadline = server_module.DEFAULT_DEADLINE_S
    server_module.DEFAULT_DEADLINE_S = 0.05
    try:
        # A preflight-free tool: the queued call job is the FIRST dispatch,
        # so the 0.05s queued deadline (not a 30s preflight wait) is what
        # cancels it before FreeCAD is ever entered.
        response = dispatch(
            server,
            "tools/call",
            {"name": "inspect_objects", "arguments": {}},
            rpc_id=8,
        )
        events = drain_stream(response, 2, timeout=5.0)
        result = events[0]["result"]
        assert result["isError"] is True
        assert result["structuredContent"]["error"]["code"] == "GUI_DISPATCH_FAILED"
        message = result["structuredContent"]["error"]["message"]
        assert "timed out" in message
        assert "never started and will not execute" in message
        assert STUB_CALLS == []  # never entered FreeCAD
        assert not server.has_pending_operations()
    finally:
        server_module.DEFAULT_DEADLINE_S = original_deadline


def test_service_actions_queued_deadline_settles_completed_without_execution():
    """A detached queued deadline is terminal, honest, and never executes."""
    server = make_server()
    gui_dispatch._waker = None  # keep the detached job queued
    STUB_HANDLERS["run_script"] = lambda ctx, args: {"tool": "run_script"}
    task_id = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    assert wait_until(lambda: gui_dispatch.pending_count() == 1)

    op = next(iter(server._ops.values()))
    op.deadline_mono = server._clock() - 0.001
    server._service_actions()

    tasks_get = dispatch(
        server,
        "tasks/get",
        {"taskId": task_id},
        rpc_id=2,
        capabilities=TASKS_CAPS,
    )["result"]
    assert tasks_get["status"] == "completed"
    assert tasks_get["result"]["isError"] is True
    error = tasks_get["result"]["structuredContent"]["error"]
    assert error["code"] == "GUI_DISPATCH_FAILED"
    assert "timed out" in error["message"]
    assert "never started and will not execute" in error["message"]
    assert STUB_CALLS == []  # zero handler calls
    assert not server.has_pending_operations()

    # A later drain must not execute the cancelled job.
    gui_dispatch.process_gui_tasks(reschedule=False)
    assert STUB_CALLS == []


# ---------------------------------------------------------------------------
# Consent choreography.
# ---------------------------------------------------------------------------


CONSENT_TARGET = {
    "kind": "document",
    "document": "Smoke",
    "generation": 1,
    "requires_consent": True,
    "message": "Close unsaved document?",
}


ELICITATION_FORM_CAPS = {"elicitation": {"form": {}}}


def _call_close(
    server,
    *,
    rpc_id,
    request_state=None,
    input_responses=None,
    arguments=None,
    capabilities=None,
):
    params = {"name": "close_document", "arguments": arguments or {}}
    if request_state is not None:
        params["requestState"] = request_state
    if input_responses is not None:
        params["inputResponses"] = input_responses
    # Consent MRTR challenges and accepted retries require the per-request
    # form elicitation capability. An explicitly passed value — including
    # {} — is preserved verbatim so the absent-capability path stays
    # testable.
    if capabilities is None:
        capabilities = ELICITATION_FORM_CAPS
    return dispatch(server, "tools/call", params, rpc_id=rpc_id, capabilities=capabilities)


def test_consent_challenge_precedes_any_execution():
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    response = _call_close(server, rpc_id=1)
    result = response["result"]
    assert result["resultType"] == "input_required"
    assert result["requestState"]
    confirm = result["inputRequests"]["confirm"]
    assert confirm["method"] == "elicitation/create"
    assert confirm["params"]["requestedSchema"]["required"] == ["confirmed"]
    assert STUB_CALLS == []  # nothing executed before consent
    assert not server.has_pending_operations()


@pytest.fixture
def project_server(tmp_path):
    server = make_server()
    server.settings["allowed_roots"] = [str(tmp_path)]
    server._state = "running"
    project = tmp_path / "project"
    project.mkdir()
    server.approve_project_folder(server.project_folder(str(project)))
    return server, project


def test_project_paths_resolve_from_root_and_refuse_escapes(project_server):
    server, project = project_server
    outside = project.parent / "outside"
    outside.mkdir()
    (project / "link").symlink_to(outside, target_is_directory=True)

    assert server.canonical_path("parts/plate.FCStd") == str(project / "parts/plate.FCStd")
    for path in ("../outside/plate.FCStd", "link/plate.FCStd", str(outside / "plate.FCStd")):
        with pytest.raises(protocol.ToolError) as excinfo:
            server.canonical_path(path)
        assert excinfo.value.code == protocol.PATH_NOT_ALLOWED


def test_shared_working_folder_preserves_redirect_guidance(project_server):
    server, project = project_server
    project = project.resolve()
    server.settings.update(allowed_roots=[str(project)], allowed_roots_resolved=True)
    context = server_module._ProjectContext(server, server._project)
    relocated = project.rename(project.with_name("relocated"))
    try:
        project.symlink_to(relocated, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")

    with pytest.raises(protocol.ToolError, match="under Allowed roots in FreeCAD") as exc:
        context.require_working_folder()
    assert exc.value.code == protocol.PATH_NOT_ALLOWED
    assert exc.value.details == {
        "reason": "allowed_root_redirected",
        "nextAction": "update_allowed_roots",
        "path": str(relocated),
    }


def test_project_inventory_excludes_other_live_documents(project_server):
    server, project = project_server
    inside = FakeDoc("Inside")
    inside.FileName = str(project / "plate.FCStd")
    outside = FakeDoc("Outside")
    outside.FileName = str(project.parent / "outside.FCStd")
    new = FakeDoc("New")
    unowned = FakeDoc("Unowned")
    FC_STATE["documents"] = {doc.Name: doc for doc in (inside, outside, new, unowned)}
    FC_STATE["active_document"] = outside
    server.track_new_document(new)

    inventory = server._handle_inspect_documents(
        server_module._ProjectContext(server, server._project), {}
    )
    assert inventory["projectRoot"] == str(project)
    assert inventory["activeDocument"] is None
    assert [row["name"] for row in inventory["documents"]] == ["Inside", "New"]
    assert [row["name"] for row in server._read_documents()["documents"]] == ["Inside", "New"]
    assert server.require_document("New") is new
    with pytest.raises(protocol.ToolError) as excinfo:
        server.require_document("Outside")
    assert excinfo.value.code == protocol.DOCUMENT_NOT_FOUND

    other_project = project.parent / "other_project"
    other_project.mkdir()
    server.approve_project_folder(str(other_project))
    assert server.require_document("New") is new
    server.revoke_project_folder(str(project))
    assert not server.document_in_scope(new)
    server.approve_project_folder(str(project))
    assert server.require_document("New") is new


@pytest.mark.parametrize(
    ("name", "extra"),
    [
        ("open_document", {}),
        ("save_document", {}),
        ("export", {}),
        ("import_model", {}),
        ("reload_document", {"discardChanges": False}),
    ],
)
def test_project_grant_skips_prompt_for_covered_targets(project_server, monkeypatch, name, extra):
    server, project = project_server
    _reset_dispatcher_for_tests()
    target = (
        CONSENT_TARGET | {"path": str(project / "part.FCStd"), "fingerprint": {"size": 1}} | extra
    )
    PREFLIGHT_RESULTS[name] = target
    prompts = []
    monkeypatch.setattr(
        server_module.gui_approval, "confirm_operation", lambda *_a, **_kw: prompts.append(True)
    )
    stream = dispatch(server, "tools/call", {"name": name}, capabilities=ELICITATION_FORM_CAPS)
    result = drain_stream(stream, 2)[0]["result"]
    assert not result.get("isError")
    assert STUB_CALLS[0][1].approved_target == server_module._target_identity(target)
    assert prompts == []


@pytest.mark.parametrize("name", ["close_document", "reload_document", "run_script"])
def test_project_keeps_individual_consent_for_discard_or_python(project_server, name):
    server, project = project_server
    _reset_dispatcher_for_tests()
    server._preflights[name] = lambda *_args: dict(
        CONSENT_TARGET, path=str(project / "part.FCStd"), discardChanges=True
    )
    response = dispatch(server, "tools/call", {"name": name}, capabilities=ELICITATION_FORM_CAPS)
    assert response["result"]["resultType"] == "input_required"
    assert STUB_CALLS == []


@pytest.mark.parametrize("name", ["close_document", "reload_document", "run_script"])
def test_project_still_prompts_locally_without_form_support(project_server, monkeypatch, name):
    server, project = project_server
    _reset_dispatcher_for_tests()
    server._preflights[name] = lambda *_args: dict(
        CONSENT_TARGET, path=str(project / "part.FCStd"), discardChanges=True
    )
    prompts = []
    monkeypatch.setattr(
        server_module.gui_approval, "confirm_operation", lambda *_a, **_kw: prompts.append(True)
    )
    stream = dispatch(server, "tools/call", {"name": name})
    error = drain_stream(stream, 2)[0]["result"]["structuredContent"]["error"]
    assert error["code"] == protocol.CONSENT_DENIED
    assert error["details"] == {"reason": "declined"}
    assert len(prompts) == 1
    assert not STUB_CALLS


@pytest.mark.parametrize("reason", ["cancelled", "timeout"])
def test_covered_approval_keeps_structured_refusal_without_prompt(
    project_server, monkeypatch, reason
):
    server, project = project_server
    target = CONSENT_TARGET | {"path": str(project / "part.FCStd"), "fingerprint": {"size": 1}}
    PREFLIGHT_RESULTS["open_document"] = target
    op = server._register_operation(
        "open_document",
        kind="blocking",
        task_id=None,
        principal=PRINCIPAL,
        deadline_s=10,
    )
    ctx = server_module._OpContext(server, operation=op, approved_target=None)
    if reason == "cancelled":
        op.cancel_event.set()
    else:
        server._clock = lambda: op.deadline_mono
    monkeypatch.setattr(
        server_module.gui_approval, "confirm_operation", lambda *_a, **_kw: pytest.fail("prompted")
    )
    with pytest.raises(protocol.ToolError) as excinfo:
        server._approve_target(ctx, "open_document", {}, target)
    assert excinfo.value.code == protocol.CONSENT_DENIED
    assert excinfo.value.details == {"reason": reason}
    assert ctx.approved_target is None


def test_grant_covered_form_retry_explains_how_to_drop_stale_state(tmp_path):
    server = make_server()
    server._state = "running"
    server.settings["allowed_roots"] = [str(tmp_path)]
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["open_document"] = CONSENT_TARGET | {
        "path": str(tmp_path / "Part.FCStd"),
        "fingerprint": {"size": 1},
    }
    params = {"name": "open_document"}
    state = dispatch(server, "tools/call", params, capabilities=ELICITATION_FORM_CAPS)["result"][
        "requestState"
    ]
    server.approve_project_folder(str(tmp_path))
    retry = dispatch(
        server,
        "tools/call",
        params
        | {
            "requestState": state,
            "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
        },
        capabilities=ELICITATION_FORM_CAPS,
    )
    error = retry["result"]["structuredContent"]["error"]
    assert error["code"] == protocol.CONSENT_DENIED
    assert error["details"] == {"reason": "project_grant_covers_target"}
    assert not STUB_CALLS
    stream = dispatch(server, "tools/call", params, capabilities=ELICITATION_FORM_CAPS)
    assert not drain_stream(stream, 2)[0]["result"].get("isError")


def test_project_change_invalidates_signed_consent_retry(project_server):
    server, project = project_server
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    state = _call_close(server, rpc_id=1)["result"]["requestState"]
    another = project.parent / "another"
    another.mkdir()
    server.approve_project_folder(str(another))

    retry = _call_close(
        server,
        rpc_id=2,
        request_state=state,
        input_responses={
            "confirm": {"action": "accept", "content": {"confirmed": True}},
        },
    )
    assert retry["result"]["resultType"] == "input_required"
    assert retry["result"]["requestState"] != state
    assert not STUB_CALLS


@pytest.mark.parametrize("kind", ["blocking", "task"])
def test_first_grant_cancels_operations_admitted_without_grants(tmp_path, kind):
    server = make_server()
    server._state = "running"
    server.settings["allowed_roots"] = [str(tmp_path)]
    op = server._register_operation(
        "run_fem", kind=kind, task_id=None, principal=PRINCIPAL, deadline_s=10
    )
    server.approve_project_folder(str(tmp_path))
    assert op.cancel_event.is_set()


def test_resource_read_queued_before_last_revocation_does_not_fall_back(project_server):
    server, project = project_server
    gui_dispatch.initialize()
    gui_dispatch._waker = None
    doc = FakeDoc("Outside")
    doc.FileName = str(project.parent / "private.FCStd")
    FC_STATE["documents"] = {doc.Name: doc}
    result = {}

    def reader():
        try:
            result["response"] = dispatch(
                server,
                "resources/read",
                {"uri": "freecad://documents"},
            )
        except protocol.ProtocolError as exc:
            result["error"] = exc

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    assert wait_until(lambda: gui_dispatch.pending_count() == 1)
    server.revoke_project_folder()
    gui_dispatch.process_gui_tasks(reschedule=False)
    thread.join(timeout=5.0)
    assert "response" not in result
    assert result["error"].code == protocol.INVALID_REQUEST
    assert "approved project changed" in result["error"].message
    assert doc.FileName not in str(result["error"].data)


def test_inventory_and_discovery_use_admitted_scope_after_grant_addition(project_server):
    server, project = project_server
    old = FakeDoc("Zed")
    old.FileName = str(project / "Zed.FCStd")
    old.supportedTypes = lambda: ["Part::Feature"]
    FC_STATE["documents"] = {old.Name: old}
    admitted = server._project
    ctx = server_module._ProjectContext(server, admitted)

    added = project.parent / "another"
    added.mkdir()
    new = FakeDoc("Alpha")
    new.FileName = str(added / "Alpha.FCStd")
    new.supportedTypes = lambda: ["PartDesign::Body"]
    FC_STATE["documents"][new.Name] = new
    server.approve_project_folder(str(added))
    server.set_working_folder(str(added))

    for inventory in (server._read_documents(admitted), server._handle_inspect_documents(ctx, {})):
        assert [row["name"] for row in inventory["documents"]] == [old.Name]
        assert inventory["projectRoot"] == str(project)
        assert inventory["projectFolders"] == [str(project)]
    with pytest.raises(protocol.ToolError) as excinfo:
        server._probe_capabilities(admitted, new.Name)
    assert excinfo.value.code == protocol.DOCUMENT_NOT_FOUND
    probe = server._tool_discover_capabilities(ctx, {"refresh": True, "detail": "full"})
    assert probe.snapshot["supportedTypesDocument"] == old.Name


def test_queued_path_rechecks_partial_revocation_before_effects(project_server):
    server, project = project_server
    another = project.parent / "another"
    another.mkdir()
    server.approve_project_folder(str(another))
    gui_dispatch.initialize()
    gui_dispatch._waker = None
    effects = []

    def create(ctx, _arguments):
        ctx.require_working_folder()
        effects.append("created")
        return {}

    server._preflights.pop("new_document", None)  # This tool requires no consent.
    server._handlers["new_document"] = create
    stream = dispatch(server, "tools/call", {"name": "new_document"})
    assert wait_until(lambda: gui_dispatch.pending_count() == 1)
    server.revoke_project_folder(str(project))
    gui_dispatch.process_gui_tasks(reschedule=False)
    result = drain_stream(stream, 2)[0]["result"]
    error = result["structuredContent"]["error"]
    assert error["code"] == protocol.PATH_NOT_ALLOWED
    assert "working folder" in error["message"]
    assert effects == []

    # Later calls can still use an absolute path but cannot guess a new base.
    assert server.canonical_path(str(another / "part.step")) == str(another / "part.step")
    with pytest.raises(protocol.ToolError, match="Select a working folder") as relative_error:
        server.canonical_path("part.step")
    assert relative_error.value.details == {
        "reason": "working_folder_required",
        "nextAction": "select_working_folder",
        "path": "part.step",
    }
    context = server_module._ProjectContext(server, server._project)
    with pytest.raises(protocol.ToolError, match="Select a working folder") as working_error:
        context.require_working_folder()
    assert working_error.value.details == {
        "reason": "working_folder_required",
        "nextAction": "select_working_folder",
    }
    with pytest.raises(protocol.ToolError, match="outside the approved project folders"):
        server.canonical_path(str(project / "part.step"))


def test_roots_update_prunes_grants_and_cached_document_types(project_server):
    server, project = project_server
    doc = FakeDoc("Alpha")
    doc.FileName = str(project / "Alpha.FCStd")
    doc.supportedTypes = lambda: ["Part::Feature"]
    FC_STATE["documents"] = {doc.Name: doc}
    admitted = server._project
    server._publish_capability_probe(server._probe_capabilities(admitted, None), admitted)
    assert server._capability_snapshot()["supportedTypesDocument"] == doc.Name

    another = project.parent / "another"
    another.mkdir()
    old = server.settings
    server.apply_settings(old | {"allowed_roots": [str(another)]})
    assert not server.status()["projectFolders"]
    assert server._capability_snapshot()["supportedTypesDocument"] is None
    server.apply_settings(old)
    assert not server.status()["projectFolders"]
    assert server._capability_snapshot()["supportedTypesDocument"] is None


def test_discovery_drops_cached_types_when_an_allowed_root_symlink_moves(tmp_path, monkeypatch):
    server = make_server()
    server._state = "running"
    first, second, alias = (tmp_path / name for name in ("first", "second", "current"))
    first.mkdir()
    second.mkdir()
    alias.symlink_to(first, target_is_directory=True)
    server.settings["allowed_roots"] = [str(alias)]
    server.approve_project_folder(str(first))
    doc = FakeDoc("ProjectSource")
    doc.FileName = str(first / "part.FCStd")
    doc.supportedTypes = lambda: ["Part::Feature"]
    FC_STATE["documents"] = {doc.Name: doc}
    project = server._project
    realpath = os.path.realpath

    def resolve_outside_locks(path, *args, **kwargs):
        if str(path) == str(alias):
            assert not server._state_lock.locked()
            assert not server._capabilities_lock.locked()
        return realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", resolve_outside_locks)
    probe = server._probe_capabilities(project, None)
    server._publish_capability_probe(probe, project)
    assert server._capability_snapshot()["supportedTypesDocument"] == doc.Name

    alias.unlink()
    alias.symlink_to(second, target_is_directory=True)
    assert server._read_documents()["documents"] == []
    result = dispatch(server, "server/discover")["result"]
    assert result["supportedTypesDocument"] is None
    assert doc.Name not in str(result["freecadSnapshot"])
    with pytest.raises(protocol.ToolError, match="project changed"):
        server._publish_capability_probe(probe, project)


def test_approval_rejects_a_live_root_change_after_path_validation(project_server, monkeypatch):
    server, project = project_server
    sibling = project.parent / "sibling"
    sibling.mkdir()
    validate = server.project_folder

    def change_roots(path, **kwargs):
        directory = validate(path, **kwargs)
        server.apply_settings(server.settings | {"allowed_roots": [str(project)]})
        return directory

    monkeypatch.setattr(server, "project_folder", change_roots)
    with pytest.raises(protocol.ToolError) as error:
        server.approve_project_folder(str(sibling))
    assert error.value.details == {"reason": "allowed_roots_changed"}
    assert server.status()["projectFolders"] == [str(project)]


def test_scoped_discovery_rechecks_the_probe_document_when_its_path_redirects(
    project_server,
    monkeypatch,
):
    server, project = project_server
    inside, alias = project / "part.FCStd", project / "current.FCStd"
    outside = project.parent / "other.FCStd"
    for path in (inside, outside):
        path.touch()
    alias.symlink_to(inside)
    doc = FakeDoc("ProjectSource")
    doc.FileName = str(inside)
    doc.supportedTypes = lambda: ["Part::Feature"]
    FC_STATE["documents"] = {doc.Name: doc}
    admitted = server._project
    server._publish_capability_probe(server._probe_capabilities(admitted, None), admitted)

    # An in-scope Save As retains the probe and updates its native source path.
    doc.FileName = str(alias)
    server_module._DocumentObserver(server).slotFinishSaveDocument(doc, doc.FileName)
    assert server._capability_snapshot()["supportedTypesDocument"] == doc.Name
    probe = server._probe_capabilities(admitted, None)
    alias.unlink()
    alias.symlink_to(outside)
    assert server._read_documents()["documents"] == []

    realpath = os.path.realpath

    def resolve_without_locks(path, *args, **kwargs):
        if str(path) == str(alias):
            assert not server._state_lock.locked()
            assert not server._capabilities_lock.locked()
        return realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", resolve_without_locks)
    result = dispatch(server, "server/discover")["result"]
    assert result["supportedTypesDocument"] is None
    assert doc.Name not in str(result["freecadSnapshot"])
    for detail in ("compact", "full"):
        response = dispatch(
            server,
            "tools/call",
            {
                "name": "discover_capabilities",
                "arguments": {"detail": detail},
            },
        )
        capabilities = response["result"]["structuredContent"]["capabilities"]
        assert doc.Name not in str(capabilities)

    with pytest.raises(protocol.ToolError, match="probe document is no longer visible") as error:
        server._publish_capability_probe(probe, admitted)
    assert error.value.details == {"reason": "project_changed"}


def test_scope_probe_resolves_untitled_document_assigned_folder(project_server):
    server, project = project_server
    doc = FakeDoc("UntitledProbe")
    doc.supportedTypes = lambda: ["Part::Feature"]
    server.track_new_document(doc)
    FC_STATE["documents"] = {doc.Name: doc}
    admitted = server._project
    server._publish_capability_probe(server._probe_capabilities(admitted, None), admitted)
    assert server._capability_snapshot()["supportedTypesDocument"] == doc.Name

    moved = project.parent / "moved"
    project.rename(moved)
    project.symlink_to(moved, target_is_directory=True)
    assert server._read_documents()["documents"] == []
    assert server._capability_snapshot()["supportedTypesDocument"] is None


def test_discovery_cache_survives_working_folder_change_but_not_save_as(project_server):
    server, project = project_server
    another = project.parent / "another"
    another.mkdir()
    server.approve_project_folder(str(another))
    doc = FakeDoc("PrivateSource")
    doc.FileName = str(project / "Part.FCStd")
    doc.supportedTypes = lambda: ["Part::Feature"]
    FC_STATE["documents"] = {doc.Name: doc}
    admitted = server._project
    probe = server._probe_capabilities(admitted, None)
    server._publish_capability_probe(probe, admitted)
    server.set_working_folder(str(another))
    assert server._capability_snapshot()["supportedTypesDocument"] == doc.Name
    server_module._DocumentObserver(server).slotFinishSaveDocument(doc, doc.FileName)
    assert server._capability_snapshot()["supportedTypesDocument"] == doc.Name
    probe = server._probe_capabilities(admitted, None)

    doc.FileName = str(project.parent / "Moved.FCStd")
    server_module._DocumentObserver(server).slotFinishSaveDocument(doc, doc.FileName)
    with pytest.raises(protocol.ToolError, match="changed during the probe"):
        server._publish_capability_probe(probe, admitted)
    for detail in ("compact", "full"):
        result = dispatch(
            server,
            "tools/call",
            {
                "name": "discover_capabilities",
                "arguments": {"detail": detail},
            },
        )["result"]["structuredContent"]["capabilities"]
        assert doc.Name not in str(result)


def test_stop_clears_grants_even_without_a_working_folder(project_server):
    server, project = project_server
    another = project.parent / "another"
    another.mkdir()
    server.approve_project_folder(str(another))
    server.revoke_project_folder(str(project))
    assert server.project_root is None and server.project_restricted
    scope = server._project
    assert not server.stop()["projectFolders"]
    assert not server._request_project_is_valid(scope)


def test_fem_load_checks_scope_and_roots_even_without_an_initial_grant(tmp_path):
    server = make_server()
    server._state = "running"
    server.settings["allowed_roots"] = [str(tmp_path)]
    server.settings["recovery_directory"] = str(tmp_path)
    op = server._register_operation(
        "run_fem", kind="task", task_id=None, principal=PRINCIPAL, deadline_s=10
    )
    ctx = server_module._OpContext(server, operation=op, approved_target=None)
    working_dir = str(tmp_path / "scratch")
    ctx.check_fem_working_directory(working_dir)
    server.apply_settings(server.settings | {"allowed_roots": [str(tmp_path / "other")]})
    with pytest.raises(protocol.ToolError) as narrowed:
        ctx.check_fem_working_directory(working_dir)
    assert narrowed.value.code == protocol.PATH_NOT_ALLOWED
    server.apply_settings(server.settings | {"allowed_roots": [str(tmp_path)]})
    server.approve_project_folder(str(tmp_path))
    with pytest.raises(protocol.ToolError) as restricted:
        ctx.check_fem_working_directory(working_dir)
    assert restricted.value.details == {"reason": "project_changed"}


def test_warning_suppression_updates_live_profile_without_replacing_credentials(tmp_path):
    settings_path = tmp_path / "mcp-settings.json"
    server = server_module.Server(settings_path=str(settings_path))
    original = dict(server.settings)

    server.suppress_project_trust_warning()

    expected = original | {"show_project_trust_warning": False}
    assert server.settings == expected
    assert server_module.load_settings(settings_path) == expected
    applied = server.apply_settings(original)
    assert "show_project_trust_warning" in applied["applied"]
    assert server.settings["show_project_trust_warning"]


def test_ending_project_revokes_already_admitted_operations(project_server):
    server, _ = project_server
    op = server._register_operation(
        "edit_object", kind="blocking", task_id=None, principal="test", deadline_s=10
    )
    ctx = server_module._OpContext(server, operation=op, approved_target=None)
    server.revoke_project_folder()

    assert op.cancel_event.is_set()
    with pytest.raises(protocol.ToolError) as excinfo:
        server._approve_target(ctx, "edit_object", {}, None)
    assert excinfo.value.code == protocol.CONSENT_DENIED
    assert excinfo.value.details == {"reason": "project_changed"}


def test_working_folder_changes_do_not_retarget_admitted_relative_paths(project_server):
    server, project = project_server
    other = project.parent / "other"
    other.mkdir()
    admitted = server._register_operation(
        "export", kind="task", task_id=None, principal="test", deadline_s=10
    )
    ctx = server_module._OpContext(server, operation=admitted, approved_target=None)
    server.approve_project_folder(str(other))
    server.set_working_folder(str(other))

    assert server.canonical_path("part.step") == str(other / "part.step")
    assert ctx.canonical_path("part.step") == str(project / "part.step")
    with pytest.raises(protocol.ToolError) as excinfo:
        ctx.canonical_path(str(other / "part.step"))
    assert excinfo.value.code == protocol.PATH_NOT_ALLOWED
    assert not admitted.cancel_event.is_set()


def test_revoking_one_folder_preserves_work_in_the_other(project_server):
    server, project = project_server
    other = project.parent / "other"
    other.mkdir()
    server.approve_project_folder(str(other))
    contexts = []
    for folder in (project, other):
        op = server._register_operation(
            "export", kind="task", task_id=None, principal="test", deadline_s=10
        )
        ctx = server_module._OpContext(server, operation=op, approved_target=None)
        ctx.canonical_path(str(folder / "part.step"))
        contexts.append(ctx)

    server.revoke_project_folder(str(project))
    removed, retained = contexts
    assert removed.cancel_event.is_set()
    assert not retained.cancel_event.is_set()
    assert server.project_root is None
    assert retained.canonical_path(str(other / "part.step")) == str(other / "part.step")

    server.approve_project_folder(str(project))
    with pytest.raises(protocol.ToolError) as excinfo:
        removed.canonical_path(str(project / "part.step"))
    assert excinfo.value.code == protocol.PATH_NOT_ALLOWED


def test_revoking_nested_folder_preserves_access_through_approved_parent(project_server):
    server, project = project_server
    nested = project / "nested"
    nested.mkdir()
    server.approve_project_folder(str(nested))
    server.set_working_folder(str(nested))
    op = server._register_operation(
        "export", kind="task", task_id=None, principal="test", deadline_s=10
    )
    ctx = server_module._OpContext(server, operation=op, approved_target=None)
    path = ctx.canonical_path("part.step")

    server.revoke_project_folder(str(nested))
    assert not op.cancel_event.is_set()
    assert server.project_root is None
    assert ctx.canonical_path("part.step") == path == str(nested / "part.step")


def test_agent_request_can_approve_first_folder_and_return_its_grant(tmp_path, monkeypatch):
    server = make_server()
    server._state = "running"
    server.settings["allowed_roots"] = [str(tmp_path)]
    _reset_dispatcher_for_tests()
    prompts = []

    def confirm(_gui, folder, **kwargs):
        assert server.project_root is None
        prompts.append((folder, kwargs["reason"], kwargs["cancel_event"]))
        return True, False

    monkeypatch.setattr(server_module.gui_approval, "confirm_project_folder", confirm)
    arguments = {"path": str(tmp_path), "reason": "Work across\nassembly files"}
    stream = dispatch(
        server, "tools/call", {"name": "request_project_folder", "arguments": arguments}
    )
    result = drain_stream(stream, 2)[0]["result"]
    assert result["structuredContent"] == {
        "folder": str(tmp_path),
        "alreadyApproved": False,
        "projectRoot": str(tmp_path),
        "projectFolders": [str(tmp_path)],
    }
    assert len(prompts) == 1
    assert prompts[0][:2] == (str(tmp_path), "Work across assembly files")
    assert not prompts[0][2].is_set()


@pytest.mark.parametrize("cancel", [False, True])
def test_denied_or_cancelled_agent_request_leaves_grants_unchanged(
    project_server, monkeypatch, cancel
):
    server, project = project_server
    another = project.parent / "other"
    another.mkdir()
    _reset_dispatcher_for_tests()

    def confirm(_gui, _folder, **kwargs):
        if cancel:
            kwargs["cancel_event"].set()
        return cancel, False

    monkeypatch.setattr(server_module.gui_approval, "confirm_project_folder", confirm)
    arguments = {"path": str(another), "reason": "Work across assembly files"}
    stream = dispatch(
        server, "tools/call", {"name": "request_project_folder", "arguments": arguments}
    )
    result = drain_stream(stream, 2)[0]["result"]
    error = result["structuredContent"]["error"]
    assert error["code"] == protocol.CONSENT_DENIED
    assert error["details"]["reason"] == ("cancelled" if cancel else "declined")
    assert server.status()["projectFolders"] == [str(project)]


def test_agent_request_reuses_parent_grant_without_prompt(project_server, monkeypatch):
    server, project = project_server
    nested = project / "nested"
    nested.mkdir()
    _reset_dispatcher_for_tests()
    monkeypatch.setattr(
        server_module.gui_approval,
        "confirm_project_folder",
        lambda *_a, **_kw: pytest.fail("prompted"),
    )
    arguments = {"path": str(nested), "reason": "Work on this assembly"}
    stream = dispatch(
        server, "tools/call", {"name": "request_project_folder", "arguments": arguments}
    )
    result = drain_stream(stream, 2)[0]["result"]
    assert result["structuredContent"]["alreadyApproved"] is True
    assert result["structuredContent"]["projectFolders"] == [str(project)]


def test_folder_nomination_reuses_only_admitted_grants_after_a_change(project_server, monkeypatch):
    server, project = project_server
    op = server._register_operation(
        "request_project_folder", kind="blocking", task_id=None, principal=PRINCIPAL, deadline_s=10
    )
    ctx = server_module._OpContext(server, operation=op, approved_target=None)
    another = project.parent / "another"
    another.mkdir()
    server.approve_project_folder(str(another))
    server.set_working_folder(str(another))
    monkeypatch.setattr(
        server_module.gui_approval,
        "confirm_project_folder",
        lambda *_a, **_kw: pytest.fail("prompted"),
    )
    result = server._tool_request_project_folder(
        ctx, {"path": str(project), "reason": "Use the existing project"}
    )
    assert result["alreadyApproved"]
    assert result["projectFolders"] == [str(project)]
    assert result["projectRoot"] == str(project)
    with pytest.raises(protocol.ToolError) as excinfo:
        server._tool_request_project_folder(ctx, {"path": str(another), "reason": "Other project"})
    assert excinfo.value.details == {"reason": "project_changed"}


def test_stale_folder_approval_cannot_change_the_current_grants(project_server, monkeypatch):
    server, project = project_server
    requested = project.parent / "requested"
    requested.mkdir()
    _reset_dispatcher_for_tests()

    def confirm(*_args, **_kwargs):
        server.approve_project_folder(str(requested))
        return True, True

    monkeypatch.setattr(server_module.gui_approval, "confirm_project_folder", confirm)
    stream = dispatch(
        server,
        "tools/call",
        {
            "name": "request_project_folder",
            "arguments": {"path": str(requested), "reason": "Edit the assembly"},
        },
    )
    error = drain_stream(stream, 2)[0]["result"]["structuredContent"]["error"]
    assert error["details"] == {"reason": "project_changed"}
    assert server.status()["projectFolders"] == [str(project), str(requested)]
    assert server.settings.get("show_project_trust_warning", True) is True


def test_consent_without_form_capability_requires_local_approval(monkeypatch):
    prompts = []

    def confirm(gui, message, **kwargs):
        prompts.append((gui, message))
        assert STUB_CALLS == []
        return True

    monkeypatch.setattr(server_module.gui_approval, "confirm_operation", confirm)
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    response = _call_close(server, rpc_id=1, capabilities={})
    assert isinstance(response, server_module.StreamResponse)
    events = drain_stream(response, 2)
    result = events[0]["result"]
    assert result["resultType"] == "complete"
    assert not result.get("isError")
    assert prompts == [(server.Gui, CONSENT_TARGET["message"])]
    assert len(STUB_CALLS) == 1
    assert not server.has_pending_operations()


def test_valid_form_retry_without_form_capability_still_requires_local_approval(monkeypatch):
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    monkeypatch.setattr(server_module.gui_approval, "confirm_operation", lambda *_a, **_kw: False)
    # A formless retry carrying a signed token is still verified: the
    # client can accept the form, but FreeCAD can decline the operation.
    token = _call_close(server, rpc_id=2)["result"]["requestState"]
    accept = {"confirm": {"action": "accept", "content": {"confirmed": True}}}
    retry = _call_close(
        server,
        rpc_id=3,
        request_state=token,
        input_responses=accept,
        capabilities={},
    )
    events = drain_stream(retry, 2)
    error = events[0]["result"]["structuredContent"]["error"]
    assert error["code"] == protocol.CONSENT_DENIED
    assert error["details"] == {"reason": "declined"}
    # The client reply was consumed even though FreeCAD declined.
    replay = _call_close(
        server,
        rpc_id=4,
        request_state=token,
        input_responses=accept,
        capabilities={},
    )
    replay_result = replay["result"]
    assert replay_result["isError"] is True
    assert replay_result["structuredContent"]["error"]["code"] == "CONSENT_DENIED"
    assert STUB_CALLS == []


def test_import_model_consent_challenge_precedes_execution():
    server = make_server()
    _reset_dispatcher_for_tests()
    FC_STATE["documents"]["Smoke"] = FakeDoc("Smoke")
    PREFLIGHT_RESULTS["import_model"] = {
        "kind": "file",
        "path": "/tmp/part.step",
        "fingerprint": {"size": 10, "mtime_ns": 1},
        "purpose": "import",
        "requires_consent": True,
        "message": "Import untrusted geometry?",
    }
    params = {
        "name": "import_model",
        "arguments": {"document": "Smoke", "path": "/tmp/part.step", "format": "step"},
    }
    # The contract-shaped stub declares an empty schema; allow the real
    # argument shape for this consent-flow test.
    server._definitions["import_model"]["inputSchema"] = {"type": "object"}

    challenge = dispatch(server, "tools/call", params, rpc_id=1, capabilities=ELICITATION_FORM_CAPS)
    assert challenge["result"]["resultType"] == "input_required"
    assert STUB_CALLS == []  # denied/no-answer path performs no import

    accepted = dispatch(
        server,
        "tools/call",
        {
            **params,
            "requestState": challenge["result"]["requestState"],
            "inputResponses": {"confirm": {"action": "accept", "content": {"confirmed": True}}},
        },
        rpc_id=2,
        capabilities=ELICITATION_FORM_CAPS,
    )
    assert isinstance(accepted, server_module.StreamResponse)
    events = drain_stream(accepted, 2)
    assert events[0]["result"]["resultType"] == "complete"
    assert [name for name, _ctx, _args in STUB_CALLS] == ["import_model"]


def test_accepted_retry_executes_once_and_replay_is_rejected():
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    first = _call_close(server, rpc_id=1)
    token = first["result"]["requestState"]
    accept = {"confirm": {"action": "accept", "content": {"confirmed": True}}}
    retry = _call_close(server, rpc_id=2, request_state=token, input_responses=accept)
    assert isinstance(retry, server_module.StreamResponse)
    events = drain_stream(retry, 2)
    assert events[0]["result"]["resultType"] == "complete"
    assert len(STUB_CALLS) == 1  # executed exactly once

    # Replay: the same requestState cannot execute a second time.
    replay = _call_close(server, rpc_id=3, request_state=token, input_responses=accept)
    assert len(STUB_CALLS) == 1
    assert replay["result"]["isError"] is True
    assert replay["result"]["structuredContent"]["error"]["code"] == "CONSENT_DENIED"


def test_decline_does_not_burn_the_nonce():
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    token = _call_close(server, rpc_id=1)["result"]["requestState"]
    declined = _call_close(
        server,
        rpc_id=2,
        request_state=token,
        input_responses={"confirm": {"action": "decline"}},
    )
    assert declined["result"]["isError"] is True
    assert declined["result"]["structuredContent"]["error"]["code"] == "CONSENT_DENIED"
    assert STUB_CALLS == []
    # The nonce was not consumed by the decline: acceptance still works.
    accepted = _call_close(
        server,
        rpc_id=3,
        request_state=token,
        input_responses={"confirm": {"action": "accept", "content": {"confirmed": True}}},
    )
    events = drain_stream(accepted, 2)
    assert events[0]["result"]["resultType"] == "complete"
    assert len(STUB_CALLS) == 1


def test_tampered_arguments_are_rejected_before_execution():
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    server._definitions["close_document"]["inputSchema"] = {
        "type": "object",
        "properties": {"document": {"type": "string"}},
        "additionalProperties": False,
    }
    token = _call_close(server, rpc_id=1)["result"]["requestState"]
    forged = _call_close(
        server,
        rpc_id=2,
        request_state=token,
        input_responses={"confirm": {"action": "accept", "content": {"confirmed": True}}},
        arguments={"document": "DifferentDocument"},
    )
    # Consent for the original arguments cannot authorize a different target.
    assert forged["result"]["isError"] is True
    assert forged["result"]["structuredContent"]["error"]["code"] == "CONSENT_DENIED"
    assert STUB_CALLS == []


def test_target_change_gets_a_fresh_challenge():
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    token = _call_close(server, rpc_id=1)["result"]["requestState"]
    changed = dict(CONSENT_TARGET, generation=2)
    PREFLIGHT_RESULTS["close_document"] = changed
    stale = _call_close(
        server,
        rpc_id=2,
        request_state=token,
        input_responses={"confirm": {"action": "accept", "content": {"confirmed": True}}},
    )
    result = stale["result"]
    assert result["resultType"] == "input_required"
    assert result["requestState"] != token  # fresh challenge for the new target
    assert STUB_CALLS == []
    # The fresh challenge executes against the new target.
    PREFLIGHT_RESULTS["close_document"] = changed
    retry = _call_close(
        server,
        rpc_id=3,
        request_state=result["requestState"],
        input_responses={"confirm": {"action": "accept", "content": {"confirmed": True}}},
    )
    events = drain_stream(retry, 2)
    assert events[0]["result"]["resultType"] == "complete"
    assert len(STUB_CALLS) == 1


def test_requeststate_verified_even_when_consent_no_longer_needed():
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    token = _call_close(server, rpc_id=1)["result"]["requestState"]
    # The target identity is unchanged but no longer needs consent.
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET, requires_consent=False)
    retry = _call_close(
        server,
        rpc_id=2,
        request_state=token,
        input_responses={"confirm": {"action": "accept", "content": {"confirmed": True}}},
    )
    events = drain_stream(retry, 2)
    assert events[0]["result"]["resultType"] == "complete"
    assert len(STUB_CALLS) == 1


def test_requeststate_on_consentless_tool_is_invalid_params():
    server = make_server()
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(
            server,
            "tools/call",
            {
                "name": "inspect_objects",
                "arguments": {},
                "requestState": "whatever",
            },
        )
    assert exc.value.code == protocol.INVALID_PARAMS


# ---------------------------------------------------------------------------
# Tasks.
# ---------------------------------------------------------------------------


def test_task_created_queryable_and_completed_with_tool_result():
    server = make_server()
    _reset_dispatcher_for_tests()
    entered = threading.Event()
    release = threading.Event()

    def gated(ctx, arguments):
        entered.set()
        release.wait(timeout=5.0)
        return {"tool": "run_script", "arguments": {}}

    STUB_HANDLERS["run_script"] = gated
    response = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=4,
        capabilities=TASKS_CAPS,
    )
    result = response["result"]
    assert result["resultType"] == "task"
    task_id = result["taskId"]
    # An instant tool may already be terminal when the response returns;
    # the barrier pins the record as truthfully working for the assertions
    # below.
    assert entered.wait(timeout=5.0)
    assert result["status"] == "working"
    assert result["pollIntervalMs"] == 500
    # Queryable before completion.
    get_response = dispatch(
        server,
        "tasks/get",
        {"taskId": task_id},
        rpc_id=5,
        capabilities=TASKS_CAPS,
    )
    assert get_response["result"]["status"] == "working"
    assert get_response["result"]["resultType"] == "complete"
    release.set()
    assert wait_until(lambda: server._task_store.get(task_id, principal=PRINCIPAL).terminal)
    terminal = server._task_store.get(task_id, principal=PRINCIPAL)
    assert terminal.status == "completed"
    assert terminal.result["structuredContent"] == {
        "tool": "run_script",
        "arguments": {},
    }
    detailed = dispatch(
        server,
        "tasks/get",
        {"taskId": task_id},
        rpc_id=6,
        capabilities=TASKS_CAPS,
    )["result"]
    assert detailed["status"] == "completed"


def test_task_tool_error_completes_not_fails():
    server = make_server()
    _reset_dispatcher_for_tests()
    STUB_HANDLERS["run_script"] = lambda ctx, args: (_ for _ in ()).throw(
        protocol.ToolError(protocol.GUI_DISPATCH_FAILED, "boom")
    )
    response = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )
    task_id = response["result"]["taskId"]
    assert wait_until(lambda: server._task_store.get(task_id, principal=PRINCIPAL).terminal)
    task = server._task_store.get(task_id, principal=PRINCIPAL)
    assert task.status == "completed"  # isError tool result, not failed
    assert task.result["isError"] is True


def test_task_schema_violation_fails_with_protocol_error():
    server = make_server()
    # The real dispatcher must run: without a waker nothing drains the
    # queued job, so the violating handler never executes and the task
    # record never reaches a terminal state.
    _reset_dispatcher_for_tests()
    STUB_HANDLERS["run_script"] = lambda ctx, args: {"unexpected": "payload"}
    # The stub's permissive output schema is tightened for this test so the
    # handler's payload genuinely violates the registered contract.
    server._definitions["run_script"]["outputSchema"] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    response = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )
    task_id = response["result"]["taskId"]
    assert wait_until(lambda: server._task_store.get(task_id, principal=PRINCIPAL).terminal)
    task = server._task_store.get(task_id, principal=PRINCIPAL)
    assert task.status == "failed"
    assert task.error["code"] == protocol.INTERNAL_ERROR


def test_task_eligible_without_tasks_capability_runs_blocking():
    server = make_server()
    _reset_dispatcher_for_tests()
    response = dispatch(server, "tools/call", {"name": "run_script", "arguments": {}}, rpc_id=1)
    assert isinstance(response, server_module.StreamResponse)
    events = drain_stream(response, 2)
    assert events[0]["result"]["resultType"] == "complete"


def test_tasks_get_requires_extension_capability():
    server = make_server()
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(server, "tasks/get", {"taskId": "abc"}, rpc_id=1)
    assert exc.value.code == protocol.MISSING_REQUIRED_CLIENT_CAPABILITY
    assert exc.value.data["requiredCapabilities"] == {
        "extensions": {"io.modelcontextprotocol/tasks": {}}
    }


def test_tasks_get_unknown_id_is_invalid_params():
    server = make_server()
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(
            server,
            "tasks/get",
            {"taskId": "missing"},
            rpc_id=1,
            capabilities=TASKS_CAPS,
        )
    assert exc.value.code == protocol.INVALID_PARAMS
    assert exc.value.data["taskId"] == "missing"


def test_tasks_update_ignores_keys_and_acks_empty():
    server = make_server()
    _reset_dispatcher_for_tests()
    task_id = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    response = dispatch(
        server,
        "tasks/update",
        {"taskId": task_id, "inputResponses": {"confirm": {"action": "accept"}}},
        rpc_id=2,
        capabilities=TASKS_CAPS,
    )
    assert response["result"] == {
        "resultType": "complete",
        "_meta": {META_SERVER_INFO: protocol.SERVER_INFO},
    }


def test_tasks_cancel_requests_cooperative_cancellation_and_real_result_wins():
    server = make_server()
    _reset_dispatcher_for_tests()
    entered = threading.Event()
    release = threading.Event()

    def blocked(ctx, arguments):
        entered.set()
        release.wait(timeout=5.0)
        return {"tool": "run_script", "finished": True}

    STUB_HANDLERS["run_script"] = blocked
    task_id = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    assert entered.wait(timeout=5.0)
    dispatch(
        server,
        "tasks/cancel",
        {"taskId": task_id},
        rpc_id=2,
        capabilities=TASKS_CAPS,
    )
    task = server._task_store.get(task_id, principal=PRINCIPAL)
    assert task.status == "working"
    assert task.status_message == "Cancellation requested"
    assert task.cancel_event.is_set()
    release.set()
    assert wait_until(lambda: server._task_store.get(task_id, principal=PRINCIPAL).terminal)
    # Work finished before cancellation took effect: real result wins.
    assert server._task_store.get(task_id, principal=PRINCIPAL).status == "completed"


def test_task_subscription_requires_tasks_capability():
    server = make_server()
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(
            server,
            "subscriptions/listen",
            {"notifications": {"taskIds": ["anything"]}},
            rpc_id=9,
        )
    assert exc.value.code == protocol.MISSING_REQUIRED_CLIENT_CAPABILITY


def test_task_notifications_flow_to_subscribed_stream_only():
    server = make_server()
    _reset_dispatcher_for_tests()
    entered = threading.Event()
    release = threading.Event()

    def blocked(ctx, arguments):
        entered.set()
        release.wait(timeout=5.0)
        return {"tool": "run_script"}

    STUB_HANDLERS["run_script"] = blocked
    task_id = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    assert entered.wait(timeout=5.0)
    stream = dispatch(
        server,
        "subscriptions/listen",
        {"notifications": {"taskIds": [task_id]}},
        rpc_id=2,
        capabilities=TASKS_CAPS,
    )
    ack = stream.events.get(timeout=3.0)
    assert ack["method"] == "notifications/subscriptions/acknowledged"
    assert ack["params"]["notifications"] == {"taskIds": [task_id]}
    assert ack["params"]["_meta"][META_SUBSCRIPTION_ID] == 2
    release.set()
    notification = stream.events.get(timeout=3.0)
    assert notification["method"] == "notifications/tasks"
    assert notification["params"]["taskId"] == task_id
    assert notification["params"]["status"] == "completed"
    assert notification["params"]["_meta"][META_SUBSCRIPTION_ID] == 2
    assert not server.has_pending_operations()


# ---------------------------------------------------------------------------
# Operation cap and FEM-style async flattening.
# ---------------------------------------------------------------------------


def test_operation_cap_counts_blocking_and_tasks():
    server = make_server()
    for _index in range(server_module.MAX_OPERATIONS):
        server._register_operation(
            "inspect_objects",
            kind="blocking",
            task_id=None,
            principal=PRINCIPAL,
            deadline_s=60.0,
        )
    response = dispatch(
        server,
        "tools/call",
        {"name": "inspect_objects", "arguments": {}},
        rpc_id=1,
    )
    result = response["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "SERVER_BUSY"
    assert result["structuredContent"]["error"]["details"]["reason"] == "operation_limit"
    # Task path shares the cap.
    response = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=2,
        capabilities=TASKS_CAPS,
    )
    assert response["result"]["structuredContent"]["error"]["code"] == "SERVER_BUSY"
    assert len(server._task_store._tasks) == 0  # no orphan task record


def test_async_fem_future_is_flattened_and_operation_retained():
    server = make_server()
    _reset_dispatcher_for_tests()
    deferred: Future = Future()

    STUB_HANDLERS["run_fem"] = lambda ctx, arguments: deferred
    response = dispatch(
        server,
        "tools/call",
        {"name": "run_fem", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )
    result = response["result"]
    task_id = result["taskId"]
    assert result["status"] == "working"
    # The operation stays tracked while only the Future is retained.
    assert server.has_pending_operations()
    task = server._task_store.get(task_id, principal=PRINCIPAL)
    assert task.status == "working"
    deferred.set_result({"pipeline": "Result", "blocks": 1})
    assert wait_until(lambda: server._task_store.get(task_id, principal=PRINCIPAL).terminal)
    task = server._task_store.get(task_id, principal=PRINCIPAL)
    assert task.status == "completed"
    assert task.result["structuredContent"] == {"pipeline": "Result", "blocks": 1}
    assert not server.has_pending_operations()


def test_async_fem_tool_error_flattens_to_completed_is_error():
    server = make_server()
    _reset_dispatcher_for_tests()
    deferred: Future = Future()
    STUB_HANDLERS["run_fem"] = lambda ctx, arguments: deferred
    task_id = dispatch(
        server,
        "tools/call",
        {"name": "run_fem", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    deferred.set_exception(protocol.ToolError("SOLVER_FAILED", "CalculiX failed", {"exit": 1}))
    assert wait_until(lambda: server._task_store.get(task_id, principal=PRINCIPAL).terminal)
    task = server._task_store.get(task_id, principal=PRINCIPAL)
    assert task.status == "completed"
    assert task.result["structuredContent"]["error"]["code"] == "SOLVER_FAILED"
    assert not server.has_pending_operations()


def test_blocking_async_future_completes_stream_at_real_completion():
    server = make_server()
    _reset_dispatcher_for_tests()
    deferred: Future = Future()
    STUB_HANDLERS["run_fem"] = lambda ctx, arguments: deferred
    response = dispatch(server, "tools/call", {"name": "run_fem", "arguments": {}}, rpc_id=1)
    assert isinstance(response, server_module.StreamResponse)
    # Nothing is emitted while only the Future is pending: the operation
    # stays truthfully tracked and the SSE wait is not finalized early.
    assert server.has_pending_operations()
    assert wait_until(lambda: not _stream_has_event(response))
    deferred.set_result({"pipeline": "Result", "blocks": 2})
    events = drain_stream(response, 2, timeout=5.0)
    assert events[1] is None
    result = events[0]["result"]
    assert result["resultType"] == "complete"
    assert result["structuredContent"] == {"pipeline": "Result", "blocks": 2}
    # The operation is released only by the Future's real resolution.
    assert wait_until(lambda: not server.has_pending_operations())


def test_blocking_async_tool_error_flattens_to_is_error_result():
    server = make_server()
    _reset_dispatcher_for_tests()
    deferred: Future = Future()
    STUB_HANDLERS["run_fem"] = lambda ctx, arguments: deferred
    response = dispatch(server, "tools/call", {"name": "run_fem", "arguments": {}}, rpc_id=1)
    deferred.set_exception(protocol.ToolError("SOLVER_FAILED", "CalculiX failed", {"exit": 1}))
    events = drain_stream(response, 2, timeout=5.0)
    result = events[0]["result"]
    assert result["resultType"] == "complete"
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "SOLVER_FAILED"
    assert wait_until(lambda: not server.has_pending_operations())


def test_blocking_async_future_deadline_reports_still_running_and_retains():
    server = make_server()
    _reset_dispatcher_for_tests()
    deferred: Future = Future()
    STUB_HANDLERS["run_fem"] = lambda ctx, arguments: deferred
    stream = dispatch(server, "tools/call", {"name": "run_fem", "arguments": {}}, rpc_id=1)
    op = next(iter(server._ops.values()))
    # Force the operation deadline overdue while the producer awaits the
    # retained Future: the wait must end with a truthful still-running
    # tool error (never a fabricated result) and keep the slot retained.
    op.deadline_mono = server._clock() - 0.001
    events = drain_stream(stream, 2, timeout=5.0)
    assert events[1] is None
    result = events[0]["result"]
    assert result["resultType"] == "complete"
    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert error["code"] == "SERVER_BUSY"
    assert error["details"]["reason"] == "deadline_exceeded"
    assert error["details"]["stillRunning"] is True
    assert server.has_pending_operations()
    # The retained Future's real resolution still releases the slot.
    deferred.set_result({"pipeline": "Result", "blocks": 1})
    assert wait_until(lambda: not server.has_pending_operations())


def test_blocking_async_cancellation_request_reports_still_running():
    server = make_server()
    _reset_dispatcher_for_tests()
    deferred: Future = Future()
    ran = threading.Event()

    def fem(ctx, arguments):
        ran.set()
        return deferred

    STUB_HANDLERS["run_fem"] = fem
    stream = dispatch(server, "tools/call", {"name": "run_fem", "arguments": {}}, rpc_id=1)
    assert ran.wait(timeout=5.0)  # job created: the shared event is wired
    op = next(iter(server._ops.values()))
    # A cancellation request (disconnect, stop, or the deadline sweep —
    # this is the same shared Event) ends the SSE wait honestly: the
    # native work keeps running and the slot stays retained.
    op.cancel_event.set()
    events = drain_stream(stream, 2, timeout=5.0)
    assert events[1] is None
    result = events[0]["result"]
    assert result["resultType"] == "complete"
    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert error["code"] == "SERVER_BUSY"
    assert error["details"]["reason"] == "cancelled"
    assert error["details"]["stillRunning"] is True
    assert server.has_pending_operations()
    deferred.set_result({"pipeline": "Result", "blocks": 1})
    assert wait_until(lambda: not server.has_pending_operations())


def test_stop_defers_waker_disposal_until_async_future_resolves(lifecycle):
    server_module.start_server()
    server = server_module.get_server()
    # bind() already initialized the dispatcher; swap in the real-Qt-like
    # drainer for the one queued job.
    install_waker()
    deferred: Future = Future()
    STUB_HANDLERS["run_fem"] = lambda ctx, arguments: deferred
    stream = dispatch(server, "tools/call", {"name": "run_fem", "arguments": {}}, rpc_id=1)
    assert isinstance(stream, server_module.StreamResponse)
    # The dispatcher job itself is done; only the server still retains
    # the async Future.
    assert wait_until(lambda: gui_dispatch.pending_count() == 0)
    assert server.has_pending_operations()
    result = server_module.stop_server()
    assert result["running"] is False
    assert result["state"] == "draining"
    # Draining with a retained async operation must NOT dispose the waker
    # (dispatcher pending_count is already zero — ops are not).
    assert server.status()["pendingOperations"] == 1
    assert gui_dispatch._waker is not None
    deferred.set_result({"pipeline": "Result", "blocks": 1})
    # True completion releases the slot; only then is the Qt cleanup
    # scheduled.
    assert wait_until(lambda: gui_dispatch._waker is None)
    assert not server.has_pending_operations()


def _stream_has_event(stream) -> bool:
    try:
        stream.events.get_nowait()
    except queue.Empty:
        return False
    return True


# ---------------------------------------------------------------------------
# Document observer, resources and subscriptions.
# ---------------------------------------------------------------------------


def test_native_object_and_save_callbacks_bump_document_generation(monkeypatch):
    server = make_server()
    observer = server_module._DocumentObserver(server)
    doc = FakeDoc("Observed")
    FC_STATE["documents"][doc.Name] = doc
    obj = types.SimpleNamespace(Document=doc)
    updates = []
    monkeypatch.setattr(server._registry, "publish_resource_updated", updates.append)

    for callback, args, publish in (
        (observer.slotCreatedObject, (obj,), True),
        (observer.slotBeforeChangeObject, (obj, "Length"), False),
        (observer.slotChangedObject, (obj, "Length"), True),
        (observer.slotRecomputedObject, (obj,), False),
        (observer.slotDeletedObject, (obj,), True),
        (observer.slotStartSaveDocument, (doc, "/scratch/Observed.FCStd"), False),
        (observer.slotFinishSaveDocument, (doc, "/scratch/Observed.FCStd"), True),
    ):
        generation = server.document_generation(doc)
        callback(*args)
        assert server.document_generation(doc) == generation + 1
        assert updates == (["freecad://documents"] if publish else [])
        updates.clear()


def test_resources_list_and_read_with_event_publication():
    import json as _json

    server = make_server()
    _reset_dispatcher_for_tests()
    listing = dispatch(server, "resources/list", rpc_id=1)
    assert listing["result"]["resources"][0]["uri"] == "freecad://documents"
    # Live document listing: ttl 0, private.
    assert listing["result"]["ttlMs"] == 0
    assert listing["result"]["cacheScope"] == "private"

    stream = dispatch(
        server,
        "subscriptions/listen",
        {"notifications": {"resourceSubscriptions": ["freecad://documents"]}},
        rpc_id=2,
    )
    ack = stream.events.get(timeout=3.0)
    assert ack["method"] == "notifications/subscriptions/acknowledged"

    doc = FakeDoc("Smoke", "Smoke label")
    doc.FileName = "/tmp/fc-test/Smoke.FCStd"
    doc.Objects = [object(), object()]
    FC_STATE["documents"]["Smoke"] = doc
    server._on_document_event(doc, bump=True, publish=True)

    event = stream.events.get(timeout=3.0)
    assert event["method"] == "notifications/resources/updated"
    assert event["params"]["uri"] == "freecad://documents"
    assert event["params"]["_meta"][META_SUBSCRIPTION_ID] == 2
    # Every real event bumps the monotonic generation relative to the
    # prior snapshot; the lifetime entry is retained (a stale instance
    # never adopts a fresh identity) and deletion never resets it.
    generation_before = server.document_generation(doc)
    server._on_document_event(doc, bump=True, publish=True)
    assert server.document_generation(doc) == generation_before + 1

    gui_dispatch._waker = None  # read must go through dispatch_to_gui
    read_threadbox: dict = {}

    def reader():
        read_threadbox["response"] = dispatch(
            server, "resources/read", {"uri": "freecad://documents"}, rpc_id=3
        )

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    # The read job was queued; drain it like the GUI thread would.
    assert wait_until(lambda: gui_dispatch.pending_count() > 0)
    gui_dispatch.process_gui_tasks(reschedule=False)
    reader_thread.join(timeout=5.0)
    read_result = read_threadbox["response"]["result"]
    # Native ReadResourceResult: contents=[{uri, mimeType, text}] with the
    # compact JSON document listing, ttl 0 and private scope.
    assert read_result["ttlMs"] == 0
    assert read_result["cacheScope"] == "private"
    (content,) = read_result["contents"]
    assert content["uri"] == "freecad://documents"
    assert content["mimeType"] == "application/json"
    assert _json.loads(content["text"]) == {
        "documents": [
            {
                "name": "Smoke",
                "label": "Smoke label",
                "fileName": "/tmp/fc-test/Smoke.FCStd",
                "objectCount": 2,
            }
        ]
    }
    assert set(content) == {"uri", "mimeType", "text"}


def test_resource_read_unknown_uri_is_invalid_params():
    server = make_server()
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(server, "resources/read", {"uri": "freecad://other"}, rpc_id=1)
    assert exc.value.code == protocol.INVALID_PARAMS


def test_duplicate_subscription_id_on_same_connection_is_rejected():
    server = make_server()
    first = dispatch(server, "subscriptions/listen", {"notifications": {}}, rpc_id=5)
    assert isinstance(first, server_module.StreamResponse)
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(server, "subscriptions/listen", {"notifications": {}}, rpc_id=5)
    assert exc.value.code == protocol.INVALID_PARAMS


def test_disconnect_closes_only_that_connection():
    server = make_server()
    dispatch(server, "subscriptions/listen", {"notifications": {}}, rpc_id=1)
    # A different subscription id on the same connection is fine.
    dispatch(server, "subscriptions/listen", {"notifications": {}}, rpc_id=2)
    # The same JSON-RPC id on a separate connection is isolated identity.
    view = validated_view("subscriptions/listen", {"notifications": {}}, rpc_id=1)
    server.dispatch(view, PRINCIPAL, "conn-2")
    assert len(server._registry) == 3
    server._registry.disconnect("conn-1")
    assert len(server._registry) == 1
    # Disconnecting never fabricated cancellations: task records untouched.
    with pytest.raises(protocol.ProtocolError):
        server._task_store.get("missing", principal=PRINCIPAL)


def test_same_name_reopen_replaces_identity_with_monotonic_generation():
    server = make_server()
    doc = FakeDoc("Smoke")
    FC_STATE["documents"]["Smoke"] = doc
    server._on_document_event(doc, bump=True, publish=False)
    identity_before = server.document_identity(doc)
    generation_before = server.document_generation(doc)
    assert generation_before >= 1  # created event bumped the fresh entry

    # Identity- and generation-bound consumers (consent targets, topology
    # tokens, cursors) captured before the close/reopen.
    captured = (identity_before, generation_before)

    # Same Name, NEW document instance (close + reopen).
    reopened = FakeDoc("Smoke")
    FC_STATE["documents"]["Smoke"] = reopened
    server._on_document_event(reopened, bump=True, publish=False)

    identity_after = server.document_identity(reopened)
    server.document_generation(reopened)
    assert identity_after != captured[0]  # fresh lifetime UUID
    # The stale instance can never adopt or report the live identity.
    with pytest.raises(protocol.ToolError):
        server.document_identity(doc)
    with pytest.raises(protocol.ToolError):
        server.document_generation(doc)


def test_subscription_listen_rejects_unknown_or_foreign_task_ids():
    server = make_server()
    _reset_dispatcher_for_tests()
    owned = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    assert wait_until(lambda: server._task_store.get(owned, principal=PRINCIPAL).terminal)
    # Unknown id: -32602 before any stream is registered.
    with pytest.raises(protocol.ProtocolError) as unknown_exc:
        dispatch(
            server,
            "subscriptions/listen",
            {"notifications": {"taskIds": ["missing"]}},
            rpc_id=2,
            capabilities=TASKS_CAPS,
        )
    assert unknown_exc.value.code == protocol.INVALID_PARAMS
    # Foreign principal: indistinguishable from unknown, still rejected.
    view = validated_view(
        "subscriptions/listen",
        {"notifications": {"taskIds": [owned]}},
        rpc_id=3,
        capabilities=TASKS_CAPS,
    )
    with pytest.raises(protocol.ProtocolError) as foreign_exc:
        server.dispatch(view, "sha256:someone-else", CONN)
    assert foreign_exc.value.code == protocol.INVALID_PARAMS
    assert len(server._registry) == 0


def test_subscription_stream_ends_with_final_result_and_sentinel():
    server = make_server()
    stream = dispatch(server, "subscriptions/listen", {"notifications": {}}, rpc_id=1)
    ack = stream.events.get(timeout=3.0)
    assert ack["method"] == "notifications/subscriptions/acknowledged"
    # Graceful shutdown: the final complete listen result is delivered and
    # the stream then terminates with the None sentinel (zero chunk).
    assert server._registry.shutdown() == 1
    final = stream.events.get(timeout=3.0)
    assert final["id"] == 1
    assert final["result"]["resultType"] == "complete"
    assert final["result"]["_meta"][META_SUBSCRIPTION_ID] == 1
    assert stream.events.get(timeout=3.0) is None


def test_subscription_stream_terminates_after_disconnect_close():
    server = make_server()
    stream = dispatch(server, "subscriptions/listen", {"notifications": {}}, rpc_id=1)
    ack = stream.events.get(timeout=3.0)
    assert ack["method"] == "notifications/subscriptions/acknowledged"
    # A broken transport closes the subscription (registry drops it on
    # next access) and the source still terminates instead of hanging.
    server._registry.disconnect(CONN)
    assert stream.events.get(timeout=3.0) is None
    assert len(server._registry) == 0


# ---------------------------------------------------------------------------
# Startup / shutdown lifecycle.
# ---------------------------------------------------------------------------


class FakeHTTP:
    instances: list = []

    def __init__(
        self,
        dispatch,
        *,
        token,
        host,
        port,
        allowed_ips,
        remote_enabled=False,
        authenticate=None,
        principal_is_live=None,
        service_hook=None,
    ):
        self.dispatch = dispatch
        self.token = token
        self.host = host
        self.bound_host = host
        self.port = port
        self.allowed_ips = allowed_ips
        self.remote_enabled = remote_enabled
        self.service_hook = service_hook
        self.started = False
        self.stopped = False
        FakeHTTP.instances.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


TEST_SETTINGS = {
    "port": 9876,
    "local_token": "lifecycle-loopback-token",
    "token": "lifecycle-token",
    "auto_start": False,
    "allowed_ips": "127.0.0.1",
    "allowed_roots": ["/tmp/fc-test"],
    "remote_enabled": False,
}


@pytest.fixture()
def lifecycle(monkeypatch):
    monkeypatch.setattr(server_module, "load_settings", lambda path=None: dict(TEST_SETTINGS))
    monkeypatch.setattr(server_module, "McpHTTPServer", FakeHTTP)
    FakeHTTP.instances = []
    return FakeHTTP


@pytest.mark.parametrize(
    "version",
    [
        ["1", "1", "3"],
        ["1", "1", "4"],
        ["26", "3", "0", "20261203 (Git shallow)"],
        ["26", "3", "1"],
    ],
)
def test_version_guard_starts_supported_releases(version, lifecycle, monkeypatch):
    monkeypatch.setitem(FC_STATE, "version", version)

    assert server_module.start_server()["running"] is True
    assert len(lifecycle.instances) == 1


@pytest.mark.parametrize(
    ("version", "suffix", "diagnostic"),
    [
        (["1", "1", "2"], "", "found 1.1.2"),
        (["1", "2", "0"], "", "found 1.2.0"),
        (["26", "2", "0"], "", "found 26.2.0"),
        (["26", "3", "-1"], "", "found 26.3.-1"),
        (["26", "3", "0"], "RC3", "found 26.3.0RC3"),
        (["26", "3", "0"], "dev", "found 26.3.0dev"),
        (["26", "4", "0"], "", "found 26.4.0"),
        (["27", "1", "0"], "dev", "found 27.1.0"),
        (["26", "3"], "", "could not parse version"),
        (["26", "3", "bad"], "", "could not parse version"),
        ("113", "", "could not parse version"),
    ],
)
def test_version_guard_fails_before_any_binding(
    version, suffix, diagnostic, lifecycle, monkeypatch
):
    def unexpected_settings():
        pytest.fail("unsupported FreeCAD version reached settings loading")

    monkeypatch.setattr(server_module.FreeCAD, "Version", lambda: version)
    monkeypatch.setattr(
        server_module.FreeCAD, "ConfigGet", {"BuildVersionSuffix": suffix}.__getitem__
    )
    monkeypatch.setattr(server_module, "load_settings", unexpected_settings)

    with pytest.raises(RuntimeError) as exc:
        server_module.start_server()
    assert "1.1.3+ within 1.1.x and stable 26.3.x" in str(exc.value)
    assert diagnostic in str(exc.value)
    assert server_module.get_server() is None
    assert FC_STATE["observers"] == []
    assert lifecycle.instances == []


def test_bind_failure_unwinds_and_never_reports_running(lifecycle, monkeypatch):
    def exploding(*_args, **_kwargs):
        raise OSError("address already in use")

    monkeypatch.setattr(server_module, "McpHTTPServer", exploding)
    with pytest.raises(OSError):
        server_module.start_server()
    assert server_module.get_server() is None
    assert FC_STATE["observers"] == []  # observer unwound, never registered
    assert gui_dispatch._waker is None  # waker disposed
    assert server_module.server_status()["running"] is False

    status = server_module.server_status()
    assert status["running"] is False
    assert status["state"] == "stopped"
    assert status["pendingOperations"] == 0
    assert status["connection"] == {}


def test_startup_captures_static_capabilities_and_registers_observer(lifecycle):
    status = server_module.start_server()
    assert status["running"] is True
    assert status["port"] == 9876
    assert status["endpoint"] == "http://127.0.0.1:9876/mcp"
    assert lifecycle.instances[0].token == TEST_SETTINGS["local_token"]
    server = server_module.get_server()
    assert server is not None
    snapshot = server._static_capabilities
    assert snapshot["freecad"]["version"] == ["1", "1", "3"]
    assert snapshot["workbenches"] == ["Mesh", "Part"]
    assert isinstance(snapshot["supportedTypes"], dict)  # no open documents
    assert FC_STATE["observers"] == [server._observer]
    # Duplicate start returns the existing state.
    again = server_module.start_server()
    assert again == status
    assert len(lifecycle.instances) == 1
    server_module.stop_server()


def test_startup_uses_existing_token_in_network_mode(lifecycle, monkeypatch):
    settings = dict(TEST_SETTINGS, remote_enabled=True)
    monkeypatch.setattr(server_module, "load_settings", lambda: settings)

    status = server_module.start_server()
    try:
        assert status["connection"]["remote_enabled"] is True
        assert lifecycle.instances[0].host == "0.0.0.0"
        assert lifecycle.instances[0].token == settings["token"]
    finally:
        server_module.stop_server()


def test_stop_closes_streams_and_retains_late_finalizers(lifecycle):
    server_module.start_server()
    server = server_module.get_server()
    stream = dispatch(server, "subscriptions/listen", {"notifications": {}}, rpc_id=1)
    assert isinstance(stream, server_module.StreamResponse)
    server._register_operation(
        "run_fem", kind="task", task_id=None, principal=PRINCIPAL, deadline_s=60.0
    )
    # The service hook rides the HTTP server instance.
    assert lifecycle.instances[0].service_hook is not None
    # Stop enters draining: the stream gets its graceful final result, and
    # the late finalizer's operation slot stays retained.
    result = server_module.stop_server()
    assert result["running"] is False
    assert result["state"] == "draining"
    assert result["closedSubscriptions"] == 1
    assert server.status()["pendingOperations"] == 1
    # Qt/waker disposal is DEFERRED while a late finalizer is retained —
    # both while running and once draining.
    assert gui_dispatch._waker is not None
    # Restart is refused while the retained GUI work is still active.
    with pytest.raises(RuntimeError) as exc:
        server_module.start_server()
    assert "restart is refused" in str(exc.value)
    # Once the retained work is truly done AND the dispatcher has no
    # inflight jobs, the Qt cleanup happens.
    server._remove_op_by_id(next(iter(server._ops)))
    assert gui_dispatch._waker is None
    # Once drained, the retained server is dropped and a start succeeds.
    assert server_module.stop_server()["running"] is False
    assert server_module.get_server() is None


def test_service_actions_deadline_sets_one_shared_cancellation_event():
    server = make_server()
    _reset_dispatcher_for_tests()
    entered = threading.Event()
    release = threading.Event()
    seen: dict = {}

    def blocked(ctx, arguments):
        seen["ctx"] = ctx
        entered.set()
        release.wait(timeout=5.0)
        return {"tool": "run_script"}

    STUB_HANDLERS["run_script"] = blocked
    task_id = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    assert entered.wait(timeout=5.0)
    op = next(iter(server._ops.values()))
    record = server._task_store.get(task_id, principal=PRINCIPAL)
    # One Event per operation, shared by every cancellation route.
    assert op.cancel_event is record.cancel_event
    assert op.cancel_event is seen["ctx"].cancel_event

    # Force the monotonic deadline overdue and sweep exactly once (as the
    # HTTP service thread would).
    op.deadline_mono = server._clock() - 0.001
    server._service_actions()
    assert op.deadline_noted
    assert record.cancel_event.is_set()
    # Truthful: still working, never finalized by the sweep, and the status
    # states the deadline without touching FreeCAD Console.
    assert record.status == "working"
    assert "deadline" in (record.status_message or "")
    assert server.has_pending_operations()
    assert FakeConsole.messages == []
    # The detached dispatcher job is marked timed out through the stored
    # Future handle: health reports the stuck running work while the job
    # stays inflight until true completion.
    assert op.future is not None
    health = gui_dispatch.get_dispatch_status()
    assert health["state"] == "stuck"
    assert health["timeout_seconds"] == op.deadline_s
    assert gui_dispatch.pending_count() == 1
    # A second sweep does not repeat the note.
    server._service_actions()
    assert len([op for op in server._ops.values() if op.deadline_noted]) == 1
    release.set()
    assert wait_until(lambda: server._task_store.get(task_id, principal=PRINCIPAL).terminal)
    # The real result still wins over the deadline cancellation request.
    assert server._task_store.get(task_id, principal=PRINCIPAL).status == "completed"
    # True completion clears the stuck health and the inflight job.
    assert wait_until(lambda: gui_dispatch.get_dispatch_status()["state"] == "healthy")
    assert gui_dispatch.pending_count() == 0


def test_service_actions_stay_responsive_while_gui_work_is_stuck():
    server = make_server()
    _reset_dispatcher_for_tests()
    entered = threading.Event()
    release = threading.Event()

    def stuck(ctx, arguments):
        entered.set()
        release.wait(timeout=5.0)
        return {"tool": "inspect_objects"}

    STUB_HANDLERS["inspect_objects"] = stuck
    response = dispatch(
        server,
        "tools/call",
        {"name": "inspect_objects", "arguments": {}},
        rpc_id=1,
    )
    assert entered.wait(timeout=5.0)
    # The service thread sweeps independently of the stuck GUI callable:
    # discovery and list stay answered from cached/static state too.
    server._service_actions()
    server._service_actions()
    assert server.has_pending_operations()  # nothing was finalized
    release.set()
    assert wait_until(lambda: not server.has_pending_operations())
    events = drain_stream(response, 2, timeout=5.0)
    assert events[0]["result"]["resultType"] == "complete"


def test_script_session_cap_is_bounded():
    server = make_server()
    namespace = server.ensure_script_namespace("seeded")
    assert namespace["App"] is server.App
    assert namespace["FreeCAD"] is server.App
    assert namespace["Gui"] is server.Gui
    # The same session is reused, never re-seeded.
    assert server.ensure_script_namespace("seeded") is namespace

    cap_server = make_server()
    for index in range(server_module.MAX_SCRIPT_SESSIONS):
        cap_server.ensure_script_namespace(f"s{index}")
    with pytest.raises(protocol.ToolError) as exc:
        cap_server.ensure_script_namespace("one-too-many")
    assert exc.value.code == "SERVER_BUSY"
    assert exc.value.details["reason"] == "session_limit"


def test_canonical_path_and_fingerprint_helpers():
    server = make_server()
    assert server.canonical_path("/tmp/fc-test/sub/file.FCStd") == (
        "/private/tmp/fc-test/sub/file.FCStd"
        if sys.platform == "darwin"
        else "/tmp/fc-test/sub/file.FCStd"
    )
    with pytest.raises(protocol.ToolError) as exc:
        server.canonical_path("/etc/passwd")
    assert exc.value.code == protocol.PATH_NOT_ALLOWED
    assert server.file_fingerprint("/tmp/fc-test/missing") is None


def test_file_fingerprint_detects_replacement_with_same_size_and_mtime(tmp_path):
    server = make_server()
    target = tmp_path / "part.FCStd"
    target.write_text("initial")
    before = server.file_fingerprint(target)
    replacement = tmp_path / "replacement.FCStd"
    replacement.write_text("changed")
    os.utime(replacement, ns=(before["mtime_ns"], before["mtime_ns"]))
    replacement.replace(target)

    after = server.file_fingerprint(target)
    assert before["size"] == after["size"]
    assert before["mtime_ns"] == after["mtime_ns"]
    assert before != after


# ---------------------------------------------------------------------------
# Discover refresh (document-scoped capability snapshot).
# ---------------------------------------------------------------------------


class _TypesDoc:
    """Read-only document double with a full supportedTypes list."""

    def __init__(self, name: str, types: list[str]) -> None:
        self.Name = name
        self.Label = name
        self._types = types

    def supportedTypes(self) -> list[str]:
        return list(self._types)


def test_discover_refresh_rejects_document_without_refresh_flag():
    server = make_server()
    response = dispatch(server, "server/discover", {"document": "Doc"}, rpc_id=3)
    result = response["result"]
    # Validation errors for the method are complete tool-style errors.
    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert error["code"] == "VALIDATION_FAILED"
    assert error["message"] == "document requires refresh=true"
    assert error["details"] == {"document": "Doc"}


def test_discover_refresh_requires_known_document():
    server = make_server()
    _reset_dispatcher_for_tests()
    response = dispatch(server, "server/discover", {"refresh": True, "document": "Missing"})
    result = response["result"]
    assert result["refreshError"]["code"] == "DOCUMENT_NOT_FOUND"
    assert result["refreshError"]["message"] == "no such document: Missing"
    # A failed refresh leaves the cache untouched.
    assert result["freecadSnapshot"] == {
        "scriptingEnabled": True,
        "recoveryEnabled": False,
    }
    assert result["supportedTypesDocument"] is None
    assert "gui" in result


def test_discover_refresh_publishes_full_sorted_types_and_scope():
    server = make_server()
    waker = _reset_dispatcher_for_tests()
    types = [f"Test::Type{index:03d}" for index in range(70)]
    types.append("App::Document")  # duplicate name in native order
    FC_STATE["documents"] = {"Zed": FakeDoc("Zed"), "Alpha": _TypesDoc("Alpha", types)}
    try:
        dispatch(server, "server/discover", {"refresh": True})
        assert wait_until(
            lambda: (
                server._static_capabilities is not None
                and server._static_capabilities.get("supportedTypesDocument") == "Alpha"
            )
        )
        waker.join()
    finally:
        FC_STATE["documents"] = {}
    # Re-read through the published cache (the dispatch thread published it).
    snapshot = server._capability_snapshot()
    assert snapshot["supportedTypesDocument"] == "Alpha"
    supported = snapshot["supportedTypes"]
    assert isinstance(supported, list)
    assert len(supported) == len(set(types))  # de-duplicated, complete
    assert supported == sorted(set(types))
    assert "Test::Type069" in supported  # beyond the old 64-entry cut-off
    assert snapshot["fem"]["readiness"]["available"] is False


def _capability_snapshot_fixture() -> dict:
    return {
        "freecad": {"version": [1, 1, 3], "full": ["1", "1", "3", "dev"]},
        "occ": {"version": "7.8.0"},
        "workbenches": ["Mesh", "Part"],
        "supportedTypes": ["Mesh::Mesh", "Part::Feature"],
        "exporters": {
            "mesh": True,
            "meshPart": True,
            "part": True,
            "step": True,
            "fem": True,
        },
        "fem": {
            "module": True,
            "objectsFem": True,
            "femsolver": True,
            "readiness": {
                "available": True,
                "has_frd_to_vtk": True,
                "vtk_support": True,
                "calculix_binary": "/usr/bin/ccx",
                "reason": None,
            },
        },
        "supportedTypesDocument": "Alpha",
        "geometryQueries": {
            "syntax": "cadquery-string-v1",
            "roles": ["face", "edge"],
            "maxSteps": 8,
            "maxSelectorLength": 256,
            "maxCandidates": 256,
        },
        "paths": {
            "home": "/fc",
            "userAppData": "/fc/app",
            "userMacro": "/fc/macro",
            "temp": "/tmp",
            "resource": "/fc/resource",
        },
    }


def test_discover_capabilities_full_detail_returns_complete_snapshot():
    server = make_server()
    snapshot = _capability_snapshot_fixture()
    server._static_capabilities = dict(snapshot)
    capabilities = dispatch(
        server,
        "tools/call",
        {"name": "discover_capabilities", "arguments": {"detail": "full"}},
        rpc_id=22,
    )["result"]["structuredContent"]["capabilities"]
    assert capabilities == {
        **snapshot,
        "scriptingEnabled": True,
        "recoveryEnabled": False,
    }
    assert capabilities["workbenches"] == ["Mesh", "Part"]
    assert capabilities["supportedTypes"] == ["Mesh::Mesh", "Part::Feature"]
    assert capabilities["paths"] == {
        "home": "/fc",
        "userAppData": "/fc/app",
        "userMacro": "/fc/macro",
        "temp": "/tmp",
        "resource": "/fc/resource",
    }
    # Nothing was refreshed: the cached snapshot is returned unchanged.
    assert server._static_capabilities == snapshot


def test_discover_capabilities_refresh_publishes_through_blocking_path():
    server = make_server()
    waker = _reset_dispatcher_for_tests()
    assert server._capability_snapshot() == {}  # nothing cached yet
    types_list = ["Part::Feature", "Mesh::Mesh", "Part::Feature"]
    FC_STATE["documents"] = {"Alpha": _TypesDoc("Alpha", types_list)}
    try:
        response = dispatch(
            server,
            "tools/call",
            {"name": "discover_capabilities", "arguments": {"refresh": True}},
            rpc_id=23,
        )
        # refresh=true is NOT GUI independent: it takes the blocking call
        # (handler on the GUI thread), unlike the cached default.
        assert isinstance(response, server_module.StreamResponse)
        events = drain_stream(response, 2, timeout=5.0)
        assert events[1] is None
        result = events[0]["result"]
        assert result["resultType"] == "complete"
        capabilities = result["structuredContent"]["capabilities"]
        assert capabilities["supportedTypesCount"] == 2  # de-duplicated
        assert capabilities["supportedTypesDocument"] == "Alpha"
        assert "supportedTypes" not in capabilities
        assert result["structuredContent"]["gui"]["state"] is not None
        waker.join()
    finally:
        FC_STATE["documents"] = {}
    # The handler captured directly on the GUI thread and republished the
    # fresh snapshot under the capabilities lock (no nested GUI dispatch).
    assert wait_until(
        lambda: (server._static_capabilities or {}).get("supportedTypesDocument") == "Alpha"
    )
    assert server._capability_snapshot()["supportedTypes"] == ["Mesh::Mesh", "Part::Feature"]


def test_capability_probe_long_exception_stays_schema_bounded(monkeypatch):
    """A capability probe raising >512-char text cannot break discovery.

    Every ``unavailable`` reason is schema-bounded at 512 characters; the
    bounded renderer must cut a long exception deterministically so the
    schema-validated ``discover_capabilities`` result stays complete
    instead of collapsing into -32603.
    """

    def exploding(*_args, **_kwargs):
        raise RuntimeError("x" * 600)

    monkeypatch.setattr(server_module.FreeCAD, "getHomePath", exploding)
    server = make_server()
    server._capture_static_capabilities()
    full = dispatch(
        server,
        "tools/call",
        {"name": "discover_capabilities", "arguments": {"detail": "full"}},
        rpc_id=30,
    )
    assert "error" not in full  # a >512 reason would fail validation: -32603
    result = full["result"]
    assert result["resultType"] == "complete"
    home = result["structuredContent"]["capabilities"]["paths"]["home"]
    assert set(home) == {"unavailable"}
    reason = home["unavailable"]
    assert len(reason) == 512  # deterministic cut at the exact schema limit
    assert reason.startswith("RuntimeError: ")
    assert reason.endswith("...[truncated]")


# ---------------------------------------------------------------------------
# Inspect documents (built-in inventory tool).
# ---------------------------------------------------------------------------


def test_inspect_documents_rows_report_document_state():
    server = make_server()
    _reset_dispatcher_for_tests()
    loaded = FakeDoc("Loaded", "Loaded label")
    loaded.FileName = "/tmp/fc-test/Loaded.FCStd"
    loaded.Objects = [object(), object()]
    loaded.Modified = False
    loaded.HasPendingTransaction = True
    FC_STATE["documents"] = {"Loaded": loaded, "Fresh": FakeDoc("Fresh")}
    FC_STATE["active_document"] = loaded
    FC_GUI_STATE["documents"]["Loaded"] = FakeGuiDocument(
        types.SimpleNamespace(Object=types.SimpleNamespace(Name="Box"))
    )
    try:
        response = dispatch(
            server,
            "tools/call",
            {"name": "inspect_documents", "arguments": {}},
            rpc_id=24,
        )
        assert isinstance(response, server_module.StreamResponse)
        events = drain_stream(response, 2, timeout=5.0)
    finally:
        FC_STATE["documents"] = {}
        FC_STATE["active_document"] = None
        FC_GUI_STATE["documents"] = {}
    assert events[1] is None
    result = events[0]["result"]
    assert result["resultType"] == "complete"
    assert STUB_CALLS == []  # built-in: no tool module, no run_script
    payload = result["structuredContent"]
    assert payload["activeDocument"] == "Loaded"
    assert [row["name"] for row in payload["documents"]] == ["Loaded", "Fresh"]
    rows = {row["name"]: row for row in payload["documents"]}
    assert rows["Loaded"] == {
        "name": "Loaded",
        "label": "Loaded label",
        "fileName": "/tmp/fc-test/Loaded.FCStd",
        "objectCount": 2,
        "generation": 0,
        "dirty": False,
        "active": True,
        "transactionOpen": True,
        "editObject": "Box",
    }
    assert rows["Fresh"] == {
        "name": "Fresh",
        "label": "Fresh",
        "fileName": "",
        "objectCount": 0,
        "generation": 0,
        "dirty": True,  # unknown Modified: conservative, never clean
        "active": False,
        "transactionOpen": False,
        "editObject": None,
    }


def test_inspect_documents_reports_generation_and_null_active_document():
    server = make_server()
    _reset_dispatcher_for_tests()
    doc = FakeDoc("Only")
    FC_STATE["documents"] = {"Only": doc}
    try:
        # Real observer generations are what the rows must report.
        server._on_document_event(doc, bump=True, publish=False)
        server._on_document_event(doc, bump=True, publish=False)
        events = drain_stream(
            dispatch(
                server,
                "tools/call",
                {"name": "inspect_documents", "arguments": {}},
                rpc_id=25,
            ),
            2,
            timeout=5.0,
        )
    finally:
        FC_STATE["documents"] = {}
    payload = events[0]["result"]["structuredContent"]
    assert payload["activeDocument"] is None  # no active document
    (row,) = payload["documents"]
    assert row["generation"] == 2
    assert row["active"] is False
    assert row["editObject"] is None


def test_inspect_documents_with_no_open_documents():
    server = make_server()
    _reset_dispatcher_for_tests()
    events = drain_stream(
        dispatch(
            server,
            "tools/call",
            {"name": "inspect_documents", "arguments": {}},
            rpc_id=26,
        ),
        2,
        timeout=5.0,
    )
    assert events[0]["result"]["structuredContent"] == {
        "documents": [],
        "activeDocument": None,
    }
    assert STUB_CALLS == []


# ---------------------------------------------------------------------------
# inspect_user_context: registration and publication contract.
# ---------------------------------------------------------------------------


def _load_real_view_definitions():
    """Load the real view module beside the stubbed tool package."""

    import importlib.util

    module_name = "mcp_server.tools.view_real_contract"
    spec = importlib.util.spec_from_file_location(
        module_name, ADDON_DIR / "mcp_server" / "tools" / "view.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


def _register_real_context_tool(server):
    """Register the real inspect_user_context definition on a stub server."""

    module = _load_real_view_definitions()
    # The stubbed view module already lists the tool name; replace the
    # stub registration with the real definition under the same name.
    for registry in (
        server._definitions,
        server._handlers,
        server._normalizers,
        server._preflights,
        server._raw_output_schemas,
    ):
        registry.pop("inspect_user_context", None)
    (definition,) = [
        item for item in module.TOOL_DEFINITIONS if item["name"] == "inspect_user_context"
    ]
    server._add_definition(
        definition,
        {"inspect_user_context": module.HANDLERS["inspect_user_context"]},
        None,
    )
    # tools/list serves a construction-time snapshot; refresh it so the
    # post-hoc registration is visible exactly as an at-startup
    # registration would be.
    server._tool_defs = list(server._definitions.values())
    return module, definition


def _context_payload(**overrides):
    """A schema-valid raw handler payload (JSON-only shape)."""

    payload = {
        "activeDocument": {"name": "Smoke", "label": "Smoke", "generation": 3},
        "activeObject": {"document": "Smoke", "object": "Box"},
        "editObject": None,
        "workbench": "PartDesign",
        "activeView": {
            "type": "<View3DInventor>",
            "camera": {
                "position": [1.0, 2.0, 3.0],
                "direction": [0.0, 0.0, -1.0],
                "up": [0.0, 1.0, 0.0],
                "projection": "perspective",
            },
            "viewport": {"width": 768, "height": 576},
        },
        "selection": {"status": "available", "count": 0, "entries": [], "truncated": False},
        "unavailable": [],
    }
    payload.update(overrides)
    return payload


def test_inspect_user_context_registration_contract():
    server = make_server()
    _module, definition = _register_real_context_tool(server)

    listed = dispatch(server, "tools/list")["result"]["tools"]
    (entry,) = [tool for tool in listed if tool["name"] == "inspect_user_context"]
    assert entry["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    # The published schema keeps image metadata but never the bytes.
    assert "data" not in entry["outputSchema"]["properties"]
    assert "data" not in entry["outputSchema"]["required"]
    assert "mimeType" in entry["outputSchema"]["properties"]
    assert "width" in entry["outputSchema"]["properties"]
    assert "height" in entry["outputSchema"]["properties"]
    # The raw schema still carries the optional image payload fields.
    raw = server._raw_output_schemas["inspect_user_context"]
    assert raw["properties"]["data"] == {"type": "string", "minLength": 1}
    for field in ("mimeType", "width", "height"):
        assert field not in raw["required"]

    # Input: closed, no required properties, no document argument.
    server_module.validate_schema({}, definition["inputSchema"])
    server_module.validate_schema({"include_image": True}, definition["inputSchema"])
    with pytest.raises(server_module.ProtocolError):
        server_module.validate_schema({"document": "Smoke"}, definition["inputSchema"])


def test_inspect_user_context_json_only_result_validates_and_publishes():
    server = make_server()
    module, _definition = _register_real_context_tool(server)
    payload = _context_payload()
    server_module.validate_schema(payload, module._CONTEXT_OUTPUT_SCHEMA)

    result = server._validated_tool_result("inspect_user_context", payload)

    # A JSON-only result is a text mapping with the full structured
    # payload; no image content block is produced.
    assert result["structuredContent"] == payload
    assert result["content"] == [
        {"type": "text", "text": json.dumps(payload, ensure_ascii=False, allow_nan=False)}
    ]


def test_inspect_user_context_image_result_publishes_png_exactly_once():
    server = make_server()
    module, _definition = _register_real_context_tool(server)
    png = _minimal_png(width=4, height=3)
    data = base64.b64encode(png).decode("ascii")
    payload = _context_payload(
        mimeType="image/png",
        data=data,
        width=4,
        height=3,
    )
    server_module.validate_schema(payload, module._CONTEXT_OUTPUT_SCHEMA)

    result = server._validated_tool_result("inspect_user_context", payload)

    assert result["content"] == [{"type": "image", "mimeType": "image/png", "data": data}]
    decoded = base64.b64decode(result["content"][0]["data"], validate=True)
    assert decoded == png
    _assert_decodable_png(decoded, width=4, height=3)
    # The structured payload keeps the metadata and never the bytes; the
    # base64 text occurs exactly once on the wire.
    expected_metadata = _context_payload(mimeType="image/png", width=4, height=3)
    assert result["structuredContent"] == expected_metadata
    assert json.dumps(result).count(data) == 1


# ---------------------------------------------------------------------------
# Lifecycle admission, Stop ownership and GUI-thread final cleanup.
# ---------------------------------------------------------------------------


class _GateLock:
    """Lock double that flags (and optionally parks) one named thread's first acquire."""

    def __init__(self, gated_thread: str, *, park: bool = True) -> None:
        self._lock = threading.Lock()
        self._gated_thread = gated_thread
        self._park = park
        self.entered = threading.Event()
        self.acquired = threading.Event()
        self.release = threading.Event()

    def __enter__(self):
        gated = threading.current_thread().name == self._gated_thread
        if gated and not self.entered.is_set():
            self.entered.set()
            if self._park:
                assert self.release.wait(timeout=5.0)
        self._lock.acquire()
        if gated:
            self.acquired.set()
        return self

    def __exit__(self, *_exc) -> bool:
        self._lock.release()
        return False


def test_stop_cannot_overtake_an_admission_past_its_state_check(lifecycle):
    server_module.start_server()
    server = server_module.get_server()
    gate = _GateLock("admit")
    server._ops_lock = gate
    # Flags the stopper's draining transition attempt on the state lock.
    stop_attempt = _GateLock("stopper", park=False)
    server._state_lock = stop_attempt
    box: dict = {}

    def admit() -> None:
        box["op"] = server._register_operation(
            "run_fem", kind="task", task_id=None, principal=PRINCIPAL, deadline_s=60.0
        )

    admitter = threading.Thread(target=admit, name="admit", daemon=True)
    admitter.start()
    assert gate.entered.wait(timeout=5.0)  # state checked, insertion pending
    stopper = threading.Thread(
        target=lambda: box.setdefault("stop", server_module.stop_server()),
        name="stopper",
        daemon=True,
    )
    stopper.start()
    assert stop_attempt.entered.wait(timeout=5.0)  # Stop is now blocked on state
    # Stop cannot take the state lock while the admission is mid-insertion.
    assert not wait_until(stop_attempt.acquired.is_set, timeout=0.2)
    assert server._state == "running"
    gate.release.set()
    admitter.join(timeout=5.0)
    stopper.join(timeout=5.0)

    op = box["op"]
    assert box["stop"]["state"] == "draining"
    assert op.op_id in server._ops
    assert op.cancel_event.is_set()
    with pytest.raises(protocol.ToolError) as exc:
        server._register_operation(
            "run_fem", kind="task", task_id=None, principal=PRINCIPAL, deadline_s=60.0
        )
    assert exc.value.details["reason"] == "server_not_running"
    assert server.status()["state"] == "draining"  # never stopped with admitted work
    server._remove_op(op)  # true completion on the (fake) GUI thread
    assert server.status()["state"] == "stopped"
    assert FC_STATE["observers"] == []


@pytest.mark.parametrize("kind", ["preflight", "discover_refresh", "resources_read"])
def test_timed_out_direct_gui_call_finishes_draining_at_true_completion(
    lifecycle, monkeypatch, kind
):
    monkeypatch.setattr(server_module, "_PREFLIGHT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(server_module, "_RESOURCE_READ_TIMEOUT_S", 0.05)
    server_module.start_server()
    server = server_module.get_server()
    install_waker()
    entered = threading.Event()
    release = threading.Event()

    def blocked(*_args):
        entered.set()
        release.wait(timeout=5.0)
        return None

    server._preflights["close_document"] = blocked
    monkeypatch.setattr(server_module, "_capture_static_capabilities", lambda _doc: blocked() or {})
    server._read_documents = lambda _project: blocked() or {"documents": []}
    try:
        if kind == "preflight":
            server._run_preflight("close_document", {})
        elif kind == "discover_refresh":
            server._refresh_capabilities(None)
        else:
            dispatch(server, "resources/read", {"uri": "freecad://documents"}, rpc_id=1)
    except (protocol.ToolError, protocol.ProtocolError):
        pass  # the waiter timed out; the GUI callable is still running
    assert entered.is_set()
    assert server.pending_operation_count() == 0  # the caller fully unwound
    assert gui_dispatch.pending_count() == 1

    assert server_module.stop_server()["state"] == "draining"
    release.set()
    assert wait_until(lambda: bool(GUI_CLEANUPS))  # no further request needed
    assert FC_STATE["observers"] == [server._observer]  # still on the GUI queue
    run_gui_cleanups()
    assert server.status()["state"] == "stopped"
    assert FC_STATE["observers"] == []
    assert gui_dispatch._waker is None


def test_stop_retains_solve_observer_and_retries_failed_cleanup(lifecycle, monkeypatch):
    server_module.start_server()
    server = server_module.get_server()
    install_waker()
    deferred: Future = Future()
    STUB_HANDLERS["run_fem"] = lambda _ctx, _arguments: deferred
    task_id = dispatch(
        server,
        "tools/call",
        {"name": "run_fem", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    assert wait_until(lambda: gui_dispatch.pending_count() == 0 and bool(STUB_CALLS))
    record = server._task_store.get(task_id, principal=PRINCIPAL)

    stopped = server_module.stop_server()
    assert stopped["state"] == "draining"
    assert stopped["cancel_requested"] == 1
    # The shared event is set; the solve itself keeps running.
    assert record.cancel_event.is_set()
    assert not deferred.done()
    assert record.status == "working"
    # The observer stays installed: an edit during the solve advances the
    # generation the FEM loader compares (stale_generation, test_fem.py).
    doc = FakeDoc("Solve")
    FC_STATE["documents"]["Solve"] = doc
    before = server.document_generation(doc)
    server._observer.slotChangedObject(types.SimpleNamespace(Document=doc), "Length")
    assert server.document_generation(doc) == before + 1

    real_remove = server_module.FreeCAD.removeDocumentObserver
    attempts: list = []

    def flaky_remove(observer) -> None:
        attempts.append(threading.get_ident())
        if len(attempts) == 1:
            raise RuntimeError("native observer removal failed")
        real_remove(observer)

    monkeypatch.setattr(server_module.FreeCAD, "removeDocumentObserver", flaky_remove)
    resolver = threading.Thread(target=lambda: deferred.set_result({"blocks": 1}), daemon=True)
    resolver.start()
    resolver.join(timeout=5.0)
    assert record.status == "completed"
    assert attempts == []  # nothing native ran on the resolver thread
    gui_thread = threading.get_ident()
    assert run_gui_cleanups() == 1
    assert attempts == [gui_thread]
    # Failed removal: no premature stopped, the observer stays recorded.
    assert server.status()["state"] == "draining"
    assert FC_STATE["observers"] == [server._observer]
    assert gui_dispatch._waker is not None

    # Start on the same GUI thread retries the due cleanup, then restarts.
    status = server_module.start_server()
    assert attempts == [gui_thread, gui_thread]
    assert server.status()["state"] == "stopped"
    replacement = server_module.get_server()
    assert replacement is not server
    assert status["state"] == "running"
    assert FC_STATE["observers"] == [replacement._observer]
    server._finalize_stop_cleanup()  # duplicate after success: no-op
    assert len(attempts) == 2
    server_module.stop_server()


def test_task_creation_racing_stop_keeps_its_cancellation(lifecycle, monkeypatch):
    server_module.start_server()
    server = server_module.get_server()
    real_create = server._task_store.create
    box: dict = {}

    def racing_create(*args, **kwargs):
        record = real_create(*args, **kwargs)
        box["stop"] = server_module.stop_server()
        return record

    monkeypatch.setattr(server._task_store, "create", racing_create)
    task_id = dispatch(
        server,
        "tools/call",
        {"name": "measure", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    record = server._task_store.get(task_id, principal=PRINCIPAL)
    assert record.cancel_event.is_set()  # the replacement event kept Stop's request
    assert record.status == "cancelled"
    assert STUB_CALLS == []
    assert server.status()["state"] == "stopped"


def test_queued_cancellations_cannot_finalize_before_stop_teardown(lifecycle, monkeypatch):
    server_module.start_server()
    server = server_module.get_server()
    # The stub wake signal never drains: the task job stays queued.
    task_id = dispatch(
        server,
        "tools/call",
        {"name": "measure", "arguments": {}},
        rpc_id=1,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    assert gui_dispatch.pending_count() == 1
    real_remove = server_module.FreeCAD.removeDocumentObserver
    seen: list = []

    def recording_remove(observer) -> None:
        seen.append(server._shutdown_in_progress)
        real_remove(observer)

    monkeypatch.setattr(server_module.FreeCAD, "removeDocumentObserver", recording_remove)
    result = server_module.stop_server()
    assert result["cancelled_queued"] == 1
    assert server._task_store.get(task_id, principal=PRINCIPAL).status == "cancelled"
    assert seen == [False]  # cleanup ran once, only after teardown completed
    assert server.status()["state"] == "stopped"

    # A duplicate queued cleanup of the old server cannot touch a restart.
    GUI_CLEANUPS.append(server._finalize_stop_cleanup)
    server_module.start_server()
    live_waker = gui_dispatch._waker
    assert live_waker is not None
    run_gui_cleanups()
    assert gui_dispatch._waker is live_waker
    assert len(seen) == 1
    server_module.stop_server()


def test_worker_start_failure_releases_the_operation_slot(lifecycle, monkeypatch):
    server_module.start_server()
    server = server_module.get_server()

    class NoThread:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patched:
        patched.setattr(server_module.threading, "Thread", NoThread)
        response = dispatch(
            server, "tools/call", {"name": "inspect_objects", "arguments": {}}, rpc_id=1
        )
    error = response["result"]["structuredContent"]["error"]
    assert response["result"]["isError"] is True
    assert error["code"] == "SERVER_BUSY"
    assert error["message"] == "could not start the worker for 'inspect_objects'; retry"
    assert error["details"] == {"reason": "worker_unavailable"}
    assert server.pending_operation_count() == 0
    assert server_module.stop_server()["state"] == "stopped"


def test_queued_run_script_rechecks_permission_before_execution():
    server = make_server()
    _reset_dispatcher_for_tests()
    gui_dispatch._waker = None  # keep both calls queued
    blocking = dispatch(server, "tools/call", {"name": "run_script", "arguments": {}}, rpc_id=1)
    task_id = dispatch(
        server,
        "tools/call",
        {"name": "run_script", "arguments": {}},
        rpc_id=2,
        capabilities=TASKS_CAPS,
    )["result"]["taskId"]
    assert wait_until(lambda: gui_dispatch.pending_count() == 2)
    server.apply_settings({**server.settings, "allow_scripts": False})
    gui_dispatch.process_gui_tasks(reschedule=False)

    event = drain_stream(blocking, 1)[0]
    error = event["result"]["structuredContent"]["error"]
    assert error["code"] == "VALIDATION_FAILED"
    assert error["details"] == {"reason": "tool_disabled"}
    record = server._task_store.get(task_id, principal=PRINCIPAL)
    assert wait_until(lambda: record.terminal)
    task_error = record.result["structuredContent"]["error"]
    assert task_error["code"] == "VALIDATION_FAILED"
    assert task_error["details"] == {"reason": "tool_disabled"}
    assert STUB_CALLS == []
    with pytest.raises(protocol.ProtocolError) as exc:
        dispatch(server, "tools/call", {"name": "run_script", "arguments": {}}, rpc_id=3)
    assert exc.value.code == protocol.METHOD_NOT_FOUND


@pytest.mark.parametrize("change", [None, {"generation": 2}])
def test_consent_target_change_during_dialog_prevents_execution(monkeypatch, change):
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    request_thread = threading.get_ident()

    def confirm(*_args, **_kwargs):
        assert threading.get_ident() != request_thread
        assert STUB_CALLS == []
        PREFLIGHT_RESULTS["close_document"] = None if change is None else CONSENT_TARGET | change
        return True

    monkeypatch.setattr(server_module.gui_approval, "confirm_operation", confirm)
    events = drain_stream(_call_close(server, rpc_id=1, capabilities={}), 2)
    error = events[0]["result"]["structuredContent"]["error"]
    assert error["code"] == protocol.CONSENT_DENIED
    assert error["details"] == {"reason": "target_changed"}
    assert STUB_CALLS == []


@pytest.mark.parametrize(("timeout", "reason"), [(30.0, "approval_unavailable"), (0.0, "timeout")])
def test_missing_or_expired_freecad_approval_fails_closed(monkeypatch, timeout, reason):
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    monkeypatch.setattr(server_module, "_APPROVAL_TIMEOUT_S", timeout)
    monkeypatch.setattr(server_module.gui_approval, "confirm_operation", _confirm_operation)
    events = drain_stream(_call_close(server, rpc_id=1, capabilities={}), 2)
    error = events[0]["result"]["structuredContent"]["error"]
    assert error["code"] == protocol.CONSENT_DENIED
    assert error["details"] == {"reason": reason}
    assert STUB_CALLS == []


def test_blocking_disconnect_cancels_pending_approval(monkeypatch):
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    entered = threading.Event()

    def confirm(*_args, cancel_event, **_kwargs):
        entered.set()
        assert cancel_event.wait(timeout=3)
        return True  # A raced approval must still lose to cancellation.

    monkeypatch.setattr(server_module.gui_approval, "confirm_operation", confirm)
    stream = _call_close(server, rpc_id=1, capabilities={})
    assert entered.wait(timeout=3)
    stream.on_disconnect()
    events = drain_stream(stream, 2)
    error = events[0]["result"]["structuredContent"]["error"]
    assert error["code"] == protocol.CONSENT_DENIED
    assert error["details"] == {"reason": "cancelled"}
    assert STUB_CALLS == []


def test_export_task_cancellation_cancels_pending_approval(monkeypatch):
    server = make_server()
    _reset_dispatcher_for_tests()
    PREFLIGHT_RESULTS["export"] = dict(CONSENT_TARGET)
    entered = threading.Event()

    def confirm(*_args, cancel_event, **_kwargs):
        entered.set()
        assert cancel_event.wait(timeout=3)
        return True

    monkeypatch.setattr(server_module.gui_approval, "confirm_operation", confirm)
    result = dispatch(server, "tools/call", {"name": "export"}, capabilities=TASKS_CAPS)
    task_id = result["result"]["taskId"]
    assert entered.wait(timeout=3)
    dispatch(server, "tasks/cancel", {"taskId": task_id}, capabilities=TASKS_CAPS)

    record = server._task_store.get(task_id, principal=PRINCIPAL)
    assert wait_until(lambda: record.terminal)
    error = record.result["structuredContent"]["error"]
    assert error["code"] == protocol.CONSENT_DENIED
    assert error["details"] == {"reason": "cancelled"}
    assert STUB_CALLS == []


def test_server_stop_cancels_pending_approval(lifecycle, monkeypatch):
    server_module.start_server()
    server = server_module.get_server()
    install_waker()
    PREFLIGHT_RESULTS["close_document"] = dict(CONSENT_TARGET)
    entered = threading.Event()
    release = threading.Event()

    def confirm(*_args, cancel_event, **_kwargs):
        entered.set()
        assert cancel_event.wait(timeout=3)
        assert release.wait(timeout=3)
        return True

    monkeypatch.setattr(server_module.gui_approval, "confirm_operation", confirm)
    stream = _call_close(server, rpc_id=1, capabilities={})
    assert entered.wait(timeout=3)
    try:
        assert server_module.stop_server()["state"] == "draining"
        assert server.has_pending_operations()
    finally:
        release.set()
    events = drain_stream(stream, 2)
    error = events[0]["result"]["structuredContent"]["error"]
    assert error["details"] == {"reason": "cancelled"}
    assert STUB_CALLS == []
    assert wait_until(lambda: bool(GUI_CLEANUPS))
    run_gui_cleanups()
    assert server.status()["state"] == "stopped"


def test_agent_grants_and_revocation_follow_the_authenticated_session(tmp_path, monkeypatch):
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    )
    server._state = "running"
    _reset_dispatcher_for_tests()
    monkeypatch.setattr(
        server_module, "load_settings", lambda: {"show_project_trust_warning": True}
    )
    alpha = server.create_agent_session("Alpha")
    beta = server.create_agent_session("Beta")
    a_dir = tmp_path / "alpha"
    b_dir = tmp_path / "beta"
    a_dir.mkdir()
    b_dir.mkdir()
    prompts = []

    def confirm(_gui, folder, *, session_label, **kwargs):
        prompts.append((folder, session_label))
        return True, False

    monkeypatch.setattr(server_module.gui_approval, "confirm_project_folder", confirm)

    def call(session_id, method, params):
        return server.dispatch(validated_view(method, params), f"agent:{session_id}", session_id)

    granted = call(
        alpha,
        "tools/call",
        {
            "name": "request_project_folder",
            "arguments": {"path": str(a_dir), "reason": "Edit parts"},
        },
    )
    assert drain_stream(granted, 2)[0]["result"]["structuredContent"]["sessionId"] == alpha
    assert prompts == [(str(a_dir), f"Alpha ({alpha[:8]})")]

    server.approve_project_folder(str(b_dir), session_id=beta)
    with pytest.raises(protocol.ToolError) as overlapping:
        server.approve_project_folder(str(tmp_path), session_id=beta)
    assert overlapping.value.details == {"reason": "project_overlap"}

    uri = "freecad://documents"
    streams = {
        session: call(
            session, "subscriptions/listen", {"notifications": {"resourceSubscriptions": [uri]}}
        )
        for session in (alpha, beta)
    }
    for stream in streams.values():
        assert stream.events.get(timeout=0)["method"] == "notifications/subscriptions/acknowledged"

    projects = [server._current_project(session) for session in (alpha, beta)]
    ops = [
        server._register_operation(
            "export",
            kind="task",
            task_id=None,
            principal=f"agent:{project.session_id}",
            deadline_s=10,
            project=project,
        )
        for project in projects
    ]
    alpha_context, beta_context = [
        server_module._OpContext(server, operation=op, approved_target=None) for op in ops
    ]
    part = FakeDoc("AlphaPart")
    FC_STATE["documents"][part.Name] = part
    alpha_context.track_new_document(part)
    assert alpha_context.require_document(part.Name) is part
    with pytest.raises(protocol.ToolError) as foreign_doc:
        beta_context.require_document(part.Name)
    assert foreign_doc.value.code == protocol.DOCUMENT_NOT_FOUND
    with pytest.raises(protocol.ToolError) as foreign_path:
        beta_context.canonical_path(str(a_dir / "part.FCStd"))
    assert foreign_path.value.code == protocol.PATH_NOT_ALLOWED
    assert streams[alpha].events.get(timeout=0)["params"]["uri"] == uri
    with pytest.raises(queue.Empty):
        streams[beta].events.get(timeout=0)

    server.revoke_agent_session(alpha)
    assert ops[0].cancel_event.is_set()
    assert not ops[1].cancel_event.is_set()
    assert streams[alpha].events.get(timeout=0) is None
    with pytest.raises(queue.Empty):
        streams[beta].events.get(timeout=0)
    assert beta_context.canonical_path("part.FCStd") == str(b_dir / "part.FCStd")


@pytest.fixture
def named_session_pair(tmp_path):
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    )
    server._state = "running"
    sessions = []
    for label in ("alpha", "beta"):
        folder = tmp_path / label
        folder.mkdir()
        identity = server.create_agent_session(label)
        project = server.approve_project_folder(str(folder), session_id=identity)
        sessions.append((identity, folder, project))
    return server, sessions


def test_overlapping_case_alias_and_draining_grant_are_refused(named_session_pair, monkeypatch):
    from mcp_server import agent_paths

    server, ((alpha, first, scope), (beta, second, _)) = named_session_pair
    alias = first.with_name("ALPHA")
    alias.mkdir(exist_ok=True)
    ancestry = agent_paths.directory_ancestors
    monkeypatch.setattr(
        agent_paths,
        "directory_ancestors",
        lambda path: ancestry(str(first)) if path == str(alias) else ancestry(path),
    )
    with pytest.raises(protocol.ToolError) as error:
        server.approve_project_folder(str(alias), session_id=beta)
    assert error.value.details == {"reason": "project_overlap"}

    op = server._register_operation(
        "export",
        kind="task",
        task_id=None,
        principal=f"agent:{alpha}",
        deadline_s=10,
        project=scope,
    )
    server.revoke_agent_session(alpha)
    with pytest.raises(protocol.ToolError, match="draining work"):
        server.approve_project_folder(str(first), session_id=beta)
    server._remove_op(op)
    server.approve_project_folder(str(first), session_id=beta)
    assert server.project_status(beta)["projectFolders"] == [str(second), str(first)]


def test_named_sessions_reject_hard_links_and_files_owned_after_revocation(named_session_pair):
    server, ((alpha, first, scope), (beta, _, _)) = named_session_pair
    model = first / "model.FCStd"
    model.touch()
    link = first / "alias.FCStd"
    os.link(model, link)
    with pytest.raises(protocol.ToolError) as error:
        server.canonical_path(str(model), project=scope)
    assert error.value.details == {"reason": "multiple_hard_links"}
    link.unlink()

    doc = FakeDoc("Owned")
    doc.FileName = str(model)
    FC_STATE["documents"] = {doc.Name: doc}
    server.claim_opened_document(doc, scope)
    server.revoke_agent_session(alpha)
    with pytest.raises(protocol.ToolError) as owned:
        server._guard_session_file(str(model), beta)
    assert owned.value.details == {"reason": "file_owned_by_another_session"}


def test_named_session_inventory_updates_and_discovery_stay_scoped(
    tmp_path,
    monkeypatch,
    named_session_pair,
):
    server, ((alpha, first, scope_a), (beta, second, scope_b)) = named_session_pair
    uri = "freecad://documents"
    pending = []
    monkeypatch.setattr(
        server_module.QtCore.QTimer, "singleShot", lambda _delay, callback: pending.append(callback)
    )
    subs = []
    docs = []
    for session, folder, project, name in (
        (alpha, first, scope_a, "First"),
        (beta, second, scope_b, "Second"),
    ):
        doc = FakeDoc(name)
        doc.FileName = str(folder / f"{name}.FCStd")
        doc.supportedTypes = lambda: ["Part::Feature"]
        FC_STATE["documents"][name] = doc
        server.claim_opened_document(doc, project)
        docs.append(doc)
        sub = server._registry.register(
            session, 1, {"resourceSubscriptions": [uri]}, principal=f"agent:{session}"
        )
        sub.receive(timeout=0)  # acknowledgement
        subs.append(sub)
        probe = server._probe_capabilities(project, None)
        assert server._publish_capability_probe(probe, project)["supportedTypesDocument"] == name
    assert server._capability_snapshot(scope_a)["supportedTypesDocument"] == "First"
    assert server._capability_snapshot(scope_b)["supportedTypesDocument"] == "Second"

    checks = []
    in_scope = server.document_in_scope

    def record_check(doc, *, project=None):
        checks.append(doc.Name)
        return in_scope(doc, project=project)

    monkeypatch.setattr(server, "document_in_scope", record_check)
    observer = server_module._DocumentObserver(server)
    doc = docs[0]
    for _ in range(20):
        observer.slotRelabelDocument(doc)
    assert checks == []
    assert len(pending) == 1
    pending.pop()()
    assert checks == ["First"]
    assert subs[0].receive(timeout=0)["params"]["uri"] == uri
    assert subs[1].receive(timeout=0) is None
    assert server._capability_snapshot(scope_a)["supportedTypesDocument"] == "First"

    doc.FileName = str(tmp_path / "moved.FCStd")
    observer.slotFinishSaveDocument(doc, doc.FileName)
    assert server._capability_snapshot(scope_a).get("supportedTypesDocument") is None
    pending.pop()()
    assert subs[0].receive(timeout=0)["params"]["uri"] == uri
    observer.slotRelabelDocument(doc)
    pending.pop()()
    assert subs[0].receive(timeout=0) is None
    assert server._capability_snapshot(scope_b)["supportedTypesDocument"] == "Second"

    FC_STATE["documents"].pop(docs[1].Name)
    observer.slotDeletedDocument(docs[1])
    pending.pop()()
    assert subs[1].receive(timeout=0)["params"]["uri"] == uri
    assert server._capability_snapshot(scope_b).get("supportedTypesDocument") is None
    assert subs[0].receive(timeout=0) is None


def test_named_session_tasks_and_live_roots_are_isolated(named_session_pair):
    server, ((alpha, first, _), (beta, _, scope_b)) = named_session_pair
    principal_a, principal_b = f"agent:{alpha}", f"agent:{beta}"
    task = server._task_store.create("export", {}, principal=principal_a)
    subs = [
        server._registry.register(owner, 1, {"taskIds": [task.task_id]}, principal=owner)
        for owner in (principal_a, principal_b)
    ]
    for sub in subs:
        sub.receive(timeout=0)
    server._publish_task_update(task.task_id, principal_a)
    assert subs[0].receive(timeout=0)["method"] == "notifications/tasks"
    assert subs[1].receive(timeout=0) is None
    for method in ("tasks/get", "tasks/cancel"):
        request = validated_view(method, {"taskId": task.task_id}, capabilities=TASKS_CAPS)
        with pytest.raises(protocol.ProtocolError):
            server.dispatch(request, principal_b, "beta")
    server.apply_settings(server.settings | {"allowed_roots": [str(first)]})
    assert server.project_status(alpha)["projectFolders"] == [str(first)]
    assert server.project_status(beta)["projectFolders"] == []
    assert not server._request_project_is_valid(scope_b)


def test_ordinary_server_stop_still_drains_named_subscriptions(named_session_pair):
    server, ((alpha, _, _), _) = named_session_pair
    stream = server.dispatch(
        validated_view("subscriptions/listen", {"notifications": {}}),
        f"agent:{alpha}",
        "alpha",
    )
    server.stop()
    assert stream.events.get(timeout=0)["method"] == "notifications/subscriptions/acknowledged"
    assert stream.events.get(timeout=0)["result"]["resultType"] == "complete"
    assert stream.events.get(timeout=0) is None


def test_overflowed_stream_discards_pending_events_after_credential_revocation(named_session_pair):
    server, ((alpha, _, _), _) = named_session_pair
    uri = subs_module.DOCUMENTS_RESOURCE_URI
    server._registry = subs_module.SubscriptionRegistry(queue_limit=2)
    stream = server.dispatch(
        validated_view("subscriptions/listen", {"notifications": {"resourceSubscriptions": [uri]}}),
        f"agent:{alpha}",
        "alpha",
    )
    server._publish_documents_updated(alpha)
    server._publish_documents_updated(alpha)  # Overflow while the writer still holds the stream.
    assert len(server._registry) == 0
    server.revoke_agent_session(alpha)
    assert stream.events.get(timeout=0) is None


def test_named_subscription_admission_refuses_a_concurrent_stop(named_session_pair, monkeypatch):
    server, ((alpha, _, _), _) = named_session_pair
    project_for = server._project_for_principal

    def stop_after_admission(principal, **kwargs):
        project = project_for(principal, **kwargs)
        server.stop()
        return project

    monkeypatch.setattr(server, "_project_for_principal", stop_after_admission)
    with pytest.raises(protocol.ProtocolError, match=r"stopping|ended"):
        server.dispatch(
            validated_view("subscriptions/listen", {"notifications": {}}), f"agent:{alpha}", "alpha"
        )
    assert len(server._registry) == 0


@pytest.mark.parametrize("pending_directory", ["", "relative-checkpoints"])
def test_shared_recovery_keeps_active_settings_until_a_compatible_restart(
    tmp_path, pending_directory
):
    server = make_server()
    original = str(tmp_path / "existing")
    server.settings.update(recovery_enabled=False, recovery_directory=original)
    pending = server.settings | {
        "require_agent_sessions": True,
        "recovery_enabled": True,
        "recovery_directory": pending_directory,
    }

    result = server.apply_settings(pending)

    assert result == {
        "applied": [],
        "restartRequired": ["recovery_directory", "recovery_enabled", "require_agent_sessions"],
    }
    assert server.settings["recovery_directory"] == original
    assert server.settings["recovery_enabled"] is False
    result = server.apply_settings(pending | {"recovery_directory": original})
    assert result == {
        "applied": ["recovery_enabled"],
        "restartRequired": ["require_agent_sessions"],
    }


def test_named_discovery_rechecks_link_count_for_both_cached_and_pending_probes(named_session_pair):
    server, ((_, first, project), _) = named_session_pair
    model, alias = first / "model.FCStd", first / "alias.FCStd"
    model.touch()
    doc = FakeDoc("Owned")
    doc.FileName = str(model)
    doc.supportedTypes = lambda: ["Part::Feature"]
    FC_STATE["documents"] = {doc.Name: doc}
    server.claim_opened_document(doc, project)
    probe = server._probe_capabilities(project, None)
    server._publish_capability_probe(probe, project)
    assert server._capability_snapshot(project)["supportedTypesDocument"] == doc.Name

    os.link(model, alias)
    assert server._read_documents(project)["documents"] == []
    assert server._capability_snapshot(project)["supportedTypesDocument"] is None
    with pytest.raises(protocol.ToolError, match="probe document is no longer visible"):
        server._publish_capability_probe(probe, project)


def test_foreign_open_file_identity_is_checked_across_path_spellings(
    named_session_pair, monkeypatch
):
    server, ((_, first, scope), (beta, second, _)) = named_session_pair
    model, alternate = first / "Model.FCStd", second / "model.FCStd"
    model.touch()
    alternate.touch()
    doc = FakeDoc("Owned")
    doc.FileName = str(model)
    FC_STATE["documents"] = {doc.Name: doc}
    server.claim_opened_document(doc, scope)
    stat_file = os.stat

    def case_alias(path, *args, **kwargs):
        return stat_file(model if os.fspath(path) == str(alternate) else path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", case_alias)
    with pytest.raises(protocol.ToolError) as error:
        server._guard_session_file(str(alternate), beta)
    assert error.value.details == {"reason": "file_owned_by_another_session"}


def test_missing_grant_allows_disjoint_folders_but_reserves_existing_ancestor(
    tmp_path,
    named_session_pair,
):
    server, ((_, first, _), (beta, _, _)) = named_session_pair
    first.rmdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    scope = server.approve_project_folder(str(extra), session_id=beta)
    assert str(extra) in [grant.root for grant in scope.folders]
    with pytest.raises(protocol.ToolError, match="overlaps"):
        server.approve_project_folder(str(tmp_path), session_id=beta)


def test_grant_commit_accepts_removal_of_a_previously_checked_grant(
    tmp_path,
    named_session_pair,
    monkeypatch,
):
    server, ((alpha, first, _), (beta, _, _)) = named_session_pair
    extra = tmp_path / "extra"
    extra.mkdir()
    check = server.check_project_folder_available

    def check_then_remove(directory, session_id):
        checked = check(directory, session_id)
        server.revoke_project_folder(str(first), session_id=alpha)
        return checked

    monkeypatch.setattr(server, "check_project_folder_available", check_then_remove)
    scope = server.approve_project_folder(str(extra), session_id=beta)
    assert str(extra) in [grant.root for grant in scope.folders]


@pytest.mark.parametrize("remove_access", ["revoke", "narrow_roots"])
def test_owner_notifications_reconcile_grants_and_live_link_changes(
    tmp_path,
    named_session_pair,
    monkeypatch,
    remove_access,
):
    server, ((alpha, first, project), (beta, second, _)) = named_session_pair
    pending = []
    monkeypatch.setattr(
        server_module.QtCore.QTimer, "singleShot", lambda _delay, callback: pending.append(callback)
    )
    uri = subs_module.DOCUMENTS_RESOURCE_URI
    doc = FakeDoc("Owned")
    doc.FileName = str(first / "model.FCStd")
    FC_STATE["documents"] = {doc.Name: doc}
    server.claim_opened_document(doc, project)
    sub = server._registry.register(
        "alpha", 1, {"resourceSubscriptions": [uri]}, principal=f"agent:{alpha}"
    )
    other = server._registry.register(
        "beta", 1, {"resourceSubscriptions": [uri]}, principal=f"agent:{beta}"
    )
    sub.receive(timeout=0)
    other.receive(timeout=0)
    observer = server_module._DocumentObserver(server)

    # A live link can make a previously visible model leave its inventory.
    doc.Objects = [
        types.SimpleNamespace(OutList=[types.SimpleNamespace(Document=FakeDoc("Other"))])
    ]
    observer.slotRelabelDocument(doc)
    pending.pop()()
    assert sub.receive(timeout=0)["params"]["uri"] == uri
    assert not server._live_doc_entry(doc).visible_to_session
    assert other.receive(timeout=0) is None

    doc.Objects.clear()
    observer.slotRelabelDocument(doc)
    pending.pop()()
    assert sub.receive(timeout=0)["params"]["uri"] == uri
    if remove_access == "revoke":
        server.revoke_project_folder(str(first), session_id=alpha)
    else:
        server.apply_settings(server.settings | {"allowed_roots": [str(second)]})
    assert sub.receive(timeout=0)["params"]["uri"] == uri
    assert not server._live_doc_entry(doc).visible_to_session
    observer.slotRelabelDocument(doc)
    pending.pop()()
    assert sub.receive(timeout=0) is None

    if remove_access == "narrow_roots":
        server.apply_settings(server.settings | {"allowed_roots": [str(tmp_path)]})
        assert sub.receive(timeout=0)["params"]["uri"] == uri
    server.approve_project_folder(str(first), session_id=alpha)
    assert sub.receive(timeout=0)["params"]["uri"] == uri
    assert server._live_doc_entry(doc).visible_to_session
    FC_STATE["documents"].pop(doc.Name)
    observer.slotDeletedDocument(doc)
    pending.pop()()
    assert sub.receive(timeout=0)["params"]["uri"] == uri


def test_owned_document_updates_can_reschedule_after_a_timer_failure(
    named_session_pair, monkeypatch
):
    server, ((_alpha, first, project), _) = named_session_pair
    pending = []
    failed = False

    def schedule(_delay, callback):
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("scheduler unavailable")
        pending.append(callback)

    monkeypatch.setattr(server_module.QtCore.QTimer, "singleShot", schedule)
    doc = FakeDoc("Owned")
    doc.FileName = str(first / "model.FCStd")
    FC_STATE["documents"] = {doc.Name: doc}
    server.claim_opened_document(doc, project)
    observer = server_module._DocumentObserver(server)
    observer.slotRelabelDocument(doc)
    assert not server._owned_document_update_scheduled and not pending
    observer.slotRelabelDocument(doc)
    assert len(pending) == 1
    pending.pop()()
    assert not server._owned_document_updates


def test_desktop_link_updates_the_target_session_without_notifying_a_sibling(
    named_session_pair,
    monkeypatch,
):
    server, ((alpha, first, project), (beta, second, project_b)) = named_session_pair
    callbacks = []
    monkeypatch.setattr(
        server_module.QtCore.QTimer,
        "singleShot",
        lambda _delay, callback: callbacks.append(callback),
    )
    sub_a, sub_b = [
        server._registry.register(
            session,
            1,
            {"resourceSubscriptions": ["freecad://documents"]},
            principal=f"agent:{session}",
        )
        for session in (alpha, beta)
    ]
    sub_a.receive(timeout=0)
    sub_b.receive(timeout=0)

    target, sibling, source = FakeDoc("Target"), FakeDoc("Sibling"), FakeDoc("DesktopAssembly")
    for doc, folder in ((target, first), (sibling, second)):
        doc.FileName = str(folder / "model.FCStd")
        doc.supportedTypes = lambda: ["Part::Feature"]
    FC_STATE["documents"] = {doc.Name: doc for doc in (target, sibling, source)}
    server.claim_opened_document(target, project)
    server.claim_opened_document(sibling, project_b)
    sub_a.receive(timeout=0)
    sub_b.receive(timeout=0)
    for scope in (project, project_b):
        server._publish_capability_probe(server._probe_capabilities(scope, None), scope)

    part = types.SimpleNamespace(Document=target, InList=[])
    target.Objects = [part]
    desktop_link = types.SimpleNamespace(
        Document=source, getTypeIdOfProperty=lambda _name: "App::PropertyXLink"
    )
    observer = server_module._DocumentObserver(server)

    pending_probe = server._probe_capabilities(project, None)
    part.InList = [desktop_link]
    # FreeCAD emits this event on the source assembly, without a target callback.
    for _ in range(20):
        observer.slotChangedObject(desktop_link, "LinkedObject")
    assert len(callbacks) == 1
    assert server._capability_snapshot(project).get("supportedTypesDocument") is None
    with pytest.raises(server_module._ProbeLinkVisibilityPending):
        server._publish_capability_probe(pending_probe, project)
    callbacks.pop()()
    with pytest.raises(protocol.ToolError, match="changed during the probe"):
        server._publish_capability_probe(pending_probe, project)

    assert not server._read_documents(project)["documents"]
    assert server._capability_snapshot(project).get("supportedTypesDocument") is None
    assert sub_a.receive(timeout=0)["params"]["uri"] == "freecad://documents"
    assert sub_b.receive(timeout=0) is None
    assert server._capability_snapshot(project_b)["supportedTypesDocument"] == "Sibling"

    part.InList = []
    observer.slotDeletedObject(desktop_link)
    callbacks.pop()()
    assert sub_a.receive(timeout=0)["params"]["uri"] == "freecad://documents"
    assert [row["name"] for row in server._read_documents(project)["documents"]] == ["Target"]
    assert sub_b.receive(timeout=0) is None


@pytest.mark.parametrize("console_available", [True, False])
def test_folder_availability_keeps_a_foreign_path_in_operator_diagnostics(
    tmp_path,
    monkeypatch,
    named_session_pair,
    console_available,
):
    server, ((_, foreign, _), (beta, _, _)) = named_session_pair
    requested = tmp_path / "requested"
    requested.mkdir()

    def unavailable(directory, other_folders):
        assert directory == str(requested)
        assert str(foreign) in other_folders
        raise PermissionError(13, "Permission denied", str(foreign))

    monkeypatch.setattr(server_module, "folders_overlap", unavailable)
    if not console_available:

        def refused_warning(_message):
            raise RuntimeError("Console closed")

        monkeypatch.setattr(FakeConsole, "PrintWarning", refused_warning)
    _reset_dispatcher_for_tests()
    stream = server.dispatch(
        validated_view(
            "tools/call",
            {
                "name": "request_project_folder",
                "arguments": {"path": str(requested), "reason": "Work on the requested project"},
            },
        ),
        f"agent:{beta}",
        "beta",
    )
    result = drain_stream(stream, 2)[0]["result"]
    error = result["structuredContent"]["error"]
    assert error["details"] == {"reason": "folder_identity_unavailable"}
    assert str(foreign) not in str(result)
    assert any(str(foreign) in message for message in FakeConsole.messages) is console_available


def test_missing_grant_reserves_an_identity_alias_of_its_existing_parent(
    tmp_path,
    monkeypatch,
    named_session_pair,
):
    from mcp_server import agent_paths

    server, ((alpha, _, _), (beta, _, _)) = named_session_pair
    parent, alias = tmp_path / "parent", tmp_path / "alias"
    parent.mkdir()
    alias.mkdir()
    granted = parent / "workspace"
    granted.mkdir()
    server.approve_project_folder(str(granted), session_id=alpha)
    granted.rmdir()
    ancestors = agent_paths.directory_ancestors
    nearest = agent_paths._nearest_existing_directory
    fallback = []

    def same_identity(path):
        return ancestors(str(parent)) if path == str(alias) else ancestors(path)

    def record_fallback(path):
        fallback.append(path)
        return nearest(path)

    monkeypatch.setattr(agent_paths, "directory_ancestors", same_identity)
    monkeypatch.setattr(agent_paths, "_nearest_existing_directory", record_fallback)
    with pytest.raises(protocol.ToolError) as error:
        server.approve_project_folder(str(alias), session_id=beta)
    assert error.value.details == {"reason": "project_overlap"}
    assert str(granted) in fallback


def test_removing_dynamic_link_restores_the_source_owner_inventory(named_session_pair, monkeypatch):
    server, ((alpha, first, scope), _) = named_session_pair
    callbacks = []
    monkeypatch.setattr(
        server_module.QtCore.QTimer,
        "singleShot",
        lambda _delay, callback: callbacks.append(callback),
    )
    source = FakeDoc("OwnedAssembly")
    source.FileName = str(first / "assembly.FCStd")
    desktop = FakeDoc("DesktopTarget")
    FC_STATE["documents"] = {doc.Name: doc for doc in (source, desktop)}
    server.claim_opened_document(source, scope)
    sub = server._registry.register(
        "alpha", 1, {"resourceSubscriptions": ["freecad://documents"]}, principal=f"agent:{alpha}"
    )
    sub.receive(timeout=0)
    observer = server_module._DocumentObserver(server)
    holder = types.SimpleNamespace(
        Document=source, OutList=[types.SimpleNamespace(Document=desktop)]
    )
    source.Objects = [holder]
    observer.slotChangedObject(holder, "TemporaryReference")
    callbacks.pop()()
    assert sub.receive(timeout=0)["params"]["uri"] == "freecad://documents"
    assert server._read_documents(scope)["documents"] == []

    # Native FreeCAD may emit only the dynamic-property removal callback.
    observer.slotRemoveDynamicProperty(holder, "TemporaryReference")
    holder.OutList = []
    callbacks.pop()()
    assert sub.receive(timeout=0)["params"]["uri"] == "freecad://documents"
    assert [row["name"] for row in server._read_documents(scope)["documents"]] == ["OwnedAssembly"]


@pytest.mark.parametrize("sibling_job", ["activation", "unrelated_object", "cross_document_link"])
def test_named_refresh_checks_link_changes_without_rejecting_unrelated_work(
    named_session_pair,
    monkeypatch,
    sibling_job,
):
    server, ((alpha, first, scope_a), (_, second, scope_b)) = named_session_pair
    for name, folder, scope in (("Alpha", first, scope_a), ("Beta", second, scope_b)):
        doc = FakeDoc(name)
        doc.FileName = str(folder / "model.FCStd")
        doc.supportedTypes = lambda: ["Part::Feature"]
        FC_STATE["documents"][name] = doc
        server.claim_opened_document(doc, scope)
    alpha_doc, beta_doc = (FC_STATE["documents"][name] for name in ("Alpha", "Beta"))
    observer = server_module._DocumentObserver(server)
    calls = []

    def dispatch_then_edit(fn, **_kwargs):
        calls.append(fn)
        outcome = gui_dispatch.Outcome(value=fn())
        if len(calls) == 1:
            # The probe is still private even after the GUI callable returned.
            assert server._require_agent_session(alpha).discovery.probe is None
            if sibling_job == "unrelated_object":
                observer.slotCreatedObject(types.SimpleNamespace(Document=beta_doc))
            if sibling_job == "cross_document_link":
                link = types.SimpleNamespace(
                    Document=beta_doc, getTypeIdOfProperty=lambda _name: "App::PropertyXLink"
                )
                alpha_doc.Objects = [types.SimpleNamespace(InList=[link])]
                observer.slotChangedObject(link, "Reference")
            observer.slotActivateDocument(beta_doc)
            observer.slotActivateDocument(alpha_doc)  # Restore the active model after a Beta edit.
        return outcome

    monkeypatch.setattr(gui_dispatch, "dispatch_to_gui", dispatch_then_edit)
    reply = server.dispatch(
        validated_view("server/discover", {"refresh": True}), f"agent:{alpha}", "alpha"
    )["result"]
    if sibling_job == "cross_document_link":
        assert reply["refreshError"]["code"] == protocol.VALIDATION_FAILED
        assert reply["supportedTypesDocument"] is None
        assert server._require_agent_session(alpha).discovery.probe is None
    else:
        assert reply["refreshError"] is None
        assert reply["supportedTypesDocument"] == "Alpha"
        assert server._capability_snapshot(scope_a)["supportedTypesDocument"] == "Alpha"
    assert len(calls) == (1 if sibling_job == "activation" else 2)


def test_rejected_named_refresh_keeps_its_last_successful_cache(named_session_pair, monkeypatch):
    server, ((alpha, first, scope), _) = named_session_pair
    old, fresh = FakeDoc("Old"), FakeDoc("Fresh")
    for doc in (old, fresh):
        doc.FileName = str(first / f"{doc.Name}.FCStd")
        doc.supportedTypes = lambda: ["Part::Feature"]
        FC_STATE["documents"][doc.Name] = doc
        server.claim_opened_document(doc, scope)
    server._publish_capability_probe(server._probe_capabilities(scope, old.Name), scope)
    observer = server_module._DocumentObserver(server)

    def dispatch_then_relabel(fn, **_kwargs):
        outcome = gui_dispatch.Outcome(value=fn())
        observer.slotRelabelDocument(old)
        server._flush_owned_document_updates()
        return outcome

    monkeypatch.setattr(gui_dispatch, "dispatch_to_gui", dispatch_then_relabel)
    result = server.dispatch(
        validated_view("server/discover", {"refresh": True, "document": "Fresh"}),
        f"agent:{alpha}",
        "alpha",
    )["result"]
    assert result["refreshError"]["code"] == protocol.VALIDATION_FAILED
    assert result["supportedTypesDocument"] == "Old"
    assert server._capability_snapshot(scope)["supportedTypesDocument"] == "Old"


def test_desktop_placement_and_shape_edits_do_not_request_a_link_visibility_scan(
    named_session_pair,
    monkeypatch,
):
    server, _ = named_session_pair
    callbacks = []
    monkeypatch.setattr(
        server_module.QtCore.QTimer,
        "singleShot",
        lambda _delay, callback: callbacks.append(callback),
    )
    desktop = FakeDoc("Desktop")
    native_types = {"Placement": "App::PropertyPlacement", "Shape": "Part::PropertyPartShape"}
    obj = types.SimpleNamespace(Document=desktop, getTypeIdOfProperty=native_types.__getitem__)
    observer = server_module._DocumentObserver(server)
    observer.slotChangedObject(obj, "Placement")
    observer.slotChangedObject(obj, "Shape")
    assert callbacks == []
    assert server._link_visibility_epoch == server._checked_link_visibility_epoch


@pytest.mark.parametrize("entrypoint", ["server/discover", "discover_capabilities"])
def test_timed_out_named_refresh_cannot_replace_the_cache(
    named_session_pair,
    monkeypatch,
    entrypoint,
):
    server, ((alpha, first, scope), _) = named_session_pair
    old, delayed = FakeDoc("Old"), FakeDoc("Delayed")
    for doc in (old, delayed):
        doc.FileName = str(first / f"{doc.Name}.FCStd")
        doc.supportedTypes = lambda: ["Part::Feature"]
        FC_STATE["documents"][doc.Name] = doc
        server.claim_opened_document(doc, scope)
    probe_types = server._probe_capabilities
    server._publish_capability_probe(probe_types(scope, old.Name), scope)
    entered, release = threading.Event(), threading.Event()
    waker = _reset_dispatcher_for_tests()

    def blocked_probe(project, document):
        entered.set()
        assert release.wait(timeout=5.0)
        return probe_types(project, document)

    monkeypatch.setattr(server, "_probe_capabilities", blocked_probe)
    monkeypatch.setattr(server_module, "_PREFLIGHT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(server_module, "_deadline_for", lambda *_args: 0.05)
    try:
        if entrypoint == "server/discover":
            result = server.dispatch(
                validated_view("server/discover", {"refresh": True, "document": "Delayed"}),
                f"agent:{alpha}",
                "alpha",
            )["result"]
            assert result["refreshError"]["code"] == protocol.GUI_DISPATCH_STUCK
            assert result["supportedTypesDocument"] == "Old"
        else:
            stream = server.dispatch(
                validated_view(
                    "tools/call",
                    {
                        "name": "discover_capabilities",
                        "arguments": {"refresh": True},
                    },
                ),
                f"agent:{alpha}",
                "alpha",
            )
            result = drain_stream(stream, 2)[0]["result"]
            assert result["structuredContent"]["error"]["code"] == protocol.GUI_DISPATCH_STUCK
        assert entered.is_set()
    finally:
        release.set()
        waker.join()
    assert server._capability_snapshot(scope)["supportedTypesDocument"] == "Old"


def test_grant_ancestry_preserves_unavailable_grant_root_for_local_diagnostics(
    tmp_path,
    monkeypatch,
):
    from mcp_server import agent_paths

    requested = tmp_path / "requested"
    requested.mkdir()
    foreign = tmp_path / "parent" / "foreign"
    ancestors = agent_paths.directory_ancestors

    def verify(path):
        if path == str(foreign):
            raise PermissionError(13, "Parent not available", str(foreign.parent))
        return ancestors(path)

    monkeypatch.setattr(agent_paths, "directory_ancestors", verify)
    with pytest.raises(OSError) as error:
        agent_paths.folders_overlap(str(requested), {str(foreign)})
    assert error.value.filename == str(foreign)


def test_revoked_named_session_cannot_open_another_subscription(named_session_pair):
    server, ((alpha, _, _), _) = named_session_pair
    server.revoke_agent_session(alpha)
    with pytest.raises(protocol.ProtocolError, match="The agent session has ended"):
        server.dispatch(
            validated_view("subscriptions/listen", {"notifications": {}}), f"agent:{alpha}", "alpha"
        )


@pytest.mark.parametrize(
    ("entrypoint", "relink"),
    [("server/discover", True), ("discover_capabilities", True), ("server/discover", False)],
)
def test_refresh_uses_the_sources_checked_visibility_instead_of_the_old_baseline(
    named_session_pair,
    monkeypatch,
    entrypoint,
    relink,
):
    server, ((alpha, first, scope), _) = named_session_pair
    old, fresh, desktop = (FakeDoc(name) for name in ("Old", "Fresh", "Desktop"))
    FC_STATE["documents"] = {doc.Name: doc for doc in (old, fresh, desktop)}
    for doc in (old, fresh):
        doc.FileName = str(first / f"{doc.Name}.FCStd")
        doc.supportedTypes = lambda: ["Part::Feature"]
        server.claim_opened_document(doc, scope)

    observer = server_module._DocumentObserver(server)
    link = types.SimpleNamespace(
        Document=desktop, getTypeIdOfProperty=lambda _: "App::PropertyXLink"
    )
    part = types.SimpleNamespace(InList=[link])
    fresh.Objects = [part]
    observer.slotChangedObject(link, "Reference")
    server._flush_owned_document_updates()
    assert not server._live_doc_entry(fresh).visible_to_session
    server._publish_capability_probe(server._probe_capabilities(scope, old.Name), scope)

    part.InList = []
    observer.slotChangedObject(link, "Reference")
    calls = []

    def probe_then_reconcile(fn, **_kwargs):
        calls.append(fn)
        value = fn()
        if len(calls) == 1:
            assert value.snapshot["supportedTypesDocument"] == "Fresh"
            if relink:
                part.InList = [link]
                observer.slotChangedObject(link, "Reference")
            if entrypoint == "discover_capabilities" or not relink:
                server._flush_owned_document_updates()
        return gui_dispatch.Outcome(value=value)

    monkeypatch.setattr(gui_dispatch, "dispatch_to_gui", probe_then_reconcile)
    if entrypoint == "server/discover":
        response = server.dispatch(
            validated_view("server/discover", {"document": "Fresh", "refresh": True}),
            f"agent:{alpha}",
            "alpha",
        )["result"]
        if relink:
            assert response["refreshError"]["code"] == protocol.CONSENT_DENIED
            assert response["supportedTypesDocument"] == "Old"
        else:
            assert response["refreshError"] is None
            assert response["supportedTypesDocument"] == "Fresh"
    else:
        stream = server.dispatch(
            validated_view(
                "tools/call",
                {
                    "name": "discover_capabilities",
                    "arguments": {"refresh": True},
                },
            ),
            f"agent:{alpha}",
            "alpha",
        )
        result = drain_stream(stream, 2)[0]["result"]
        error = result["structuredContent"]["error"]
        assert error["code"] == protocol.CONSENT_DENIED
        assert error["details"] == {"reason": "project_changed"}
    assert server._capability_snapshot(scope)["supportedTypesDocument"] == (
        "Old" if relink else "Fresh"
    )


@pytest.mark.parametrize(
    "pending_result", ["deadline", "no_budget", "failed_flush", "new_link_event"]
)
def test_link_recheck_stays_bounded_and_keeps_the_previous_cache(
    named_session_pair,
    monkeypatch,
    pending_result,
):
    server, ((alpha, first, scope), (_, _, _)) = named_session_pair
    old, fresh, desktop = (FakeDoc(name) for name in ("Old", "Fresh", "Desktop"))
    FC_STATE["documents"] = {doc.Name: doc for doc in (old, fresh, desktop)}
    for doc in (old, fresh):
        doc.FileName = str(first / f"{doc.Name}.FCStd")
        doc.supportedTypes = lambda: ["Part::Feature"]
        server.claim_opened_document(doc, scope)
    server._publish_capability_probe(server._probe_capabilities(scope, old.Name), scope)
    previous = server._require_agent_session(alpha).discovery.probe
    observer = server_module._DocumentObserver(server)
    now = [100.0]
    monkeypatch.setattr(server, "_clock", lambda: now[0])
    monkeypatch.setattr(server_module, "_PREFLIGHT_TIMEOUT_S", 1.0)
    calls = []

    def dispatch_with_link_events(fn, **_kwargs):
        calls.append(fn)
        if len(calls) == 2 and pending_result == "failed_flush":
            return gui_dispatch.Outcome(error="visibility check failed")
        result = fn()
        observer.slotCreatedObject(types.SimpleNamespace(Document=desktop))
        if pending_result == "deadline":
            now[0] += 1.0
        if pending_result == "no_budget":
            now[0] += 0.95
        return gui_dispatch.Outcome(value=result)

    monkeypatch.setattr(gui_dispatch, "dispatch_to_gui", dispatch_with_link_events)
    payload, error = server._refresh_capabilities("Fresh", project=scope)
    assert payload == {}
    assert error["code"] == (
        protocol.GUI_DISPATCH_FAILED
        if pending_result == "failed_flush"
        else protocol.VALIDATION_FAILED
    )
    if pending_result in {"deadline", "no_budget"}:
        assert error["details"] == {"reason": "deadline_exceeded"}
    assert len(calls) == (1 if pending_result in {"deadline", "no_budget"} else 2)
    assert server._require_agent_session(alpha).discovery.probe is previous
    server._flush_owned_document_updates()
    assert server._capability_snapshot(scope)["supportedTypesDocument"] == "Old"


@pytest.mark.parametrize("activate_replacement", [False, True])
@pytest.mark.parametrize("refresh_replacement", [False, True])
@pytest.mark.parametrize("same_instance", [False, True], ids=["reopen", "revert"])
def test_same_name_document_updates_follow_the_probed_lifetime(
    named_session_pair,
    activate_replacement,
    refresh_replacement,
    same_instance,
):
    server, ((alpha, folder, scope), _) = named_session_pair
    observer = server_module._DocumentObserver(server)

    def open_model(path, type_id):
        doc = FakeDoc("Model")
        doc.FileName = str(folder / path)
        doc.supportedTypes = lambda: [type_id]
        FC_STATE["documents"][doc.Name] = doc
        observer.slotCreatedDocument(doc)
        server.claim_opened_document(doc, scope)
        return doc

    old = open_model("old.FCStd", "Part::Box")
    server._flush_owned_document_updates()
    cache = server._require_agent_session(alpha).discovery
    server._publish_capability_probe(server._probe_capabilities(scope, old.Name), scope)
    old_entry = server._live_doc_entry(old)
    assert cache.probe.source_entry is old_entry

    if same_instance:
        # File > Revert keeps the native document object and replaces its contents.
        observer.slotDeletedDocument(old)
        assert server._read_documents(scope)["documents"] == []
        replacement = old
        replacement.supportedTypes = lambda: ["Part::Sphere"]
        observer.slotCreatedDocument(replacement)
    else:
        FC_STATE["documents"].pop(old.Name)
        observer.slotDeletedDocument(old)
        replacement = open_model("replacement.FCStd", "Part::Sphere")
    if activate_replacement:
        observer.slotActivateDocument(replacement)
    current_entry = server._live_doc_entry(replacement)
    assert current_entry.uid != old_entry.uid
    assert current_entry.generation > old_entry.generation
    assert server.require_document(replacement.Name, project=scope) is replacement
    assert server._capability_snapshot(scope)["supportedTypesDocument"] is None
    if refresh_replacement:
        probe = server._probe_capabilities(scope, replacement.Name)
        server._publish_capability_probe(probe, scope)

    server._flush_owned_document_updates()
    assert not old_entry.visible_to_session
    assert current_entry.visible_to_session

    if refresh_replacement:
        assert cache.probe is probe
        assert server._capability_snapshot(scope)["supportedTypes"] == ["Part::Sphere"]
    else:
        assert cache.probe is None
        assert server._capability_snapshot(scope).get("supportedTypesDocument") is None


def test_revert_starts_a_new_document_lifetime_in_shared_mode():
    server = make_server()
    observer = server_module._DocumentObserver(server)
    doc = FakeDoc("Model")
    FC_STATE["documents"][doc.Name] = doc
    observer.slotCreatedDocument(doc)
    uid = server.document_identity(doc)
    observer.slotDeletedDocument(doc)
    observer.slotCreatedDocument(doc)
    assert server.document_identity(doc) != uid


def test_close_and_flush_rejects_stale_identity_and_preserves_generation(named_session_pair):
    server, ((_, folder, scope), _) = named_session_pair
    observer = server_module._DocumentObserver(server)
    old = FakeDoc("Model")
    old.FileName = str(folder / "model.FCStd")
    FC_STATE["documents"][old.Name] = old
    observer.slotCreatedDocument(old)
    server.claim_opened_document(old, scope)
    # Advance the generation enough to detect a reset across reopening.
    observer.slotBeforeRecomputeDocument(old)
    observer.slotRecomputedDocument(old)
    previous_generation = server.document_generation(old)

    del FC_STATE["documents"][old.Name]
    observer.slotDeletedDocument(old)
    server._flush_owned_document_updates()

    with pytest.raises(protocol.ToolError, match="no longer the current instance"):
        server.document_identity(old)

    reopened = FakeDoc(old.Name)
    FC_STATE["documents"][reopened.Name] = reopened
    observer.slotCreatedDocument(reopened)
    assert server.document_generation(reopened) > previous_generation


def test_retired_open_document_blocks_only_its_own_file(named_session_pair):
    server, ((_, folder, owner), (_, other_folder, sibling)) = named_session_pair
    doc = FakeDoc("RetiringModel")
    doc.FileName = str(folder / "model.FCStd")
    FC_STATE["documents"][doc.Name] = doc
    server.claim_opened_document(doc, owner)
    server_module._DocumentObserver(server).slotDeletedDocument(doc)

    unrelated = str(other_folder / "part.FCStd")
    assert server.canonical_path(unrelated, project=sibling) == unrelated
    with pytest.raises(protocol.ToolError) as refusal:
        server.canonical_path(doc.FileName, project=owner)
    assert refusal.value.code == protocol.PATH_NOT_ALLOWED
    assert refusal.value.details == {"reason": "file_owned_by_another_session"}
    assert doc.Name not in refusal.value.message


@pytest.mark.parametrize("entrypoint", ["server/discover", "discover_capabilities"])
@pytest.mark.parametrize("deferred_link_check", [False, True])
def test_deadline_during_source_check_refuses_cache_publication(
    named_session_pair,
    monkeypatch,
    entrypoint,
    deferred_link_check,
):
    server, ((alpha, folder, scope), _) = named_session_pair
    old, fresh = FakeDoc("Old"), FakeDoc("Fresh")
    FC_STATE["documents"] = {doc.Name: doc for doc in (old, fresh)}
    for doc in (old, fresh):
        doc.FileName = str(folder / f"{doc.Name}.FCStd")
        doc.supportedTypes = lambda: ["Part::Feature"]
        server.claim_opened_document(doc, scope)
    server._publish_capability_probe(server._probe_capabilities(scope, old.Name), scope)
    cache = server._require_agent_session(alpha).discovery
    previous = cache.probe

    now = [100.0]
    monkeypatch.setattr(server, "_clock", lambda: now[0])
    monkeypatch.setattr(server_module, "_PREFLIGHT_TIMEOUT_S", 1.0)
    monkeypatch.setattr(server_module, "_deadline_for", lambda *_args: 1.0)
    checks = []
    source_in_scope = server._capability_source_in_scope

    def check_source(snapshot, source_path, *args, **kwargs):
        visible = source_in_scope(snapshot, source_path, *args, **kwargs)
        if source_path == fresh.FileName:
            checks.append(source_path)
            if not deferred_link_check or len(checks) == 2:
                now[0] += 1.0
        return visible

    def dispatch_then_link_event(fn, **kwargs):
        value = fn()
        if deferred_link_check and isinstance(value, server_module._CapabilityProbe):
            server._queue_link_visibility_check()
        outcome = gui_dispatch.Outcome(value=value)
        on_finished = kwargs.get("on_finished")
        if on_finished is not None:
            on_finished(outcome)
        return outcome

    monkeypatch.setattr(server, "_capability_source_in_scope", check_source)
    monkeypatch.setattr(gui_dispatch, "dispatch_to_gui", dispatch_then_link_event)
    if entrypoint == "server/discover":
        reply = server.dispatch(
            validated_view("server/discover", {"document": "Fresh", "refresh": True}),
            f"agent:{alpha}",
            "alpha",
        )["result"]
        error = reply["refreshError"]
        assert reply["supportedTypesDocument"] == "Old"
    else:
        stream = server.dispatch(
            validated_view(
                "tools/call", {"name": "discover_capabilities", "arguments": {"refresh": True}}
            ),
            f"agent:{alpha}",
            "alpha",
        )
        error = drain_stream(stream, 2)[0]["result"]["structuredContent"]["error"]
    assert error["code"] == protocol.VALIDATION_FAILED
    assert error["details"] == {"reason": "deadline_exceeded"}
    assert len(checks) == (2 if deferred_link_check else 1)
    assert cache.probe is previous


@pytest.mark.parametrize("refusal", ["cancelled", "draining"])
def test_discovery_tool_refuses_publication_after_gui_completion(
    named_session_pair,
    monkeypatch,
    refusal,
):
    server, ((alpha, folder, scope), _) = named_session_pair
    doc = FakeDoc("Model")
    doc.FileName = str(folder / "model.FCStd")
    doc.supportedTypes = lambda: ["Part::Box"]
    FC_STATE["documents"] = {doc.Name: doc}
    server.claim_opened_document(doc, scope)
    cache = server._require_agent_session(alpha).discovery
    server._publish_capability_probe(server._probe_capabilities(scope, doc.Name), scope)
    previous = cache.probe
    doc.supportedTypes = lambda: ["Part::Sphere"]
    server._bound = True

    def dispatch_then_refuse(fn, *, cancel_event, on_finished, **_kwargs):
        outcome = gui_dispatch.Outcome(value=fn())
        on_finished(outcome)
        if refusal == "cancelled":
            cancel_event.set()
        else:
            # Hold shutdown in the draining phase until the worker attempts publication.
            server._state = "draining"
        return outcome

    monkeypatch.setattr(gui_dispatch, "dispatch_to_gui", dispatch_then_refuse)
    stream = server.dispatch(
        validated_view(
            "tools/call", {"name": "discover_capabilities", "arguments": {"refresh": True}}
        ),
        f"agent:{alpha}",
        "alpha",
    )
    error = drain_stream(stream, 2)[0]["result"]["structuredContent"]["error"]
    if refusal == "cancelled":
        assert error["code"] == protocol.CONSENT_DENIED
        assert error["details"] == {"reason": "cancelled"}
    else:
        assert error["code"] == protocol.GUI_DISPATCH_FAILED
        assert "draining" in error["message"]
    assert cache.probe is previous


@pytest.mark.parametrize("entrypoint", ["server/discover", "discover_capabilities"])
def test_shared_discovery_cannot_publish_after_stop_during_source_check(
    lifecycle, monkeypatch, entrypoint
):
    model = FakeDoc("Model")
    model.supportedTypes = lambda: ["Part::Box"]
    FC_STATE["documents"] = {model.Name: model}
    FC_STATE["active_document"] = model
    server_module.start_server()
    server = server_module.get_server()
    waker = install_waker()
    previous = server._static_capabilities
    model.supportedTypes = lambda: ["Part::Sphere"]
    entered, release = threading.Event(), threading.Event()
    check_source = server._capability_source_in_scope

    def wait_for_stop(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5.0)
        return check_source(*args, **kwargs)

    def refresh():
        if entrypoint == "server/discover":
            reply = dispatch(server, entrypoint, {"refresh": True})["result"]
            return reply["refreshError"]
        stream = dispatch(
            server,
            "tools/call",
            {"name": entrypoint, "arguments": {"refresh": True}},
        )
        result = drain_stream(stream, 2)[0]["result"]
        return result["structuredContent"].get("error")

    monkeypatch.setattr(server, "_capability_source_in_scope", wait_for_stop)
    with ThreadPoolExecutor(max_workers=1) as executor:
        response = executor.submit(refresh)
        try:
            assert entered.wait(timeout=5.0)
            assert server.pending_operation_count() == 1  # The publication scope is still active.
            assert server_module.stop_server()["state"] == "draining"
        finally:
            release.set()
        error = response.result(timeout=5.0)

    assert error["code"] == protocol.GUI_DISPATCH_FAILED
    assert error["details"] == {"reason": "server_not_running"}
    assert server._static_capabilities is previous
    waker.join()
    run_gui_cleanups()
    assert server.status()["state"] == "stopped"


def test_persisted_folder_storage_failure_keeps_live_and_saved_state_consistent(
    tmp_path, monkeypatch
):
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]},
        settings_path=tmp_path / "test-settings.json",
    )
    server._state = "running"
    session = server.create_agent_session("Keep my project")
    server.approve_project_folder(str(tmp_path), session_id=session)
    server.set_agent_session_persistent(session, True)
    token = server.agent_session_token(session)

    def fail(_records, **_kwargs):
        raise server_module.SettingsError("The profile is temporarily read-only.")

    with monkeypatch.context() as patch:
        patch.setattr(server._agent_store, "save", fail)
        for change in (
            lambda: server.set_agent_session_persistent(session, False),
            lambda: server.revoke_project_folder(str(tmp_path), session_id=session),
        ):
            with pytest.raises(protocol.ToolError) as excinfo:
                change()
            assert excinfo.value.details == {"reason": "session_storage"}
            assert server.agent_session_is_persistent(session)
            assert server.project_status(session)["projectFolders"] == [str(tmp_path)]
            assert server._authenticate_agent(token.encode()) == f"agent:{session}"

    server.revoke_agent_session(session)
    assert server._authenticate_agent(token.encode()) is None
    assert server._agent_store.load() == []


def test_unwritable_store_cannot_keep_a_locally_revoked_session_active(tmp_path, monkeypatch):
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    server = server_module.Server(settings=settings, settings_path=tmp_path / "settings.json")
    server._state = "running"
    identity = server.create_agent_session("Saved seat")
    other = server.create_agent_session("Temporary seat")
    server.set_agent_session_persistent(identity, True)
    token = server.agent_session_token(identity)
    principal = f"agent:{identity}"
    operation = server._register_operation(
        "export",
        kind="task",
        task_id=None,
        principal=principal,
        deadline_s=10,
        project=server._current_project(identity),
    )
    stream = server.dispatch(
        validated_view("subscriptions/listen", {"notifications": {}}), principal, "saved"
    )

    def fail(_records, **_kwargs):
        raise server_module.SettingsError("The profile is temporarily read-only.")

    with monkeypatch.context() as patch:
        patch.setattr(server._agent_store, "save", fail)
        with pytest.raises(protocol.ToolError, match="was revoked in this running server"):
            server.revoke_agent_session(identity)
    assert operation.cancel_event.is_set()
    assert stream.events.get(timeout=0) is None
    assert server._authenticate_agent(token.encode()) is None
    assert server.agent_sessions() == [(other, "Temporary seat")]
    assert [record.session_id for record in server._agent_store.load()] == [identity]
    server.set_agent_session_persistent(other, True)
    assert [record.session_id for record in server._agent_store.load()] == [other]


def test_persisted_grants_can_reopen_without_a_working_folder(tmp_path):
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    config = tmp_path / "test-settings.json"
    server = server_module.Server(settings=settings, settings_path=config)
    server._state = "running"
    session = server.create_agent_session("Keep my project")
    first, second = tmp_path / "first", tmp_path / "second"
    for path in (first, second):
        path.mkdir()
        server.approve_project_folder(str(path), session_id=session)
    server.set_agent_session_persistent(session, True)
    server.revoke_project_folder(str(first), session_id=session)

    restored = server_module.Server(settings=settings, settings_path=config)
    restored._restore_agent_sessions()
    assert restored.project_status(session) == {
        "projectRoot": None,
        "projectFolders": [str(second)],
    }
    scope = restored._current_project(session)
    ctx = server_module._ProjectContext(restored, scope)
    assert ctx.canonical_path(str(second / "part.FCStd")) == str(second / "part.FCStd")
    with pytest.raises(protocol.ToolError, match="Select a working folder"):
        ctx.canonical_path("part.FCStd")


@pytest.mark.parametrize("trigger", ["stream", "sweep", "local_revoke"])
def test_stale_profile_instance_retires_live_work_and_streams(tmp_path, trigger):
    config = tmp_path / "settings.json"
    server = server_module.Server(settings={"require_agent_sessions": True}, settings_path=config)
    server._state = "running"
    session = server.create_agent_session("Project seat")
    temporary = server.create_agent_session("Temporary seat")
    server.set_agent_session_persistent(session, True)
    old_token = server.agent_session_token(session)
    temporary_token = server.agent_session_token(temporary)
    streams = {}
    operations = {}
    for identity in (session, temporary):
        principal = f"agent:{identity}"
        streams[identity] = server.dispatch(
            validated_view(
                "subscriptions/listen",
                {"notifications": {"resourceSubscriptions": ["freecad://documents"]}},
            ),
            principal,
            identity,
        )
        streams[identity].events.get(timeout=0)
        operations[identity] = server._register_operation(
            "export",
            kind="task",
            task_id=None,
            principal=principal,
            deadline_s=10,
            project=server._current_project(identity),
        )
        server._publish_documents_updated(identity)

    other_store = server_module.AgentSessionStore(config)
    assert [record.session_id for record in other_store.load()] == [session]
    other_store.save([])

    if trigger == "sweep":
        server._service_actions()
    elif trigger == "local_revoke":
        with pytest.raises(protocol.ToolError) as error:
            server.revoke_agent_session(session)
        assert error.value.details == {"reason": "session_storage"}
        assert operations[session].cancel_event.is_set()
    assert streams[session].events.get(timeout=0) is None
    assert operations[session].cancel_event.is_set()
    assert streams[temporary].events.get(timeout=0)["params"]["uri"] == "freecad://documents"
    assert not operations[temporary].cancel_event.is_set()
    assert server._authenticate_agent(temporary_token.encode()) == f"agent:{temporary}"
    assert server._authenticate_agent(old_token.encode()) is None
    assert not server._agent_principal_is_live(f"agent:{session}")
    with pytest.raises(protocol.ProtocolError):
        server._project_for_principal(f"agent:{session}")
    other_session = server.create_agent_session("New seat")
    with pytest.raises(protocol.ToolError) as excinfo:
        server.set_agent_session_persistent(other_session, True)
    assert excinfo.value.details == {"reason": "session_storage"}
    assert not server.agent_session_is_persistent(other_session)
    assert other_store.load() == []


def test_unavailable_stamp_after_persistence_cannot_acknowledge_revocation(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    settings = {"require_agent_sessions": True}
    server = server_module.Server(settings=settings, settings_path=config)
    server._state = "running"
    session = server.create_agent_session("Project seat")
    token = server.agent_session_token(session)
    store = server._agent_store
    real_stamp = store._current_stamp
    failed = False

    def fail_after_replacement():
        nonlocal failed
        if store.path.exists() and not failed:
            failed = True
            raise PermissionError("The committed file cannot be identified.")
        return real_stamp()

    monkeypatch.setattr(store, "_current_stamp", fail_after_replacement)
    server.set_agent_session_persistent(session, True)
    assert failed and server.agent_session_is_persistent(session)
    server._service_actions()
    assert server._authenticate_agent(token.encode()) is None
    with pytest.raises(protocol.ToolError) as error:
        server.revoke_agent_session(session)
    assert error.value.details == {"reason": "session_storage"}

    recovered = server_module.Server(settings=settings, settings_path=config)
    recovered._restore_agent_sessions()
    recovered._state = "running"
    assert recovered._authenticate_agent(token.encode()) == f"agent:{session}"
    recovered.revoke_agent_session(session)
    assert store.load() == []


def test_lock_cleanup_failure_after_opt_in_still_allows_durable_revocation(tmp_path, monkeypatch):
    from mcp_server import agent_sessions

    config = tmp_path / "settings.json"
    server = server_module.Server(settings={"require_agent_sessions": True}, settings_path=config)
    server._state = "running"
    identity = server.create_agent_session("Project seat")
    lock = agent_sessions.lock_profile_file

    @contextmanager
    def fail_on_exit(path, **kwargs):
        with lock(path, **kwargs) as directory:
            yield directory
        raise server_module.SettingsError("Lock descriptor cleanup failed after replacement.")

    with monkeypatch.context() as patch:
        patch.setattr(agent_sessions, "lock_profile_file", fail_on_exit)
        server.set_agent_session_persistent(identity, True)
    assert server.agent_session_is_persistent(identity)
    server.revoke_agent_session(identity)
    assert agent_sessions.AgentSessionStore(config).load() == []


def test_stopping_before_a_pruned_snapshot_preserves_other_saved_sessions(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    server = server_module.Server(settings=settings, settings_path=config)
    server._state = "running"
    identities = []
    for label in ("First", "Second"):
        folder = tmp_path / label
        folder.mkdir()
        identity = server.create_agent_session(label)
        server.approve_project_folder(str(folder), session_id=identity)
        server.set_agent_session_persistent(identity, True)
        identities.append(identity)
    (tmp_path / "First").rmdir()
    before = server._agent_store.path.read_bytes()
    entered, release = threading.Event(), threading.Event()
    save = server._save_agent_sessions

    def pause(changes, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        save(changes, **kwargs)

    monkeypatch.setattr(server, "_save_agent_sessions", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        request = executor.submit(server._project_for_principal, f"agent:{identities[0]}")
        try:
            assert entered.wait(timeout=5)
            assert server.stop()["state"] != "running"
        finally:
            release.set()
        with pytest.raises(protocol.ProtocolError, match="Start the MCP server"):
            request.result(timeout=5)
    assert server._agent_store.path.read_bytes() == before
    assert [record.session_id for record in server._agent_store.load()] == identities


@pytest.mark.parametrize(
    "change", ["transient_stat_failure", "external_records", "restored_before_sweep"]
)
def test_unavailable_saved_session_cannot_be_revived_by_unchecking(tmp_path, monkeypatch, change):
    config = tmp_path / "settings.json"
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    server = server_module.Server(settings=settings, settings_path=config)
    server._state = "running"
    identity = server.create_agent_session("Project seat")
    folder = tmp_path / "project"
    folder.mkdir()
    server.approve_project_folder(str(folder), session_id=identity)
    token = server.agent_session_token(identity).encode()
    server.set_agent_session_persistent(identity, True)
    if change == "transient_stat_failure":

        def unavailable():
            raise PermissionError("Profile temporarily unreachable.")

        with monkeypatch.context() as patch:
            patch.setattr(server._agent_store, "_current_stamp", unavailable)
            server._service_actions()
    else:
        external = server_module.AgentSessionStore(config)
        saved = external.load()
        external.save([])
        if change == "restored_before_sweep":
            assert server._authenticate_agent(token) is None
            external.save(saved)
        server._service_actions()
        if change == "external_records":
            external.save(saved)

    assert server.agent_session_rows() == [(identity, "Project seat", True, False)]
    with pytest.raises(protocol.ToolError, match="Reload saved sessions"):
        server.set_agent_session_persistent(identity, False)
    with pytest.raises(protocol.ToolError, match="Reload saved sessions"):
        server.project_status(identity)
    with pytest.raises(protocol.ToolError, match="Reload saved sessions"):
        server.approve_project_folder(str(folder), session_id=identity)
    assert server._authenticate_agent(token) is None
    assert not server._agent_principal_is_live(f"agent:{identity}")
    unrelated = server.create_agent_session("Another seat")
    with pytest.raises(protocol.ToolError) as refused:
        server.set_agent_session_persistent(unrelated, True)
    assert refused.value.details == {"reason": "session_storage"}


@pytest.mark.parametrize("cause", ["cancelled", "timeout"])
def test_folder_approval_rechecks_authority_at_saved_profile_replace(tmp_path, monkeypatch, cause):
    from mcp_server import agent_sessions

    config = tmp_path / "settings.json"
    now = [100.0]
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    server = server_module.Server(settings=settings, settings_path=config, clock=lambda: now[0])
    server._state = "running"
    identity = server.create_agent_session("Project seat")
    server.set_agent_session_persistent(identity, True)
    folder = tmp_path / "project"
    folder.mkdir()
    project = server._current_project(identity)
    operation = server._register_operation(
        "request_project_folder",
        kind="blocking",
        task_id=None,
        principal=f"agent:{identity}",
        deadline_s=10,
        project=project,
    )
    lock = agent_sessions.lock_profile_file
    before = server._agent_store.path.read_bytes()

    @contextmanager
    def pause_before_lock(path, **kwargs):
        if cause == "cancelled":
            operation.cancel_event.set()
        else:
            now[0] += 15
        with lock(path, **kwargs) as directory:
            yield directory

    monkeypatch.setattr(agent_sessions, "lock_profile_file", pause_before_lock)
    with pytest.raises(protocol.ToolError) as refusal:
        server.approve_project_folder(
            str(folder),
            session_id=identity,
            approved_operation=operation,
            expected_project=project,
        )
    assert refusal.value.details == {"reason": cause}
    assert server._current_project(identity) is project
    assert server._agent_store.path.read_bytes() == before


def test_failed_bind_keeps_another_instances_saved_sessions_current(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)], "port": 0}
    config.write_text(json.dumps(settings), encoding="utf-8")
    first = server_module.Server(settings_path=config)
    first._state = "running"
    identity = first.create_agent_session("Project seat")
    token = first.agent_session_token(identity)
    folder = tmp_path / "project"
    folder.mkdir()
    first.approve_project_folder(str(folder), session_id=identity)
    first.set_agent_session_persistent(identity, True)
    before = first._agent_store.path.read_bytes()
    folder.rmdir()

    def unavailable_listener(*_args, **_kwargs):
        raise OSError("Address already in use")

    monkeypatch.setattr(server_module, "McpHTTPServer", unavailable_listener)
    second = server_module.Server(settings_path=config)
    with pytest.raises(OSError, match="Address already in use"):
        second.bind()

    assert second.status()["state"] == "stopped"
    assert second.agent_sessions() == []
    assert first._agent_store.path.read_bytes() == before
    assert first._authenticate_agent(token.encode()) == f"agent:{identity}"


def test_startup_sweep_does_not_invalidate_its_own_pruned_profile(tmp_path, monkeypatch, lifecycle):
    config = tmp_path / "settings.json"
    settings = {
        "require_agent_sessions": True,
        "allowed_roots": [str(tmp_path)],
        "port": 0,
        "local_token": "C" * 43,
        "session_request_seed": "R" * 43,
    }
    first = server_module.Server(settings=settings, settings_path=config)
    first._state = "running"
    identity = first.create_agent_session("Project seat")
    token = first.agent_session_token(identity).encode()
    folder = tmp_path / "project"
    folder.mkdir()
    first.approve_project_folder(str(folder), session_id=identity)
    first.set_agent_session_persistent(identity, True)
    folder.rmdir()

    restored = server_module.Server(settings=settings, settings_path=config)
    store = restored._agent_store
    current_stamp = store._current_stamp
    swept = False

    def sweep_after_replacement():
        nonlocal swept
        stamp = current_stamp()
        if not swept and store._stamp is not None and stamp != store._stamp:
            swept = True
            assert restored.status()["state"] == "starting"
            restored._service_actions()
        return stamp

    monkeypatch.setattr(store, "_current_stamp", sweep_after_replacement)
    restored.bind()
    assert swept
    assert restored.project_status(identity) == {"projectRoot": None, "projectFolders": []}
    assert restored._authenticate_agent(token) == f"agent:{identity}"
    restored.stop()


@pytest.mark.parametrize("unavailable", [False, True])
def test_restore_distinguishes_overlap_from_directory_verification(
    tmp_path, monkeypatch, unavailable
):
    config = tmp_path / "settings.json"
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]},
        settings_path=config,
    )
    path = tmp_path / "project"
    path.mkdir()
    folder = server_module.SavedFolder.current(str(path))
    saved = [
        server_module.SavedAgentSession(
            str(number) * 32, f"Seat {number}", character * 43, folder.path, (folder,)
        )
        for number, character in ((1, "A"), (2, "B"))
    ]
    server._agent_store.save(saved)

    if unavailable:

        def refuse(*_args):
            raise protocol.ToolError(
                protocol.PATH_NOT_ALLOWED,
                "Could not verify a folder grant. The FreeCAD Report view identifies it.",
                {"reason": "folder_identity_unavailable"},
            )

        monkeypatch.setattr(server, "check_project_folder_available", refuse)
    message = "Report view" if unavailable else "overlapping project folders"
    with pytest.raises(server_module.SettingsError, match=message):
        server._restore_agent_sessions()
    assert server._agent_store.load() == saved


def test_temporary_sessions_remain_available_during_a_saved_session_write(tmp_path, monkeypatch):
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]},
        settings_path=tmp_path / "settings.json",
    )
    server._state = "running"
    persistent = server.create_agent_session("Saved seat")
    temporary = server.create_agent_session("Temporary seat")
    credential = server.agent_session_token(temporary)
    entered, release = threading.Event(), threading.Event()
    save = server._agent_store.save

    def blocked(records, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        save(records, **kwargs)

    def check_temporary():
        principal = f"agent:{temporary}"
        assert server._authenticate_agent(credential.encode()) == principal
        response = server.dispatch(validated_view("server/discover"), principal, "temporary")
        assert response["result"]["sessionId"] == temporary
        assert server.status()["state"] == "running"

    monkeypatch.setattr(server._agent_store, "save", blocked)
    with ThreadPoolExecutor(max_workers=2) as executor:
        saving = executor.submit(server.set_agent_session_persistent, persistent, True)
        try:
            assert entered.wait(timeout=5)
            executor.submit(check_temporary).result(timeout=2)
        finally:
            release.set()
        saving.result(timeout=5)
    assert server.agent_session_is_persistent(persistent)


@pytest.mark.parametrize("failure", ["write", "stat"])
def test_failed_root_narrowing_leaves_all_grants_intact_until_retry(tmp_path, monkeypatch, failure):
    config = tmp_path / "settings.json"
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    server = server_module.Server(settings=settings, settings_path=config)
    server._state = "running"
    sessions = []
    for label in ("Saved", "Temporary"):
        folder = tmp_path / label
        folder.mkdir()
        identity = server.create_agent_session(label)
        sessions.append(identity)
        server.approve_project_folder(str(folder), session_id=identity)
    server.set_agent_session_persistent(sessions[0], True)
    admitted = {identity: server._current_project(identity) for identity in sessions}
    kept = tmp_path / "kept"
    kept.mkdir()
    narrowed = settings | {"allowed_roots": [str(kept)]}

    def fail(_records, **_kwargs):
        raise server_module.SettingsError("The profile is temporarily read-only.")

    def unavailable():
        raise PermissionError("The profile is temporarily unreachable.")

    with monkeypatch.context() as patch:
        if failure == "write":
            patch.setattr(server._agent_store, "save", fail)
        else:
            patch.setattr(server._agent_store, "_current_stamp", unavailable)
        with pytest.raises(protocol.ToolError) as error:
            server.apply_settings(narrowed)
        assert error.value.details == {"reason": "session_storage"}
    assert server.settings["allowed_roots"] == settings["allowed_roots"]
    assert not server._agent_store.profile_changed
    for identity, project in admitted.items():
        assert server._current_project(identity) is project

    assert server.apply_settings(narrowed)["applied"] == ["allowed_roots"]
    assert all(not server.project_status(identity)["projectFolders"] for identity in sessions)
    assert server._agent_store.load()[0].folders == ()
    server.apply_settings(settings)
    assert all(not server.project_status(identity)["projectFolders"] for identity in sessions)


@pytest.mark.parametrize("observe_first", ["neither", "authentication", "sweep"])
def test_stale_saved_profile_does_not_block_live_root_narrowing(
    tmp_path, monkeypatch, observe_first
):
    config = tmp_path / "settings.json"
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    server = server_module.Server(settings=settings, settings_path=config)
    server._state = "running"
    saved, temporary = (server.create_agent_session(label) for label in ("Saved", "Temporary"))
    for identity, name in ((saved, "saved"), (temporary, "temporary")):
        folder = tmp_path / name
        folder.mkdir()
        server.approve_project_folder(str(folder), session_id=identity)
    token = server.agent_session_token(saved).encode()
    server.set_agent_session_persistent(saved, True)
    external = server_module.AgentSessionStore(config)
    (record,) = external.load()
    external.save([server_module.replace(record, label="Updated elsewhere")])
    before = external.path.read_bytes()
    if observe_first != "neither":
        if observe_first == "sweep":
            server._service_actions()
        else:
            assert server._authenticate_agent(token) is None

        def fail(*_args, **_kwargs):
            pytest.fail("a known stale profile must not be written")

        monkeypatch.setattr(server._agent_store, "save", fail)

    kept = tmp_path / "kept"
    kept.mkdir()
    narrowed = settings | {"allowed_roots": [str(kept)]}
    config.write_text(json.dumps(narrowed), encoding="utf-8")
    result = server.apply_settings(narrowed)
    assert result == {
        "applied": ["allowed_roots"],
        "restartRequired": [],
        "profileReloadRequired": True,
    }
    assert server.settings["allowed_roots"] == [str(kept)]
    assert server.project_status(temporary) == {"projectRoot": None, "projectFolders": []}
    assert server._authenticate_agent(token) is None
    assert external.path.read_bytes() == before
    for attempt in (server.check_allowed_roots, server.apply_settings):
        with pytest.raises(protocol.ToolError) as refusal:
            attempt(settings)
        assert refusal.value.details == {"reason": "profile_reload_required"}
    assert server.settings["allowed_roots"] == [str(kept)]

    server.stop()
    monkeypatch.setattr(server_module, "McpHTTPServer", FakeHTTP)
    restored = server_module.Server(settings_path=config)
    restored.bind()
    try:
        assert restored._authenticate_agent(token) == f"agent:{saved}"
        assert restored.project_status(saved) == {"projectRoot": None, "projectFolders": []}
        assert restored._agent_store.load()[0].folders == ()
        restored.check_allowed_roots(settings)
        restored.apply_settings(settings)
        assert restored.project_status(saved)["projectFolders"] == []
    finally:
        restored.stop()


@pytest.mark.parametrize("invalidate_first", [False, True])
def test_unverifiable_profile_with_an_external_only_grant_defers_root_pruning(
    tmp_path, monkeypatch, invalidate_first
):
    config = tmp_path / "settings.json"
    kept = tmp_path / "kept"
    external_folder = tmp_path / "external"
    kept.mkdir()
    external_folder.mkdir()
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    server = server_module.Server(settings=settings, settings_path=config)
    server._state = "running"
    identity = server.create_agent_session("Designer")
    server.approve_project_folder(str(kept), session_id=identity)
    server.set_agent_session_persistent(identity, True)
    other = server_module.AgentSessionStore(config)
    records = other.load()
    folder = server_module.SavedFolder.current(str(external_folder))
    records.append(
        server_module.SavedAgentSession("1" * 32, "External seat", "B" * 43, folder.path, (folder,))
    )
    other.save(records)
    before = other.path.read_bytes()

    def unavailable():
        raise PermissionError("The profile is temporarily unreachable.")

    narrowed = settings | {"allowed_roots": [str(kept)]}
    with monkeypatch.context() as patch:
        patch.setattr(server._agent_store, "_current_stamp", unavailable)
        if invalidate_first:
            server._service_actions()
        assert server.apply_settings(narrowed)["profileReloadRequired"]
    assert other.path.read_bytes() == before
    assert server.settings["allowed_roots"] == narrowed["allowed_roots"]
    with pytest.raises(protocol.ToolError, match="before widening"):
        server.check_allowed_roots(settings)


@pytest.mark.parametrize("failure", ["permissions", "stamp_after_save"])
def test_known_unavailable_profile_allows_root_narrowing_before_sweep(
    tmp_path, monkeypatch, failure
):
    config = tmp_path / "settings.json"
    folder = tmp_path / "project"
    folder.mkdir()
    kept = tmp_path / "kept"
    kept.mkdir()
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    server = server_module.Server(settings=settings, settings_path=config)
    server._state = "running"
    identity = server.create_agent_session("Designer")
    token = server.agent_session_token(identity).encode()
    server.approve_project_folder(str(folder), session_id=identity)
    store = server._agent_store

    original_stamp = store._current_stamp

    def stamp_after_save():
        if store.path.exists():
            raise PermissionError("The saved file cannot be identified.")
        return original_stamp()

    if failure == "permissions":
        if os.name != "posix":
            pytest.skip("POSIX profile mode bits")
        server.set_agent_session_persistent(identity, True)
        store.path.chmod(0o644)
    else:
        with monkeypatch.context() as patch:
            patch.setattr(store, "_current_stamp", stamp_after_save)
            server.set_agent_session_persistent(identity, True)

    assert server.agent_session_rows() == [(identity, "Designer", True, True)]
    narrowed = settings | {"allowed_roots": [str(kept)]}
    assert server.apply_settings(narrowed)["profileReloadRequired"]
    assert server.settings["allowed_roots"] == [str(kept)]
    assert server.agent_session_rows() == [(identity, "Designer", True, False)]
    assert server._authenticate_agent(token) is None


@pytest.mark.parametrize("refresh", [False, True])
def test_failed_grant_retirement_reports_an_application_error(tmp_path, monkeypatch, refresh):
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]},
        settings_path=tmp_path / "settings.json",
    )
    server._state = "running"
    identity = server.create_agent_session("Designer")
    project = tmp_path / "project"
    project.mkdir()
    server.approve_project_folder(str(project), session_id=identity)
    server.set_agent_session_persistent(identity, True)
    project.rmdir()

    def read_only(*_args, **_kwargs):
        raise server_module.SettingsError("The profile is read-only.")

    monkeypatch.setattr(server._agent_store, "save", read_only)
    monkeypatch.setattr(gui_dispatch, "dispatch_to_gui", lambda *_a, **_k: pytest.fail("GUI work"))
    principal = f"agent:{identity}"
    inspect = validated_view("tools/call", {"name": "inspect_documents", "arguments": {}})
    response = server.dispatch(inspect, principal, "designer")["result"]
    assert response["isError"]
    assert response["structuredContent"]["error"]["details"] == {"reason": "session_storage"}
    for name, arguments, code in (
        ("run_script", {}, protocol.METHOD_NOT_FOUND),
        ("missing_tool", {}, protocol.METHOD_NOT_FOUND),
        ("discover_capabilities", {"refresh": "yes"}, protocol.INVALID_PARAMS),
    ):
        request = validated_view("tools/call", {"name": name, "arguments": arguments})
        with pytest.raises(protocol.ProtocolError) as refusal:
            server.dispatch(request, principal, "designer")
        assert refusal.value.code == code
    with monkeypatch.context() as patch:
        patch.setattr(
            server._agent_store, "save", lambda *_a, **_k: pytest.fail("unexpected grant cleanup")
        )
        for method, params, code in (
            ("prompts/list", {}, protocol.METHOD_NOT_FOUND),
            ("resources/read", {"uri": "freecad://unknown"}, protocol.INVALID_PARAMS),
        ):
            with pytest.raises(protocol.ProtocolError) as refusal:
                server.dispatch(validated_view(method, params), principal, "designer")
            assert refusal.value.code == code
    discover = validated_view("server/discover", {"refresh": refresh})
    response = server.dispatch(discover, principal, "designer")["result"]
    assert response["supportedTypesDocument"] is None
    assert response["refreshError"]["details"] == {"reason": "session_storage"}
    assert response["sessionId"] == identity


@pytest.mark.parametrize("persistent", [False, True])
def test_fresh_requests_retire_a_replaced_grant_and_can_request_access_again(tmp_path, persistent):
    config = tmp_path / "settings.json"
    settings = {"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    server = server_module.Server(settings=settings, settings_path=config)
    server._state = "running"
    identity = server.create_agent_session("Project seat")
    server.set_agent_session_persistent(identity, persistent)
    folder = tmp_path / "project"
    folder.mkdir()
    admitted = server.approve_project_folder(str(folder), session_id=identity)
    folder.rename(tmp_path / "original")
    folder.mkdir()

    project = server._project_for_principal(f"agent:{identity}")
    assert server._read_documents(project)["projectFolders"] == []
    assert server.project_status(identity) == {"projectRoot": None, "projectFolders": []}
    if persistent:
        assert server._agent_store.load()[0].folders == ()
    with pytest.raises(protocol.ToolError) as error:
        server._check_project(admitted)
    assert error.value.details == {"reason": "project_changed"}
    replacement = server.approve_project_folder(str(folder), session_id=identity)
    assert replacement.root == str(folder)
    assert not server._request_project_is_valid(admitted)


@pytest.mark.parametrize("persistent", [False, True])
def test_temporary_filesystem_outage_preserves_the_grant(tmp_path, monkeypatch, persistent):
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]},
        settings_path=tmp_path / "settings.json",
    )
    server._state = "running"
    identity = server.create_agent_session("Project seat")
    folder = tmp_path / "project"
    folder.mkdir()
    original = server.approve_project_folder(str(folder), session_id=identity)
    server.set_agent_session_persistent(identity, persistent)
    store = server._agent_store.path
    before = store.read_bytes() if persistent else None
    stat = os.stat

    def intermittent(path, *args, **kwargs):
        if os.fspath(path) == str(folder):
            raise OSError(errno.EIO, "Filesystem temporarily unreachable")
        return stat(path, *args, **kwargs)

    principal = f"agent:{identity}"
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", intermittent)
        response = server.dispatch(
            validated_view("tools/call", {"name": "inspect_documents", "arguments": {}}),
            principal,
            "agent",
        )["result"]
        assert response["isError"]
        error = response["structuredContent"]["error"]
        assert error["code"] == protocol.PATH_NOT_ALLOWED
        assert error["details"] == {"reason": "project_folder_unavailable"}
        assert server._current_project(identity) is original
    assert server._project_for_principal(principal) is original
    assert server._request_project_is_valid(original)
    if persistent:
        assert store.read_bytes() == before


def test_revocation_while_a_folder_check_is_pending_ends_admission(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]},
        settings_path=config,
    )
    server._state = "running"
    identity = server.create_agent_session("Project seat")
    folder = tmp_path / "project"
    folder.mkdir()
    server.approve_project_folder(str(folder), session_id=identity)
    server.set_agent_session_persistent(identity, True)
    folder.rmdir()
    before = server._revalidate_session_folders
    entered, release = threading.Event(), threading.Event()

    def pause(project):
        revalidated = before(project)
        entered.set()
        assert release.wait(timeout=5)
        return revalidated

    monkeypatch.setattr(server, "_revalidate_session_folders", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        request = executor.submit(server._project_for_principal, f"agent:{identity}")
        try:
            assert entered.wait(timeout=5)
            external = server_module.AgentSessionStore(config)
            assert external.load()
            external.save([])
            server._service_actions()
        finally:
            release.set()
        with pytest.raises(protocol.ProtocolError, match="The agent session has ended"):
            request.result(timeout=5)


def test_replaced_folder_during_a_request_reports_project_change(named_session_pair):
    server, ((_, folder, admitted), _) = named_session_pair
    folder.rename(folder.with_name("original"))
    folder.mkdir()

    with pytest.raises(protocol.ToolError) as refusal:
        server._check_project(admitted)
    assert refusal.value.code == protocol.CONSENT_DENIED
    assert refusal.value.details == {"reason": "project_changed"}


def test_task_owner_can_poll_and_cancel_during_a_folder_outage(named_session_pair, monkeypatch):
    server, ((owner, folder, _), (other, _, _)) = named_session_pair
    principal = f"agent:{owner}"
    record = server._task_store.create("export", {}, principal=principal)
    request = validated_view("tasks/cancel", {"taskId": record.task_id}, capabilities=TASKS_CAPS)
    poll = validated_view("tasks/get", {"taskId": record.task_id}, capabilities=TASKS_CAPS)
    stat = os.stat

    def unavailable(path, *args, **kwargs):
        if os.fspath(path) == str(folder):
            raise OSError(errno.EIO, "Filesystem temporarily unreachable")
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", unavailable)
    with pytest.raises(protocol.ProtocolError):
        server.dispatch(request, f"agent:{other}", "other")
    assert not record.cancel_event.is_set()
    assert server.dispatch(poll, principal, "owner")["result"]["status"] == "working"
    assert server.dispatch(request, principal, "owner")["result"]["resultType"] == "complete"
    assert record.cancel_event.is_set()
    for method in ("tools/list", "resources/list", "server/discover"):
        assert server.dispatch(validated_view(method), principal, "owner")["result"]
    stream = server.dispatch(
        validated_view("subscriptions/listen", {"notifications": {}}), principal, "owner"
    )
    assert stream.events.get(timeout=0)["method"] == "notifications/subscriptions/acknowledged"


def test_agent_can_request_a_reachable_folder_during_an_outage(named_session_pair, monkeypatch):
    server, ((identity, unavailable, _), _) = named_session_pair
    reachable = unavailable.with_name("reachable")
    reachable.mkdir()
    stat = os.stat

    def intermittent(path, *args, **kwargs):
        if os.fspath(path) == str(unavailable):
            raise OSError(errno.EIO, "Filesystem temporarily unreachable")
        return stat(path, *args, **kwargs)

    prompts = []

    def approve(_gui, directory, **_kwargs):
        prompts.append(directory)
        return True, False

    monkeypatch.setattr(os, "stat", intermittent)
    monkeypatch.setattr(server_module.gui_approval, "confirm_project_folder", approve)
    _reset_dispatcher_for_tests()
    request = validated_view(
        "tools/call",
        {
            "name": "request_project_folder",
            "arguments": {"path": str(reachable), "reason": "Continue CAD work"},
        },
    )
    stream = server.dispatch(request, f"agent:{identity}", "designer")
    result = drain_stream(stream, 2)[0]["result"]
    assert not result.get("isError")
    assert prompts == [str(reachable)]
    assert server.project_status(identity)["projectFolders"] == [str(unavailable), str(reachable)]
    assert result["structuredContent"]["projectFolders"] == [str(unavailable), str(reachable)]
    target = str(reachable / "model.FCStd")
    assert server.canonical_path(target, project=server._current_project(identity)) == target


def test_first_named_grant_requires_a_usable_directory_identity(tmp_path, monkeypatch):
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]},
        settings_path=tmp_path / "settings.json",
    )
    server._state = "running"
    session = server.create_agent_session("Project seat")
    server.set_agent_session_persistent(session, True)
    folder = tmp_path / "project"
    folder.mkdir()
    real_stat = os.stat

    def stat_with_missing_inode(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if os.fspath(path) == str(folder):
            return types.SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_ino=0)
        return info

    monkeypatch.setattr(os, "stat", stat_with_missing_inode)
    with pytest.raises(protocol.ToolError) as error:
        server.approve_project_folder(str(folder), session_id=session)
    assert error.value.details == {"reason": "folder_target_changed"}
    assert server._agent_store.load()[0].folders == ()


def test_legacy_zero_inode_record_loses_its_grant_without_losing_the_session(tmp_path):
    config = tmp_path / "settings.json"
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]},
        settings_path=config,
    )
    path = tmp_path / "project"
    path.mkdir()
    folder = server_module.SavedFolder(str(path), path.stat().st_dev, 0)
    record = server_module.SavedAgentSession("1" * 32, "Designer", "A" * 43, folder.path, (folder,))
    server._agent_store.save([record])

    restored = server._restore_agent_sessions()
    assert restored is not None and len(restored) == 1
    assert restored[0].session_id == record.session_id
    assert restored[0].token == record.token
    assert restored[0].folders == ()
    assert server.project_status(record.session_id) == {"projectRoot": None, "projectFolders": []}
