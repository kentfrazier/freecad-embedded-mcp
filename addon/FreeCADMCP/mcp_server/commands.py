"""Native workbench commands for the embedded MCP v2 add-on.

The lifecycle toggle (:class:`ToggleMCPServerCommand`) follows the confirmed server
state. Project approval and revocation, connection details, and persisted settings
run in FreeCAD's GUI. One GUI-thread
:class:`McpUiController` owns the permanent status indicator, refreshes the
toggle action from the shared pure mapping, and its button opens only
Connection Details. Start and stop show transient status-bar messages plus
detailed Report-view output, and failures surface through native warning
dialogs for user-triggered actions. Tokens never appear in status
snapshots, the settings dialog, tooltips or logs.
"""

import os
import secrets
import socket

import FreeCAD
import FreeCADGui
from PySide import QtCore, QtGui, QtWidgets

from mcp_server import gui_approval
from mcp_server import server as mcp_server_module
from mcp_server.ip_parse import validate_allowed_ips
from mcp_server.project_scope import path_in_root
from mcp_server.protocol import ToolError
from mcp_server.settings import (
    SettingsError,
    SettingsWriteAfterPrune,
    load_settings,
    save_settings,
)

_TOGGLE_COMMAND = "Toggle_MCP_Server"
_DETAILS_COMMAND = "Connection_Details"
_SETTINGS_COMMAND = "MCP_Settings"
_MANAGE_PROJECTS_COMMAND = "Manage_Project_Folders"
_END_PROJECT_COMMAND = "End_Project_Access"
_AGENT_SESSIONS_COMMAND = "Manage_Agent_Sessions"

_STATUSBAR_MESSAGE_MS = 5000

_ICONS_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "Resources", "icons")
)


def _icon_path(name: str) -> str:
    """Return the path of a bundled icon file by name."""
    return os.path.join(_ICONS_DIR, name)


def _tr(text: str) -> str:
    """Translate with the add-on's Qt translation context."""
    return QtWidgets.QApplication.translate("FreeCADMCP", text)


def _main_window():
    """Return the main window, or ``None`` when it is unavailable."""
    try:
        return FreeCADGui.getMainWindow()
    except Exception:
        return None


def _show_status_bar(message: str) -> None:
    """Transient native status-bar message (Report view keeps the detail)."""

    window = _main_window()
    if window is not None:
        try:
            window.statusBar().showMessage(message, _STATUSBAR_MESSAGE_MS)
            return
        except Exception:
            pass
    FreeCAD.Console.PrintMessage(f"[MCP] {message}\n")


def _report_message(message: str) -> None:
    """Print an informational message to FreeCAD's Report view."""
    FreeCAD.Console.PrintMessage(f"{message}\n")


def _report_error(message: str) -> None:
    """Print an error message to FreeCAD's Report view."""
    FreeCAD.Console.PrintError(f"{message}\n")


def _warn(message: str, *, parent=None) -> None:
    """Show a native warning owned by the dialog that initiated the action."""
    window = parent if parent is not None else _main_window()
    QtWidgets.QMessageBox.warning(window, "FreeCAD MCP", message)


def _indicator_state(status: dict) -> dict:
    """Pure mapping from one server status to indicator and action state.

    Shared by the controller and the toggle command so both can never
    disagree. Start is available only for a fully stopped server with
    zero retained operations; Stop only while running; both are
    unavailable during starting and draining, and the action copy always
    matches the confirmed server state.
    """

    state = status.get("state")
    pending = int(status.get("pendingOperations") or 0)
    gui = status.get("gui") or {}
    connection = status.get("connection") or {}
    remote = bool(connection.get("remote_enabled"))
    if state == "running":
        if gui.get("state") == "stuck":
            text = "MCP: Running — GUI blocked"
        elif remote:
            text = "MCP: Running (Network enabled)"
        else:
            text = "MCP: Running (Local only)"
        if project := status.get("projectRoot"):
            text += f" · {os.path.basename(project) or project}"
        elif status.get("projectFolders"):
            text += _tr(" · No working folder")
    elif state == "starting":
        text = "MCP: Starting"
    elif state == "draining":
        text = f"MCP: Stopping ({pending} operations)"
    elif state == "stopped":
        text = "MCP: Stopped"
    else:
        text = "MCP: State unknown"
    if state == "running":
        action_text = "Stop MCP Server"
        action_tooltip = "Stop the embedded MCP server"
        action_icon = "mcp-stop.svg"
    elif state == "starting":
        action_text = "Starting MCP Server…"
        action_tooltip = "The MCP server is starting; wait for it to finish"
        action_icon = "mcp-start.svg"
    elif state == "draining":
        action_text = "Stopping MCP Server…"
        action_tooltip = f"MCP is stopping ({pending} operations still active)"
        action_icon = "mcp-stop.svg"
    elif state == "stopped":
        action_text = "Start MCP Server"
        action_tooltip = "Start the embedded MCP server"
        action_icon = "mcp-start.svg"
        if pending:
            action_tooltip = f"Waiting for {pending} retained operations to finish"
    else:
        action_text = "MCP Server State Unknown"
        action_tooltip = "The MCP server state cannot be determined"
        action_icon = "mcp-workbench.svg"
    start_enabled = state == "stopped" and pending == 0
    stop_enabled = state == "running"
    return {
        "text": text,
        "start_enabled": start_enabled,
        "stop_enabled": stop_enabled,
        "action_text": action_text,
        "action_tooltip": action_tooltip,
        "action_icon": action_icon,
        "action_enabled": start_enabled or stop_enabled,
    }


def _restart_required(saved: dict | None, status: dict) -> list[str]:
    """Return the saved connection settings a restart must still apply.

    The listener and session mode keep their bind-time values. The server
    separately reports recovery settings that depend on the pending mode.
    """

    if saved is None:
        return []
    connection = status.get("connection") or {}
    active = status.get("state") in ("running", "starting", "draining")
    if not active:
        return []
    pending: list[str] = []
    if bool(saved.get("remote_enabled", False)) != bool(connection.get("remote_enabled")):
        pending.append("network access")
    if str(saved.get("allowed_ips", "")) != str(connection.get("allowed_ips", "")):
        pending.append("allowed IPs")
    if saved.get("port") != connection.get("configured_port"):
        pending.append("port")
    if bool(saved.get("require_agent_sessions")) != bool(connection.get("require_agent_sessions")):
        pending.append("agent sessions")
    return pending


