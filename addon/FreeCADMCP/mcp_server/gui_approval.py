"""Consent prompts owned by FreeCAD's GUI."""

from __future__ import annotations

import threading
import time
from typing import Any

from PySide import QtCore, QtWidgets

from .protocol import CONSENT_DENIED, ToolError

_CANCEL_CHECK_MS = 100
_FOLDER_TRUST_WARNING = (
    "Only approve folders you trust. Opening an .FCStd file can execute "
    "embedded Python with your user permissions."
)


def _tr(text: str) -> str:
    return QtWidgets.QApplication.translate("FreeCADMCP", text)


def confirm_operation(
    gui: Any,
    message: str,
    *,
    cancel_event: threading.Event,
    timeout_s: float,
    details_text: str | None = None,
) -> bool:
    """Wait on the GUI thread for an explicit Allow Once click."""
    approved, _ = _confirm(
        gui,
        message,
        title="FreeCAD MCP approval",
        approve_text="Allow Once",
        cancel_event=cancel_event,
        timeout_s=timeout_s,
        details_text=details_text,
    )
    return approved


def confirm_agent_session(
    gui: Any,
    label: str,
    reason: str,
    *,
    directory: str | None,
    show_warning: bool,
    cancel_event: threading.Event,
    timeout_s: float,
) -> tuple[bool, bool]:
    """Approve a temporary session and its optional initial folder together."""
    message = _tr('An MCP client requests a temporary session named "{session}".').format(
        session=label if label.isprintable() else repr(label)
    )
    if directory is not None:
        message += "\n\n" + _tr("Project folder and subfolders (read and write)") + "\n"
        message += directory if directory.isprintable() else repr(directory)
        message += "\n" + _tr(
            "The agent can load, edit, save and export models, including overwriting files. "
            "Discarding unsaved changes still requires approval."
        )
    message += "\n\n" + _tr("Reason") + "\n"
    message += reason if reason.isprintable() else repr(reason)
    message += "\n\n" + _tr("The session lasts until you revoke it or stop the MCP server.")
    if show_warning:
        message += "\n\n" + _tr(_FOLDER_TRUST_WARNING)
    return _confirm(
        gui,
        message,
        title=_tr("FreeCAD MCP — Session Request"),
        approve_text=_tr("Create Session and Approve Folder")
        if directory is not None
        else _tr("Create Session"),
        cancel_event=cancel_event,
        timeout_s=timeout_s,
        warning=show_warning,
        checkbox_text=_tr("Don't show this warning again") if show_warning else None,
    )


def confirm_project_folder(
    gui: Any,
    directory: str,
    *,
    show_warning: bool,
    reason: str | None = None,
    session_label: str | None = None,
    parent: Any = None,
    cancel_event: threading.Event | None = None,
    timeout_s: float | None = None,
) -> tuple[bool, bool]:
    """Ask for a folder grant and return the decision and warning preference."""
    folder = directory if directory.isprintable() else repr(directory)
    if session_label is None:
        message = _tr(
            "Approve this folder and its subfolders for all authenticated MCP clients?\n\n"
            "{folder}\n\n"
            "The grant lasts until you revoke it or stop the MCP server. "
            "Clients can load, edit, save and export models, including overwriting files. "
            "Discarding unsaved changes and running submitted Python still require approval."
        ).format(folder=folder)
    else:
        message = _tr(
            "Approve this folder and its subfolders for agent session {session}?\n\n"
            "{folder}\n\n"
            "The agent can load, edit, save and export models, including overwriting files. "
            "Discarding unsaved changes still requires approval."
        ).format(session=session_label, folder=folder)
    if reason is not None:
        message += "\n\n" + _tr("Reason from the MCP client") + "\n"
        message += reason if reason.isprintable() else repr(reason)
    if show_warning:
        message += "\n\n" + _tr(_FOLDER_TRUST_WARNING)
    return _confirm(
        gui,
        message,
        title=_tr("Approve Project Folder"),
        approve_text=_tr("Approve Project Folder"),
        cancel_event=cancel_event,
        timeout_s=timeout_s,
        parent=parent,
        warning=show_warning,
        checkbox_text=_tr("Don't show this warning again") if show_warning else None,
    )


def _confirm(
    gui: Any,
    message: str,
    *,
    title: str,
    approve_text: str,
    cancel_event: threading.Event | None,
    timeout_s: float | None,
    details_text: str | None = None,
    parent: Any = None,
    warning: bool = True,
    checkbox_text: str | None = None,
) -> tuple[bool, bool]:
    """Run a native modal dialog and reject it on cancellation or expiry."""
    deadline = None if timeout_s is None else time.monotonic() + timeout_s

    def refusal() -> ToolError | None:
        if cancel_event is not None and cancel_event.is_set():
            return ToolError(CONSENT_DENIED, "FreeCAD approval cancelled", {"reason": "cancelled"})
        if deadline is not None and time.monotonic() >= deadline:
            return ToolError(CONSENT_DENIED, "FreeCAD approval timed out", {"reason": "timeout"})
        return None

    error = refusal()
    if error is not None:
        raise error

    try:
        app = QtWidgets.QApplication.instance()
        window = parent if parent is not None else gui.getMainWindow()
        if (
            app is None
            or app.closingDown()
            or window is None
            or not window.isVisible()
            or app.activeModalWidget() not in (None, parent)
            or app.activePopupWidget() is not None
        ):
            raise RuntimeError("no available FreeCAD main window")

        dialog = QtWidgets.QMessageBox(window)
        dialog.setWindowTitle(title)
        dialog.setIcon(QtWidgets.QMessageBox.Warning if warning else QtWidgets.QMessageBox.Question)
        dialog.setTextFormat(QtCore.Qt.PlainText)
        dialog.setText(message)
        if details_text is not None:
            dialog.setDetailedText(details_text)
        checkbox = None
        if checkbox_text is not None:
            checkbox = QtWidgets.QCheckBox(checkbox_text, dialog)
            dialog.setCheckBox(checkbox)
        allow = dialog.addButton(approve_text, QtWidgets.QMessageBox.AcceptRole)
        cancel = dialog.addButton(QtWidgets.QMessageBox.Cancel)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)

        timer = QtCore.QTimer(dialog)

        def check_wait() -> None:
            if refusal() is not None:
                dialog.reject()

        timer.timeout.connect(check_wait)
        # The dispatcher's reentrancy guard prevents other MCP work from
        # running while the modal dialog processes GUI events.
        app.setOverrideCursor(QtCore.Qt.ArrowCursor)
        try:
            timer.start(_CANCEL_CHECK_MS)
            dialog.exec()
            approved = (
                dialog.clickedButton() is allow and not app.closingDown() and window.isVisible()
            )
            checked = approved and checkbox is not None and checkbox.isChecked()
        finally:
            app.restoreOverrideCursor()
            timer.stop()
            dialog.deleteLater()
    except Exception as exc:
        raise ToolError(
            CONSENT_DENIED,
            "FreeCAD could not show its approval dialog",
            {"reason": "approval_unavailable"},
        ) from exc

    error = refusal()
    if error is not None:
        raise error
    return approved, checked
