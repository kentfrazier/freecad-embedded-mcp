"""Native UI command tests (controller, actions, Connection Details).

Shares ``test_server``'s harness for the FreeCAD stubs and the single
server-module binding, then installs a RICHER fake PySide before loading
``mcp_server.commands`` under importlib. Covers: the pure status-to-UI
mapping, contextual lifecycle action synchronization and dispatch,
transition states, consolidated settings validation and persistence,
command registration, active-vs-saved connection settings, wildcard
endpoint mapping, token masking in Connection Details, and the draining
to stopped transition only after true completion.
"""

import sys
import threading
import types
from pathlib import Path

import pytest

ADDON_DIR = Path(__file__).resolve().parents[1] / "addon" / "FreeCADMCP"
if str(ADDON_DIR) not in sys.path:
    sys.path.insert(0, str(ADDON_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import test_server as ts

# ---------------------------------------------------------------------------
# Rich fake PySide (replaces the minimal harness stub before commands loads).
# ---------------------------------------------------------------------------


class FakeSignal:
    # probes["qt.signals"]: queued Qt signals deliver on the
    # application thread between GUI operations.
    def __init__(self) -> None:
        self._slots: list = []

    def connect(self, slot) -> None:
        self._slots.append(slot)

    def emit(self, *args) -> None:
        for slot in list(self._slots):
            slot(*args)


class FakeQObject:
    def __init__(self, parent=None) -> None:
        self._qt_parent = parent


class FakeTimer:
    instances: list["FakeTimer"] = []

    def __init__(self, parent=None) -> None:
        self.interval: int | None = None
        self.timeout = FakeSignal()
        self.running = False
        FakeTimer.instances.append(self)

    def setInterval(self, milliseconds: int) -> None:
        self.interval = milliseconds

    def start(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False

    @staticmethod
    def singleShot(_delay, _callback) -> None:
        pass


class FakeSignalBlocker:
    def __init__(self, *_args) -> None:
        self.blocked: list = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False


class FakeApp:
    instance_calls: list = []
    aboutToQuit = FakeSignal()

    @classmethod
    def instance(cls):
        cls.instance_calls.append(True)
        return cls

    @staticmethod
    def translate(_context, text):
        return text

    @staticmethod
    def clipboard():
        return FakeClipboard


class FakeClipboard:
    text_value = ""
    calls: list[str] = []

    @classmethod
    def setText(cls, value: str) -> None:
        cls.calls.append(value)
        cls.text_value = value


class FakeQtNamespace:
    ToolButtonTextBesideIcon = "text-beside-icon"


class FakeAction:
    def __init__(self, name: str) -> None:
        self._name = name
        self._enabled = True
        self._text = ""
        self._tooltip = ""
        self._status_tip = ""
        self._icon = None
        self.set_enabled_calls: list[bool] = []

    def objectName(self) -> str:
        return self._name

    def isEnabled(self) -> bool:
        return self._enabled

    def setEnabled(self, value: bool) -> None:
        self._enabled = bool(value)
        self.set_enabled_calls.append(bool(value))

    def text(self) -> str:
        return self._text

    def setText(self, value: str) -> None:
        self._text = value

    def toolTip(self) -> str:
        return self._tooltip

    def setToolTip(self, value: str) -> None:
        self._tooltip = value

    def statusTip(self) -> str:
        return self._status_tip

    def setStatusTip(self, value: str) -> None:
        self._status_tip = value

    def setIcon(self, value) -> None:
        self._icon = value


class FakeToolButton:
    def __init__(self, parent=None) -> None:
        self.clicked = FakeSignal()
        self._text = ""
        self._tooltip = ""
        self._icon = None
        self._accessible = None
        self._style = None
        self._auto_raise = False
        self._object_name = ""

    def setObjectName(self, name: str) -> None:
        self._object_name = name

    def setAutoRaise(self, value: bool) -> None:
        self._auto_raise = bool(value)

    def setToolButtonStyle(self, style) -> None:
        self._style = style

    def setAccessibleName(self, name: str) -> None:
        self._accessible = name

    def setIcon(self, icon) -> None:
        self._icon = icon

    def setText(self, text: str) -> None:
        self._text = text

    def text(self) -> str:
        return self._text

    def setToolTip(self, text: str) -> None:
        self._tooltip = text

    def toolTip(self) -> str:
        return self._tooltip


class FakeStatusBar:
    def __init__(self) -> None:
        self.messages: list[tuple[str, int]] = []
        self.permanent: list = []

    def showMessage(self, message: str, milliseconds: int = 0) -> None:
        self.messages.append((message, milliseconds))

    def addPermanentWidget(self, widget) -> None:
        self.permanent.append(widget)


class FakeMainWindow:
    def __init__(self, actions=None) -> None:
        self.status_bar = FakeStatusBar()
        self._actions = list(actions or [])

    def statusBar(self) -> FakeStatusBar:
        return self.status_bar

    def findChildren(self, _cls) -> list:
        return list(self._actions)


class FakeMessageBox:
    warnings: list[tuple] = []

    @classmethod
    def warning(cls, parent, title, text):
        cls.warnings.append((parent, title, text))


class FakeWidget:
    """Generic widget double; every setter records its argument."""

    instances: list["FakeWidget"] = []
    auto_accept = False

    def __init__(self, *args, **kwargs) -> None:
        self._text = args[0] if args and isinstance(args[0], str) else ""
        self._echo = None
        self._enabled = True
        self.checked = False
        self.toggled = FakeSignal()
        self.clicked = FakeSignal()
        self.rejected_signal = FakeSignal()
        self._parent = kwargs.get("parent")
        FakeWidget.instances.append(self)

    def setText(self, text) -> None:
        self._text = text

    def text(self):
        return self._text

    def setReadOnly(self, value) -> None:
        self._read_only = bool(value)

    def isReadOnly(self) -> bool:
        return getattr(self, "_read_only", False)

    def setPlaceholderText(self, text) -> None:
        self._placeholder = text

    def setEchoMode(self, mode) -> None:
        self._echo = mode

    def echoMode(self):
        return self._echo

    def setEnabled(self, value) -> None:
        self._enabled = bool(value)

    def isEnabled(self) -> bool:
        return self._enabled

    def isChecked(self) -> bool:
        return self.checked

    def setRange(self, minimum, maximum) -> None:
        self._range = (minimum, maximum)

    def setValue(self, value) -> None:
        self._value = value

    def value(self):
        return self._value

    def setPlainText(self, text) -> None:
        self._text = text

    def toPlainText(self):
        return self._text

    def setWordWrap(self, _value) -> None:
        pass

    def setIndent(self, _value) -> None:
        pass

    def hide(self) -> None:
        self._visible = False

    def setVisible(self, value) -> None:
        self._visible = bool(value)

    def accept(self) -> None:
        self._accepted = True

    def setChecked(self, value) -> None:
        self.checked = bool(value)

    def setWindowTitle(self, _title) -> None:
        pass

    def setMinimumWidth(self, _width) -> None:
        pass

    def exec(self) -> None:
        if self.auto_accept and FakeDialogButtonBox.instances:
            FakeDialogButtonBox.instances[-1].accepted.emit()

    def reject(self) -> None:
        self.rejected_signal.emit()

    Password = "password"
    Normal = "normal"

    def setTextValue(self, text) -> None:  # pragma: no cover - unused
        self._text = text


class FakeLayout:
    def addRow(self, *args) -> None:
        for arg in args:
            if hasattr(arg, "addWidget"):
                pass

    def addWidget(self, *args) -> None:
        pass

    def addStretch(self, *args) -> None:
        pass


class FakeDialogButtonBox:
    Close = 1
    Ok = 2
    Cancel = 4
    instances: list["FakeDialogButtonBox"] = []

    def __init__(self, _buttons, parent=None) -> None:
        self.accepted = FakeSignal()
        self.rejected = FakeSignal()
        FakeDialogButtonBox.instances.append(self)


def _build_fake_pyside():
    qt_core = types.SimpleNamespace(
        QObject=FakeQObject,
        QTimer=FakeTimer,
        QSignalBlocker=FakeSignalBlocker,
        QCoreApplication=FakeApp,
        Qt=FakeQtNamespace,
    )
    qt_gui = types.SimpleNamespace(
        QAction=FakeAction,
        QIcon=lambda path: {"icon": path},
    )
    qt_widgets = types.SimpleNamespace(
        QApplication=FakeApp,
        QMessageBox=FakeMessageBox,
        QToolButton=FakeToolButton,
        QDialog=FakeWidget,
        QLabel=FakeWidget,
        QLineEdit=FakeWidget,
        QCheckBox=FakeWidget,
        QSpinBox=FakeWidget,
        QPlainTextEdit=FakeWidget,
        QPushButton=FakeWidget,
        QFormLayout=lambda *_a, **_k: FakeLayout(),
        QHBoxLayout=lambda *_a, **_k: FakeLayout(),
        QDialogButtonBox=FakeDialogButtonBox,
        QInputDialog=types.SimpleNamespace(getText=lambda *_a, **_k: ("", False)),
        QWidget=types.SimpleNamespace(setTabOrder=lambda *_a: None),
    )
    pyside = types.ModuleType("PySide")
    pyside.QtCore = qt_core
    pyside.QtWidgets = qt_widgets
    pyside.QtGui = qt_gui
    return pyside, qt_core, qt_gui, qt_widgets


_pyside, _core, _gui, _widgets = _build_fake_pyside()
sys.modules["PySide"] = _pyside
sys.modules["PySide.QtCore"] = _core
sys.modules["PySide.QtGui"] = _gui
sys.modules["PySide.QtWidgets"] = _widgets

import mcp_server.server as server_module
from mcp_server import (
    commands,
    gui_dispatch,
    protocol,
)

SAVED_SETTINGS = {
    "port": 9876,
    "local_token": "saved-loopback-token",
    "token": "saved-token-value",
    "session_request_seed": "r" * 43,
    "auto_start": False,
    "remote_enabled": False,
    "allowed_ips": "127.0.0.1",
    "allowed_roots": ["/tmp/fc-test"],
}


def _status(**overrides):
    status = {
        "running": False,
        "state": "stopped",
        "port": None,
        "endpoint": None,
        "pendingOperations": 0,
        "gui": {"state": "healthy"},
        "connection": {
            "remote_enabled": False,
            "allowed_ips": "127.0.0.1",
            "allowed_roots": ["/tmp/fc-test"],
            "configured_port": 9876,
        },
    }
    status.update(overrides)
    return status


@pytest.fixture(autouse=True)
def _clean_commands_state(monkeypatch):
    ts.STUB_CALLS.clear()
    ts.PREFLIGHT_RESULTS.clear()
    ts.STUB_HANDLERS.clear()
    ts.FC_STATE["documents"] = {}
    server_module._server = None
    previous_waker = gui_dispatch._waker
    gui_dispatch._waker = None
    gui_dispatch._draining = False
    gui_dispatch._dispatch_health._active_task_id = 0
    gui_dispatch._dispatch_health._timed_out = False
    gui_dispatch._dispatch_health._timeout_seconds = 0.0
    ts._drain_gui_queue()
    monkeypatch.setattr(commands, "load_settings", lambda: dict(SAVED_SETTINGS))
    monkeypatch.setattr(commands, "save_settings", _fake_save_settings)
    monkeypatch.setattr(FakeMessageBox, "warnings", [])
    FakeClipboard.calls = []
    FakeTimer.instances = []
    FakeWidget.instances.clear()
    FakeWidget.auto_accept = False
    FakeDialogButtonBox.instances.clear()
    commands._controller = None
    commands._REGISTERED = False
    ts.FakeConsole.messages.clear()
    yield
    gui_dispatch.shutdown()
    ts._drain_gui_queue()
    gui_dispatch.cleanup_waker()
    gui_dispatch._waker = previous_waker
    server_module._server = None
    commands._controller = None


# ---------------------------------------------------------------------------
# Pure status mapping.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Controller refresh.
# ---------------------------------------------------------------------------


def _make_window(monkeypatch, actions):
    window = FakeMainWindow(actions)
    monkeypatch.setattr(commands, "_main_window", lambda: window)
    return window


def test_controller_refresh_updates_indicator_and_shared_action(monkeypatch):
    action = FakeAction("Toggle_MCP_Server")
    action.setStatusTip("Start the embedded MCP server")
    window = _make_window(monkeypatch, [action])
    status = _status(state="running", pendingOperations=0)
    monkeypatch.setattr(server_module, "server_status", lambda: status)
    controller = commands.McpUiController(window)

    assert controller._button.text() == "MCP: Running (Local only)"
    assert controller._button._accessible == "FreeCAD MCP server status"
    assert action.text() == "Stop MCP Server"
    assert action._icon["icon"].endswith("mcp-stop.svg")
    assert action.toolTip() == "Stop the embedded MCP server"
    assert action.statusTip() == action.toolTip()
    assert action.isEnabled() is True
    assert controller._timer.interval == 500
    assert "Dispatch health" in controller._button.toolTip()
    assert SAVED_SETTINGS["local_token"] not in controller._button.toolTip()
    assert SAVED_SETTINGS["token"] not in controller._button.toolTip()

    status["state"] = "stopped"
    controller.refresh()
    assert action.toolTip() == "Start the embedded MCP server"
    assert action.statusTip() == action.toolTip()

    controller.shutdown()
    assert controller._timer.running is False


def test_initialize_ui_is_idempotent_and_survives_missing_window(monkeypatch):
    monkeypatch.setattr(commands, "_main_window", lambda: None)
    assert commands.initialize_ui() is None
    commands._controller = None
    _make_window(monkeypatch, [])
    first = commands.initialize_ui()
    second = commands.initialize_ui()
    assert first is not None and first is second
    assert len(FakeTimer.instances) == 1
    commands._controller = None


# ---------------------------------------------------------------------------
# Command UX and settings.
# ---------------------------------------------------------------------------


def _fake_save_settings(settings, *, before_write=None):
    saved = dict(settings)
    if before_write is not None:
        before_write(saved)
    return saved


def _record_settings_save(monkeypatch, saved):
    def save(settings, *, before_write=None):
        normalized = _fake_save_settings(settings, before_write=before_write)
        saved.append(normalized)
        return normalized

    monkeypatch.setattr(commands, "save_settings", save)


def test_settings_save_uses_existing_owner_and_never_restarts(monkeypatch):
    settings = dict(SAVED_SETTINGS)
    settings["token"] = ""
    settings["remote_enabled"] = True
    saved = []
    monkeypatch.setattr(commands, "load_settings", lambda: dict(settings))
    _record_settings_save(monkeypatch, saved)
    monkeypatch.setattr(server_module, "start_server", lambda: pytest.fail("implicit start"))
    monkeypatch.setattr(server_module, "stop_server", lambda: pytest.fail("implicit stop"))
    monkeypatch.setattr(server_module, "server_status", lambda: _status(state="stopped"))
    FakeWidget.auto_accept = True

    commands.MCPSettingsCommand().Activated()

    assert len(saved) == 1
    assert saved[0]["port"] == 9876
    assert saved[0]["auto_start"] is False
    assert saved[0]["remote_enabled"] is True
    assert saved[0]["allowed_ips"] == "127.0.0.1"
    assert saved[0]["allowed_roots"] == ["/tmp/fc-test"]
    assert saved[0]["token"]


@pytest.mark.parametrize("retry", [False, True])
def test_settings_dialog_reports_live_failure_and_keeps_saved_edits(monkeypatch, retry):
    original = dict(SAVED_SETTINGS, remote_enabled=True, token="")
    monkeypatch.setattr(commands, "load_settings", lambda: dict(original))
    saved = []
    refreshed = []
    _record_settings_save(monkeypatch, saved)
    monkeypatch.setattr(commands, "_controller_settings_changed", lambda: refreshed.append(True))
    calls = []

    def apply(settings):
        calls.append(settings)
        if len(calls) == 1:
            raise protocol.ToolError(protocol.VALIDATION_FAILED, "Cannot save agent sessions.")
        return {"applied": ["allowed_roots"], "restartRequired": [], "profileReloadRequired": True}

    class Dialog(FakeWidget):
        def exec(self):
            accept = FakeDialogButtonBox.instances[-1].accepted
            accept.emit()
            assert not getattr(self, "_accepted", False)
            assert "previous settings" in FakeMessageBox.warnings[-1][2]
            if retry:
                accept.emit()
                assert self._accepted
            else:
                self.reject()

    monkeypatch.setattr(server_module, "apply_settings", apply)
    monkeypatch.setattr(commands.QtWidgets, "QDialog", Dialog)
    commands.MCPSettingsCommand().Activated()
    assert len(calls) == (2 if retry else 1)
    assert len(saved) == len(calls)
    assert saved[0]["token"] and all(value["token"] == saved[0]["token"] for value in saved)
    assert refreshed == [True]
    assert any("A bearer token was generated" in message for message in ts.FakeConsole.messages)
    if retry:
        assert "reload saved sessions" in FakeMessageBox.warnings[-1][2]


def test_settings_dialog_checks_pending_grant_prune_before_saving(monkeypatch, tmp_path):
    server = server_module.Server(settings={"require_agent_sessions": True})
    server._state = "running"
    server._pending_grant_prune_roots = (str(tmp_path / "kept"),)
    monkeypatch.setattr(server_module, "_server", server)
    monkeypatch.setattr(
        commands, "load_settings", lambda: dict(SAVED_SETTINGS, allowed_roots=[str(tmp_path)])
    )
    saved = []
    _record_settings_save(monkeypatch, saved)
    FakeWidget.auto_accept = True

    commands.MCPSettingsCommand().Activated()

    assert "Restart the MCP server" in FakeMessageBox.warnings[-1][2]
    assert saved == []


def test_settings_dialog_reports_retired_grants_after_partial_write(monkeypatch):
    server = server_module.Server(settings={"require_agent_sessions": True})
    server._state = "running"
    monkeypatch.setattr(server_module, "_server", server)

    def fail_after_prune(_settings, **_kwargs):
        raise commands.SettingsWriteAfterPrune("The settings file is read-only.")

    monkeypatch.setattr(commands, "save_settings", fail_after_prune)
    FakeWidget.auto_accept = True

    commands.MCPSettingsCommand().Activated()

    message = FakeMessageBox.warnings[-1][2]
    assert "saved grants were retired" in message
    assert "Restart the MCP server to reload saved sessions" in message


@pytest.mark.parametrize(
    "field,value",
    [("allowed_ips", "not-an-ip"), ("allowed_roots", [])],
)
def test_settings_refuses_invalid_ip_or_empty_roots(monkeypatch, field, value):
    settings = dict(SAVED_SETTINGS)
    settings[field] = value
    saved = []
    monkeypatch.setattr(commands, "load_settings", lambda: dict(settings))
    _record_settings_save(monkeypatch, saved)
    FakeWidget.auto_accept = True

    commands.MCPSettingsCommand().Activated()

    assert saved == []


# ---------------------------------------------------------------------------
# Connection Details.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("separate", [False, True])
def test_connection_details_dialog_masks_token_and_maps_endpoint(monkeypatch, remote, separate):
    host = "0.0.0.0" if remote else "127.0.0.1"
    status = _status(
        state="running",
        running=True,
        port=9876,
        endpoint=f"http://{host}:9876/mcp",
        connection={
            "remote_enabled": remote,
            "allowed_ips": "192.168.1.0/24",
            "configured_port": 9876,
            "require_agent_sessions": separate,
        },
    )
    active = server_module.Server(
        settings=dict(
            SAVED_SETTINGS,
            remote_enabled=remote,
            require_agent_sessions=separate,
            local_token="active-loopback-token",
            token="active-network-token",
        ),
        signer=protocol.ConsentSigner(),
        task_store=ts.tasks_module.TaskStore(),
        registry=ts.subs_module.SubscriptionRegistry(),
    )
    monkeypatch.setattr(server_module, "server_status", lambda: status)
    monkeypatch.setattr(server_module, "get_server", lambda: active)
    monkeypatch.setattr(commands, "_network_host", lambda: "192.168.1.50")
    window = _make_window(monkeypatch, [])
    rows = []
    monkeypatch.setattr(FakeLayout, "addRow", lambda self, *row: rows.append(row))

    commands.ConnectionDetailsCommand().Activated()

    # The wildcard listener maps to this machine's network address for
    # the copyable endpoint; the wildcard URL is never shown. The active
    # token is never echoed into the status bar, console output or tooltips.
    widget_texts = [str(widget.text()) for widget in FakeWidget.instances]
    expected_host = "192.168.1.50" if remote else "127.0.0.1"
    assert f"http://{expected_host}:9876/mcp" in widget_texts
    assert "http://0.0.0.0:9876/mcp" not in widget_texts
    endpoint_texts = [call[0] for call in window.status_bar.messages]
    assert endpoint_texts == []
    assert all("0.0.0.0" not in message for message in ts.FakeConsole.messages)
    assert all("0.0.0.0" not in message for message, _ms in window.status_bar.messages)
    # The dialog used the ACTIVE server's token, never a stale saved one.
    active_token = active.connection_token()
    assert all(active_token not in message for message, _ms in window.status_bar.messages)
    assert active_token not in "".join(ts.FakeConsole.messages)
    # Masking: one token field, holding the ACTIVE token, password-echoed
    # and read-only.
    token_fields = [
        widget for widget in FakeWidget.instances if widget.echoMode() == FakeWidget.Password
    ]
    assert len(token_fields) == 1
    assert token_fields[0].text() == active_token
    assert token_fields[0].isReadOnly() is True
    label = "Session request token:" if separate else "Bearer token:"
    assert (label, token_fields[0]) in rows
    copy = next(widget for widget in FakeWidget.instances if widget.text() == "Copy Token")
    assert copy.isEnabled()
    assert FakeClipboard.calls == []
    copy.clicked.emit()
    assert FakeClipboard.calls == [active_token]


def test_connection_details_shows_saved_local_endpoint_and_token_when_stopped(monkeypatch):
    monkeypatch.setattr(server_module, "server_status", lambda: _status(connection={}))

    commands.ConnectionDetailsCommand().Activated()

    assert any(widget.text() == "http://127.0.0.1:9876/mcp" for widget in FakeWidget.instances)
    token_field = next(
        widget for widget in FakeWidget.instances if widget.echoMode() == FakeWidget.Password
    )
    assert token_field.text() == SAVED_SETTINGS["local_token"]


@pytest.mark.parametrize("state", ["draining", "stopped"])
@pytest.mark.parametrize("saved_separate", [False, True])
def test_connection_details_uses_saved_mode_and_credential_together(
    monkeypatch, state, saved_separate
):
    saved = dict(SAVED_SETTINGS, require_agent_sessions=saved_separate)
    status = _status(state=state)
    status["connection"].update(
        remote_enabled=True, require_agent_sessions=not saved_separate, configured_port=7654
    )
    monkeypatch.setattr(server_module, "server_status", lambda: status)
    monkeypatch.setattr(commands, "load_settings", lambda: saved)

    model = commands._connection_details(status, saved)
    assert model["agent_sessions"] is saved_separate
    assert model["mode"] == "Local only"
    assert model["endpoint"] == "http://127.0.0.1:9876/mcp"

    commands.ConnectionDetailsCommand().Activated()
    token_field = next(
        widget for widget in FakeWidget.instances if widget.echoMode() == FakeWidget.Password
    )
    assert token_field.text() == commands.connection_credential(saved)
    assert (token_field.text() != saved["local_token"]) is saved_separate


def test_connection_details_network_mode_uses_configured_port_when_stopped(monkeypatch):
    monkeypatch.setattr(commands, "_network_host", lambda: "192.168.1.50")
    status = _status(
        state="stopped",
        connection={
            "remote_enabled": True,
            "allowed_ips": "",
            "configured_port": 9999,
        },
    )

    model = commands._connection_details(status, None)

    assert model["endpoint"] == "http://192.168.1.50:9999/mcp"
    assert model["listening"] is False
    assert model["endpoint_copyable"] is True
    assert model["bind_address"] == "0.0.0.0"


def test_connection_details_local_only_stays_loopback(monkeypatch):
    monkeypatch.setattr(commands, "_network_host", lambda: pytest.fail("probe must not run"))
    status = _status(
        state="running",
        running=True,
        port=9876,
        endpoint="http://127.0.0.1:9876/mcp",
    )

    model = commands._connection_details(status, None)

    assert model["endpoint"] == "http://127.0.0.1:9876/mcp"
    assert model["bind_address"] == "127.0.0.1"


def test_network_host_uses_route_probe_and_closes_the_socket(monkeypatch):
    class FakeProbeSocket:
        def __init__(self) -> None:
            self.target = None
            self.closed = False

        def connect(self, target) -> None:
            self.target = target

        def getsockname(self):
            return ("192.168.1.50", 0)

        def close(self) -> None:
            self.closed = True

    probe = FakeProbeSocket()
    monkeypatch.setattr(commands.socket, "socket", lambda *_args: probe)

    assert commands._network_host() == "192.168.1.50"
    assert probe.target == ("10.255.255.255", 1)
    assert probe.closed is True


@pytest.mark.parametrize("probe_result", ["oserror", "0.0.0.0", "127.0.0.1"])
def test_network_host_falls_back_to_loopback(monkeypatch, probe_result):
    if probe_result == "oserror":

        def _fail(*_args, **_kwargs):
            raise OSError("no route to host")

        monkeypatch.setattr(commands.socket, "socket", _fail)
    else:

        class FakeProbeSocket:
            def connect(self, _target) -> None:
                pass

            def getsockname(self):
                return (probe_result, 0)

            def close(self) -> None:
                pass

        monkeypatch.setattr(commands.socket, "socket", lambda *_args: FakeProbeSocket())

    assert commands._network_host() == "127.0.0.1"


def test_tooltip_endpoint_uses_network_host(monkeypatch):
    monkeypatch.setattr(commands, "_network_host", lambda: "192.168.1.50")
    status = _status(
        state="running",
        running=True,
        port=9876,
        endpoint="http://0.0.0.0:9876/mcp",
        connection={
            "remote_enabled": True,
            "allowed_ips": "",
            "configured_port": 9876,
        },
    )
    controller = object.__new__(commands.McpUiController)
    controller._settings = None

    tooltip = controller._tooltip(status)

    endpoint_line = next(line for line in tooltip.splitlines() if line.startswith("Endpoint: "))
    assert endpoint_line.endswith("http://192.168.1.50:9876/mcp")
    assert SAVED_SETTINGS["token"] not in tooltip


def test_status_snapshots_never_contain_the_token():
    server = ts.make_server()
    status = server.status()
    serialized = repr(status)
    assert "test-token" not in serialized
    assert "token" not in status["connection"]
    assert "local_token" not in status["connection"]
    module_status = server_module.server_status()
    assert "test-token" not in repr(module_status)


# ---------------------------------------------------------------------------
# Draining to stopped only after true completion.
# ---------------------------------------------------------------------------


def test_draining_finishes_into_stopped_only_after_true_completion(monkeypatch):
    server = ts.make_server()
    # This thread is the designated fake GUI thread: final cleanup runs inline.
    monkeypatch.setattr(ts.gui_dispatch, "_gui_thread_id", threading.get_ident())
    with server._state_lock:
        server._state = "draining"
    # A retained operation keeps the server in draining.
    op = server._register_operation(
        "run_script", kind="blocking", task_id=None, principal="p", deadline_s=60
    )
    server._maybe_finish_draining()
    with server._state_lock:
        assert server._state == "draining"
    server._remove_op(op)
    with server._state_lock:
        assert server._state == "stopped"
    # server_status reflects the finish without another Start/Stop click.
    assert server.status()["state"] == "stopped"


def test_project_approval_warning_is_parented_to_the_folder_manager(tmp_path, monkeypatch):
    window = FakeWidget()
    server = ts.make_server()
    server._state = "running"
    server.settings["allowed_roots"] = [str(tmp_path)]
    outside = str(tmp_path.parent)
    monkeypatch.setattr(
        commands.QtWidgets,
        "QFileDialog",
        types.SimpleNamespace(getExistingDirectory=lambda *_args: outside),
        raising=False,
    )

    commands._approve_project_folder(server, window)

    parent, title, message = FakeMessageBox.warnings[-1]
    assert parent is window
    assert title == "FreeCAD MCP"
    assert "outside the allowed roots" in message
    assert not server.status()["projectFolders"]


def test_end_project_access_removes_grants_and_working_folder_indicator(tmp_path, monkeypatch):
    server = ts.make_server()
    server._state = "running"
    server.settings["allowed_roots"] = [str(tmp_path.parent)]
    server.approve_project_folder(str(tmp_path))
    monkeypatch.setattr(server_module, "_server", server)
    window = _make_window(monkeypatch, [])
    controller = commands.McpUiController(window)
    commands._controller = controller
    controller.refresh()
    command = commands.EndProjectAccessCommand()
    assert command.IsActive()
    assert controller._button.text().endswith(tmp_path.name)
    assert str(tmp_path) in controller._button.toolTip()

    command.Activated()

    assert not command.IsActive()
    assert not server.status()["projectFolders"]
    assert controller._button.text() == "MCP: Running (Local only)"


def test_settings_applies_warning_checkbox_before_refresh(monkeypatch):
    settings = SAVED_SETTINGS | {"show_project_trust_warning": True}
    applied = []
    monkeypatch.setattr(commands, "load_settings", lambda: dict(settings))

    def apply_warning(saved):
        applied.append(saved)
        return {"applied": ["show_project_trust_warning"], "restartRequired": []}

    monkeypatch.setattr(server_module, "apply_settings", apply_warning)

    def assert_warning_applied():
        assert applied[-1]["show_project_trust_warning"] is False

    monkeypatch.setattr(commands, "_controller_settings_changed", assert_warning_applied)

    class Dialog(FakeWidget):
        def exec(self):
            checkbox = next(
                widget
                for widget in FakeWidget.instances
                if widget.text() == "Show a warning when approving project folders"
            )
            assert checkbox.isChecked()
            checkbox.setChecked(False)
            FakeDialogButtonBox.instances[-1].accepted.emit()

    monkeypatch.setattr(commands.QtWidgets, "QDialog", Dialog)
    commands.MCPSettingsCommand().Activated()
    assert len(applied) == 1


def test_manage_folders_approves_selects_and_revokes(tmp_path, monkeypatch):
    server = ts.make_server()
    server._state = "running"
    server.settings["allowed_roots"] = [str(tmp_path)]
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    server.approve_project_folder(str(first))
    monkeypatch.setattr(server_module, "_server", server)
    _make_window(monkeypatch, [])
    monkeypatch.setattr(commands.QtCore.Qt, "UserRole", 32, raising=False)
    monkeypatch.setattr(commands.QtCore.Qt, "PlainText", "plain", raising=False)
    monkeypatch.setattr(
        commands.QtWidgets,
        "QFileDialog",
        types.SimpleNamespace(getExistingDirectory=lambda *_args: str(second)),
        raising=False,
    )
    monkeypatch.setattr(
        commands.gui_approval, "confirm_project_folder", lambda *_a, **_k: (True, True)
    )
    monkeypatch.setattr(
        server,
        "suppress_project_trust_warning",
        lambda: server.settings.update(show_project_trust_warning=False),
    )

    class FolderList(FakeWidget):
        def __init__(self, parent):
            super().__init__(parent)
            self.rows = []
            self.currentItemChanged = FakeSignal()
            self.selected = None

        def setAccessibleName(self, _name):
            pass

        def currentItem(self):
            return self.selected

        def setCurrentItem(self, row):
            previous, self.selected = self.selected, row
            self.currentItemChanged.emit(row, previous)

        def clear(self):
            self.rows.clear()
            self.setCurrentItem(None)

    class Row:
        def __init__(self, _label, folders):
            folders.rows.append(self)

        def setData(self, _role, folder):
            self.path = folder

        def data(self, _role):
            return self.path

    class Dialog(FakeWidget):
        def exec(self):
            widgets = {widget.text(): widget for widget in FakeWidget.instances}
            folders = next(
                widget for widget in FakeWidget.instances if isinstance(widget, FolderList)
            )
            widgets["Add Folder…"].clicked.emit()
            assert server.status()["projectFolders"] == [str(first), str(second)]
            assert server.settings["show_project_trust_warning"] is False
            folders.setCurrentItem(folders.rows[1])
            widgets["Use as Working Folder"].clicked.emit()
            assert server.project_root == str(second)
            widgets["Revoke"].clicked.emit()
            assert server.project_root is None
            assert server.status()["projectFolders"] == [str(first)]

    monkeypatch.setattr(FakeWidget, "setTextFormat", lambda *_a: None, raising=False)
    monkeypatch.setattr(FakeLayout, "addLayout", lambda *_a: None, raising=False)
    monkeypatch.setattr(commands.QtWidgets, "QVBoxLayout", lambda *_a: FakeLayout(), raising=False)
    monkeypatch.setattr(commands.QtWidgets, "QListWidget", FolderList, raising=False)
    monkeypatch.setattr(commands.QtWidgets, "QListWidgetItem", Row, raising=False)
    monkeypatch.setattr(commands.QtWidgets, "QDialog", Dialog)

    def show_manager(dialog, _server, refresh):
        refresh()
        dialog.exec()

    monkeypatch.setattr(commands, "_new_manager_dialog", lambda _name: Dialog())
    monkeypatch.setattr(commands, "_show_manager_dialog", show_manager)
    commands.ManageProjectFoldersCommand().Activated()
    assert server.project_restricted and server.project_root is None
    status = server.status()
    controller = object.__new__(commands.McpUiController)
    controller._settings = None
    assert commands._indicator_state(status)["text"].endswith("No working folder")
    assert "No working folder selected" in controller._tooltip(status)
    assert commands.EndProjectAccessCommand().IsActive()


@pytest.mark.parametrize(
    ("show_warning", "approve", "expected"),
    [(True, True, (True, True)), (True, False, (False, False)), (False, True, (True, False))],
)
def test_confirm_project_folder_explains_scope_in_plain_text(
    monkeypatch,
    show_warning,
    approve,
    expected,
):
    native = commands.gui_approval
    window = types.SimpleNamespace(isVisible=lambda: True)
    app = types.SimpleNamespace(
        closingDown=lambda: False,
        activeModalWidget=lambda: None,
        activePopupWidget=lambda: None,
        setOverrideCursor=lambda _cursor: None,
        restoreOverrideCursor=lambda: None,
    )
    reason = "Review\u202ereason"

    class MessageBox(FakeWidget):
        Warning = "warning"
        Question = "question"
        AcceptRole = "Accept"
        Cancel = "Cancel"

        def __init__(self, parent):
            super().__init__(parent)
            assert parent is window
            self.checkbox = None

        def setIcon(self, icon):
            assert icon == ("warning" if show_warning else "question")

        def setTextFormat(self, fmt):
            assert fmt == "plain"

        def setCheckBox(self, checkbox):
            assert checkbox.text() == "Don't show this warning again"
            self.checkbox = checkbox
            checkbox.setChecked(True)

        def addButton(self, *args):
            button = object()
            if len(args) == 2:
                self.allow = button
            else:
                self.cancel = button
            return button

        def setDefaultButton(self, button):
            assert button is self.cancel

        setEscapeButton = setDefaultButton

        def exec(self):
            assert ("embedded Python" in self.text()) is show_warning
            assert "all authenticated MCP clients" in self.text()
            assert "revoke it or stop the MCP server" in self.text()
            assert repr(reason) in self.text()
            assert (self.checkbox is not None) is show_warning

        def clickedButton(self):
            return self.allow if approve else self.cancel

        def deleteLater(self):
            pass

    qt = types.SimpleNamespace(PlainText="plain", ArrowCursor="arrow")
    timer = type("Timer", (FakeTimer,), {"start": lambda self, _delay: None})
    monkeypatch.setattr(native, "QtCore", types.SimpleNamespace(Qt=qt, QTimer=timer))
    monkeypatch.setattr(
        native,
        "QtWidgets",
        types.SimpleNamespace(
            QApplication=types.SimpleNamespace(
                instance=lambda: app,
                translate=lambda _c, text: text,
            ),
            QMessageBox=MessageBox,
            QCheckBox=FakeWidget,
        ),
    )
    assert (
        native.confirm_project_folder(
            None,
            "/example/project",
            show_warning=show_warning,
            reason=reason,
            parent=window,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("saved", "running"), [(False, False), (True, True), (False, True), (True, False)]
)
def test_session_mode_restart_indicator_compares_saved_and_active_settings(
    monkeypatch, saved, running
):
    monkeypatch.setattr(
        commands, "load_settings", lambda: SAVED_SETTINGS | {"require_agent_sessions": saved}
    )
    controller = object.__new__(commands.McpUiController)
    controller._settings = controller._load_settings()
    status = _status(state="running")
    status["connection"]["require_agent_sessions"] = running

    assert ("Restart required" in controller._tooltip(status)) is (saved != running)


def test_session_folder_overlap_is_reported_before_the_trust_prompt(tmp_path, monkeypatch):
    server = server_module.Server(
        settings={"require_agent_sessions": True, "allowed_roots": [str(tmp_path)]}
    )
    server._state = "running"
    owner = server.create_agent_session("Owner")
    other = server.create_agent_session("Other")
    server.approve_project_folder(str(tmp_path), session_id=owner)
    dialog = FakeWidget()
    monkeypatch.setattr(
        commands.QtWidgets,
        "QFileDialog",
        types.SimpleNamespace(getExistingDirectory=lambda *_args: str(tmp_path)),
        raising=False,
    )
    monkeypatch.setattr(
        commands.gui_approval,
        "confirm_project_folder",
        lambda *_a, **_k: pytest.fail("overlapping folder prompted for trust"),
    )

    commands._approve_project_folder(server, dialog, other)

    parent, _, message = FakeMessageBox.warnings[-1]
    assert parent is dialog
    assert "overlaps" in message
    assert not server.project_status(other)["projectFolders"]


def test_modeless_agent_manager_routes_copy_persistence_and_revocation(monkeypatch, tmp_path):
    server = server_module.Server(
        settings={"require_agent_sessions": True}, settings_path=tmp_path / "settings.json"
    )
    server._state = "running"
    first, second = (server.create_agent_session(name) for name in ("First", "Second"))
    monkeypatch.setattr(server_module, "_server", server)
    window = _make_window(monkeypatch, [])
    monkeypatch.setattr(window, "findChild", lambda *_a: None, raising=False)
    monkeypatch.setattr(commands.QtCore.Qt, "UserRole", 32, raising=False)
    for name in (
        "WA_DeleteOnClose",
        "WidgetWithChildrenShortcut",
        "StrongFocus",
        "ToolButtonTextOnly",
        "Checked",
        "Unchecked",
    ):
        monkeypatch.setattr(commands.QtCore.Qt, name, name, raising=False)
    monkeypatch.setattr(
        commands.QtGui,
        "QKeySequence",
        types.SimpleNamespace(StandardKey=types.SimpleNamespace(Copy="copy")),
        raising=False,
    )
    monkeypatch.setattr(
        commands.QtGui,
        "QIcon",
        types.SimpleNamespace(fromTheme=lambda _name: types.SimpleNamespace(isNull=lambda: True)),
    )
    monkeypatch.setattr(
        FakeWidget, "setToolTip", lambda self, text: setattr(self, "tip", text), raising=False
    )
    monkeypatch.setattr(FakeClipboard, "text", lambda: FakeClipboard.text_value, raising=False)
    monkeypatch.setattr(FakeClipboard, "clear", lambda: FakeClipboard.setText(""), raising=False)
    monkeypatch.setattr(
        FakeWidget, "setFocus", lambda self: setattr(self, "focused", True), raising=False
    )
    for method in ("addLayout", "setContentsMargins", "setSpacing", "addSpacing", "activate"):
        monkeypatch.setattr(FakeLayout, method, lambda *_a: None, raising=False)

    class Dialog(FakeWidget):
        def __init__(self, parent):
            super().__init__(parent)
            self.finished = FakeSignal()
            self.shown = False
            self.actions = []

        def addAction(self, action):
            self.actions.append(action)

        def adjustSize(self):
            self.adjust_count = getattr(self, "adjust_count", 0) + 1

        def setMinimumWidth(self, width):
            self.minimum_width = width

        def setObjectName(self, name):
            self.name = name

        def setAttribute(self, attribute):
            assert attribute == commands.QtCore.Qt.WA_DeleteOnClose

        def show(self):
            self.shown = True

        def reject(self):
            self.finished.emit(0)

    class SessionList(FakeWidget):
        def __init__(self, parent):
            super().__init__(parent)
            self.rows = []
            self.selected = None
            self.itemSelectionChanged = FakeSignal()
            self.itemChanged = FakeSignal()

        def setAccessibleName(self, _name):
            pass

        def setHeaderLabels(self, _labels):
            pass

        def setRootIsDecorated(self, _state):
            pass

        def setUniformRowHeights(self, _state):
            pass

        def header(self):
            return types.SimpleNamespace(
                setSectionsMovable=lambda _state: None,
                setStretchLastSection=lambda _state: None,
                setSectionResizeMode=lambda *_args: None,
                sectionSizeHint=lambda _column: 20,
                sizeHint=lambda: types.SimpleNamespace(height=lambda: 20),
            )

        def sizeHintForRow(self, _index):
            return 20

        def frameWidth(self):
            return 1

        def setMinimumHeight(self, height):
            self.minimum_height = height

        def sizeHintForColumn(self, column):
            return 360 if column == 1 else 120

        def horizontalScrollBar(self):
            return types.SimpleNamespace(sizeHint=lambda: types.SimpleNamespace(height=lambda: 14))

        def verticalScrollBar(self):
            return types.SimpleNamespace(sizeHint=lambda: types.SimpleNamespace(width=lambda: 14))

        def setItemWidget(self, row, column, widget):
            row.widgets[column] = widget
            if column == 1:
                row.panel = widget

        def itemWidget(self, row, column):
            return row.widgets.get(column)

        def topLevelItemCount(self):
            return len(self.rows)

        def topLevelItem(self, index):
            return self.rows[index]

        def currentItem(self):
            return self.selected

        def setCurrentItem(self, row):
            self.selected = row
            self.itemSelectionChanged.emit()

        def selectedItems(self):
            return [self.selected] if self.selected else []

        def clear(self):
            self.rows.clear()
            self.setCurrentItem(None)

    class Row:
        def __init__(self, sessions, _label):
            sessions.rows.append(self)
            self.widgets = {}

        def setData(self, _column, _role, session):
            self.session = session

        def data(self, _column, _role):
            return self.session

        def setToolTip(self, _column, _text):
            pass

        def setSizeHint(self, _column, _size):
            pass

    class Action(FakeWidget):
        def __init__(self, *args):
            super().__init__(*args)
            self.triggered = FakeSignal()

        def setShortcuts(self, keys):
            self.shortcuts = keys

        def setShortcutContext(self, context):
            self.shortcut_context = context

    class Panel(FakeWidget):
        def sizeHint(self):
            return object()

        def isAncestorOf(self, widget):
            return getattr(widget, "panel", None) is self

    class Checkbox(FakeWidget):
        def setAccessibleName(self, name):
            self.accessible_name = name

        def setFocusPolicy(self, policy):
            self.focus_policy = policy

    class ToolButton(FakeWidget):
        def __init__(self, panel):
            super().__init__()
            self.panel = panel

        def setAutoRaise(self, _state):
            pass

        def setFocusPolicy(self, _policy):
            pass

        def setToolButtonStyle(self, _style):
            pass

        def setAccessibleName(self, _name):
            pass

    monkeypatch.setattr(commands.QtGui, "QAction", Action)
    monkeypatch.setattr(commands.QtWidgets, "QDialog", Dialog)
    monkeypatch.setattr(commands.QtWidgets, "QTreeWidget", SessionList, raising=False)
    monkeypatch.setattr(commands.QtWidgets, "QTreeWidgetItem", Row, raising=False)
    monkeypatch.setattr(commands.QtWidgets, "QCheckBox", Checkbox)
    monkeypatch.setattr(commands.QtWidgets, "QToolButton", ToolButton)
    monkeypatch.setattr(commands.QtWidgets, "QWidget", Panel)
    monkeypatch.setattr(
        commands.QtWidgets,
        "QHeaderView",
        types.SimpleNamespace(Stretch=1, ResizeToContents=2),
        raising=False,
    )
    monkeypatch.setattr(commands.QtWidgets, "QVBoxLayout", lambda *_a: FakeLayout(), raising=False)
    monkeypatch.setattr(
        FakeLayout,
        "contentsMargins",
        lambda _layout: types.SimpleNamespace(left=lambda: 8, right=lambda: 8),
        raising=False,
    )
    managed = []
    monkeypatch.setattr(
        commands, "_manage_project_folders", lambda _server, identity: managed.append(identity)
    )

    commands.ManageAgentSessionsCommand().Activated()
    dialog = next(widget for widget in FakeWidget.instances if isinstance(widget, Dialog))
    sessions = next(widget for widget in FakeWidget.instances if isinstance(widget, SessionList))
    assert [row.session for row in sessions.rows] == [first, second]
    assert sessions.minimum_height == 76
    assert dialog.minimum_width >= 672
    (copy_action,) = dialog.actions
    assert copy_action.shortcuts == "copy"
    assert copy_action.shortcut_context == commands.QtCore.Qt.WidgetWithChildrenShortcut
    assert copy_action.isEnabled()
    copy_first = next(
        widget
        for widget in FakeWidget.instances
        if isinstance(widget, ToolButton)
        and widget.panel is sessions.rows[0].panel
        and widget.text() == "Copy Token"
    )
    monkeypatch.setattr(FakeApp, "focusWidget", lambda: copy_first, raising=False)
    assert not sessions.selectedItems()
    copy_action.triggered.emit()
    assert FakeClipboard.text_value == server.agent_session_token(first)
    sessions.setCurrentItem(sessions.rows[1])
    copy_first.clicked.emit()
    assert FakeClipboard.text_value == server.agent_session_token(first)
    copy_action.triggered.emit()
    assert FakeClipboard.text_value == server.agent_session_token(first)
    monkeypatch.setattr(FakeApp, "focusWidget", lambda: sessions)
    copy_action.triggered.emit()
    assert FakeClipboard.text_value == server.agent_session_token(second)
    row = sessions.rows[0]
    manage_first = next(
        widget
        for widget in FakeWidget.instances
        if isinstance(widget, ToolButton)
        and widget.panel is row.panel
        and widget.text() == "Manage Folders…"
    )
    manage_first.clicked.emit()
    assert managed == [first]
    keep = sessions.itemWidget(row, 2)
    assert keep.accessible_name == "Keep First after restart"
    assert keep.focus_policy == commands.QtCore.Qt.StrongFocus
    keep.setChecked(True)
    keep.toggled.emit(True)
    assert server.agent_session_is_persistent(first)

    def fail(_records, **_kwargs):
        raise server_module.SettingsError("Could not save agent sessions.")

    with monkeypatch.context() as patch:
        patch.setattr(server._agent_store, "save", fail)
        keep.setChecked(False)
        keep.toggled.emit(False)
    assert keep.isChecked()
    assert server.agent_session_is_persistent(first)
    assert "Could not save agent sessions" in FakeMessageBox.warnings[-1][2]
    keep.setChecked(False)
    keep.toggled.emit(False)
    assert not server.agent_session_is_persistent(first)
    revoke = next(
        widget
        for widget in FakeWidget.instances
        if isinstance(widget, ToolButton)
        and widget.panel is sessions.rows[0].panel
        and widget.text() == "Revoke"
    )
    timer = FakeTimer.instances[-1]
    assert dialog.shown and timer.running
    assert "Immediately" in revoke.tip
    revoke.clicked.emit()
    assert server.agent_sessions() == [(second, "Second")]
    assert first != second and len(sessions.rows) == 1
    assert dialog.adjust_count == 1
    assert FakeClipboard.text_value == server.agent_session_token(second)

    revoke_second = next(
        widget
        for widget in FakeWidget.instances
        if isinstance(widget, ToolButton)
        and widget.panel is sessions.rows[0].panel
        and widget.text() == "Revoke"
    )
    revoke_second.clicked.emit()
    assert server.agent_sessions() == []
    assert not sessions._visible and dialog.minimum_width == 340
    assert not copy_action.isEnabled()
    assert FakeClipboard.text_value == ""
    assert dialog.adjust_count == 2

    monkeypatch.setattr(server_module, "_server", None)
    timer.timeout.emit()
    assert not timer.running
    assert dialog.name == ""


def test_settings_restart_message_includes_deferred_recovery(monkeypatch):
    server = ts.make_server()
    server._state = "running"
    monkeypatch.setattr(server_module, "_server", server)
    monkeypatch.setattr(commands, "load_settings", lambda: dict(SAVED_SETTINGS))

    class Dialog(FakeWidget):
        def exec(self):
            for widget in FakeWidget.instances:
                if widget.text().startswith(
                    (
                        "Require separate agent sessions",
                        "Create recovery copies before expensive features",
                    )
                ):
                    widget.setChecked(True)
            FakeDialogButtonBox.instances[-1].accepted.emit()

    monkeypatch.setattr(commands.QtWidgets, "QDialog", Dialog)
    commands.MCPSettingsCommand().Activated()
    assert any(
        "Restart the MCP server to apply:" in message and "recovery settings" in message
        for message in ts.FakeConsole.messages
    )
    assert not server.settings.get("recovery_enabled")