class McpUiController(QtCore.QObject):
    """Single GUI-thread owner of the status indicator and action state.

    Polls only actual server state every 500 ms; failures already have
    their own native dialog/status message, so no error state is cached
    here. The indicator button opens Connection Details. Saved settings
    are loaded on initialization, after a successful settings save and
    when Connection Details opens — never in the timer.
    """

    def __init__(self, parent=None):
        """Load settings, build the indicator and start the poll timer."""
        super().__init__(parent)
        self._settings = self._load_settings()
        self._toggle_action = None
        self._toggle_icon = None
        self._button = self._build_indicator()
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        # Paint the indicator immediately instead of waiting one tick.
        self.refresh()

    # -- settings ---------------------------------------------------------

    @staticmethod
    def _load_settings():
        """Cache only the saved connection fields used by the indicator."""
        try:
            settings = load_settings()
        except SettingsError:
            return None
        return {
            **{key: settings[key] for key in ("remote_enabled", "allowed_ips", "port")},
            "require_agent_sessions": settings.get("require_agent_sessions", False),
        }

    def settings_changed(self) -> None:
        """Re-read saved settings (after a successful settings save)."""

        self._settings = self._load_settings()
        self.refresh()

    # -- indicator ---------------------------------------------------------

    def _build_indicator(self):
        """Build the permanent indicator button; ``None`` without a window."""
        window = _main_window()
        if window is None:
            return None
        button = QtWidgets.QToolButton(window.statusBar())
        button.setObjectName("FreeCAD MCP Status")
        button.setAutoRaise(True)
        button.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        button.setAccessibleName("FreeCAD MCP server status")
        button.setIcon(QtGui.QIcon(_icon_path("mcp-workbench.svg")))
        button.clicked.connect(self._open_connection_details)
        window.statusBar().addPermanentWidget(button)
        return button

    def _open_connection_details(self):
        """Open Connection Details through the registered command."""
        # Invoke the existing command so the dialog works even before the
        # workbench has registered anything special for the button.
        try:
            FreeCADGui.runCommand(_DETAILS_COMMAND)
        except Exception:
            ConnectionDetailsCommand().Activated()

    def _tooltip(self, status: dict) -> str:
        """Build the indicator tooltip from one server status snapshot."""
        connection = status.get("connection") or {}
        gui = status.get("gui") or {}
        remote = bool(connection.get("remote_enabled"))
        # The bind address is informational; only the endpoint must be usable.
        bind_address = "0.0.0.0" if remote else "127.0.0.1"
        # The tooltip shares the dialog's endpoint mapping.
        endpoint = _display_endpoint(status)[0]
        lines = [
            f"Endpoint: {endpoint or 'not listening'}",
            f"Bind address: {bind_address}",
            f"Access: {'Network enabled' if remote else 'Local only'}",
            f"Dispatch health: {gui.get('state', 'unknown')}",
            f"Pending operations: {int(status.get('pendingOperations') or 0)}",
        ]
        if approved := status.get("projectFolders"):
            project = status.get("projectRoot") or _tr("No working folder selected")
            lines.append(f"Working folder: {project}")
            lines.append(f"Approved project folders: {len(approved)}")
        if _restart_required(self._settings, status):
            lines.append("Restart required to apply saved connection settings")
        return "\n".join(lines)

    # -- refresh -------------------------------------------------------------

    def refresh(self) -> None:
        """One bounded pass: poll state, then sync indicator and action.

        QAction handles are resolved fresh every pass (no caching of
        destroyed widgets); the toggle action's text, icon, hover text and
        availability are re-derived from the pure mapping every time.
        """

        status = mcp_server_module.server_status()
        state_map = _indicator_state(status)
        if self._button is not None:
            self._button.setText(state_map["text"])
            self._button.setToolTip(self._tooltip(status))
        window = _main_window()
        if window is None:
            return
        for action in window.findChildren(QtGui.QAction):
            if action.objectName() != _TOGGLE_COMMAND:
                continue
            if action is not self._toggle_action:
                # A rebuilt action starts from the GetResources defaults.
                self._toggle_action = action
                self._toggle_icon = None
            if action.text() != state_map["action_text"]:
                action.setText(state_map["action_text"])
            if state_map["action_icon"] != self._toggle_icon:
                action.setIcon(QtGui.QIcon(_icon_path(state_map["action_icon"])))
                self._toggle_icon = state_map["action_icon"]
            if action.toolTip() != state_map["action_tooltip"]:
                action.setToolTip(state_map["action_tooltip"])
            if action.statusTip() != state_map["action_tooltip"]:
                action.setStatusTip(state_map["action_tooltip"])
            if action.isEnabled() != state_map["action_enabled"]:
                action.setEnabled(state_map["action_enabled"])

    def shutdown(self) -> None:
        """Stop polling; the indicator dies with its parent window."""

        if self._timer is not None:
            self._timer.stop()


_controller = None


def initialize_ui():
    """Idempotently create the UI controller; ``None`` without a main window.

    Called from the deferred startup callback before the auto-start check
    and again from workbench Initialize after toolbar/menu construction.
    """

    global _controller
    if _controller is not None:
        return _controller
    window = _main_window()
    if window is None:
        return None
    try:
        _controller = McpUiController(window)
        application = QtCore.QCoreApplication.instance()
        if application is not None:
            application.aboutToQuit.connect(_controller.shutdown)
    except Exception:
        _controller = None
        return None
    return _controller


def _controller_refresh():
    """Refresh the controller if present; no-op without a main window."""
    controller = initialize_ui()
    if controller is not None:
        controller.refresh()


def _controller_settings_changed():
    """Reload controller settings if present; no-op without a main window."""
    controller = initialize_ui()
    if controller is not None:
        controller.settings_changed()


# ---------------------------------------------------------------------------
# Lifecycle toggle.
# ---------------------------------------------------------------------------


