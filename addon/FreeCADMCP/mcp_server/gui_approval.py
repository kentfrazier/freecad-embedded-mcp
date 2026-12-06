"""One-use consent prompt owned by FreeCAD's main window."""

from __future__ import annotations

import threading
import time
from typing import Any

from PySide import QtCore, QtWidgets

from .protocol import CONSENT_DENIED, ToolError

_CANCEL_CHECK_MS = 100


def confirm_operation(
    gui: Any,
    message: str,
    *,
    cancel_event: threading.Event,
    timeout_s: float,
    details_text: str | None = None,
) -> bool:
    """Wait on the GUI thread for an explicit Allow Once click."""
    deadline = time.monotonic() + timeout_s

    def refusal() -> ToolError | None:
        if cancel_event.is_set():
            return ToolError(CONSENT_DENIED, "FreeCAD approval cancelled", {"reason": "cancelled"})
        if time.monotonic() >= deadline:
            return ToolError(CONSENT_DENIED, "FreeCAD approval timed out", {"reason": "timeout"})
        return None

    error = refusal()
    if error is not None:
        raise error

    try:
        app = QtWidgets.QApplication.instance()
        window = gui.getMainWindow()
        if (
            app is None
            or app.closingDown()
            or window is None
            or not window.isVisible()
            or app.activeModalWidget() is not None
            or app.activePopupWidget() is not None
        ):
            raise RuntimeError("no available FreeCAD main window")

        dialog = QtWidgets.QMessageBox(window)
        dialog.setWindowTitle("FreeCAD MCP approval")
        dialog.setIcon(QtWidgets.QMessageBox.Warning)
        dialog.setTextFormat(QtCore.Qt.PlainText)
        dialog.setText(message)
        if details_text is not None:
            dialog.setDetailedText(details_text)
        allow = dialog.addButton("Allow Once", QtWidgets.QMessageBox.AcceptRole)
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
    return approved
