"""Settings > Advanced > Objectives...: edit machine_configs/objectives.yaml (spec A §5)."""

import os
from typing import Callable, Dict, List, Optional, Set

from qtpy.QtCore import Qt
from qtpy.QtGui import QColor
from qtpy.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

import control._def
import control.theme as theme
import control.objectives_config as oc
from control.atomic_file import NotDurableError
from control.core.config.repository import ChannelCopyError
import squid.logging

_COLUMNS = [
    "Name",
    "Magnification",
    "NA",
    "Immersion",
    "Tube lens (mm)",
    "Slot",
    "Model",
    "Serial",
    "Copy settings from",
]
(
    _COL_NAME,
    _COL_MAG,
    _COL_NA,
    _COL_IMMERSION,
    _COL_TUBE,
    _COL_SLOT,
    _COL_MODEL,
    _COL_SERIAL,
    _COL_COPY,
) = range(len(_COLUMNS))


def _number_text(value: Optional[float]) -> str:
    """The shortest text that reads back as exactly `value` (repr, not ":g", which keeps six
    significant digits and would change declared optics on a plain open and Save)."""
    if value is None:
        return ""
    text = repr(float(value))
    return text[:-2] if text.endswith(".0") else text


def _reason(e: Exception) -> str:
    """An error's text for a message that already names the file: an OSError's reason without the
    path it repeats."""
    if isinstance(e, OSError) and e.strerror:
        return e.strerror
    return str(e) or type(e).__name__


def _float_or_none(text: str) -> Optional[float]:
    try:
        return float(text)
    except ValueError:
        return None