class ToggleMCPServerCommand:
    """One command for both directions: stop while running, start while fully stopped."""

    def GetResources(self):
        """Return the initial resources describing the stopped server state."""
        # Initial resources describe the stopped state; the controller
        # refresh rewrites text, icon, tooltip and availability from the
        # confirmed server state.
        return {
            "MenuText": "Start MCP Server",
            "ToolTip": "Start the embedded MCP server",
            "Pixmap": _icon_path("mcp-start.svg"),
        }

    def Activated(self):
        """Start or stop the server as the confirmed state allows."""
        state_map = _indicator_state(mcp_server_module.server_status())
        if state_map["stop_enabled"]:
            self._stop()
        elif state_map["start_enabled"]:
            self._start()
        else:
            # The state moved between the last refresh and this click;
            # report truth instead of forcing an invalid transition.
            message = state_map["text"]
            _show_status_bar(message)
            _report_message(f"[MCP] No action taken: {message}")

    def _start(self):
        """Start the server and report the outcome natively."""
        try:
            status = mcp_server_module.start_server()
        except (SettingsError, RuntimeError, OSError) as exc:
            _report_error(f"[MCP] Start failed: {exc}")
            _warn(f"Starting the MCP server failed:\n{exc}")
            _controller_refresh()
            return
        state = status.get("state")
        # The reported URL is the same copyable form the dialogs show.
        endpoint = _display_endpoint(status)[0] or "not listening"
        if state == "running":
            _show_status_bar(f"MCP server running at {endpoint}")
            _report_message(f"[MCP] Server started at {endpoint}")
        else:
            _show_status_bar(f"MCP server state: {state}")
            _report_message(f"[MCP] Server start returned state {state}")
        _controller_refresh()

    def _stop(self):
        """Request a server stop and report the draining or final state."""
        try:
            result = mcp_server_module.stop_server()
        except (SettingsError, RuntimeError, OSError) as exc:
            _report_error(f"[MCP] Stop failed: {exc}")
            _warn(f"Stopping the MCP server failed:\n{exc}")
            _controller_refresh()
            return
        state = result.get("state")
        pending = int(result.get("pendingOperations") or 0)
        if state == "draining" and pending:
            message = f"MCP is stopping; {pending} operations are still active."
        elif state == "draining":
            message = "MCP is stopping."
        else:
            message = "MCP server stopped."
        _show_status_bar(message)
        _report_message(
            f"[MCP] Server stop requested (state: {state}, pending operations: {pending})"
        )
        _controller_refresh()

    def IsActive(self):
        """Enable the command only while a start or stop transition is valid."""
        return _indicator_state(mcp_server_module.server_status())["action_enabled"]


# ---------------------------------------------------------------------------
# Connection Details.
# ---------------------------------------------------------------------------


