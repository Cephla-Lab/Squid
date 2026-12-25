"""The focus map widget: the points of a focus map, the surface fitted through them, and their per-region offsets.

control/widgets/__init__.py imports it, so `control.widgets.FocusMapWidget` is this class.
"""

import csv
import math

from qtpy.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
)

import squid.logging
from control._def import SOFTWARE_POS_LIMIT
from squid.abc import AbstractStage


class FocusMapWidget(QFrame):
    """Widget for managing focus map points and surface fitting"""

    def __init__(
        self,
        stage: AbstractStage,
        navigationViewer,
        scanCoordinates,
        focusMap,
        laserAutofocusController=None,
        liveController=None,
    ):
        super().__init__()
        self.setFrameStyle(QFrame.Panel | QFrame.Raised)
        self._allow_updating_focus_points_on_signal = True
        self._log = squid.logging.get_logger(self.__class__.__name__)

        # Store controllers
        self.stage = stage
        self.navigationViewer = navigationViewer
        self.scanCoordinates = scanCoordinates
        self.focusMap = focusMap
        self.laserAutofocusController = laserAutofocusController
        # Main imaging live controller — suspended around laser-AF offset captures (see
        # _capture_region_offset). May be None when laser AF is unsupported.
        self.liveController = liveController

        # Store focus points in widget
        self.focus_points = []  # list of (region_id, x, y, z) tuples
        self.enabled = False  # toggled when focus map enabled for next acquisition
        # Per-region laser-AF offsets (µm from the global laser-AF reference), keyed by
        # region_id. Captured at each focus point when the combined mode is enabled.
        self.region_laser_af_offsets = {}
        self.capture_laser_af_offset_enabled = False
        # The laser-AF reference (x_reference) the current offsets were measured against.
        # Used to distinguish a genuine re-reference (which invalidates offsets) from the
        # benign, unchanged re-emit of signal_reference_changed on every config reload.
        self._offsets_reference_x = None

        self.setup_ui()
        self.make_connections()
        self.setEnabled(False)
        self.add_margin = True  # margin for focus grid makes it smaller, but will avoid points at the borders

        if self.laserAutofocusController is not None:
            self.laserAutofocusController.signal_reference_changed.connect(self._on_laser_af_reference_changed)

    def setup_ui(self):
        """Create and arrange UI components"""
        self.layout = QVBoxLayout(self)

        # Point combo and Z control
        controls_layout = QHBoxLayout()
        controls_layout.addWidget(QLabel("Focus Point:"))
        self.point_combo = QComboBox()
        controls_layout.addWidget(self.point_combo, stretch=1)
        self.update_z_btn = QPushButton("Update Z")
        controls_layout.addWidget(self.update_z_btn)
        self.layout.addLayout(controls_layout)

        # Point control buttons - line 1
        point_controls = QHBoxLayout()
        self.add_point_btn = QPushButton("Add")
        self.remove_point_btn = QPushButton("Remove")
        self.next_point_btn = QPushButton("Next")
        self.edit_point_btn = QPushButton("Edit")
        point_controls.addWidget(self.add_point_btn)
        point_controls.addWidget(self.remove_point_btn)
        point_controls.addWidget(self.next_point_btn)
        point_controls.addWidget(self.edit_point_btn)
        self.layout.addLayout(point_controls)

        # Point control buttons - line 2
        point_controls_2 = QHBoxLayout()
        point_controls_2.addWidget(QLabel("Focus Grid:"))
        self.rows_spin = QSpinBox()
        self.rows_spin.setKeyboardTracking(False)
        self.rows_spin.setRange(1, 10)
        self.rows_spin.setValue(4)
        point_controls_2.addWidget(self.rows_spin)
        x_label = QLabel("×")
        x_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        point_controls_2.addWidget(x_label)
        self.cols_spin = QSpinBox()
        self.cols_spin.setKeyboardTracking(False)
        self.cols_spin.setRange(1, 10)
        self.cols_spin.setValue(4)
        point_controls_2.addWidget(self.cols_spin)
        self.export_btn = QPushButton("Export")
        self.export_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.import_btn = QPushButton("Import")
        self.import_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        point_controls_2.addWidget(self.export_btn)
        point_controls_2.addWidget(self.import_btn)
        self.layout.addLayout(point_controls_2)

        # Surface fitting controls
        settings_layout = QHBoxLayout()
        settings_layout.addWidget(QLabel("Fitting Method:"))
        self.fit_method_combo = QComboBox()
        self.fit_method_combo.addItems(["spline", "rbf", "constant"])
        settings_layout.addWidget(self.fit_method_combo)
        settings_layout.addWidget(QLabel("Smoothing:"))
        self.smoothing_spin = QDoubleSpinBox()
        self.smoothing_spin.setKeyboardTracking(False)
        self.smoothing_spin.setRange(0.01, 1.0)
        self.smoothing_spin.setValue(0.1)
        self.smoothing_spin.setSingleStep(0.05)
        settings_layout.addWidget(self.smoothing_spin)
        self.by_region_checkbox = QCheckBox("Fit by Region")
        self.by_region_checkbox.setChecked(False)
        settings_layout.addWidget(self.by_region_checkbox)
        self.checkbox_perRegionLaserAFOffset = QCheckBox("Laser AF Offset")
        self.checkbox_perRegionLaserAFOffset.setChecked(False)
        self.checkbox_perRegionLaserAFOffset.setEnabled(False)
        self.checkbox_perRegionLaserAFOffset.setToolTip(
            "With laser AF and focus map both on: capture each region's offset from the laser AF "
            "reference at its focus point, and drive laser AF to that per-region target during acquisition."
        )
        settings_layout.addWidget(self.checkbox_perRegionLaserAFOffset)
        self.layout.addLayout(settings_layout)

        # Status label - reserve space even when hidden
        self.status_label = QLabel()
        self.status_label.setText(" ")  # Empty text to keep space
        self.layout.addWidget(self.status_label)

    def make_connections(self):
        # Auto-navigate when point selection changes
        self.point_combo.currentIndexChanged.connect(self.goto_selected_point)

        # Update Z for current point
        self.update_z_btn.clicked.connect(self.update_current_z)

        # Connect grid size changes
        self.rows_spin.valueChanged.connect(self.regenerate_grid)
        self.cols_spin.valueChanged.connect(self.regenerate_grid)

        # Connect point control buttons
        self.add_point_btn.clicked.connect(self.add_current_point)
        self.remove_point_btn.clicked.connect(self.remove_current_point)
        self.next_point_btn.clicked.connect(self.goto_next_point)
        self.edit_point_btn.clicked.connect(self.edit_current_point)
        self.export_btn.clicked.connect(self.export_focus_points)
        self.import_btn.clicked.connect(self.import_focus_points)

        # Connect fitting method change
        self.fit_method_combo.currentTextChanged.connect(self._match_by_region_box)
        self.fit_method_combo.currentTextChanged.connect(self._update_per_region_offset_enabled)
        self.by_region_checkbox.toggled.connect(self._update_per_region_offset_enabled)
        self.checkbox_perRegionLaserAFOffset.toggled.connect(self._on_per_region_offset_toggled)

    def update_point_list(self):
        """Update point selection combo showing grid coordinates for points"""
        self.point_combo.blockSignals(True)
        curr_focus_point = self.point_combo.currentIndex()
        self.point_combo.clear()
        for idx, (region_id, x, y, z) in enumerate(self.focus_points):
            point_text = (
                f"{region_id}: "
                + "x:"
                + str(round(x, 3))
                + "mm  y:"
                + str(round(y, 3))
                + "mm  z:"
                + str(round(1000 * z, 2))
                + "μm"
            )
            self.point_combo.addItem(point_text)
        self.point_combo.setCurrentIndex(max(0, min(curr_focus_point, len(self.focus_points) - 1)))
        self.point_combo.blockSignals(False)

    def edit_current_point(self):
        """Edit coordinates of current point in a popup dialog"""
        index = self.point_combo.currentIndex()
        if 0 <= index < len(self.focus_points):
            region_id, x, y, z = self.focus_points[index]

            # Create dialog
            dialog = QDialog(self)
            dialog.setWindowTitle("Edit Focus Point")
            layout = QFormLayout()

            # Add coordinate spinboxes with good precision
            x_spin = QDoubleSpinBox()
            x_spin.setKeyboardTracking(False)
            x_spin.setRange(SOFTWARE_POS_LIMIT.X_NEGATIVE, SOFTWARE_POS_LIMIT.X_POSITIVE)
            x_spin.setDecimals(3)
            x_spin.setValue(x)
            x_spin.setSuffix(" mm")

            y_spin = QDoubleSpinBox()
            y_spin.setKeyboardTracking(False)
            y_spin.setRange(SOFTWARE_POS_LIMIT.Y_NEGATIVE, SOFTWARE_POS_LIMIT.Y_POSITIVE)
            y_spin.setDecimals(3)
            y_spin.setValue(y)
            y_spin.setSuffix(" mm")

            z_spin = QDoubleSpinBox()
            z_spin.setKeyboardTracking(False)
            z_spin.setRange(
                SOFTWARE_POS_LIMIT.Z_NEGATIVE * 1000, SOFTWARE_POS_LIMIT.Z_POSITIVE * 1000
            )  # Convert mm limits to μm
            z_spin.setDecimals(2)
            z_spin.setValue(z * 1000)  # Convert mm to μm
            z_spin.setSuffix(" μm")

            layout.addRow("X:", x_spin)
            layout.addRow("Y:", y_spin)
            layout.addRow("Z:", z_spin)

            # Add OK/Cancel buttons
            buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout.addRow(buttons)
            dialog.setLayout(layout)

            # Show dialog and handle result
            if dialog.exec_() == QDialog.Accepted:
                new_x = x_spin.value()
                new_y = y_spin.value()
                new_z = z_spin.value() / 1000  # Convert μm back to mm for storage
                self.focus_points[index] = (region_id, new_x, new_y, new_z)
                # The point moved but the stage isn't there to re-measure, so any captured
                # laser-AF offset is now stale — drop it (do NOT blind-capture) so it can't
                # override the edited z at acquisition. Prompt the user to re-capture.
                if self.region_laser_af_offsets.pop(region_id, None) is not None:
                    msg = f"Region {region_id}: edited — laser AF offset cleared; re-capture with Update Z"
                    self.status_label.setText(msg)
                    self._log.info(msg)
                self.update_point_list()
                self.update_focus_point_display()

    def update_focus_point_display(self):
        """Update all focus points on navigation viewer"""
        self.navigationViewer.clear_focus_points()
        for _, x, y, _ in self.focus_points:
            self.navigationViewer.register_focus_point(x, y)

    def generate_grid(self, rows=4, cols=4):
        """Generate focus point grid that spans scan bounds"""
        if self.enabled:
            self.point_combo.blockSignals(True)
            self.focus_points.clear()
            self._clear_region_offsets()
            self.navigationViewer.clear_focus_points()
            self.status_label.setText(" ")
            current_z = self.stage.get_pos().z_mm

            # Use FocusMap to generate coordinates
            coordinates = self.focusMap.generate_grid_coordinates(
                self.scanCoordinates, rows=rows, cols=cols, add_margin=self.add_margin
            )

            # Add points with current z coordinate
            for region_id, coords_list in coordinates.items():
                for coords in coords_list:
                    self.focus_points.append((region_id, coords[0], coords[1], current_z))
                    self.navigationViewer.register_focus_point(coords[0], coords[1])

            self.update_point_list()
            self.point_combo.blockSignals(False)

    def regenerate_grid(self):
        """Generate focus point grid given updated dims"""
        self.generate_grid(self.rows_spin.value(), self.cols_spin.value())

    def add_current_point(self):
        # Check if any scan regions exist
        if not self.scanCoordinates.has_regions():
            QMessageBox.warning(self, "No Regions Defined", "Please define scan regions before adding focus points.")
            return

        pos = self.stage.get_pos()
        region_id = None

        # If by_region checkbox is checked, ask for region ID
        if self.by_region_checkbox.isChecked():
            region_ids = list(self.scanCoordinates.region_centers.keys())
            if not region_ids:
                QMessageBox.warning(
                    self, "No Regions Defined", "Please define scan regions before adding focus points."
                )
                return

            region_id, ok = QInputDialog.getItem(
                self, "Select Region", "Choose a region:", [str(r) for r in region_ids], 0, False
            )
            if not ok or not region_id:
                return
            region_id = str(region_id)  # Ensure string format
        else:
            # Find the closest region to current position
            closest_region = None
            min_distance = float("inf")
            for rid, center in self.scanCoordinates.region_centers.items():
                dx = center[0] - pos.x_mm
                dy = center[1] - pos.y_mm
                distance = dx * dx + dy * dy
                if distance < min_distance:
                    min_distance = distance
                    closest_region = rid
            region_id = closest_region

        if region_id is not None:
            self.focus_points.append((region_id, pos.x_mm, pos.y_mm, pos.z_mm))
            self.update_point_list()
            self.navigationViewer.register_focus_point(pos.x_mm, pos.y_mm)
            self._capture_region_offset(region_id)
        else:
            QMessageBox.warning(self, "Region Error", "Could not determine a valid region for this focus point.")

    def remove_current_point(self):
        index = self.point_combo.currentIndex()
        if 0 <= index < len(self.focus_points):
            self.focus_points.pop(index)
            self._sync_offsets_to_focus_points()
            self.update_point_list()
            self.update_focus_point_display()

    def goto_next_point(self):
        if not self.focus_points:
            return
        current = self.point_combo.currentIndex()
        next_index = (current + 1) % len(self.focus_points)
        # setCurrentIndex emits currentIndexChanged -> goto_selected_point; block it so we move once, not twice.
        self.point_combo.blockSignals(True)
        self.point_combo.setCurrentIndex(next_index)
        self.point_combo.blockSignals(False)
        self.goto_selected_point()

    def goto_selected_point(self):
        if self.enabled:
            index = self.point_combo.currentIndex()
            if 0 <= index < len(self.focus_points):
                _, x, y, z = self.focus_points[index]
                self.stage.move_x_to(x)
                self.stage.move_y_to(y)
                self.stage.move_z_to(z)

    def update_current_z(self):
        index = self.point_combo.currentIndex()
        if 0 <= index < len(self.focus_points):
            new_z = self.stage.get_pos().z_mm
            region_id, x, y, _ = self.focus_points[index]
            self.focus_points[index] = (region_id, x, y, new_z)
            self.update_point_list()
            self._capture_region_offset(region_id)

    def get_region_points_dict(self):
        points_dict = {}
        for region_id, x, y, z in self.focus_points:
            if region_id not in points_dict:
                points_dict[region_id] = []
            points_dict[region_id].append((x, y, z))
        return points_dict

    def _capture_region_offset(self, region_id):
        """Record the laser-AF displacement at the current z as this region's offset.

        Called after a focus point's z is (re)set (Add / Update Z). The region's previous
        offset is dropped up-front: the point's z just changed, so any prior offset is stale
        and only a fresh, valid reading may replace it. On any failure (mode off / no
        controller / no reference / bad reading) the region is left WITHOUT an offset — it
        falls back to the reference plane at acquisition — and the reason is both shown on the
        status line and logged (get_offsets_for_acquisition also warns at run start about
        regions missing an offset). Warns but still stores when the offset exceeds range.
        """
        self.region_laser_af_offsets.pop(region_id, None)
        if not self.capture_laser_af_offset_enabled or self.laserAutofocusController is None:
            return
        if not self.laserAutofocusController.laser_af_properties.has_reference:
            msg = f"Laser AF reference not set — offset not captured for region {region_id}"
            self.status_label.setText(msg)
            self._log.warning(msg)
            return
        # Suspend the main camera's live stream during the measurement: laser AF toggles the
        # AF laser via the microcontroller and waits for completion, while live keeps queuing
        # triggers on the same serial link; the contention can time out and return NaN. Mirror
        # LiveControlWidget.capture_current_z_offset. start_live() alone (no signal) resumes the
        # stream without yanking the user to the Live tab.
        was_live = self.liveController is not None and self.liveController.is_live
        try:
            if was_live:
                self.liveController.stop_live()
            offset_um = self.laserAutofocusController.measure_displacement()
        finally:
            if was_live:
                self.liveController.start_live()
        # measure_displacement() returns float('nan') on a soft failure; guard with isfinite
        # (matching capture_current_z_offset) so an invalid reading is never stored.
        if offset_um is None or not math.isfinite(offset_um):
            msg = f"Laser AF spot not detected — offset not captured for region {region_id}"
            self.status_label.setText(msg)
            self._log.warning(msg)
            return
        laser_af_range = self.laserAutofocusController.laser_af_properties.laser_af_range
        if abs(offset_um) > laser_af_range:
            msg = (
                f"Warning: region {region_id} offset {offset_um:.1f} µm exceeds laser AF range "
                f"({laser_af_range:.1f} µm); it may fail AF during acquisition"
            )
            self.status_label.setText(msg)
            self._log.warning(msg)
        else:
            self.status_label.setText(f"Region {region_id}: Laser AF offset {offset_um:+.2f} µm")
            self._log.info(f"Captured laser AF offset for region {region_id}: {offset_um:+.2f} µm")
        self.region_laser_af_offsets[region_id] = offset_um
        # Remember which reference these offsets were measured against (see _on_laser_af_reference_changed).
        self._offsets_reference_x = self.laserAutofocusController.laser_af_properties.x_reference

    def _on_per_region_offset_toggled(self, checked):
        # Toggling only gates whether NEW captures happen; it deliberately does not clear
        # already-captured offsets. Those are cleared only when the laser-AF reference
        # changes or the focus points change. get_offsets_for_acquisition returns {} while
        # unchecked, so retaining them here is safe and avoids losing data on an incidental
        # uncheck (e.g. switching focus-map method).
        self.capture_laser_af_offset_enabled = checked

    def _update_per_region_offset_enabled(self, *args):
        # The per-region laser-AF offset is only valid for the constant, one-point-per-well
        # focus map (method="constant" + Fit by Region): a non-constant surface has many
        # points per region, so a single per-region offset cannot represent it. Enable is
        # driven ONLY by these two SHARED focus-map controls — deliberately NOT by any
        # multipoint tab's Reflection AF checkbox, because this one widget is shared across
        # all tabs and a per-tab toggle would clobber the others ("last toggle wins").
        # Whether laser AF is actually active is enforced at acquisition by
        # get_offsets_for_acquisition, using the running tab's own checkbox.
        # (*args absorbs the value emitted by the combo/checkbox signals.)
        enabled = self.fit_method_combo.currentText() == "constant" and self.by_region_checkbox.isChecked()
        self.checkbox_perRegionLaserAFOffset.setEnabled(enabled)
        if not enabled and self.checkbox_perRegionLaserAFOffset.isChecked():
            self.checkbox_perRegionLaserAFOffset.setChecked(False)

    def _clear_region_offsets(self):
        self.region_laser_af_offsets = {}
        self._offsets_reference_x = None

    def _sync_offsets_to_focus_points(self):
        """Drop offsets for regions that no longer have any focus point."""
        live_regions = {rid for rid, _, _, _ in self.focus_points}
        self.region_laser_af_offsets = {
            rid: offset for rid, offset in self.region_laser_af_offsets.items() if rid in live_regions
        }

    def get_offsets_for_acquisition(self, reflection_af_active):
        """Per-region laser-AF offsets to apply for an acquisition, or {} when the combined
        mode is inactive (reflection AF off, or the per-region checkbox unchecked).

        Centralizes the reflection-AF/checkbox gating so both multipoint widgets — and any
        future acquisition entry point — share one source of truth.
        """
        if not (reflection_af_active and self.checkbox_perRegionLaserAFOffset.isChecked()):
            return {}
        offsets = dict(self.region_laser_af_offsets)
        # Flag scan regions with no captured offset (they fall back to the reference plane),
        # so a silently-missing well is visible at run start rather than only diagnosable later.
        try:
            scan_regions = set(self.scanCoordinates.region_centers.keys())
        except AttributeError:
            scan_regions = set()
        missing = sorted(str(r) for r in scan_regions if r not in offsets)
        if missing:
            msg = (
                f"Laser AF Offset: {len(missing)} region(s) without a captured offset will use "
                f"the reference plane: {', '.join(missing)}"
            )
            self.status_label.setText(msg)
            self._log.warning(msg)
        return offsets

    def _on_laser_af_reference_changed(self, has_reference):
        # signal_reference_changed is re-emitted on every config reload (objective/profile
        # switch) with an UNCHANGED reference, so clear only when the reference actually differs
        # from the one the current offsets were measured against — otherwise a benign reload
        # would silently wipe valid offsets.
        if not self.region_laser_af_offsets:
            return
        current_x = None
        if has_reference and self.laserAutofocusController is not None:
            current_x = self.laserAutofocusController.laser_af_properties.x_reference
        if current_x == self._offsets_reference_x:
            return
        self._clear_region_offsets()
        msg = "Laser AF reference changed — captured per-region offsets cleared"
        self.status_label.setText(msg)
        self._log.info(msg)

    def fit_surface(self):
        try:
            method = self.fit_method_combo.currentText()
            rows = self.rows_spin.value()
            cols = self.cols_spin.value()
            by_region = self.by_region_checkbox.isChecked()

            # Validate settings
            if by_region:
                scan_regions = set(self.scanCoordinates.region_centers.keys())
                focus_regions = set(region_id for region_id, _, _, _ in self.focus_points)
                if focus_regions != scan_regions:
                    QMessageBox.warning(
                        self,
                        "Region Mismatch",
                        "The focus points region IDs do not match the scan regions. Please uncheck 'By Region' or select the correct regions.",
                    )
                    return False

            if method == "constant" and (rows != 1 or cols != 1):
                QMessageBox.warning(
                    self,
                    "Confirm Your Configuration",
                    "For 'constant' method, grid size should be 1×1.\nUse 'constant' with 'By Region' checked to define a Z value for each region.",
                )
                return False

            if method != "constant" and (rows < 2 or cols < 2):
                QMessageBox.warning(
                    self,
                    "Confirm Your Configuration",
                    "For surface fitting methods ('spline' or 'rbf'), a grid size of at least 2×2 is recommended.\nAlternatively, use 1x1 grid and 'constant' with 'By Region' checked to define a Z value for each region.",
                )
                return False

            self.focusMap.set_method(method)
            self.focusMap.set_fit_by_region(by_region)
            self.focusMap.smoothing_factor = self.smoothing_spin.value()

            mean_error, std_error = self.focusMap.fit(self.get_region_points_dict())

            self.status_label.setText(f"Surface fit: {mean_error:.3f} mm mean error")
            return True

        except Exception as e:
            self.status_label.setText(f"Fitting failed: {str(e)}")
            return False

    def _match_by_region_box(self):
        if self.fit_method_combo.currentText() == "constant":
            self.by_region_checkbox.setChecked(True)

    def _write_focus_points_csv(self, file_path):
        with open(file_path, "w", newline="") as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(["Region_ID", "X_mm", "Y_mm", "Z_um"])
            for region_id, x, y, z in self.focus_points:
                writer.writerow([region_id, x, y, z])

    def _read_focus_points_csv(self, file_path):
        """Parse a focus-points CSV into a list of (region_id, x, y, z) points.

        Unknown columns are ignored. Raises ValueError if any required column is missing.
        """
        points = []
        with open(file_path, "r", newline="") as csvfile:
            reader = csv.reader(csvfile)
            header = next(reader)
            required_columns = ["Region_ID", "X_mm", "Y_mm", "Z_um"]
            if not all(col in header for col in required_columns):
                raise ValueError(f"CSV file must contain columns: {', '.join(required_columns)}")
            region_idx = header.index("Region_ID")
            x_idx = header.index("X_mm")
            y_idx = header.index("Y_mm")
            z_idx = header.index("Z_um")
            for row in reader:
                if len(row) >= 4:
                    try:
                        region_id = str(row[region_idx])
                        x = float(row[x_idx])
                        y = float(row[y_idx])
                        z = float(row[z_idx])
                    except (ValueError, IndexError):
                        continue
                    # Reject non-finite coordinates: float('nan')/'inf' parse fine but blow up
                    # later in FOV pixel mapping (round(nan)/round(inf)).
                    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                        continue
                    points.append((region_id, x, y, z))
        return points

    def export_focus_points(self):
        """Export focus points to a CSV file"""
        if not self.focus_points:
            QMessageBox.warning(self, "No Focus Points", "There are no focus points to export.")
            return

        file_path, _ = QFileDialog.getSaveFileName(self, "Export Focus Points", "", "CSV Files (*.csv);;All Files (*)")
        if not file_path:
            return
        if not file_path.lower().endswith(".csv"):
            file_path += ".csv"

        try:
            self._write_focus_points_csv(file_path)
            self.status_label.setText(f"Exported {len(self.focus_points)} points to {file_path}")
        except Exception as e:
            QMessageBox.critical(self, "Export Error", f"Failed to export focus points: {str(e)}")

    def import_focus_points(self):
        """Import focus points from a CSV file"""
        file_path, _ = QFileDialog.getOpenFileName(self, "Import Focus Points", "", "CSV Files (*.csv);;All Files (*)")
        if not file_path:
            return

        # Whole body guarded so a failure anywhere (parse, region-mismatch dialog, state
        # assignment, display refresh) surfaces a dialog rather than only logging via the Qt
        # excepthook and leaving the widget silently half-updated.
        try:
            imported_points = self._read_focus_points_csv(file_path)

            # If by_region is checked, validate regions
            if self.by_region_checkbox.isChecked():
                scan_regions = set(self.scanCoordinates.region_centers.keys())
                focus_regions = set(region_id for region_id, _, _, _ in imported_points)
                if not focus_regions == scan_regions:
                    response = QMessageBox.warning(
                        self,
                        "Region Mismatch",
                        f"The imported focus points have regions: {', '.join(sorted(focus_regions))}\n\n"
                        f"Current scan has regions: {', '.join(sorted(scan_regions))}\n\n"
                        "Import anyway (disable 'By Region') or cancel?",
                        QMessageBox.Ok | QMessageBox.Cancel,
                        QMessageBox.Cancel,
                    )
                    if response == QMessageBox.Cancel:
                        return
                    else:
                        # User chose to continue, uncheck by_region
                        self.by_region_checkbox.setChecked(False)

            # Replace existing points with the imported ones. Captured laser-AF offsets
            # belong to the replaced points, so they are dropped (re-capture per region).
            self.focus_points = imported_points
            self._clear_region_offsets()
            self.update_point_list()
            self.update_focus_point_display()
            self.status_label.setText(f"Imported {len(imported_points)} focus points")
        except ValueError as e:
            QMessageBox.warning(self, "Invalid Format", str(e))
        except Exception as e:
            QMessageBox.critical(self, "Import Error", f"Failed to import focus points: {str(e)}")

    def on_regions_updated(self):
        if not self._allow_updating_focus_points_on_signal:
            return
        if self.scanCoordinates.has_regions():
            self.generate_grid(self.rows_spin.value(), self.cols_spin.value())

    def disable_updating_focus_points_on_signal(self):
        self._allow_updating_focus_points_on_signal = False

    def enable_updating_focus_points_on_signal(self):
        self._allow_updating_focus_points_on_signal = True

    def setEnabled(self, enabled):
        self.enabled = enabled
        super().setEnabled(enabled)
        self.navigationViewer.focus_point_overlay_item.setVisible(enabled)
        self.on_regions_updated()

    def resizeEvent(self, event):
        """Handle resize events to maintain button sizing"""
        super().resizeEvent(event)
        self.update_z_btn.setFixedWidth(self.edit_point_btn.width())
