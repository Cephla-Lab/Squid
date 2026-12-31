"""Asking the user to remove some of the local copies of past acquisitions' mosaics once they take a lot of disk.

:class:`MosaicCopiesKeeper` looks at what they take when Squid has started and after an acquisition, and opens
:class:`MosaicCopiesDialog` when that is over the limit (control._def.MOSAIC_LOCAL_COPIES_ASK_ABOVE_GB). The
window holds nothing up: it is not modal, and it does not open while an acquisition runs. Only what the user
selects in it, and confirms, is removed.

The disk is read, and files are removed, on worker threads."""

import threading
from dataclasses import replace
from datetime import datetime
from typing import Callable, Container, List, Optional

from qtpy.QtCore import QObject, Qt, QTimer, Signal
from qtpy.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
)

import control._def
import squid.logging
from control.core.mosaic_copies import (
    DRIVE_OFFLINE,
    FOLDER_MISSING,
    IN_FOLDER,
    NOT_CHECKED,
    NOT_IN_FOLDER,
    PARTLY_IN_FOLDER,
    CopyInUse,
    MosaicCopy,
    copy_elsewhere,
    list_copies,
    remove_copy,
    total_size,
)
from control.widgets_gallery import _SortItem

GB = 1024**3
ASK_AGAIN_AFTER_BYTES = 10 * GB  # more than when the user was last asked, and left it over the limit
FIRST_CHECK_MS = 5_000  # after Squid's window is up
BUSY_RECHECK_MS = 60_000

_ELSEWHERE_LABELS = {
    IN_FOLDER: "Yes",
    PARTLY_IN_FOLDER: "Some time points",
    NOT_IN_FOLDER: "No",
    FOLDER_MISSING: "No, the folder is missing",
    DRIVE_OFFLINE: "Unknown, the drive is offline",
    NOT_CHECKED: "Checking…",
}


def size_text(num_bytes: int) -> str:
    """In the unit of the limit (1 GB = 1024³ bytes)."""
    if num_bytes >= GB:
        return f"{num_bytes / GB:.1f} GB"
    return f"{num_bytes / 1024**2:.1f} MB"


def _count(n: int) -> str:
    return f"{n} acquisition{'' if n == 1 else 's'}"


def limit_bytes() -> int:
    """0: the user is not asked."""
    return max(0, int(float(control._def.MOSAIC_LOCAL_COPIES_ASK_ABOVE_GB or 0) * GB))


def confirm_text(copies: List[MosaicCopy]) -> str:
    """What the user is asked before the copies are removed; says which are the last mosaic of their acquisition."""
    text = (
        f"Remove the mosaic copies of {_count(len(copies))} ({size_text(sum(c.bytes for c in copies))}) from this "
        "computer? This cannot be undone. The acquisitions' own folders are not touched."
    )
    last = [copy for copy in copies if copy.is_last]
    if last:
        names = "\n".join(f"  • {copy.name}" for copy in last[:10])
        more = f"\n  … and {len(last) - 10} more" if len(last) > 10 else ""
        text += (
            f"\n\nFor {len(last)} of them no complete mosaic is known to be in the acquisition's folder. Squid may "
            f"not be able to show these again:\n{names}{more}"
        )
    return text


class _Events(QObject):
    """Signals the worker threads use to hand results to the GUI thread."""

    checked = Signal(object)  # bytes, or None when it could not be told
    listed = Signal(int, object)  # generation, List[MosaicCopy]
    removed = Signal(int, object)  # how many were removed, [(name, why not)]


class _Worker:
    """Runs functions on daemon threads and emits their results, until it is closed. Squid does not wait for one at
    its end: a folder on a drive that does not answer must not hold the window open."""

    def __init__(self):
        self.closed = threading.Event()
        self._lock = threading.Lock()

    def start(self, function, *args) -> None:
        threading.Thread(target=function, args=args, name="MosaicCopies", daemon=True).start()

    def emit(self, signal, *args) -> None:
        with self._lock:
            if self.closed.is_set():
                return
            try:
                signal.emit(*args)
            except RuntimeError:  # the Qt object was deleted under us
                pass

    def close(self) -> None:
        with self._lock:
            self.closed.set()