def _network_host() -> str:
    """Return this machine's primary IPv4 address, loopback on failure.

    A UDP connect to a non-routable address selects the outbound
    interface without sending a packet. A loopback or wildcard result is
    unusable in a client URL, so it maps to 127.0.0.1.
    """

    # The probe socket is closed on every path, including connect failure.
    probe = None
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("10.255.255.255", 1))
        # getsockname() reports the local address selected by the route.
        host = str(probe.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        if probe is not None:
            probe.close()
    if not host or host == "0.0.0.0" or host.startswith("127."):
        return "127.0.0.1"
    return host


def _display_endpoint(status: dict) -> tuple[str | None, bool]:
    """Return the user-facing endpoint URL and whether the server is listening.

    The URL is ``None`` when no listening or configured port is known.
    Network mode advertises this machine's network address with the
    actual listening port, or the configured port otherwise. Local-only
    mode keeps the loopback form. The dialog, tooltip and startup
    messages share this mapping so they cannot disagree.
    """

    connection = status.get("connection") or {}
    network_active = bool(connection.get("remote_enabled"))
    actual_port = status.get("port")
    configured_port = connection.get("configured_port")
    running = status.get("state") in ("running", "starting", "draining")
    # A running server reports its bound port; otherwise the configured port is next.
    listening = bool(running and actual_port)
    if network_active:
        port = actual_port if listening else configured_port
        endpoint = f"http://{_network_host()}:{port}/mcp" if port else None
        return endpoint, listening
    if listening:
        endpoint = str(status.get("endpoint") or f"http://127.0.0.1:{actual_port}/mcp")
        return endpoint, True
    endpoint = f"http://127.0.0.1:{configured_port}/mcp" if configured_port else None
    return endpoint, False


def _connection_details(status: dict, saved: dict | None) -> dict:
    """Pure rows model for the Connection Details dialog.

    In network mode the copyable endpoint is this machine's network
    address with the actual or configured port. In local-only mode the
    endpoint stays loopback. The wildcard address is only ever shown as
    the bind address. Tokens are NOT part of the model — the dialog
    handles them separately and they never reach status snapshots or
    tooltips.
    """

    state = status.get("state")
    connection = status.get("connection") or {}
    if not connection and saved is not None:
        connection = {
            "remote_enabled": saved.get("remote_enabled", False),
            "allowed_ips": saved.get("allowed_ips", ""),
            "configured_port": saved.get("port"),
            "require_agent_sessions": saved.get("require_agent_sessions", False),
        }
    network_active = bool(connection.get("remote_enabled"))
    configured_port = connection.get("configured_port")
    # The shared mapping resolves listening state, port precedence and host.
    endpoint, listening = _display_endpoint({**status, "connection": connection})
    mode = "Network enabled" if network_active else "Local only"
    return {
        "state": state or "stopped",
        "mode": mode,
        "agent_sessions": bool(connection.get("require_agent_sessions")),
        "bind_address": "0.0.0.0" if network_active else "127.0.0.1",
        "allowed_ips": (
            str(connection.get("allowed_ips") or "(any host - open)")
            if network_active
            else "(loopback only)"
        ),
        "endpoint": endpoint,
        "listening": listening,
        "endpoint_copyable": bool(listening or configured_port),
        "configured_port": configured_port,
        "restart_required": _restart_required(saved, status),
    }


class ConnectionDetailsCommand:
    """Dialog reporting connection state, endpoint and the bearer token."""

    def GetResources(self):
        """Return the menu text, tooltip and icon for this command."""
        return {
            "MenuText": "Connection Details…",
            "ToolTip": (
                "Show the MCP endpoint, access mode and bearer token for connecting clients."
            ),
            "Pixmap": _icon_path("mcp-connection.svg"),
        }

    def Activated(self):
        """Show the details dialog with freshly loaded saved settings.

        A listening server's credential takes precedence over saved settings.
        """
        status = mcp_server_module.server_status()
        active = mcp_server_module.get_server() if status.get("port") else None
        try:
            saved = load_settings()
        except SettingsError as exc:
            _report_error(f"[MCP] Cannot load settings: {exc}")
            if active is None:
                _warn(f"Loading the saved settings failed:\n{exc}")
                return
            saved = None

        model = _connection_details(status, saved)
        saved_token = ""
        if saved is not None:
            key = "token" if saved.get("remote_enabled") else "local_token"
            saved_token = saved.get(key, "")
        token = active.connection_token() if active is not None else saved_token
        if saved_token and token != saved_token and not model["restart_required"]:
            model["restart_required"].append("authentication")

        parent = _main_window()
        dialog = QtWidgets.QDialog(parent)
        dialog.setWindowTitle(_tr("FreeCAD MCP — Connection Details"))
        dialog.setMinimumWidth(480)

        endpoint_field = QtWidgets.QLineEdit(model["endpoint"] or "", dialog)
        endpoint_field.setReadOnly(True)
        if not model["endpoint"]:
            endpoint_field.setPlaceholderText("Configured endpoint (not listening)")

        bind_field = QtWidgets.QLineEdit(model["bind_address"], dialog)
        bind_field.setReadOnly(True)
        mode_field = QtWidgets.QLineEdit(model["mode"], dialog)
        mode_field.setReadOnly(True)
        state_field = QtWidgets.QLineEdit(str(model["state"]), dialog)
        state_field.setReadOnly(True)
        allowed_field = QtWidgets.QLineEdit(model["allowed_ips"], dialog)
        allowed_field.setReadOnly(True)

        token_field = QtWidgets.QLineEdit(dialog)
        token_field.setReadOnly(True)
        token_field.setEchoMode(QtWidgets.QLineEdit.Password)
        token_field.setText(token)
        if not token:
            token_field.setPlaceholderText(_tr("Available after the server starts"))

        reveal = QtWidgets.QCheckBox(_tr("Reveal"), dialog)
        reveal.setChecked(False)
        reveal.setEnabled(bool(token))

        def _set_reveal(checked: bool) -> None:
            """Show the token in plain text only while Reveal is checked."""
            token_field.setEchoMode(
                QtWidgets.QLineEdit.Normal if checked else QtWidgets.QLineEdit.Password
            )

        reveal.toggled.connect(_set_reveal)

        copy_endpoint = QtWidgets.QPushButton(_tr("Copy Endpoint"), dialog)
        copy_endpoint.setEnabled(bool(model["endpoint_copyable"] and model["endpoint"]))

        def _copy_endpoint():
            """Copy the endpoint field to the clipboard and confirm."""
            QtWidgets.QApplication.clipboard().setText(endpoint_field.text())
            copy_endpoint.setText(_tr("Copied"))

        copy_endpoint.clicked.connect(_copy_endpoint)

        copy_token = QtWidgets.QPushButton(_tr("Copy Token"), dialog)
        copy_token.setEnabled(bool(token))

        def _copy_token():
            """Copy the token field to the clipboard and confirm."""
            QtWidgets.QApplication.clipboard().setText(token_field.text())
            copy_token.setText(_tr("Copied"))

        copy_token.clicked.connect(_copy_token)

        restart_note = QtWidgets.QLabel(dialog)
        if model["restart_required"]:
            restart_note.setText(_tr("Restart required to apply saved connection settings."))

        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close, parent=dialog)
        buttons.rejected.connect(dialog.reject)

        layout = QtWidgets.QFormLayout(dialog)
        layout.addRow(_tr("State:"), state_field)
        layout.addRow(_tr("Access:"), mode_field)
        layout.addRow(_tr("Endpoint:"), endpoint_field)
        layout.addRow(_tr("Bind address:"), bind_field)
        layout.addRow(_tr("Allowed IPs:"), allowed_field)
        token_label = (
            _tr("Session request token:") if model["agent_sessions"] else _tr("Bearer token:")
        )
        layout.addRow(token_label, token_field)
        layout.addRow("", reveal)
        if model["agent_sessions"]:
            note = QtWidgets.QLabel(
                _tr("Use the request token to ask FreeCAD for a temporary agent session."),
                dialog,
            )
            note.setWordWrap(True)
            layout.addRow(note)
        buttons_row = QtWidgets.QHBoxLayout()
        buttons_row.addWidget(copy_endpoint)
        buttons_row.addWidget(copy_token)
        buttons_row.addStretch(1)
        layout.addRow(buttons_row)
        if model["restart_required"]:
            layout.addRow(restart_note)
        layout.addRow(buttons)

        # Keyboard tab order follows the form.
        QtWidgets.QWidget.setTabOrder(endpoint_field, bind_field)
        QtWidgets.QWidget.setTabOrder(bind_field, mode_field)
        QtWidgets.QWidget.setTabOrder(mode_field, state_field)
        QtWidgets.QWidget.setTabOrder(state_field, allowed_field)
        QtWidgets.QWidget.setTabOrder(allowed_field, token_field)
        QtWidgets.QWidget.setTabOrder(token_field, reveal)
        QtWidgets.QWidget.setTabOrder(reveal, copy_endpoint)
        QtWidgets.QWidget.setTabOrder(copy_endpoint, copy_token)

        dialog.exec()


# ---------------------------------------------------------------------------
# Project approval and settings.
# ---------------------------------------------------------------------------


def _new_manager_dialog(name: str):
    """Return a modeless manager or focus the one already open."""
    window = _main_window()
    if window is None:
        return None
    existing = window.findChild(QtWidgets.QDialog, name)
    if existing is not None:
        if existing.isMinimized():
            existing.showNormal()
        existing.raise_()
        existing.activateWindow()
        return None
    dialog = QtWidgets.QDialog(window)
    dialog.setObjectName(name)
    dialog.setAttribute(QtCore.Qt.WA_DeleteOnClose)
    return dialog


def _show_manager_dialog(dialog, server, refresh) -> None:
    """Show a manager and refresh it while the same server is running."""
    timer = QtCore.QTimer(dialog)
    timer.setInterval(500)

    def poll():
        if mcp_server_module.get_server() is not server or not server.status()["running"]:
            dialog.reject()
        else:
            refresh()

    def finished(_result):
        timer.stop()
        dialog.setObjectName("")  # Allow a new manager before deferred deletion runs.

    dialog.finished.connect(finished)
    timer.timeout.connect(poll)
    refresh()
    timer.start()
    dialog.show()


