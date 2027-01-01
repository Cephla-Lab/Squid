"""The question asked before a long run when Windows may restart the computer during it."""

from qtpy.QtWidgets import QMessageBox, QWidget

import squid.logging
from squid import windows_update


def confirm_despite_windows_restart(parent: QWidget) -> bool:
    """True to go ahead: nothing threatens a restart, or the user chose to start anyway."""
    risks = windows_update.restart_risks()
    if not risks:
        return True
    log = squid.logging.get_logger(__name__)
    log.warning(f"Windows may restart during this run: {' '.join(risks)}")

    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("Windows May Restart")
    box.setText("\n\n".join(risks))
    box.setInformativeText(
        "A restart would stop the run. Before starting, restart the computer if a restart is waiting, "
        "and pause updates in Settings > Windows Update."
    )
    start = box.addButton("Start Anyway", QMessageBox.AcceptRole)
    cancel = box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec_()
    go_ahead = box.clickedButton() is start
    log.info(f"Windows restart warning: user chose to {'start anyway' if go_ahead else 'cancel'}")
    return go_ahead