class MosaicCopiesDialog(QDialog):
    """The local copies in a table, to select the ones to remove. ``in_use`` gives the entry ids that this Squid is
    still writing."""

    COLUMNS = ("Acquisition", "Acquired", "Size", "Mosaic also in its folder")
    _ROLE_ID = Qt.UserRole

    def __init__(self, history_directory, in_use: Callable[[], Container[str]], parent=None):
        super().__init__(parent)
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._history_directory = history_directory
        self._in_use = in_use
        self._copies: List[MosaicCopy] = []
        self._generation = 0
        self._loaded = False
        self._removing = False
        self._outcome = ""  # of the last removal
        self._worker = _Worker()
        self._events = _Events(self)
        self._events.listed.connect(self._on_listed)
        self._events.removed.connect(self._on_removed)

        self.setWindowTitle("Mosaic copies on this computer")
        self.resize(820, 520)
        self.header = QLabel()
        self.header.setWordWrap(True)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for column in range(1, len(self.COLUMNS)):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.table.sortItems(1, Qt.AscendingOrder)  # the oldest first
        self.table.itemSelectionChanged.connect(self._update_state)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.remove_button = QPushButton("Remove selected…")
        self.remove_button.setAutoDefault(False)
        self.remove_button.clicked.connect(self.remove_selected)
        self.close_button = QPushButton("Close")
        self.close_button.setDefault(True)
        self.close_button.clicked.connect(self.close)

        buttons = QHBoxLayout()
        buttons.addWidget(self.status, 1)
        buttons.addWidget(self.remove_button)
        buttons.addWidget(self.close_button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.header)
        layout.addWidget(self.table, 1)
        layout.addLayout(buttons)
        self._update_state()

    # --- The list ---

    def reload(self) -> None:
        """Read the list again: first what this computer says, then what each acquisition's folder has."""
        self._generation += 1
        self._worker.start(self._list, self._generation, self._in_use())

    def _list(self, generation: int, in_use) -> None:
        try:
            copies = list_copies(self._history_directory, in_use)
            self._worker.emit(self._events.listed, generation, copies)
            offline: set = set()
            checked = []
            for copy in copies:
                if self._worker.closed.is_set() or generation != self._generation:
                    return
                checked.append(replace(copy, elsewhere=copy_elsewhere(copy, offline)))
            self._worker.emit(self._events.listed, generation, checked)
        except Exception:
            self._log.exception("Could not list the local copies of the mosaics")

    def _on_listed(self, generation: int, copies: List[MosaicCopy]) -> None:
        if generation != self._generation:
            return
        self._loaded = True
        selected = {copy.entry_id for copy in self.selected_copies()}
        self._copies = copies
        self.table.blockSignals(True)
        try:
            self.table.setSortingEnabled(False)  # or a row moves while its cells are being filled in
            self.table.clearSelection()
            self.table.setRowCount(len(copies))
            for row, copy in enumerate(copies):
                self._fill_row(row, copy)
            self.table.setSortingEnabled(True)
            mode = self.table.selectionMode()
            self.table.setSelectionMode(QAbstractItemView.MultiSelection)  # selectRow adds to the selection
            for row in range(self.table.rowCount()):
                if self.table.item(row, 0).data(self._ROLE_ID) in selected:
                    self.table.selectRow(row)
            self.table.setSelectionMode(mode)
        finally:
            self.table.blockSignals(False)
        self._update_state()

    def _fill_row(self, row: int, copy: MosaicCopy) -> None:
        try:
            acquired = f"{datetime.fromtimestamp(copy.started_at):%Y-%m-%d %H:%M}" if copy.started_at else "–"
        except (OverflowError, OSError, ValueError):
            acquired = "–"
        elsewhere = _ELSEWHERE_LABELS[copy.elsewhere]
        if copy.in_use:
            elsewhere = "In use"
        elif copy.holds_detail and copy.elsewhere != NOT_CHECKED:
            elsewhere = "Full detail is only here"
        cells = (
            (copy.name, copy.name.lower()),
            (acquired, copy.started_at or 0.0),
            (size_text(copy.bytes), copy.bytes),
            (elsewhere, elsewhere),
        )
        for column, (text, key) in enumerate(cells):
            item = _SortItem(text)
            item.setData(_SortItem._ROLE_KEY, key)
            item.setData(self._ROLE_ID, copy.entry_id)
            item.setToolTip(copy.folder or copy.entry_id)
            if column == 2:
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if copy.in_use:
                item.setFlags(Qt.NoItemFlags)  # shown, and not to be selected
            self.table.setItem(row, column, item)

    def selected_copies(self) -> List[MosaicCopy]:
        ids = {index.data(self._ROLE_ID) for index in self.table.selectionModel().selectedRows()}
        return [copy for copy in self._copies if copy.entry_id in ids and not copy.in_use]

    def _update_state(self) -> None:
        total, limit = sum(copy.bytes for copy in self._copies), limit_bytes()
        if not self._loaded:
            self.header.setText("Reading the list…")
        else:
            text = (
                f"Squid keeps a copy of each acquisition's mosaic on this computer. The copies of "
                f"{_count(len(self._copies))} take <b>{size_text(total)}</b>"
            )
            if limit and total >= limit:
                text += (
                    f", over the limit of {limit / GB:g} GB. <b>Please select the ones to remove.</b> Squid removes "
                    "none by itself."
                )
            else:
                text += f"; Squid asks you to remove some at {limit / GB:g} GB." if limit else "."
            self.header.setText(text)
        selected = self.selected_copies()
        self.remove_button.setEnabled(bool(selected) and not self._removing)
        if self._removing:
            self.status.setText("Removing…")
        elif selected:
            size = sum(copy.bytes for copy in selected)
            self.status.setText(f"{len(selected)} selected, {size_text(size)}; {size_text(total - size)} would stay")
        else:
            self.status.setText(self._outcome)

    # --- Removing ---

    def remove_selected(self) -> None:
        copies = self.selected_copies()
        if not copies or self._removing:
            return
        answer = QMessageBox.question(
            self, "Remove mosaic copies", confirm_text(copies), QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if answer != QMessageBox.Yes:
            return
        self._removing = True
        self._update_state()
        self._worker.start(self._remove, copies)

    def _remove(self, copies: List[MosaicCopy]) -> None:
        removed, kept = 0, []
        for copy in copies:
            if self._worker.closed.is_set():
                break
            try:
                if copy.entry_id in self._in_use():  # an acquisition may have started since the list was read
                    raise CopyInUse(copy.entry_id)
                remove_copy(self._history_directory, copy.entry_id)
                removed += 1
            except CopyInUse:
                kept.append((copy.name, "it is in use"))
            except Exception as error:
                self._log.exception(f"Could not remove the local copy of the mosaic of {copy.entry_id}")
                kept.append((copy.name, str(error)))
        self._worker.emit(self._events.removed, removed, kept)

    def _on_removed(self, removed: int, kept: list) -> None:
        self._removing = False
        self._outcome = f"Removed the copies of {_count(removed)}." if removed else ""
        if kept:
            name, why = kept[0]
            more = f", and {len(kept) - 1} more" if len(kept) > 1 else ""
            self._outcome = f"{self._outcome} Not removed: {name} ({why}){more}.".strip()
        self.table.clearSelection()
        self._update_state()
        self.reload()

    def shutdown(self) -> None:
        """Squid closes: a removal under way ends after the copy it is at."""
        self._worker.close()
        self.close()


class MosaicCopiesKeeper(QObject):
    """Looks at what the local copies take, and asks the user when it is over the limit: once, and again when
    Squid is started anew or they have grown by another 10 GB.

    ``busy`` says whether an acquisition is running; ``in_use`` is as for the dialog."""

    def __init__(self, history_directory, busy: Callable[[], bool], in_use: Callable[[], Container[str]], parent=None):
        super().__init__(parent)
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._history_directory = history_directory
        self._busy = busy
        self._in_use = in_use
        self._window = parent
        self._asked_at: Optional[int] = None  # what they took when the user was last asked
        self._checking = False
        self.dialog: Optional[MosaicCopiesDialog] = None
        self._worker = _Worker()
        self._events = _Events(self)
        self._events.checked.connect(self._on_checked)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.check)

    def check_in(self, milliseconds: int) -> None:
        if not self._worker.closed.is_set():
            self._timer.start(milliseconds)

    def check(self) -> None:
        if self._worker.closed.is_set() or not limit_bytes():
            return
        if self._checking:
            self.check_in(1000)  # the one under way may have passed what is new
            return
        self._checking = True
        self._worker.start(self._measure)

    def _measure(self) -> None:
        try:
            total = total_size(self._history_directory)
        except Exception:
            self._log.exception("Could not tell what the local copies of the mosaics take")
            total = None
        self._worker.emit(self._events.checked, total)

    def _on_checked(self, total: Optional[int]) -> None:
        self._checking = False
        limit = limit_bytes()
        if total is None or not limit:
            return
        if total < limit:
            self._asked_at = None
            return
        if self._asked_at is not None and total < self._asked_at + ASK_AGAIN_AFTER_BYTES:
            return
        if self._busy():
            self.check_in(BUSY_RECHECK_MS)
            return
        self._asked_at = total
        self._log.info(f"The local copies of the mosaics take {size_text(total)}: asking the user to remove some")
        self.show_dialog()

    def show_dialog(self) -> None:
        if self._worker.closed.is_set():
            return
        if self.dialog is None:
            self.dialog = MosaicCopiesDialog(self._history_directory, self._in_use, self._window)
        self.dialog.reload()
        self.dialog.show()
        self.dialog.raise_()

    def shutdown(self) -> None:
        self._timer.stop()
        self._worker.close()
        if self.dialog is not None:
            self.dialog.shutdown()