def _approve_project_folder(server, window, session_id=None) -> None:
    """Show the folder picker and the one-time local trust decision."""
    try:
        root = server.project_status(session_id)["projectRoot"]
        folder = QtWidgets.QFileDialog.getExistingDirectory(
            window, _tr("Choose Project Folder"), root or os.path.expanduser("~")
        )
        if not folder:
            return
        directory = server.project_folder(folder)
        server.check_project_folder_available(directory, session_id)
        show_warning = server.settings.get("show_project_trust_warning", True)
        approved, suppress_warning = gui_approval.confirm_project_folder(
            FreeCADGui,
            directory,
            show_warning=show_warning,
            parent=window,
            session_label=server.agent_session_label(session_id) if session_id else None,
        )
    except ToolError as exc:
        _warn(str(exc), parent=window)
        return
    if not approved:
        return

    try:
        server.approve_project_folder(directory, session_id=session_id)
    except ToolError as exc:
        _warn(str(exc), parent=window)
        return
    _controller_refresh()
    _show_status_bar(_tr("MCP project folder approved: {folder}").format(folder=directory))
    if suppress_warning:
        try:
            server.suppress_project_trust_warning()
        except SettingsError as exc:
            _warn(
                _tr("Could not save the project warning preference: {error}").format(error=exc),
                parent=window,
            )


class ManageProjectFoldersCommand:
    """Review the active folder grants and choose the working folder."""

    def GetResources(self):
        return {
            "MenuText": _tr("Manage Project Folders…"),
            "ToolTip": _tr("Add or revoke folder grants and choose the working folder"),
        }

    def IsActive(self):
        status = mcp_server_module.server_status()
        return status["state"] == "running" and not status["connection"].get(
            "require_agent_sessions"
        )

    def Activated(self):
        server = mcp_server_module.get_server()
        if server is not None and self.IsActive():
            _manage_project_folders(server)


def _manage_project_folders(server, session_id=None) -> None:
    """Manage folder approvals for the selected session."""
    name = _MANAGE_PROJECTS_COMMAND if session_id is None else f"ProjectFolders_{session_id}"
    dialog = _new_manager_dialog(name)
    if dialog is None:
        return
    title = _tr("Manage Project Folders")
    if session_id is not None:
        title += " — " + server.agent_session_label(session_id)
    dialog.setWindowTitle(title)
    dialog.setMinimumWidth(560)
    folders = QtWidgets.QListWidget(dialog)
    folders.setAccessibleName(_tr("Approved project folders"))
    note = QtWidgets.QLabel(dialog)
    note.setTextFormat(QtCore.Qt.PlainText)
    note.setWordWrap(True)
    add = QtWidgets.QPushButton(_tr("Add Folder…"), dialog)
    working = QtWidgets.QPushButton(_tr("Use as Working Folder"), dialog)
    revoke = QtWidgets.QPushButton(_tr("Revoke"), dialog)
    revoke_all = QtWidgets.QPushButton(_tr("Revoke All"), dialog)
    project = {}

    def selection():
        item = folders.currentItem()
        return item.data(QtCore.Qt.UserRole) if item is not None else None

    def update_selection(*_args):
        selected = selection()
        approved = project["projectFolders"]
        working.setEnabled(selected is not None and selected != project["projectRoot"])
        revoke.setEnabled(selected is not None)
        revoke_all.setEnabled(bool(approved))
        parents = [
            path
            for path in approved
            if selected is not None and path != selected and path_in_root(selected, path)
        ]
        if parents:
            note.setText(
                _tr(
                    "A parent folder also covers this directory. Revoking this entry leaves "
                    "access through {folder}."
                ).format(folder=max(parents, key=len))
            )
        elif approved and project["projectRoot"] is None:
            note.setText(_tr("Select a working folder to use relative paths."))
        else:
            note.setText(_tr("Relative paths use the working folder."))

    def refresh():
        nonlocal project
        try:
            current = server.project_status(session_id)
        except ToolError:
            dialog.reject()  # The parent agent session was revoked.
            return
        if current == project:
            return
        selected = selection()
        project = current
        root = project["projectRoot"]
        approved = project["projectFolders"]
        folders.clear()
        for directory in approved:
            label = (
                _tr("{folder} (Working folder)").format(folder=directory)
                if directory == root
                else directory
            )
            row = QtWidgets.QListWidgetItem(label, folders)
            row.setData(QtCore.Qt.UserRole, directory)
            if directory == (selected if selected in approved else root):
                folders.setCurrentItem(row)
        update_selection()

    def change(callback):
        try:
            callback()
        except ToolError as exc:
            _warn(str(exc), parent=dialog)
        _controller_refresh()
        refresh()

    def change_selected(callback):
        directory = selection()
        if directory is not None:
            change(lambda: callback(directory))

    folders.currentItemChanged.connect(update_selection)
    add.clicked.connect(lambda: change(lambda: _approve_project_folder(server, dialog, session_id)))
    working.clicked.connect(
        lambda: change_selected(lambda path: server.set_working_folder(path, session_id=session_id))
    )
    revoke.clicked.connect(
        lambda: change_selected(
            lambda path: server.revoke_project_folder(path, session_id=session_id)
        )
    )
    revoke_all.clicked.connect(
        lambda: change(lambda: server.revoke_project_folder(session_id=session_id))
    )
    close = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close, parent=dialog)
    close.rejected.connect(dialog.reject)
    actions = QtWidgets.QHBoxLayout()
    for button in (add, working, revoke, revoke_all):
        actions.addWidget(button)
    layout = QtWidgets.QVBoxLayout(dialog)
    layout.addWidget(folders)
    layout.addWidget(note)
    layout.addLayout(actions)
    layout.addWidget(close)
    _show_manager_dialog(dialog, server, refresh)


class EndProjectAccessCommand:
    """Return to individual approvals for file operations."""

    def GetResources(self):
        return {
            "MenuText": _tr("End Project Access"),
            "ToolTip": _tr("Revoke all project folder grants"),
        }

    def IsActive(self):
        return bool(mcp_server_module.server_status().get("projectFolders"))

    def Activated(self):
        server = mcp_server_module.get_server()
        if server is not None and server.project_restricted:
            try:
                server.revoke_project_folder()
            except ToolError as exc:
                _warn(str(exc))
                return
            _controller_refresh()
            _show_status_bar(_tr("MCP project folder approval ended"))


