"""The window shown while an acquisition waits for a save that does not go through (a full disk, a network
drive that is gone). The save is made again every few seconds and the acquisition goes on by itself; the only
thing to decide here is whether to stop it."""

from typing import Callable, Optional

from qtpy.QtCore import Qt, QTimer
from qtpy.QtWidgets import QDialog, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget

from control.core.multi_point_utils import SavingHeld, saving_held_message


class SavingHeldDialog(QDialog):
    """Stays on top and does not block the main window: its Abort button works as always."""

    def __init__(self, stop_acquisition: Callable[[], None], parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._stop_acquisition = stop_acquisition
        self._held: Optional[SavingHeld] = None
        self.setWindowTitle("Saving is waiting for the disk")
        self.setWindowModality(Qt.NonModal)
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.label = QLabel()
        self.label.setWordWrap(True)
        self.label.setMinimumWidth(520)
        self.label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.stop_button = QPushButton("Stop the acquisition")
        self.stop_button.setAutoDefault(False)  # Enter must not stop a run
        self.stop_button.clicked.connect(self._ask_to_stop)
        layout = QVBoxLayout(self)
        layout.addWidget(self.label)
        layout.addWidget(self.stop_button, alignment=Qt.AlignRight)
        self._timer = QTimer(self)  # the time waited, in the text
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh)

    def show_held(self, held: SavingHeld) -> None:
        """A wait began, or what there is to tell of it changed."""
        began = self._held is None
        self._held = held
        self._refresh()
        if began:  # not again when the user closed the window during this wait
            self.stop_button.setEnabled(True)
            self.stop_button.setText("Stop the acquisition")
            self._timer.start()
            self.show()

    def resumed(self) -> None:
        """The wait is over: saving works again, or the acquisition was stopped."""
        self._held = None
        self._timer.stop()
        self.hide()

    def _refresh(self) -> None:
        if self._held is not None:
            self.label.setText(saving_held_message(self._held))

    def _ask_to_stop(self) -> None:
        held = self._held
        if held is None:
            return
        images = "1 image is" if held.images_waiting == 1 else f"{held.images_waiting} images are"
        answer = QMessageBox.question(
            self,
            "Stop the acquisition?",
            f"{images} not saved yet and will be lost. The folder of this time point gets no .done file.\n\n"
            "Stop the acquisition?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            self.stop_button.setEnabled(False)
            self.stop_button.setText("Stopping...")
            self._stop_acquisition()