class ObjectivesEditorDialog(QDialog):
    def __init__(
        self,
        config_repo,
        *,
        use_xeryon: bool,
        use_turret: bool,
        catalog,
        turret_positions,
        xeryon_pos_1,
        xeryon_pos_2,
        running_config: Optional[oc.ObjectivesConfig] = None,
        on_restart: Optional[Callable[[], None]] = None,
        catalog_immersions: Optional[Dict[str, str]] = None,
        parent=None,
    ):
        """running_config: the objectives.yaml the software started with (None if it started
        without one). The editor reopens it when the file on disk has since been damaged."""
        super().__init__(parent)
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._repo = config_repo
        self._use_xeryon = use_xeryon
        self._use_turret = use_turret
        self._kind = oc.changer_kind_for_flags(use_xeryon, use_turret)
        self._catalog = catalog
        self._catalog_immersions = catalog_immersions or {}
        self._on_restart = on_restart
        self._copied = set()  # (source, target) pairs copied by an earlier, successful Save
        # Objective name -> profiles still holding a copy a failed save made and could not remove.
        # Save is refused until they are gone: a retry would keep them ("never overwrite").
        self._leftover: Dict[str, List[str]] = {}
        # The objectives mounted when this dialog opened (from the existing config or the seed):
        # spec A §5's "mounted objective" choices for a newly added row's copy-source combo.
        # Populated by add_row() for such rows and fixed for the life of the dialog -- removing
        # one from the table during this session does not drop it from this pool, because its
        # channel-config file stays on disk (removing an objective deletes no file), and the
        # locked-name rename workflow (remove it, then add it back under a new name) depends on
        # being able to copy its settings after it has been removed. Never includes a row added
        # during this dialog session.
        self._mounted_names: List[str] = []
        self._mounted_rows: Dict[str, oc.EditorRow] = {}
        self.setWindowTitle("Objectives")
        self.setMinimumSize(900, 360)
        self._build_ui()
        try:
            existing = config_repo.get_objectives_config()
            if existing is not None:
                # The same checks as startup: a file that only parses (slot 99, a missing slot, the
                # wrong changer kind) would otherwise be coerced by the table and saved that way.
                oc.validate_objectives_config(
                    existing,
                    use_xeryon=use_xeryon,
                    use_turret=use_turret,
                    path=config_repo.machine_configs_path / "objectives.yaml",
                )
        except oc.ObjectivesConfigError as e:
            QMessageBox.warning(
                self,
                "Objectives",
                f"{e.field}: {e.reason} — the editor opens with the objective list the software is "
                "running with; saving replaces the file",
            )
            # The list the software is running with: the file as loaded at startup, or, if it
            # started without one, today's ini/catalog setup (the seed below).
            existing = running_config
        if existing is not None:
            rows = oc.config_to_rows(existing)
        else:
            rows = oc.seed_rows(
                self._kind,
                catalog=catalog,
                turret_positions=turret_positions,
                xeryon_pos_1=xeryon_pos_1,
                xeryon_pos_2=xeryon_pos_2,
                immersions=self._catalog_immersions,
            )
        for row in rows:
            self.add_row(row)

    @classmethod
    def for_current_machine(cls, config_repo, on_restart=None, parent=None):
        catalog_path = os.path.join("objective_and_sample_formats", "objectives.csv")
        catalog = control._def.read_objectives_csv(catalog_path)
        return cls(
            config_repo,
            use_xeryon=control._def.USE_XERYON,
            use_turret=control._def.USE_OBJECTIVE_TURRET,
            catalog=catalog,
            # Passed straight through (no dict()/list() wrapping): the shipped Xeryon ini loads
            # these as Python-literal strings (e.g. "['10x', '20x']"), and seed_rows() handles
            # both the string and the real dict/list forms. list()/dict() on a string would
            # corrupt it (list() splits into characters; dict() raises).
            turret_positions=control._def.OBJECTIVE_TURRET_POSITIONS,
            xeryon_pos_1=control._def.XERYON_OBJECTIVE_SWITCHER_POS_1,
            xeryon_pos_2=control._def.XERYON_OBJECTIVE_SWITCHER_POS_2,
            running_config=control._def.OBJECTIVES_CONFIG,
            on_restart=on_restart,
            catalog_immersions=control._def.read_objective_immersions_csv(catalog_path),
            parent=parent,
        )

    # --- UI ---

    def _build_ui(self):
        layout = QVBoxLayout(self)
        note = QLabel(
            "The objectives mounted on this microscope. Changes take effect after a restart. "
            "Changing an objective's optics, serial or slot invalidates calibrations measured with the "
            "old values (Objective Calibration will show which). Removing an objective keeps its files."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self._table = QTableWidget(0, len(_COLUMNS))
        self._table.setHorizontalHeaderLabels(_COLUMNS)
        self._table.setSelectionBehavior(QTableWidget.SelectRows)
        self._table.setColumnWidth(_COL_IMMERSION, 150)
        self._table.setColumnHidden(_COL_SLOT, self._kind is oc.ChangerKind.NONE)
        self._table.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self._table)
        buttons = QHBoxLayout()
        for text, slot in (
            ("Add from catalog...", self._add_from_catalog),
            ("Add custom", self._add_custom),
            ("Remove", self._remove_selected),
        ):
            button = QPushButton(text)
            button.clicked.connect(slot)
            buttons.addWidget(button)
        buttons.addStretch()
        save = QPushButton("Save")
        save.clicked.connect(self.save)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(save)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)

    def _slot_combo(self, slot: Optional[int]) -> QComboBox:
        combo = QComboBox()
        for s in range(1, oc.SLOT_COUNTS[self._kind] + 1):
            combo.addItem(str(s), s)
        if slot is not None and combo.findData(slot) >= 0:
            combo.setCurrentIndex(combo.findData(slot))
        combo.currentIndexChanged.connect(self._refresh_highlight)
        return combo

    def _immersion_combo(self, immersion: Optional[str]) -> QComboBox:
        combo = QComboBox()
        combo.addItem("", None)  # not entered; _show_immersion_guess writes the text
        for medium in oc.IMMERSIONS:
            combo.addItem(medium, medium)
        combo.setCurrentIndex(combo.findData(immersion) if immersion is not None else 0)
        combo.setToolTip("Used by the laser autofocus simulation only. A guess is made from the NA and is not saved.")
        return combo

    def _show_immersion_guess(self, r: int) -> None:
        na = _float_or_none(self._table.item(r, _COL_NA).text())
        text = f"{oc.guess_immersion(na)} (guess)" if na is not None else "(guess)"
        self._table.cellWidget(r, _COL_IMMERSION).setItemText(0, text)

    def _copy_from_combo(self, copy_from: Optional[str]) -> QComboBox:
        combo = QComboBox()
        combo.addItems(self._mounted_names)
        combo._user_picked = False  # cleared once the user (not this dialog) chooses a source
        self._set_combo_selection(combo, copy_from)
        combo.setEnabled(combo.count() > 0)
        # currentIndexChanged fires for both programmatic and user-driven changes; only the
        # ones not wrapped in _set_combo_selection() count as the user picking a source.
        combo.currentIndexChanged.connect(lambda _index=None, c=combo: self._on_copy_combo_changed(c))
        return combo

    @staticmethod
    def _set_combo_selection(combo: QComboBox, name: Optional[str]) -> None:
        combo._programmatic_change = True
        try:
            combo.setCurrentIndex(combo.findText(name) if name is not None else -1)
        finally:
            combo._programmatic_change = False

    @staticmethod
    def _on_copy_combo_changed(combo: QComboBox) -> None:
        if not getattr(combo, "_programmatic_change", False):
            combo._user_picked = True

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() == _COL_NA and self._table.cellWidget(item.row(), _COL_IMMERSION) is not None:
            self._show_immersion_guess(item.row())
        # While a new row's copy source has not been picked by hand, retarget it to the nearest
        # mounted objective whenever the row's magnification changes.
        if item.column() != _COL_MAG:
            return
        combo = self._table.cellWidget(item.row(), _COL_COPY)
        if combo is None or not combo.isEnabled() or getattr(combo, "_user_picked", False):
            return
        nearest = oc.nearest_by_magnification(_float_or_none(item.text()), list(self._mounted_rows.values()))
        if nearest is not None:
            self._set_combo_selection(combo, nearest)

    def add_row(self, row: oc.EditorRow, *, new: bool = False) -> None:
        # `new` distinguishes a row added during this dialog session (always gets a copy-source
        # combo, even when it has no copy source yet) from an existing/seeded (mounted) row.
        r = self._table.rowCount()
        self._table.insertRow(r)
        texts = {
            _COL_NAME: row.name,
            _COL_MAG: _number_text(row.magnification),
            _COL_NA: _number_text(row.na),
            _COL_TUBE: _number_text(row.tube_lens_f_mm),
            _COL_MODEL: row.model,
            _COL_SERIAL: row.serial,
        }
        for col, text in texts.items():
            self._table.setItem(r, col, QTableWidgetItem(text))
        self._table.setCellWidget(r, _COL_IMMERSION, self._immersion_combo(row.immersion))
        self._show_immersion_guess(r)
        if not new:
            # No rename for a mounted row: remove it and add it again instead.
            name_item = self._table.item(r, _COL_NAME)
            name_item.setFlags(name_item.flags() & ~Qt.ItemIsEditable)
            name_item.setToolTip("To rename, remove it and add it again")
        if self._kind is not oc.ChangerKind.NONE:
            self._table.setCellWidget(r, _COL_SLOT, self._slot_combo(row.slot))
        if not new:
            # An existing (mounted) row: it is not itself copying settings from anywhere, and it
            # becomes one of the choices offered to rows added after it (spec A §5), for the life
            # of the dialog even if this row is later removed from the table.
            self._mounted_names.append(row.name)
            self._mounted_rows[row.name] = row
            copy_item = QTableWidgetItem("")
            copy_item.setFlags(copy_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(r, _COL_COPY, copy_item)
        else:
            self._table.setCellWidget(r, _COL_COPY, self._copy_from_combo(row.copy_from))
        self._refresh_highlight()

    def remove_row(self, index: int) -> None:
        self._table.removeRow(index)
        self._refresh_highlight()

    def rows(self) -> List[oc.EditorRow]:
        rows = []
        for r in range(self._table.rowCount()):
            slot_combo = self._table.cellWidget(r, _COL_SLOT)
            copy_combo = self._table.cellWidget(r, _COL_COPY)
            if copy_combo is not None:
                copy_from = copy_combo.currentText() or None
            else:
                copy_from = self._table.item(r, _COL_COPY).text() or None
            rows.append(
                oc.EditorRow(
                    name=self._table.item(r, _COL_NAME).text(),
                    magnification=_float_or_none(self._table.item(r, _COL_MAG).text()),
                    na=_float_or_none(self._table.item(r, _COL_NA).text()),
                    tube_lens_f_mm=_float_or_none(self._table.item(r, _COL_TUBE).text()),
                    slot=slot_combo.currentData() if slot_combo is not None else None,
                    model=self._table.item(r, _COL_MODEL).text(),
                    serial=self._table.item(r, _COL_SERIAL).text(),
                    copy_from=copy_from,
                    immersion=self._table.cellWidget(r, _COL_IMMERSION).currentData(),
                )
            )
        return rows

    def highlighted_rows(self) -> Set[int]:
        return oc.slot_conflicts(self.rows())

    def _refresh_highlight(self, *_):
        conflicts = self.highlighted_rows()
        for r in range(self._table.rowCount()):
            item = self._table.item(r, _COL_NAME)
            if item is not None:
                item.setBackground(theme.manager().row_brush("row_conflict") if r in conflicts else QColor(0, 0, 0, 0))

    # --- actions ---

    def _new_row(self, name, magnification, na, tube_lens_f_mm, immersion=None) -> oc.EditorRow:
        rows = self.rows()
        used = {r.slot for r in rows}
        free = [s for s in range(1, oc.SLOT_COUNTS[self._kind] + 1) if s not in used]
        # The copy source is always one of the objectives mounted when this dialog opened, never
        # a row added earlier in this same session.
        return oc.EditorRow(
            name,
            magnification,
            na,
            tube_lens_f_mm,
            free[0] if free else None,
            copy_from=oc.nearest_by_magnification(magnification, list(self._mounted_rows.values())),
            immersion=immersion,
        )

    def _add_from_catalog(self):
        name, ok = QInputDialog.getItem(self, "Add from catalog", "Objective:", list(self._catalog), 0, False)
        if ok:
            optics = self._catalog[name]
            immersion = oc.catalog_immersion(name, self._catalog, self._catalog_immersions)
            row = self._new_row(name, optics["magnification"], optics["NA"], optics["tube_lens_f_mm"], immersion)
            self.add_row(row, new=True)

    def _add_custom(self):
        name, ok = QInputDialog.getText(self, "Add custom objective", "Name:")
        if ok:
            self.add_row(self._new_row(name, None, None, None), new=True)

    def _remove_selected(self):
        for index in sorted({i.row() for i in self._table.selectedIndexes()}, reverse=True):
            self.remove_row(index)

    def _undo_copies(self, made) -> str:
        """Remove the copies a failed save attempt made, and any an earlier attempt left behind.
        Returns a sentence for the error message naming the files still in place ("" when none)."""
        pending = {name: list(profiles) for name, profiles in self._leftover.items()}
        for row, profiles in made:
            pending.setdefault(row.name, []).extend(profiles)
        self._leftover = {}
        stuck = []
        for name, profiles in pending.items():
            failed = self._repo.remove_objective_channel_configs(name, profiles)
            if failed:
                self._leftover[name] = list(failed)
                stuck += [
                    f"{self._repo.objective_channel_config_path(p, name)} ({_reason(e)})" for p, e in failed.items()
                ]
        if not stuck:
            return ""
        return (
            " The channel settings copied by a failed save could not be removed, so delete these files by hand "
            f"before saving again: {'; '.join(stuck)}."
        )

    def _lock_copy_source(self, name: str, source: str) -> None:
        """Once the list is saved, the copy is in place and "never overwrite" keeps it: a source
        chosen afterwards would be silently ignored, so it can no longer be chosen."""
        for r in range(self._table.rowCount()):
            combo = self._table.cellWidget(r, _COL_COPY)
            if combo is not None and self._table.item(r, _COL_NAME).text() == name:
                combo.setEnabled(False)
                combo.setToolTip(f"Channel settings were copied from {source} when the list was saved")

    def reject(self):
        """Closing (Cancel, Esc, the window's close button) names any copy a failed save could not
        remove: once the dialog is gone, nothing refuses a save while it remains, and adding that
        objective again would keep it as its channel settings ("never overwrite")."""
        stuck = self._undo_copies([])
        if stuck:
            QMessageBox.warning(self, "Objectives", stuck.strip())
        super().reject()

    def save(self) -> bool:
        rows = self.rows()
        try:
            config = oc.rows_to_config(self._kind, rows)
            oc.validate_objectives_config(config, use_xeryon=self._use_xeryon, use_turret=self._use_turret)
        except oc.ObjectivesConfigError as e:
            QMessageBox.warning(self, "Objectives", f"{e.field}: {e.reason}")
            return False
        stuck = self._undo_copies([])
        if stuck:
            QMessageBox.critical(self, "Objectives", "The objective list was NOT saved." + stuck)
            return False
        # Channel-config copies happen before the YAML write, so a copy failure never leaves an
        # objectives.yaml pointing at an objective whose channel settings did not make it to disk.
        # The attempt is all or nothing: when a copy or the YAML write fails, the copies it made are
        # removed again. One left behind would be kept by a retry ("never overwrite"), whatever
        # source is selected by then.
        made = []  # (row, profiles) copied by this attempt
        for row in rows:
            if row.copy_from and (row.copy_from, row.name) not in self._copied:
                try:
                    profiles = self._repo.copy_objective_channel_configs(row.copy_from, row.name)
                except ChannelCopyError as e:
                    self._log.exception(f"could not copy channel settings {row.copy_from} -> {row.name}")
                    made.append((row, list(e.leftover)))
                    QMessageBox.critical(
                        self,
                        "Objectives",
                        f"Could not copy channel settings from '{row.copy_from}' to '{row.name}': {e}. "
                        "The objective list was NOT saved." + self._undo_copies(made),
                    )
                    return False
                made.append((row, profiles))
        objectives_yaml_path = self._repo.machine_configs_path / "objectives.yaml"
        caveat = ""
        try:
            self._repo.save_objectives_config(config)
        except NotDurableError as e:
            # The new file is already in place and applies at the next startup.
            self._log.warning(f"objective list saved, but not confirmed on disk: {e}")
            caveat = (
                f" The system could not confirm the save reached the disk ({e}): if the power fails "
                "before it does, the previous list may come back."
            )
        except Exception as e:
            # Any failure here leaves objectives.yaml as it was (save_objectives_config publishes last).
            self._log.exception(f"could not write {objectives_yaml_path}")
            QMessageBox.critical(
                self,
                "Objectives",
                f"Could not write {objectives_yaml_path}: {_reason(e)}. The objective list was not written."
                + self._undo_copies(made),
            )
            return False
        for row, profiles in made:
            self._copied.add((row.copy_from, row.name))
            self._log.info(f"copied channel settings {row.copy_from} -> {row.name} in profiles {profiles}")
            self._lock_copy_source(row.name, row.copy_from)
        answer = QMessageBox.question(
            self,
            "Restart to apply",
            f"Saved. The new objective list takes effect after a restart.{caveat} Restart now?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if answer == QMessageBox.Yes and self._on_restart is not None:
            self._on_restart()
        return True