class ManageAgentSessionsCommand:
    """Create and revoke local credentials and manage each agent's folders."""

    def GetResources(self):
        return {
            "MenuText": _tr("Manage Agent Sessions…"),
            "ToolTip": _tr("Create separate credentials and manage each agent's project access"),
            "Pixmap": _icon_path("mcp-connection.svg"),
        }

    def IsActive(self):
        status = mcp_server_module.server_status()
        return status["state"] == "running" and bool(
            status["connection"].get("require_agent_sessions")
        )

    def Activated(self):
        server = mcp_server_module.get_server()
        if server is None or not self.IsActive():
            return
        dialog = _new_manager_dialog(_AGENT_SESSIONS_COMMAND)
        if dialog is None:
            return
        dialog.setWindowTitle(_tr("Manage Agent Sessions"))
        empty_message = QtWidgets.QLabel(_tr("No agent sessions yet."), dialog)
        sessions = QtWidgets.QTreeWidget(dialog)
        sessions.setAccessibleName(_tr("Agent sessions"))
        actions_column, keep_column = 1, 2
        sessions.setHeaderLabels([_tr("Agent session"), _tr("Actions"), _tr("Keep after restart")])
        sessions.setRootIsDecorated(False)
        sessions.setUniformRowHeights(True)
        header = sessions.header()
        header.setSectionsMovable(False)
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.Stretch)
        header.setSectionResizeMode(actions_column, QtWidgets.QHeaderView.ResizeToContents)
        header.setSectionResizeMode(keep_column, QtWidgets.QHeaderView.ResizeToContents)
        add = QtWidgets.QPushButton(_tr("New Session…"), dialog)
        copy_action = QtGui.QAction(_tr("Copy Token"), dialog)
        copy_action.setShortcuts(QtGui.QKeySequence.StandardKey.Copy)
        copy_action.setShortcutContext(QtCore.Qt.WidgetWithChildrenShortcut)
        dialog.addAction(copy_action)
        listed_sessions = None

        def fit_sessions(count: int, *, resize_dialog: bool) -> None:
            empty_message.setVisible(count == 0)
            note.setVisible(count > 0)
            sessions.setVisible(count > 0)
            if count:
                frame = 2 * sessions.frameWidth()
                height = (
                    header.sizeHint().height()
                    + min(count, 8) * sessions.sizeHintForRow(0)
                    + sessions.horizontalScrollBar().sizeHint().height()
                    + frame
                )
                sessions.setMinimumHeight(height)
                margins = layout.contentsMargins()
                width = (
                    max(160, header.sectionSizeHint(0))
                    + max(
                        sessions.sizeHintForColumn(actions_column),
                        header.sectionSizeHint(actions_column),
                    )
                    + max(
                        sessions.sizeHintForColumn(keep_column), header.sectionSizeHint(keep_column)
                    )
                    + sessions.verticalScrollBar().sizeHint().width()
                    + frame
                    + margins.left()
                    + margins.right()
                )
                dialog.setMinimumWidth(max(520, width))
            else:
                add.setFocus()
                dialog.setMinimumWidth(340)
            layout.activate()
            if resize_dialog:
                dialog.adjustSize()

        def row_actions(session_id, label, available):
            panel = QtWidgets.QWidget(sessions)
            controls = QtWidgets.QHBoxLayout(panel)
            controls.setContentsMargins(3, 1, 3, 1)
            controls.setSpacing(3)
            for icon_name, caption, tooltip, callback in (
                ("edit-copy", _tr("Copy Token"), _tr("Copy token for {session}"), copy),
                (
                    "folder-open",
                    _tr("Manage Folders…"),
                    _tr("Manage folders for {session}"),
                    lambda identity: _manage_project_folders(server, identity),
                ),
                (
                    "edit-delete",
                    _tr("Revoke"),
                    _tr("Immediately revoke the token for {session} and cancel its work"),
                    end,
                ),
            ):
                button = QtWidgets.QToolButton(panel)
                button.setAutoRaise(True)
                button.setFocusPolicy(QtCore.Qt.StrongFocus)
                icon = QtGui.QIcon.fromTheme(icon_name)
                if icon.isNull():
                    button.setText(caption)
                    button.setToolButtonStyle(QtCore.Qt.ToolButtonTextOnly)
                else:
                    button.setIcon(icon)
                    button.setIconSize(QtCore.QSize(16, 16))
                description = tooltip.format(session=label)
                button.setToolTip(description)
                button.setAccessibleName(description)
                if callback is not end:
                    button.setEnabled(available)
                if callback is end:
                    controls.addSpacing(8)
                button.clicked.connect(
                    lambda _checked=False, handler=callback: with_session(session_id, handler)
                )
                controls.addWidget(button)
            return panel

        def refresh(selection=None):
            nonlocal listed_sessions
            current = server.agent_session_rows()
            if current == listed_sessions:
                return
            selected = sessions.selectedItems()
            if selection is None and selected:
                selection = selected[0].data(0, QtCore.Qt.UserRole)
            resize_dialog = listed_sessions is None or bool(current) != bool(listed_sessions)
            listed_sessions = current
            with QtCore.QSignalBlocker(sessions):
                sessions.clear()
                for session_id, label, persistent, available in current:
                    name = f"{label} ({session_id[:8]})"
                    if not available:
                        name += _tr(" — Unavailable")
                    row = QtWidgets.QTreeWidgetItem(sessions, [name])
                    row.setData(0, QtCore.Qt.UserRole, session_id)
                    row.setToolTip(
                        0,
                        label if available else _tr("Restart the server to reload saved sessions."),
                    )
                    panel = row_actions(session_id, label, available)
                    row.setSizeHint(actions_column, panel.sizeHint())
                    sessions.setItemWidget(row, actions_column, panel)
                    keep = QtWidgets.QCheckBox(sessions)
                    keep.setAccessibleName(
                        _tr("Keep {session} after restart").format(session=label)
                    )
                    keep.setFocusPolicy(QtCore.Qt.StrongFocus)
                    keep.setEnabled(available)
                    keep.setChecked(persistent)
                    keep.toggled.connect(
                        lambda checked, identity=session_id, checkbox=keep: persistence_changed(
                            identity, checkbox, checked
                        )
                    )
                    sessions.setItemWidget(row, keep_column, keep)
                    if session_id == selection:
                        sessions.setCurrentItem(row)
            fit_sessions(len(current), resize_dialog=resize_dialog)
            update_copy_action()

        def persistence_changed(session_id, checkbox, persistent):
            nonlocal listed_sessions
            try:
                server.set_agent_session_persistent(session_id, persistent)
            except ToolError as exc:
                with QtCore.QSignalBlocker(checkbox):
                    checkbox.setChecked(not persistent)
                _warn(str(exc), parent=dialog)
                refresh()
                return
            listed_sessions = [
                (identity, label, persistent if identity == session_id else checked, available)
                for identity, label, checked, available in listed_sessions
            ]

        def create():
            label, accepted = QtWidgets.QInputDialog.getText(
                dialog, _tr("New Agent Session"), _tr("Session name")
            )
            if accepted:
                try:
                    refresh(server.create_agent_session(label))
                except ToolError as exc:
                    _warn(str(exc), parent=dialog)

        def with_session(session_id, callback):
            try:
                callback(session_id)
            except ToolError as exc:
                _warn(str(exc), parent=dialog)
                refresh()

        def copy(session_id):
            token = server.agent_session_token(session_id)
            QtWidgets.QApplication.clipboard().setText(token)
            _show_status_bar(_tr("Agent token copied."))

        def update_copy_action():
            copy_action.setEnabled(sessions.topLevelItemCount() > 0)

        def copy_selected():
            selected = sessions.selectedItems()
            focused = QtWidgets.QApplication.focusWidget()
            if focused is not None:
                # Row buttons can take focus without changing tree selection.
                for index in range(sessions.topLevelItemCount()):
                    row = sessions.topLevelItem(index)
                    panel = sessions.itemWidget(row, actions_column)
                    if focused is sessions.itemWidget(row, keep_column) or (
                        panel is not None and panel.isAncestorOf(focused)
                    ):
                        selected = [row]
                        break
            if selected:
                with_session(selected[0].data(0, QtCore.Qt.UserRole), copy)

        def end(session_id):
            clipboard = QtWidgets.QApplication.clipboard()
            value = clipboard.text()
            clear_clipboard = server.agent_session_matches_token(session_id, value)
            try:
                server.revoke_agent_session(session_id)
            finally:
                if clear_clipboard and clipboard.text() == value:
                    clipboard.clear()
            refresh()

        copy_action.triggered.connect(copy_selected)
        add.clicked.connect(create)
        close = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close, parent=dialog)
        close.rejected.connect(dialog.reject)
        note = QtWidgets.QLabel(
            _tr(
                "Use a different token for each client. Checked sessions keep their "
                "credentials and folder grants after a restart."
            ),
            dialog,
        )
        note.setWordWrap(True)
        footer = QtWidgets.QHBoxLayout()
        footer.addWidget(add)
        footer.addStretch(1)
        footer.addWidget(close)
        layout = QtWidgets.QVBoxLayout(dialog)
        layout.addWidget(empty_message)
        layout.addWidget(note)
        layout.addWidget(sessions, 1)
        layout.addLayout(footer)
        _show_manager_dialog(dialog, server, refresh)


class MCPSettingsCommand:
    """Dialog for editing and persisting the embedded MCP server settings."""

    def GetResources(self):
        """Return the menu text, tooltip and icon for this command."""
        return {
            "MenuText": "MCP Settings…",
            "ToolTip": "Configure the MCP server port, auto-start, network "
            "access, allowed IPs, allowed roots, recovery copies and "
            "scripting.",
            "Pixmap": _icon_path("mcp-workbench.svg"),
        }

    def Activated(self):
        """Show the settings dialog, save valid edits and apply them."""
        try:
            settings = load_settings()
        except SettingsError as exc:
            _report_error(f"[MCP] Cannot load settings: {exc}")
            _warn(f"Loading the saved settings failed:\n{exc}")
            return

        parent = _main_window()
        dialog = QtWidgets.QDialog(parent)
        dialog.setWindowTitle(_tr("FreeCAD MCP — Settings"))
        dialog.setMinimumWidth(460)

        port_field = QtWidgets.QSpinBox(dialog)
        port_field.setRange(0, 65535)
        port_field.setValue(int(settings.get("port") or 0))

        auto_start = QtWidgets.QCheckBox(
            _tr("Start the server automatically when FreeCAD launches"), dialog
        )
        auto_start.setChecked(bool(settings.get("auto_start", False)))

        network = QtWidgets.QCheckBox(
            _tr("Allow network connections (non-loopback clients)"), dialog
        )
        network.setChecked(bool(settings.get("remote_enabled", False)))
        network_note = QtWidgets.QLabel(
            _tr("Each client must present its bearer token on every request."),
            dialog,
        )
        network_note.setWordWrap(True)
        network_note.setIndent(20)

        ips_field = QtWidgets.QLineEdit(str(settings.get("allowed_ips", "")), dialog)
        ips_field.setPlaceholderText(
            _tr("e.g. 192.168.1.0/24, 10.0.0.5 - empty allows any host (the token stays required)")
        )
        ips_error = QtWidgets.QLabel(dialog)
        ips_error.setWordWrap(True)
        ips_error.hide()

        roots_field = QtWidgets.QPlainTextEdit(dialog)
        roots_field.setPlaceholderText(_tr("One directory per line"))
        roots_field.setPlainText("\n".join(str(root) for root in settings.get("allowed_roots", [])))
        roots_error = QtWidgets.QLabel(dialog)
        roots_error.setWordWrap(True)
        roots_error.hide()

        recovery_enabled = QtWidgets.QCheckBox(
            _tr("Create recovery copies before expensive features"), dialog
        )
        recovery_enabled.setChecked(bool(settings.get("recovery_enabled", False)))
        recovery_field = QtWidgets.QLineEdit(str(settings.get("recovery_directory", "")), dialog)
        recovery_field.setPlaceholderText(_tr("Directory for recovery copies in shared mode"))
        recovery_error = QtWidgets.QLabel(dialog)
        recovery_error.setWordWrap(True)
        recovery_error.hide()

        allow_scripts = QtWidgets.QCheckBox(
            _tr("Enable unrestricted Python (full local privileges)"), dialog
        )
        allow_scripts.setChecked(bool(settings.get("allow_scripts", False)))

        agent_sessions = QtWidgets.QCheckBox(
            _tr("Require separate agent sessions (requires server restart)"), dialog
        )
        agent_sessions.setChecked(bool(settings.get("require_agent_sessions", False)))

        project_warning = QtWidgets.QCheckBox(
            _tr("Show a warning when approving project folders"), dialog
        )
        project_warning.setChecked(bool(settings.get("show_project_trust_warning", True)))

        outcome = {}

        def _set_error(label, message: str) -> None:
            """Show a validation error on a label, hiding it when empty."""
            label.setText(message)
            label.setVisible(bool(message))

        def _save() -> None:
            """Validate the form, persist the settings and close on success."""
            _set_error(ips_error, "")
            _set_error(roots_error, "")
            _set_error(recovery_error, "")
            valid_ips, ip_errors = validate_allowed_ips(ips_field.text().strip())
            if ip_errors:
                _set_error(ips_error, "Allowed IPs: " + "; ".join(ip_errors))
                return
            roots = [line.strip() for line in roots_field.toPlainText().splitlines()]
            roots = [line for line in roots if line]
            if not roots:
                _set_error(roots_error, "Allowed roots: add at least one directory.")
                return
            saved = dict(settings)
            saved["port"] = port_field.value()
            saved["auto_start"] = auto_start.isChecked()
            saved["remote_enabled"] = network.isChecked()
            saved["allowed_ips"] = ", ".join(valid_ips)
            saved["allowed_roots"] = roots
            saved["recovery_enabled"] = recovery_enabled.isChecked()
            saved["recovery_directory"] = recovery_field.text().strip()
            saved["allow_scripts"] = allow_scripts.isChecked()
            saved["show_project_trust_warning"] = project_warning.isChecked()
            saved["require_agent_sessions"] = agent_sessions.isChecked()
            if (
                saved["recovery_enabled"]
                and not saved["require_agent_sessions"]
                and not saved["recovery_directory"]
            ):
                _set_error(
                    recovery_error,
                    "Recovery: provide a directory or disable recovery copies.",
                )
                return
            token_generated = False
            if saved["remote_enabled"] and not saved.get("token"):
                # save_settings rejects a missing token; generate one here
                # instead. It is never shown in this dialog — clients read
                # it from Connection Details.
                saved["token"] = secrets.token_urlsafe(32)
                token_generated = True
            try:
                running = mcp_server_module.get_server()
                check_roots = running.check_allowed_roots if running is not None else None
                saved = save_settings(saved, before_write=check_roots)
            except ToolError as exc:
                _warn(str(exc), parent=dialog)
                return
            except SettingsError as exc:
                _report_error(f"[MCP] Cannot save settings: {exc}")
                if isinstance(exc, SettingsWriteAfterPrune):
                    message = _tr("The settings write failed after some saved grants were retired.")
                    if running is not None and running.require_agent_sessions:
                        message += "\n" + _tr("Restart the MCP server to reload saved sessions.")
                    _warn(f"{message}\n{exc}", parent=dialog)
                else:
                    _warn(f"Saving the settings failed:\n{exc}\nSettings are unchanged.")
                return
            settings.update(saved)
            outcome["saved"] = saved
            outcome["applied"] = {"applied": [], "restartRequired": []}
            outcome["token_generated"] = outcome.get("token_generated", False) or token_generated
            try:
                applied = mcp_server_module.apply_settings(saved)
            except ToolError as exc:
                _warn(
                    f"The settings were saved to the profile. The running server still uses "
                    f"its previous settings.\n{exc}",
                    parent=dialog,
                )
                return
            outcome["applied"] = applied
            dialog.accept()

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel,
            parent=dialog,
        )
        buttons.accepted.connect(_save)
        buttons.rejected.connect(dialog.reject)

        layout = QtWidgets.QFormLayout(dialog)
        layout.addRow(_tr("Port:"), port_field)
        layout.addRow("", auto_start)
        layout.addRow("", network)
        layout.addRow("", network_note)
        layout.addRow(_tr("Allowed IPs:"), ips_field)
        layout.addRow("", ips_error)
        layout.addRow(_tr("Allowed roots:"), roots_field)
        layout.addRow("", roots_error)
        layout.addRow("", recovery_enabled)
        layout.addRow(_tr("Recovery directory:"), recovery_field)
        layout.addRow("", recovery_error)
        layout.addRow("", allow_scripts)
        layout.addRow("", agent_sessions)
        layout.addRow("", project_warning)
        layout.addRow(buttons)

        # Keyboard tab order follows the form.
        QtWidgets.QWidget.setTabOrder(port_field, auto_start)
        QtWidgets.QWidget.setTabOrder(auto_start, network)
        QtWidgets.QWidget.setTabOrder(network, ips_field)
        QtWidgets.QWidget.setTabOrder(ips_field, roots_field)
        QtWidgets.QWidget.setTabOrder(roots_field, recovery_enabled)
        QtWidgets.QWidget.setTabOrder(recovery_enabled, recovery_field)
        QtWidgets.QWidget.setTabOrder(recovery_field, allow_scripts)
        QtWidgets.QWidget.setTabOrder(allow_scripts, agent_sessions)
        QtWidgets.QWidget.setTabOrder(agent_sessions, project_warning)

        dialog.exec()
        if "saved" not in outcome:
            return
        saved = outcome["saved"]
        applied = outcome["applied"]
        _controller_settings_changed()
        _report_message(
            "[MCP] Settings saved: port "
            f"{saved['port']}; auto-start "
            f"{'on' if saved['auto_start'] else 'off'}; network access "
            f"{'enabled' if saved['remote_enabled'] else 'disabled (Local only)'}; "
            f"allowed IPs {saved['allowed_ips'] or '(any host - open)'}; "
            f"{len(saved['allowed_roots'])} allowed root(s)."
        )
        if outcome["token_generated"]:
            _report_message(
                "[MCP] A bearer token was generated for network access; "
                "clients can view it in Connection Details."
            )
        if applied["applied"]:
            _report_message("[MCP] Applied without restart: " + ", ".join(applied["applied"]) + ".")
        if applied.get("profileReloadRequired"):
            _warn(
                _tr("Restart the MCP server to reload saved sessions and recheck their grants."),
                parent=parent,
            )
        pending = _restart_required(saved, mcp_server_module.server_status())
        if any(
            key in applied["restartRequired"] for key in ("recovery_enabled", "recovery_directory")
        ):
            pending.append(_tr("recovery settings"))
        if pending:
            _report_message("[MCP] Restart the MCP server to apply: " + ", ".join(pending) + ".")

    def IsActive(self):
        """Keep the settings command always available."""
        return True


# ---------------------------------------------------------------------------
# Registration.
# ---------------------------------------------------------------------------

_REGISTERED = False


def register_commands() -> None:
    """Register the workbench commands with FreeCADGui exactly once."""
    global _REGISTERED
    if _REGISTERED:
        return
    FreeCADGui.addCommand(_TOGGLE_COMMAND, ToggleMCPServerCommand())
    FreeCADGui.addCommand(_DETAILS_COMMAND, ConnectionDetailsCommand())
    FreeCADGui.addCommand(_SETTINGS_COMMAND, MCPSettingsCommand())
    FreeCADGui.addCommand(_MANAGE_PROJECTS_COMMAND, ManageProjectFoldersCommand())
    FreeCADGui.addCommand(_END_PROJECT_COMMAND, EndProjectAccessCommand())
    FreeCADGui.addCommand(_AGENT_SESSIONS_COMMAND, ManageAgentSessionsCommand())
    _REGISTERED = True
